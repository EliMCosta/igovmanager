"""Token engine of executable process deployments.

Service functions (start, cancel, retry, resolve) write rows and enqueue a ``bpms.signal`` job;
the job (``signal``) applies the signal and moves the instance's ACTIVE tokens until none is left.
Every element kind is entered through ``_enter`` and every activity leaves through ``_leave``; an
expression or path problem opens an incident on its token instead of failing the job.
"""

import hashlib
import hmac
import json
import logging
import time
from contextvars import ContextVar
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace
from uuid import UUID

import httpx
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, models, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.text import capfirst, format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.audit import audit_actor_id, serialize_instance
from core.audit import digest as audit_digest
from core.forms import person_label
from core.holders import holder_for, resolve_position
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    Notification,
    NotificationSeverity,
    OrganizationUnit,
    Position,
    RoleAssignment,
    ServiceAccount,
)
from core.module_access import ModuleDisabled, current_availability
from core.outbound import normalized_origin, pinned_request, resolve_destination
from core.permissions import (
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    unit_tree,
    unit_tree_scope,
)
from core.review import notify, record_transition, request_subject, settle_requests
from governance import models as m
from governance.bpms_models import (
    OPEN_STATES,
    RESERVED_VARIABLES,
    ProcessIncident,
    ProcessInstance,
    ProcessSubscription,
    ProcessToken,
    reserved_problem,
    unit_line,
    usable_connectors,
)
from governance.release_models import ReleaseStage
from governance.services import bpm, bpms_events, bpms_plan, bpms_projection
from governance.services.bpm_steps import step_predecessors
from governance.services.bpmn_ids import display_code
from governance.services.bpms_compile import (
    BINDING,
    element_label,
    message_waits,
    profile,
    project_problems,
    start_due,
)
from governance.services.bpms_compile import _cannot_perform as cannot_perform
from governance.services.bpms_compile import _performer as performer_problem
from governance.services.bpms_expr import (
    CYCLE,
    DURATION,
    ExpressionError,
    add_months,
    as_text,
    check_value,
    evaluate,
    fill,
    next_time,
    value,
)
from work import flows
from work.adapters import SourceTaskSpec
from work.custom_fields import _value as _field_value
from work.custom_fields import clean_custom_values, definitions
from work.flow_types import get_flow_type
from work.models import (
    TERMINAL_PROJECT_STATUSES,
    Project,
    ProjectStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskStructure,
    TaskTemplate,
)
from work.permissions import (
    can_view_task,
    eligible_users,
    is_project_manager,
    pool_eligible_user_ids,
    required_capability_action,
    task_pool_policy,
)
from work.project_services import WorkCalendar, lock_graph
from work.project_services import record as record_project
from work.services import (
    close_source_task,
    create_task,
    reassign_source_task,
    transition_task,
    upsert_source_task,
)
from work.task_workflow import ACTIONS as TASK_ACTIONS

logger = logging.getLogger(__name__)
JOB = "bpms.signal"
SOURCE = "governance.processtoken"
MAX_STEPS = 1000
MAX_VARIABLES = 256 * 1024
MAX_DEPTH = 10
MAX_HOPS = 10
MAX_RECIPIENTS = 50
MAX_RESPONSE = 64 * 1024
HTTP_SECONDS = 10
HTTP_JOB = "bpms.http"
DRY_RUN = {"dry_run": True}
INTERNAL_KEY = "govtic:"  # idempotency keys of internal sends; refused from clients
RUNNING, ACTIVE, WAITING, DONE, CANCELLED = "RUNNING", "ACTIVE", "WAITING", "DONE", "CANCELLED"
SUSPENDED = ProcessInstance.State.SUSPENDED
# What a suspended instance keeps for its resume: what wakes its tokens. A start, a retry or a cancel needs
# nothing kept (the resume runs its active tokens; a cancel ends it suspended or not).
DEFERRED = {"task", "child", "http", "resolve", "leave", "timer", "message", "event"}
LIVE = (ACTIVE, WAITING)
Kind = ProcessIncident.Kind
Starts = m.ProcessStartTrigger.Kind
STOPPED = (m.Lifecycle.SUSPENDED, m.Lifecycle.RETIRING, m.Lifecycle.RETIRED)
# Set while a signal job runs: the records the engine creates or changes never start processes.
ENGINE_WRITING = ContextVar("bpms_engine_writing", default=False)


def instance_url(instance):
    return reverse("management:process-instance-detail", args=[instance.pk])


# Where an instance may start ---------------------------------------------------------------


def _in_force(process):
    """The revision in force of ``process`` (an ``OuterRef``): its latest adoption, as ``bpm.latest_baseline``
    orders them."""
    latest = m.ProcessBaselineAdoption.objects.filter(process=process).order_by("-created_at", "pk")
    return Subquery(latest.values("revision")[:1])


# A deployment of the version an open cycle implements: the pilot.
PILOT = Q(revision__cycle__state="IMPLEMENT", revision__cycle__selected=F("revision"))


def live_deployment(process):
    revision = bpm.latest_baseline(process)
    return m.ProcessDeployment.objects.filter(revision=revision).first() if revision else None


def pilot_deployment(process):
    """The deployment of the version the open cycle implements; a critical one also on a test stage."""
    deployment = m.ProcessDeployment.objects.filter(PILOT, process=process).first()
    if deployment and bpm.cycle_requires_change(process.bpm_cycles.get(revisions=deployment.revision_id)):
        staged = ReleaseStage.objects.filter(
            target__environment="TEST",
            state__in=[ReleaseStage.State.DEPLOYED, ReleaseStage.State.ACCEPTED],
            stage_items__item__version__process_revision=deployment.revision_id,
        )
        return deployment if staged.exists() else None
    return deployment


def deployments(processes):
    """The live and pilot deployments of ``processes`` in one query, a critical pilot even before its test
    stage: the versions a model sending them messages is prepared for."""
    return m.ProcessDeployment.objects.filter(process__in=processes).filter(
        Q(revision=_in_force(OuterRef("process"))) | PILOT
    )


def waited_messages(processes):
    """{process code: [message names]} the live or pilot deployment of each process waits for: what a send to
    it may name. A process without either is absent; one whose versions wait for no message maps to []."""
    names = {}
    for code, graph in deployments(processes).values_list("process__code", "graph"):
        names.setdefault(code, set()).update(message_waits(graph["nodes"]))
    return {code: sorted(found) for code, found in names.items()}


def live_triggers():
    """Start triggers of the deployments in force of processes that start instances."""
    return m.ProcessStartTrigger.objects.filter(
        deployment__revision=_in_force(OuterRef("deployment__process"))
    ).exclude(deployment__process__lifecycle__in=STOPPED)


def _deployment(process, is_test):
    """(deployment, "") of a start, or (None, why it cannot start)."""
    if process.lifecycle in STOPPED:
        return None, _("A suspended or retiring process starts no new instances.")
    pilot = pilot_deployment(process) if is_test else None
    if process.lifecycle == m.Lifecycle.PLANNED:
        return (
            (pilot, "")
            if pilot
            else (None, _("A planned process starts only test instances of its pilot version."))
        )
    deployment = pilot or live_deployment(process)
    return (deployment, "") if deployment else (None, _("This process has no executable version in force."))


def start_blocker(process, *, is_test) -> str:
    return _deployment(process, is_test)[1]


def start_deployment(process, *, is_test):
    """The deployment a start uses (a test run's pilot, else the version in force), or None: see ``start_blocker``."""
    return _deployment(process, is_test)[0]


def person_starts(deployment):
    """The start events of ``deployment`` that a person or the API starts: its top-level ones without a trigger."""
    nodes = deployment.graph["nodes"]
    return [ident for ident in deployment.graph["starts"] if nodes[ident]["event"] is None]


def can_start_manually(user, process) -> bool:
    """The process owner, or whoever operates processes in its unit and can view the process."""
    if not (user and user.is_active):
        return False
    if user.pk == process.owner_id:
        return True
    if not has_action_capability(
        user, CapabilityCode.PROCESSES_MANAGE, "execute", unit_id=str(process.unit_id)
    ):
        return False
    return authorized_queryset(
        m.ITProcess.objects.filter(pk=process.pk),
        user,
        roles=action_capability_candidates(CapabilityCode.PROCESSES_MANAGE, "read"),
    ).exists()


def require_operator(user, process):
    if not can_start_manually(user, process):
        raise PermissionDenied(_("Only the process owner or its managers can operate its instances."))


OWNER_LOCKED = gettext_lazy(
    "Only the process owner or its managers can change the owner and unit of a process the platform executes."
)


def can_change_owner(user, process) -> bool:
    """The owner and the unit of a process the platform executes decide who operates it (and who the
    engine acts as): only its operators change them. A process never deployed is documentary."""
    return not process.deployments.exists() or can_start_manually(user, process)


def consent_problem(owner, target):
    """Why a process owned by ``owner`` may not call or message ``target``, or None: its owner must be
    able to operate the target, as an API caller must."""
    if not can_start_manually(owner, target):
        return _("The owner of this process can't operate the process “%(code)s”.") % {"code": target.code}
    return None


# Service functions -------------------------------------------------------------------------


def _enqueue(key, run_at=None, **payload):
    return BackgroundJob.enqueue(JOB, payload, unique_key=key, run_at=run_at)


def check_variables_size(variables):
    try:
        size = len(json.dumps(variables).encode())
    except (TypeError, ValueError, RecursionError) as exc:  # not JSON, or nested too deeply
        raise ValidationError(_("Process variables must be a record of named values.")) from exc
    if size > MAX_VARIABLES:
        raise ValidationError(_("Process variables are limited to 256 KB."))


def check_input(values):
    """What a client, a message or a call hands to an instance as variables: a record within the size
    limit that names none of the ``RESERVED_VARIABLES`` at its top level."""
    if not isinstance(values, dict):
        raise ValidationError(_("Process variables must be a record of named values."))
    check_variables_size(values)
    if problem := reserved_problem(values):
        raise ValidationError(problem)


@transaction.atomic
def start(
    actor,
    process,
    *,
    element_id=None,
    variables=None,
    business_key="",
    is_test=False,
    subject=None,
    responsibilities=None,
    target_date=None,
    expected_deployment_id=None,
):
    """A person (or an API client) starts the process at one of its start events without a trigger, whose
    form, when it has one, makes the variables the values of its task template's active fields, typed (a
    number field's a number, a date field's an ISO date); or an operator at a record-event start for
    ``subject``, a record of its type, to pilot it or to make up for a missed event: it starts as the event
    would, for a record as its event leaves it (``_unlike``), its refusal raised as such. ``responsibilities``
    sets who holds the responsibilities the version declares (``_check_responsibilities``); ``target_date`` is
    the day a list of steps should end by (``bpms_plan``)."""
    lock_graph()
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    require_operator(actor, process)
    deployment, blocker = _deployment(process, is_test)
    if blocker:
        raise ValidationError(blocker, code="blocked")
    if expected_deployment_id is not None and deployment.pk != expected_deployment_id:
        raise ValidationError(
            _("The process deployment changed. Review the current version before starting."),
            code="deployment_changed",
        )
    business_key = str(business_key or "")
    if len(business_key) > ProcessInstance._meta.get_field("business_key").max_length:
        raise ValidationError(_("The reference has at most 120 characters."))
    if target_date is not None and not _is_list_of_steps(deployment.graph):
        raise ValidationError(_("Only a list of steps takes a target date."))
    project = parent = None
    events = deployment.triggers.filter(kind=Starts.EVENT, element_id=element_id)
    trigger = subject is not None and events.filter(object_type=subject._meta.label_lower).first()
    if trigger:
        values = bpms_events.payload(trigger.object_type, subject, trigger.filter.get("template"))
        if refusal := _unlike(trigger, subject) or _refusal(trigger, process, subject, values):
            raise ValidationError(refusal)
        variables, business_key = _record_variables(values), str(subject.pk)
        if not is_test:  # as the event would: a project event's instance is its project's
            project, parent, refusal = _event_project(trigger, process, subject, actor, manual=True)
            if refusal:
                raise ValidationError(refusal)
    elif subject is not None:  # the version that starts (a pilot) may start otherwise at this event
        raise ValidationError(_("This start event does not start the process for records of this type."))
    else:
        element_id, variables = _manual_start(deployment, element_id, variables)
    responsibilities = _check_responsibilities(responsibilities, deployment, project)
    instance = _start_at(
        deployment,
        element_id,
        actor=actor,
        variables=variables,
        business_key=business_key,
        is_test=is_test,
        subject=subject,
        responsibilities=responsibilities,
        target_date=target_date,
        project=project,
        project_parent=parent,
    )
    _project_started(instance, actor)
    return instance


def _manual_start(deployment, element_id, variables):
    """(element_id, variables) of a start by a person: one of the starts without a trigger (the only one when
    none is named), whose form, when it has one, types the variables."""
    manual = person_starts(deployment)
    if element_id is None and len(manual) == 1:
        element_id = manual[0]
    if element_id not in manual:  # an event start without its record too
        raise ValidationError(_("Choose one of the start events that a person starts."))
    if form := deployment.graph["nodes"][element_id].get("form"):
        # Its fields are the variables, typed: another key or an empty required field is refused.
        if not isinstance(variables or {}, dict):
            raise ValidationError(_("Process variables must be a record of named values."))
        template = TaskTemplate.objects.filter(pk=form).first()
        variables = clean_custom_values(None, variables, template=template)
    if variables is not None:  # once typed: the page gives dates and decimals, which are no JSON
        check_input(variables)
    return element_id, variables


# Processes in projects ------------------------------------------------------------------------

OPEN_PROJECT = (ProjectStatus.PLANNED, ProjectStatus.ACTIVE)


def _project_deployment(process, project):
    """(deployment, "") a start of ``process`` in ``project`` uses, or (None, why it cannot start there)."""
    if process.lifecycle != m.Lifecycle.ACTIVE:
        return None, _("Only an active process starts in a project.")
    deployment = live_deployment(process)
    if deployment is None or not deployment.project_use:
        return None, _("The version in force of this process isn't available for projects.")
    if problems := project_problems(deployment.graph):
        return None, " ".join(problems)
    if not _sees(process, project.unit_id, line=True):
        return None, _("This process doesn't serve the unit of this project.")
    if project.status not in OPEN_PROJECT:
        return None, _("Processes start only in planned or active projects.")
    return deployment, ""


def can_start_in_project(user, process, project) -> str:
    """Why ``user`` can't start ``process`` in ``project``, or "": its manager starts the processes whose version
    in force is available for projects, when the project unit is in the process unit line."""
    if not is_project_manager(user, project):
        return _("Only the project manager can start processes in this project.")
    deployment, blocker = _project_deployment(process, project)
    if not blocker and not person_starts(deployment):
        return _("This process starts only on project events, not by a person.")
    return blocker


def project_processes(user, project):
    """The processes ``user`` may start in ``project`` (``can_start_in_project``), in two queries; the version
    toggle refuses one with ``project_problems``, which ``start_in_project`` checks again."""
    if project.status not in OPEN_PROJECT or not is_project_manager(user, project):
        return m.ITProcess.objects.none()
    available = m.ProcessDeployment.objects.filter(
        process=OuterRef("pk"), revision=_in_force(OuterRef("process")), project_use=True
    )
    if project.unit_id:
        line = Q(unit_id__in=unit_line(project.unit_id))  # whose line holds the project unit, both ways
    else:
        line = Q(unit_id__in=[unit for unit, parent in unit_tree().parent.items() if not parent])
    found = m.ITProcess.objects.filter(line, Exists(available), lifecycle=m.Lifecycle.ACTIVE)
    # Only those a person starts: a version started on project events alone is not offered.
    graphs = m.ProcessDeployment.objects.filter(
        process__in=found, revision=_in_force(OuterRef("process")), project_use=True
    ).values_list("process_id", "graph")
    return found.filter(pk__in=[pk for pk, graph in graphs if person_starts(SimpleNamespace(graph=graph))])


def _task_spec(graph, node):
    """The task spec of ``node`` (for a user/manual task, or the lane of a call activity of a task template)."""
    spec = node.get("task")
    if spec is None and node.get("kind") == "callActivity" and (node.get("call") or {}).get("task_template"):
        return (graph.get("lanes") or {}).get(node.get("lane")) or {}
    return spec or {}


def _fixed_people(graph, process, actor):
    """{person: [task names]} of the tasks of ``graph`` a fixed performer (starter, owner, user) does."""
    people = {}
    for ident, node in graph["nodes"].items():
        performer = _task_spec(graph, node).get("performer") or ""
        if performer in {"starter", "owner"}:
            starter = (
                performer == "starter"
                and actor is not None
                and not ServiceAccount.objects.filter(user=actor).exists()
            )
            person = actor.pk if starter else process.owner_id
        elif performer.startswith("user:") and performer[5:].isascii() and performer[5:].isdigit():
            person = int(performer[5:])
        elif performer.startswith("position:"):
            try:
                position = (
                    Position.objects.filter(pk=performer[9:], active=True)
                    .select_related("unit", "occupant")
                    .first()
                )
            except (ValueError, ValidationError):
                position = None
            person = resolve_position(position) if position else None
        else:
            continue
        people.setdefault(person, []).append(node["name"] or display_code(process, ident))
    return people


def _team_problem(graph, process, project, actor):
    """Why the team of ``project`` can't carry out ``graph``'s tasks of fixed performer or unit, or "": they
    must be on it, and the units in it."""
    for person, _names in _fixed_people(graph, process, actor).items():
        if person is None:
            return _("No one occupies this position or the seats above it.")
        if not _on_team(project, person):
            user = get_user_model().objects.filter(pk=person).first()
            if user is None:
                return _("No active user has this id.")
            return _("Add %(person)s to the project team before starting this process.") % {
                "person": person_label(user)
            }
    team = _team_units(project)
    for node in graph["nodes"].values():
        unit = _task_spec(graph, node).get("unit")
        if unit and str(UUID(str(unit))) not in team:
            return _(
                "A step of this process is carried out in %(unit)s: add a member of that unit to the project "
                "team before starting it."
            ) % {"unit": OrganizationUnit.objects.get(pk=unit)}
    return ""


@transaction.atomic
def start_in_project(
    actor,
    process,
    project,
    *,
    business_key,
    parent=None,
    responsibilities=None,
    variables=None,
    start_key="",
    element_id=None,
    target_date=None,
    expected_deployment_id=None,
):
    """The project manager starts the process in ``project``: its tasks are the project's, under the delivery
    ``parent`` (required unless the project is agile), named after ``business_key`` (the reference that tells
    runs apart). The manager need not operate the process. A repeated ``start_key`` returns its instance."""
    if not current_availability().enabled("processes"):
        raise ModuleDisabled(_("This module has been disabled by the administrator."))
    lock_graph()
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not is_project_manager(actor, project):
        raise PermissionDenied(_("Only the project manager can start processes in this project."))
    start_key = str(start_key or "").strip()
    if len(start_key) > ProcessInstance._meta.get_field("start_key").max_length:
        raise ValidationError(_("This start key is too long."))
    if start_key and (found := process.instances.filter(start_key=start_key).first()):
        if found.project_id != project.pk:  # the key is unique per process
            raise ValidationError(_("This start key belongs to another start of this process."))
        return found  # a form sent twice
    deployment, blocker = _project_deployment(process, project)
    if blocker:
        raise ValidationError(blocker)
    if expected_deployment_id is not None and deployment.pk != expected_deployment_id:
        raise ValidationError(
            _("The process deployment changed. Review the current version before starting."),
            code="deployment_changed",
        )
    business_key = str(business_key or "").strip()
    if not business_key:
        raise ValidationError(_("Give the reference that tells this run apart."))
    if len(business_key) > ProcessInstance._meta.get_field("business_key").max_length:
        raise ValidationError(_("The reference has at most 120 characters."))
    if parent is not None:
        parent = (
            project.tasks.filter(pk=parent.pk, structure_type=TaskStructure.PACKAGE)
            .exclude(status=TaskStatus.CANCELLED)
            .first()
        )
        if parent is None:
            raise ValidationError(_("Choose an open delivery of this project."))
    elif not project.is_agile:
        raise ValidationError(_("Choose the project delivery the process works under."))
    element_id, variables = _manual_start(deployment, element_id, variables)
    responsibilities = _check_responsibilities(responsibilities, deployment, project)
    if problem := _team_problem(deployment.graph, process, project, actor):
        raise ValidationError(problem)
    instance = _start_at(
        deployment,
        element_id,
        actor=actor,
        variables=variables,
        business_key=business_key,
        project=project,
        project_parent=parent,
        responsibilities=responsibilities,
        start_key=start_key,
        target_date=target_date,
    )
    record_project(
        project,
        actor,
        "PROCESS_STARTED",
        format_lazy(
            gettext_lazy("Process {value0} started: {value1}"), value0=process.name, value1=business_key
        ),
        metadata={"instance": str(instance.pk), "process": str(process.pk)},
    )
    return instance


# Processes run for a record --------------------------------------------------------------------


def context_type(instance):
    """The flow type (``work.flow_types``) of the record an instance runs for, or None."""
    return get_flow_type(instance.context) if instance.context else None


def context_subject(instance):
    """The record a context instance runs for (None if it is gone), read once per instance object."""
    if not hasattr(instance, "_context_subject"):
        flow_type = context_type(instance)
        instance._context_subject = (
            flow_type.model.objects.filter(pk=instance.subject_id).first() if flow_type else None
        )
    return instance._context_subject


def operates_context(user, instance) -> bool:
    """Whether ``user`` operates the flows of the record an instance runs for (and so may cancel it)."""
    subject = context_subject(instance)
    return subject is not None and flows.can_operate(user, context_type(instance), subject)


def serves(process, flow_type, subject) -> bool:
    """A process runs for a record of its unit line, as in projects."""
    return _sees(process, flow_type.unit_id(subject), line=True)


def can_set_default_process(user) -> bool:
    """Which process a kind of record runs by default is set by who manages record flows."""
    return bool(user) and has_action_capability(
        user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id=""
    )


def default_change_problem(user, process, changes) -> str:
    """Why ``user`` can't make ``changes`` (``flow_type``, ``default_for_flow_type``) to ``process`` (None: a new
    one), or "": marking or unmarking the default process of a kind, or moving a default process to another
    kind, needs ``can_set_default_process`` (the form and the API both ask)."""
    if can_set_default_process(user):
        return ""
    old_type, was = (process.flow_type, process.default_for_flow_type) if process else ("", False)
    if was and changes.get("flow_type", old_type) != old_type:  # cleared or moved to another kind
        return _("Whoever manages record flows changes what a default process runs for.")
    if bool(changes.get("default_for_flow_type", was)) != was:
        return _("Whoever manages record flows sets the default process of a kind of record.")
    return ""


def default_process(flow_type_code):
    """The process that runs for records of ``flow_type_code`` by default (``ITProcess.default_for_flow_type``),
    while its version in force is a list of steps; else None."""
    process = m.ITProcess.objects.filter(
        flow_type=flow_type_code, default_for_flow_type=True, lifecycle=m.Lifecycle.ACTIVE
    ).first()
    deployment = live_deployment(process) if process else None
    return process if deployment and _is_list_of_steps(deployment.graph) else None


@transaction.atomic
def start_in_context(actor, process, flow_type_code, subject, *, target_date=None):
    """``actor`` starts ``process``, a list of steps that runs for records of ``flow_type_code``, for ``subject``,
    as a flow of that type starts: who operates the type's flows on the record (not the process's
    operators), when the type accepts it (``is_open``, ``start_blocker``), one open instance per record; due by
    ``target_date``, else the record's; its unitless steps work in the record's unit, and the type marks the
    record (``on_start``) in the same transaction."""
    if not current_availability().enabled("processes"):
        raise ModuleDisabled(_("This module has been disabled by the administrator."))
    lock_graph()
    flow_type = get_flow_type(flow_type_code)
    if flow_type is None:
        raise ValidationError(_("Unknown flow type."))
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    if process.flow_type != flow_type.code:
        raise ValidationError(_("This process does not run for this kind of record."))
    subject = flow_type.model.objects.select_for_update().get(pk=subject.pk)
    flows.require_operate(actor, flow_type, subject)
    if not flow_type.is_open(subject):
        raise ValidationError(_("This record no longer accepts a flow."))
    if blocker := getattr(flow_type, "start_blocker", lambda _subject: "")(subject):
        raise ValidationError(blocker)
    if not serves(process, flow_type, subject):
        if not (unit := flow_type.unit_id(subject)):
            raise ValidationError(_("This process doesn't serve records without a unit."))
        raise ValidationError(
            _("This process doesn't serve records of %(unit)s.")
            % {"unit": OrganizationUnit.objects.get(pk=unit)}
        )
    running = ProcessInstance.objects.filter(
        context=flow_type.code, subject_id=str(subject.pk), state__in=OPEN_STATES
    )
    if running.exists():
        raise ValidationError(_("A flow is already running for this record."))
    deployment, blocker = _deployment(process, False)
    if blocker:
        raise ValidationError(blocker)
    if profile(deployment.graph):
        raise ValidationError(
            _("Only a process whose version in force is a list of steps runs for a record.")
        )
    element_id, variables = _manual_start(deployment, None, None)
    subject_target_date = flow_type.target_date(subject)
    try:
        with transaction.atomic():
            instance = _start_at(
                deployment,
                element_id,
                actor=actor,
                variables=variables,
                business_key=str(subject)[: ProcessInstance._meta.get_field("business_key").max_length],
                subject=subject,
                target_date=target_date or subject_target_date,
                subject_target_date=subject_target_date,
                context=flow_type.code,
            )
    except IntegrityError as exc:  # another start for the record got there first
        raise ValidationError(_("A flow is already running for this record.")) from exc
    instance._context_subject = subject
    flow_type.on_start(instance, actor=actor)
    return instance


def reconcile_contexts():
    """The daily job terminates the open instances whose record is gone or no longer accepts a flow
    (``is_open``): each in its own transaction, a failure logged and counted without stopping the others."""
    result = {"terminated": 0, "failures": 0}
    pending = ProcessInstance.objects.filter(state__in=OPEN_STATES).exclude(context="")
    for pk in list(pending.order_by("pk").values_list("pk", flat=True)):
        try:
            with transaction.atomic():
                lock_graph()
                instance = (
                    ProcessInstance.objects.select_for_update().filter(pk=pk, state__in=OPEN_STATES).first()
                )
                flow_type = instance and context_type(instance)
                if flow_type is None:
                    continue
                subject = context_subject(instance)
                if subject is None or not flow_type.is_open(subject):
                    _terminate(instance, None, reason=_("The record was closed."))
                    result["terminated"] += 1
        except Exception:
            logger.exception("Process instance reconciliation failed: %s", pk)
            result["failures"] += 1
    return result


@transaction.atomic
def end_for_record(instance, *, actor=None, reason=""):
    """Terminates an instance run for a record because the record's own service ended its flow (the record was
    closed or cancelled), as ``work.flows.cancel_for_subject`` cancels a flow: no permission check of its own.
    False when it had already ended.

    ponytail: the caller already holds the record's row (``close_contract``), so the graph lock comes after it,
    while ``start_in_context`` takes the graph, then the record: a close racing a start of the same record can
    deadlock on PostgreSQL (one side fails and retries). Legacy ``cancel_run`` has the same order through
    ``close_source_task``; take ``lock_graph()`` first in the records' close/cancel services if that shows."""
    lock_graph()
    instance = (
        ProcessInstance.objects.select_for_update().filter(pk=instance.pk, state__in=OPEN_STATES).first()
    )
    if instance is None:
        return False
    _terminate(instance, actor, reason=reason)
    return True


def _start_at(
    deployment,
    element_id,
    *,
    actor=None,
    variables=None,
    business_key="",
    is_test=False,
    subject=None,
    key=None,
    parent_token=None,
    digest=None,
    hops=0,
    project=None,
    project_parent=None,
    responsibilities=None,
    start_key="",
    target_date=None,
    context="",
    subject_target_date=None,
):
    """An instance waiting to leave ``element_id``, any start of the deployment; the caller holds the locks. A
    list of steps (``bpms_compile.profile``) is planned: its start makes every step's task (``_plan``)."""
    variables = {} if variables is None else variables
    if not isinstance(variables, dict):
        raise ValidationError(_("Process variables must be a record of named values."))
    check_variables_size(variables)
    process = deployment.process
    instance = ProcessInstance.objects.create(
        deployment=deployment,
        process=process,
        unit_id=process.unit_id,
        business_key=business_key,
        subject_type=subject._meta.label_lower if subject is not None else "",
        subject_id=str(subject.pk) if subject is not None else "",
        subject_target_date=subject_target_date,
        variables=variables,
        is_test=is_test,
        started_by=actor,
        parent=parent_token and parent_token.instance,
        parent_token=parent_token,
        hops=hops,
        project=project,
        project_parent=project_parent,
        responsibilities=responsibilities or {},
        start_key=start_key,
        planned=_is_list_of_steps(deployment.graph),
        target_date=target_date,
        context=context,
    )
    ProcessToken.objects.create(instance=instance, element_id=element_id)
    metadata = {"element": element_id, "test": is_test} | ({"project": str(project.pk)} if project else {})
    record_transition(instance, actor, "BPMS_INSTANCE_STARTED", metadata=metadata)
    bpms_projection.started(instance)
    _enqueue(
        key or f"bpms-start:{instance.pk}",
        kind="start",
        instance=str(instance.pk),
        **({"digest": digest} if digest else {}),
    )
    return instance


def _is_list_of_steps(graph):
    try:
        return not profile(graph) and bool(step_predecessors(graph))
    except KeyError:  # a graph compiled before the steps profile
        return False


@transaction.atomic
def start_timers():
    """Starts the instances of the live timer starts that are due, once per due time.

    A trigger due long ago (the worker was down) fires once and moves to its next future time.
    """
    now, started = timezone.now(), []
    due = live_triggers().filter(kind=Starts.TIMER, next_due__lte=now)
    if not due.exists():  # the usual minute: no lock taken
        return {"started": started}
    lock_graph()
    for trigger in due.select_related("deployment"):
        try:
            with transaction.atomic():  # one broken trigger does not hold the others back
                if instance := _start_timer(trigger, now):
                    started.append(str(instance.pk))
        except Exception:
            logger.exception(
                "Timer start %s of deployment %s failed.", trigger.element_id, trigger.deployment_id
            )
    return {"started": started}


def _start_timer(trigger, now):
    process = m.ITProcess.objects.select_for_update().get(pk=trigger.deployment.process_id)
    if _deployment(process, is_test=False)[0] != trigger.deployment:
        return None  # suspended, retiring or no longer live: kept for when it is live again
    key = f"bpms-start-timer:{trigger.pk}:{trigger.next_due.isoformat()}"
    m.ProcessStartTrigger.objects.filter(pk=trigger.pk).update(next_due=_next_start(trigger, now))
    if BackgroundJob.objects.filter(unique_key=key).exists():
        return None
    return _start_at(trigger.deployment, trigger.element_id, key=key)


def _next_start(trigger, after):
    """The next due time of a timer start after ``after``; none once a date or duration has fired or a
    cycle has run out."""
    timer = trigger.deployment.graph["nodes"][trigger.element_id]["event"]["timer"]
    return start_due(timer, trigger.deployment, after)[0]


def start_dates():
    """The daily bpms.date_starts job: a live date event (days before or after a record date) starts its
    process for each record whose day came within the last seven days, which covers a worker that was down
    and a record registered late. It takes no lock and only enqueues: the start job checks the rest, as for
    any record event. Once per process, start event, record and date: a version adopted later starts no
    second instance, and a date moved on (a contract extended) starts again."""
    today, enqueued = timezone.localdate(), 0
    with unit_tree_scope():
        events = live_triggers().filter(kind=Starts.EVENT, message_name__startswith="date:")
        for trigger in events.select_related("deployment__process"):
            try:
                with transaction.atomic():  # one broken trigger does not hold the others back
                    enqueued += _start_dates(trigger, today)
            except Exception:
                logger.exception(
                    "Date start %s of deployment %s failed.", trigger.element_id, trigger.deployment_id
                )
    return {"enqueued": enqueued}


def _start_dates(trigger, today):
    """How many start jobs of the date event ``trigger`` were enqueued today."""
    process, enqueued = trigger.deployment.process, 0
    _date, name, days = trigger.message_name.split(":")
    due = today - timedelta(days=int(days))  # the record date whose event day is today
    model = apps.get_model(trigger.object_type)
    timed = isinstance(model._meta.get_field(name), models.DateTimeField)  # its local date counts
    window = {f"{name}__date__range" if timed else f"{name}__range": (due - timedelta(days=6), due)}
    # ponytail: daily range scan per trigger; add an index on (due_date) if tasks reach millions
    records = startable(trigger, model.objects.filter(in_reach(process), **window))
    for field, ended in bpms_events.CATALOG[trigger.object_type].ended.items():
        records = records.exclude(**{f"{field}__in": ended})
    for pk, when in records.values_list("pk", name):
        day = timezone.localdate(when) if timed else when
        key = f"{process.pk}:{trigger.element_id}:{pk}:{day.isoformat()}"
        enqueued += _enqueue(
            f"bpms-date:{key}",
            kind="trigger",
            trigger=str(trigger.pk),
            record=str(pk),
            actor=None,
            start=f"bpms-date-start:{key}",
        )[1]
    return enqueued


def _locked(instance):
    lock_graph()
    return ProcessInstance.objects.select_for_update().get(pk=instance.pk)


def _manages_project_of(user, instance):
    return bool(instance.project_id) and is_project_manager(user, instance.project)


def can_read_data(user, instance) -> bool:
    """Who reads an instance's variables: its operators and, for a project instance, the project manager."""
    return _manages_project_of(user, instance) or can_start_manually(user, instance.process)


def _require_operator_or_manager(user, instance):
    if not instance.project_id:
        require_operator(user, instance.process)
    elif not (can_start_manually(user, instance.process) or _manages_project_of(user, instance)):
        raise PermissionDenied(_("Only the process operators or the project manager can do this."))


require_operator_or_manager = _require_operator_or_manager


def _locked_with_project(instance):
    """``instance`` locked as the engine locks it, its project's row first (graph → project → instance)."""
    lock_graph()
    project_id = ProcessInstance.objects.values_list("project_id", flat=True).get(pk=instance.pk)
    if project_id:
        Project.objects.select_for_update().filter(pk=project_id).first()
    return ProcessInstance.objects.select_for_update().get(pk=instance.pk)


@transaction.atomic
def cancel(actor, instance, *, reason):
    """Terminates a running instance with its tokens, their tasks and the instances they called; its operators,
    for a project instance the project manager, and for one run for a record who operates its flows."""
    instance = _locked_with_project(instance)
    if not operates_context(actor, instance):  # as a flow is cancelled
        _require_operator_or_manager(actor, instance)
    if not str(reason or "").strip():
        raise ValidationError(_("Please state a justification."))
    if instance.state not in OPEN_STATES:
        raise ValidationError(_("Only a running instance can be cancelled."))
    _terminate(instance, actor, reason=reason)
    return instance


@transaction.atomic
def terminate_for_project(project, actor, *, reason):
    """Terminates the running instances of ``project``, which is being cancelled, with all their open tasks; the
    caller holds the project row in a transaction. Their pending jobs find them ended and do nothing."""
    lock_graph()
    ended = []
    running = ProcessInstance.objects.select_for_update().filter(project=project, state__in=OPEN_STATES)
    for instance in running.order_by("pk"):
        _terminate(instance, actor, reason=reason)
        ended.append(instance)
    return ended


@transaction.atomic
def suspend_for_project(project, actor, *, reason):
    """Suspends the running instances of ``project``, which is being paused; the caller holds the project row.
    One its operators suspended stays as it is, and so stays suspended when the project resumes."""
    lock_graph()
    running = ProcessInstance.objects.select_for_update().filter(project=project, state=RUNNING)
    for instance in running.order_by("pk"):
        _suspend(instance, actor, with_project=True, reason=reason)


@transaction.atomic
def resume_for_project(project, actor):
    """Resumes the instances the pause of ``project`` suspended; the caller holds the project row."""
    lock_graph()
    paused = ProcessInstance.objects.select_for_update().filter(
        project=project, state=SUSPENDED, paused_with_project=True
    )
    for instance in paused.order_by("pk"):
        _resume(instance, actor)


@transaction.atomic
def suspend(actor, instance, *, reason):
    """Its operators pause a running instance: its steps wait and its tasks can't be completed until it resumes."""
    instance = _locked_with_project(instance)
    require_operator(actor, instance.process)
    if not str(reason or "").strip():
        raise ValidationError(_("Please state a justification."))
    if instance.state != RUNNING:
        raise ValidationError(_("Only a running instance can be suspended."))
    _suspend(instance, actor, reason=reason)
    return instance


@transaction.atomic
def resume(actor, instance, *, reason):
    """Its operators resume a suspended instance, unless its project is paused (it resumes with the project)."""
    instance = _locked_with_project(instance)
    require_operator(actor, instance.process)
    if not str(reason or "").strip():
        raise ValidationError(_("Please state a justification."))
    if instance.state != SUSPENDED:
        raise ValidationError(_("Only a suspended instance can be resumed."))
    if instance.project_id and instance.project.status == ProjectStatus.PAUSED:
        raise ValidationError(_("The project is paused: resume the project to resume this instance."))
    _resume(instance, actor, reason=reason)
    return instance


def _suspend(instance, actor, *, with_project=False, **metadata):
    instance.state, instance.paused_with_project = SUSPENDED, with_project
    instance.save(update_fields=["state", "paused_with_project", "updated_at"])
    record_transition(instance, actor, "BPMS_INSTANCE_SUSPENDED", metadata=metadata)


def _resume(instance, actor, **metadata):
    """Runs again: its active tokens go on, then what reached it while suspended applies in order (a timer due
    meanwhile fires now); a planned instance's schedule is projected again, its pause counted."""
    deferred = instance.deferred
    instance.state, instance.paused_with_project, instance.deferred = RUNNING, False, []
    instance.save(update_fields=["state", "paused_with_project", "deferred", "updated_at"])
    record_transition(instance, actor, "BPMS_INSTANCE_RESUMED", metadata=metadata)
    # No keys: each signal was deduplicated when it first came.
    # ponytail: the jobs are queued in this order, which one worker keeps; several workers may run two of them
    # at once and the graph lock then picks the order (a closed task against a timer, say), as for any jobs
    # racing while running; chain them (each queuing the next) if that ever matters.
    _enqueue(None, kind="resume", instance=str(instance.pk))
    for payload in deferred:
        if payload.get("kind") == "call":  # an HTTP call it had not sent
            BackgroundJob.enqueue(HTTP_JOB, {"token": payload["token"], "attempt": payload["attempt"]})
        else:
            _enqueue(None, **payload)
    if instance.planned:
        bpms_plan.schedule_reprojection(instance.pk)


@transaction.atomic
def change_responsibility(actor, instance, *, key, value):
    """Sets who holds the responsibility ``key`` of a running instance, checked as at its start, and hands them
    its open tasks; its operators or, for a project instance, the project manager."""
    instance = _locked_with_project(instance)
    _require_operator_or_manager(actor, instance)
    if instance.state not in OPEN_STATES:
        raise ValidationError(_("Only a running instance can change who performs its steps."))
    if key not in declared_responsibilities(instance.deployment.graph):
        raise ValidationError(_("The process declares no responsibility “%(key)s”.") % {"key": key})
    value = _check_holder(instance.deployment, key, str(value or "").strip(), instance.project)
    previous = instance.responsibilities.get(key, "")
    if value == previous:  # nothing changes: its tasks keep their progress
        return instance
    instance.responsibilities = {**instance.responsibilities, key: value}
    instance.save(update_fields=["responsibilities", "updated_at"])
    people = _people(BINDING + key, instance)
    sources = [str(instance.pk), *(str(pk) for pk in instance.tokens.values_list("pk", flat=True))]
    open_tasks = Task.objects.filter(
        source_type=SOURCE, source_object_id__in=sources, source_snapshot__binding=key
    ).exclude(status__in=[TaskStatus.DONE, TaskStatus.CANCELLED])
    for task in open_tasks.order_by("created_at", "pk"):
        task = reassign_source_task(
            task=task,
            actor=actor,
            assignee_id=people.get("assignee_id"),
            required_role_id=people.get("required_role_id"),
            required_capability_id=people.get("required_capability_id"),
        )
        if task.source_object_id == str(instance.pk):  # planned: told when its token arrives
            continue
        token = instance.tokens.get(pk=task.source_object_id)
        _notify_after_commit(
            _performers(task),
            f"bpms-task:{token.pk}:",
            title=format_lazy(gettext_lazy("Process task: {value0}"), value0=task.title_text),
            message=f"{instance.process.name} · {instance.title}"
            if instance.title
            else instance.process.name,
            link=reverse("management:task-detail", args=[task.pk]),
            about=token,
        )
    record_transition(
        instance,
        actor,
        "BPMS_RESPONSIBILITY_CHANGED",
        metadata={"responsibility": key, "from": previous, "to": value},
    )
    return instance


def _terminate(instance, actor=None, **metadata):
    _cancel(instance.tokens.filter(state__in=LIVE))  # monitoring records the stays left, then the end
    _finish(instance, ProcessInstance.State.TERMINATED, actor, **metadata)


def _settle(actor, incident, *, retrying=False, **details):
    instance = _locked(incident.instance)
    incident = ProcessIncident.objects.get(pk=incident.pk)
    require_operator(actor, instance.process)
    if incident.state != ProcessIncident.State.OPEN:
        raise ValidationError(_("This incident is already resolved."))
    incident.state, incident.resolved_by, incident.resolved_at = (
        ProcessIncident.State.RESOLVED,
        actor,
        timezone.now(),
    )
    incident.details = {**incident.details, **details}
    if retrying and incident.details.get("stage") == "leave":
        incident.details["retry_pending"] = True
    incident.save()
    token = instance.tokens.filter(pk=incident.token_id).first()
    live = instance.state in OPEN_STATES and token is not None and token.state == WAITING
    return instance, incident, token if live else None


@transaction.atomic
def retry(actor, incident):
    """Retry the outgoing flow of a completed activity, or enter the element again with a fresh token."""
    instance, incident, token = _settle(actor, incident, retrying=True)
    if token is None:  # its instance ended, or its path went on (a refused send)
        raise ValidationError(_("This incident can only be resolved."))
    if incident.details.get("stage") == "leave":
        record_transition(incident, actor, "BPMS_INCIDENT_RETRIED")
        _enqueue(
            f"bpms-retry:{incident.pk}",
            kind="leave",
            instance=str(instance.pk),
            token=str(token.pk),
            incident=str(incident.pk),
        )
        return incident
    _close(token, CANCELLED)
    # A task the token still had open (e.g. an INTERNAL incident while it waited) gives way to the new one.
    close_source_task(source_key=_task_key(token), cancelled=True)
    ProcessToken.objects.create(
        instance=instance, element_id=token.element_id, scope_id=token.scope_id, via_flow=token.via_flow
    )
    record_transition(incident, actor, "BPMS_INCIDENT_RETRIED")
    _enqueue(f"bpms-retry:{incident.pk}", kind="retry", instance=str(instance.pk))
    return incident


@transaction.atomic
def resolve(actor, incident, *, note):
    """A person settled the incident by hand: its path ends there, and its scope may complete."""
    note = str(note or "").strip()
    instance = _locked(incident.instance)
    require_operator(actor, instance.process)
    if not note:
        raise ValidationError(_("Please state a justification."))
    instance, incident, token = _settle(actor, incident, note=note)
    record_transition(incident, actor, "BPMS_INCIDENT_RESOLVED", metadata={"reason": note})
    if token is not None:
        _cancel([token])
        _enqueue(
            f"bpms-resolve:{incident.pk}", kind="resolve", instance=str(instance.pk), token=str(token.pk)
        )
    return incident


@transaction.atomic
def correct_variable(actor, instance, *, name, text, reason):
    """An operator sets the variable ``name`` while an open incident can be retried (its step waits, as
    ``retry`` needs; a refused send's has gone on), so that Retry runs the step with it: ``text`` is a value
    as a modeler writes one, over the case data (as written, ``{name}`` or ``=expression``). The trail names
    the variable and the reason; the value reaches it only in the digest of the variables."""
    instance = _locked(instance)
    require_operator(actor, instance.process)
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError(_("Please state a justification."))
    retryable = instance.incidents.filter(state=ProcessIncident.State.OPEN, token__state=WAITING)
    if instance.state not in OPEN_STATES or not retryable.exists():  # as ``retry`` needs
        raise ValidationError(_("Variables can be corrected only while an open incident can be retried."))
    if (
        not isinstance(name, str) or not name.isidentifier() or name.startswith("_")
    ):  # as expressions read names
        raise ValidationError(
            _(
                "A variable name has only letters, digits and underscores, "
                "and does not start with a digit or underscore."
            )
        )
    check_value(text)
    try:
        values = {name: value(text, _scope_values(instance))}
    except ExpressionError as exc:
        raise ValidationError(str(exc)) from exc
    check_input(values)
    _merge(instance, values)
    record_transition(
        instance, actor, "BPMS_VARIABLE_CORRECTED", metadata={"variable": name, "reason": reason}
    )
    return instance


# Messages -----------------------------------------------------------------------------------


@transaction.atomic
def correlate(actor, process, *, name, key, payload, idempotency_key=None, is_test=False, hops=0):
    """Delivers a message to the one waiting element of ``process`` (test instances only take test
    messages), else starts an instance at a message start; messages are not buffered.

    Refusals are ValidationErrors coded "missing" (nothing waits), "ambiguous", "blocked" or
    "reused" (the idempotency key came with another message). A repeated ``idempotency_key`` of the
    same caller returns the first result: the enqueued job's key and payload keep it. ``hops`` counts the
    internal sends in a row that led here; a start past ``MAX_HOPS`` is refused ("blocked").
    """
    lock_graph()
    if not isinstance(payload, dict):
        raise ValidationError(_("A message payload must be a record of named values."))
    check_input(payload)  # every message job comes from here: an internal send is checked as a client is
    _check_key(key)
    job_key = idempotency_key and f"bpms-msg:{process.pk}:{actor.pk if actor else ''}:{idempotency_key}"
    digest = audit_digest([name, key, payload, is_test])  # keyed: the job keeps it, not the message
    done = (
        job_key and BackgroundJob.objects.filter(unique_key=job_key).values_list("payload", flat=True).first()
    )
    if done and done.get("digest") != digest:
        raise ValidationError(_("This idempotency key was already used for another message."), code="reused")
    if done:
        return {"instance": done["instance"], "started": done["kind"] == "start"}
    waiting = list(
        ProcessSubscription.objects.filter(
            kind=ProcessSubscription.Kind.MESSAGE,
            active=True,
            message_name=name,
            correlation=key,
            instance__process=process,
            instance__state__in=OPEN_STATES,  # a suspended instance takes it when it resumes
            instance__is_test=is_test,
        )[:2]
    )
    if len(waiting) > 1:
        raise ValidationError(
            _("More than one waiting element matches this message; use a more specific correlation key."),
            code="ambiguous",
        )
    if waiting:
        instance = str(waiting[0].instance_id)
        _enqueue(
            job_key,
            kind="message",
            instance=instance,
            subscription=str(waiting[0].pk),
            payload=payload,
            at=timezone.now().isoformat(),  # an interrupted task done before this stays done
            digest=digest,
        )
        # Its name only: the payload (and the key) are case data, and the trail cannot be erased.
        record_transition(waiting[0].instance, actor, "BPMS_MESSAGE_ACCEPTED", metadata={"message": name})
        return {"instance": instance, "started": False}
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    deployment = (is_test and pilot_deployment(process)) or live_deployment(process)
    trigger = deployment and deployment.triggers.filter(kind=Starts.MESSAGE, message_name=name).first()
    if not trigger:
        raise ValidationError(_("No process instance is waiting for this message."), code="missing")
    if blocker := start_blocker(process, is_test=is_test):  # without one, it starts ``deployment``
        raise ValidationError(blocker, code="blocked")
    if hops > MAX_HOPS:
        raise ValidationError(
            _("Processes started each other by messages more than 10 times in a row."), code="blocked"
        )
    instance = _start_at(
        deployment,
        trigger.element_id,
        actor=actor,
        variables=payload,
        business_key=key,
        is_test=is_test,
        key=job_key,
        digest=digest,
        hops=hops,
    )
    return {"instance": str(instance.pk), "started": True}


OUTSIDE = gettext_lazy(
    "The other process now belongs to a unit outside the process unit, the units above it and the units below it."
)
MOVED = gettext_lazy("This task's unit is no longer in the process's units.")


def _left_the_line(unit, process):
    """Whether the unit a model names (an id in any spelling) is no longer in the unit line of ``process``."""
    return str(UUID(str(unit))) not in unit_line(process.unit_id)


def _deliver(payload):
    """A send job: the message goes to the target process; a refusal is an incident of the sender,
    whose instance this job does not lock. Run again, it delivers nothing twice."""
    token = ProcessToken.objects.select_related("instance__process__owner").get(pk=payload["token"])
    target = m.ITProcess.objects.get(pk=payload["process"])
    sender = token.instance.process
    try:
        if str(target.unit_id) not in unit_line(sender.unit_id):  # moved since approval
            raise ValidationError(OUTSIDE)
        if problem := consent_problem(sender.owner, target):  # owners and rights change after approval
            raise ValidationError(problem)
        return correlate(
            None,
            target,
            name=payload["name"],
            key=payload["correlation"],
            payload=payload["payload"],
            idempotency_key=f"{INTERNAL_KEY}send:{token.pk}",
            is_test=token.instance.is_test,
            hops=token.instance.hops + 1,
        )
    except ValidationError as exc:
        if not ProcessIncident.objects.filter(token=token, kind=Kind.SERVICE).exists():
            _open(token.instance, token, Kind.SERVICE, exc.messages[0])
        return {"refused": exc.messages[0]}


# Record-event starts ------------------------------------------------------------------------

TRIGGER_EVENTS = {
    (object_type, action) for object_type in bpms_events.CATALOG for action in ("CREATE", "UPDATE")
}


def observe(event):
    """Audit observer: enqueues the starts an audited record event triggers and wakes the instances waiting
    for it.

    It runs inside the writer's transaction while the audit trail's locks are held, so it costs nothing
    unless the write raises an event of the catalog (most saves, such as a title edit, raise none), and then
    one indexed read of the live triggers, and for a change (nothing waits for a record being created) one
    of the waits; the jobs check the rest. If it fails, ``core.audit`` keeps the audit row and the event is
    missed: v1 does not replay events from the audit log.
    """
    if ENGINE_WRITING.get() or event.after.get("source_type") == SOURCE:
        return  # records the engine creates or changes never start nor advance processes, nor do its tasks
    keys = bpms_events.raised(event.object_type, event.before, event.after, created=event.action == "CREATE")
    if not keys:
        return
    # ponytail: each trigger or wait that matches enqueues its job, about 5 statements and 1.2 ms inside the
    # writer's locks on PostgreSQL (13 ms more per write at 10 matching triggers, 120-130 ms at 100); enqueue
    # them with one bulk_create(ignore_conflicts=True) if many processes come to share an event.
    for trigger in live_triggers().filter(
        kind=Starts.EVENT, object_type=event.object_type, message_name__in=keys
    ):
        if trigger.filter.get("template") in (None, event.after.get("template")):
            _enqueue(
                f"bpms-trigger:{trigger.pk}:{event.pk}",
                kind="trigger",
                trigger=str(trigger.pk),
                record=event.object_id,
                actor=event.actor_id,
                start=f"bpms-trigger-start:{trigger.pk}:{event.pk}",
            )
    if event.action != "UPDATE":
        return
    waits = ProcessSubscription.objects.filter(  # the partial index bpms_sub_message
        kind=ProcessSubscription.Kind.EVENT,
        active=True,
        message_name__in=keys,
        correlation=f"{event.object_type}:{event.object_id}",
    )
    for pk, instance in waits.values_list("pk", "instance_id"):
        _enqueue(
            f"bpms-event:{pk}:{event.pk}",
            kind="event",
            instance=str(instance),
            subscription=str(pk),
            at=event.occurred_at.isoformat(),  # an interrupted task done before this stays done
        )


START_FAILED = gettext_lazy("Start condition failed: {value0}")
WAIT_FAILED = gettext_lazy("Wait condition failed: {value0}")


def _condition(process, element_id, condition, scope, title=START_FAILED):
    """Why ``condition`` of the element refuses ``scope``, or "" when it holds. One that cannot be evaluated
    also tells the process owner, once a day per element; neither carries the record's data."""
    try:
        if evaluate(condition, scope):
            return ""
        return _("The condition does not hold.")
    except ExpressionError as exc:
        logger.warning("The condition of %s of process %s fails: %s", element_id, process.pk, exc)
        if process.owner_id:
            _notify_after_commit(
                [process.owner],
                f"bpms-condition:{process.pk}:{element_id}:{timezone.localdate()}:",
                title=format_lazy(title, value0=display_code(process, element_id)),
                message=str(exc),
                link=reverse("management:process-detail", args=[process.pk]) + "#execution",
                severity=NotificationSeverity.WARNING,
            )
        return _("The condition cannot be evaluated: %(error)s") % {"error": exc}


def _refusal(trigger, process, record, values):
    """Why a record event does not reach ``process`` through ``trigger``, the first failing check as a plain
    sentence, or "". The condition reads ``values``, the ``record`` variable made from the saved record."""
    if getattr(record, "source_type", "") == SOURCE:
        return _("Tasks of process instances start no processes.")
    if not _sees(process, record.unit_id):
        return _("The record is outside the process unit and the units below it.")
    if trigger.filter.get("template") not in (None, str(getattr(record, "template_id", ""))):
        return _("The task is of another template.")
    if trigger.condition:
        return _condition(process, trigger.element_id, trigger.condition, {"record": values})
    return ""


def _unlike(trigger, record):
    """Why a record started by hand is not one its event describes, or "": it has the person, the state or the
    project moment its event names (any record was created), and a date event needs its date and skips an
    ended record as the daily job does, but not one whose day is past: a recovery may come late."""
    kind, _sep, rest = trigger.message_name.partition(":")
    moments = {"received", "state", *bpms_events.CATALOG[trigger.object_type].reached}
    if kind in moments and not bpms_events.holds(
        trigger.object_type, trigger.message_name, serialize_instance(record)
    ):
        return _("The record does not match the event: %(event)s.") % {
            "event": bpms_events.describe(trigger.object_type, trigger.message_name)
        }
    if kind == "date":
        field = rest.partition(":")[0]
        if getattr(record, field) is None:
            return _("The record has no “%(field)s”.") % {
                "field": capfirst(record._meta.get_field(field).verbose_name)
            }
        for name, states in bpms_events.CATALOG[trigger.object_type].ended.items():
            if getattr(record, name) in states:
                return _("Date events skip ended records (%(field)s: %(value)s).") % {
                    "field": capfirst(record._meta.get_field(name).verbose_name),
                    "value": getattr(record, f"get_{name}_display")(),
                }
    return ""


def _triggered(payload):
    """A trigger job starts its instance while the trigger's deployment is still live and startable and the
    record, as saved now, still passes the trigger's checks. Run again after its start, it names that start."""
    trigger = m.ProcessStartTrigger.objects.select_related("deployment").get(pk=payload["trigger"])
    process = m.ITProcess.objects.select_for_update().get(pk=trigger.deployment.process_id)
    key = payload["start"]
    if started := BackgroundJob.objects.filter(unique_key=key).values_list("payload", flat=True).first():
        return {"instance": started["instance"]}  # the job ran again after its start committed
    record = apps.get_model(trigger.object_type).objects.filter(pk=payload["record"]).first()
    if record is None:
        return {"skipped": _("The record no longer exists.")}
    deployment, blocker = _deployment(process, is_test=False)
    if deployment != trigger.deployment:
        return {"skipped": blocker or _("Another version of the process is in force.")}
    # What the condition reads and the instance gets; a start of a template's tasks reads its fields.
    values = bpms_events.payload(trigger.object_type, record, trigger.filter.get("template"))
    if refusal := _refusal(trigger, process, record, values):
        return {"skipped": refusal}
    actor = get_user_model().objects.filter(pk=payload["actor"]).first()
    project, parent, refusal = _event_project(trigger, process, record, actor)
    if refusal:
        logger.info("Process %s skipped a project event of %s: %s", process.pk, record.pk, refusal)
        return {"skipped": refusal}
    instance = _start_at(
        trigger.deployment,
        trigger.element_id,
        actor=actor,
        variables=_record_variables(values),
        business_key=str(record.pk),
        subject=record,
        key=key,
        project=project,
        project_parent=parent,
    )
    _project_started(instance, actor)
    return {"instance": str(instance.pk)}


def _project_started(instance, actor):
    if instance.project_id:
        record_project(
            instance.project,
            actor,
            "PROCESS_STARTED",
            format_lazy(
                gettext_lazy("Process {value0} started: {value1}"),
                value0=instance.process.name,
                value1=instance.title,
            ),
            metadata={"instance": str(instance.pk), "process": str(instance.process_id)},
        )


def _event_project(trigger, process, record, actor, *, manual=False):
    """(project, delivery, refusal) of a start on a project event. The instance is the event's project's when
    the version in force is available for projects: under the completed delivery, the milestone's delivery or,
    in a project that is not agile, its first open delivery (else its first one). Without that mark, or for
    another event, it is an ordinary one (None, None, ""). A project it can't start in (closed or paused, out
    of the process unit line), a team lacking its fixed performers, or a delivery or milestone that already
    started the process there (its own tasks reopen and complete the delivery again) refuse it; an operator's
    start for the record (``manual``) is refused only by one still open or completed. An empty delivery the
    project closed with itself is no delivery completed: it starts nothing, of any kind."""
    if not bpms_events.project_bound(trigger.object_type, trigger.message_name):
        return None, None, ""
    project_id = record.pk if trigger.object_type == "work.project" else record.project_id
    # Locked after the graph and the process, as a start by the manager does.
    project = Project.objects.select_for_update().filter(pk=project_id).first() if project_id else None
    if (
        trigger.message_name == "delivered"
        and project is not None
        and project.status in TERMINAL_PROJECT_STATUSES
        and not record.children.exists()
    ):
        return None, None, _("The delivery was closed with its project.")
    deployment = live_deployment(process)
    if project is None or deployment is None or not deployment.project_use:
        return None, None, ""
    if blocker := _project_deployment(process, project)[1]:
        return None, None, blocker
    if problem := _team_problem(deployment.graph, process, project, actor or process.owner):
        return None, None, problem
    earlier = process.instances.filter(project=project, subject_id=str(record.pk))
    if manual:
        earlier = earlier.filter(state__in=(*OPEN_STATES, ProcessInstance.State.COMPLETED))
    if trigger.object_type == "work.task" and earlier.exists():
        return None, None, _("This record already started this process in its project.")
    parent = record if trigger.message_name == "delivered" else getattr(record, "parent", None)
    if parent is None and not project.is_agile:
        deliveries = project.tasks.filter(structure_type=TaskStructure.PACKAGE, parent__isnull=True).exclude(
            status=TaskStatus.CANCELLED
        )
        order = ("position", "pk")
        parent = (
            deliveries.exclude(status=TaskStatus.DONE).order_by(*order).first()
            or deliveries.order_by(*order).first()
        )
    return project, parent, ""


def _record_variables(values):
    """What a record start gives its instance: the ``record`` variable and, for a task of the trigger's
    template, that template's answers by their keys too, as a start form's fields (a reserved name only in
    ``record.fields``)."""
    answers = values.get("fields") or {}
    return {**{key: v for key, v in answers.items() if key not in RESERVED_VARIABLES}, "record": values}


def _sees(process, unit_id, *, line=False):
    """A record event reaches the process of its unit or a unit above it, and a wait (``line``) a record of
    the process unit line, a unit above the process included; a root unit's process also sees records
    without a unit."""
    tree = unit_tree()
    if unit_id:
        reached = unit_line(process.unit_id) if line else tree.descendant_ids([process.unit_id])
        return str(unit_id) in reached
    return not tree.parent.get(str(process.unit_id))


def in_reach(process):
    """``_sees`` of a record event as a filter of records."""
    tree = unit_tree()
    seen = Q(unit_id__in=tree.descendant_ids([process.unit_id]))
    return seen if tree.parent.get(str(process.unit_id)) else seen | Q(unit__isnull=True)


def startable(trigger, records):
    """``records`` without those a start of ``trigger`` refuses for what they are: the engine's own tasks,
    when the trigger is limited to a task template, the tasks of another one and, for a date event, the
    records without its date."""
    kind, _sep, rest = trigger.message_name.partition(":")
    if kind == "date":
        records = records.filter(**{f"{rest.partition(':')[0]}__isnull": False})
    if trigger.object_type == "work.task":
        records = records.exclude(source_type=SOURCE)
        if template := trigger.filter.get("template"):
            records = records.filter(template_id=template)
    return records


# The job --------------------------------------------------------------------------------------


@transaction.atomic
def signal(payload):
    lock_graph()
    # What the engine writes is the system's, not that of whoever started the chain of jobs: the people
    # involved stay named in their own events and in the records' own fields.
    actor, writing = audit_actor_id.set(None), ENGINE_WRITING.set(True)
    try:
        return _signal(payload)
    finally:
        ENGINE_WRITING.reset(writing)
        audit_actor_id.reset(actor)


def _signal(payload):
    kind = payload["kind"]
    if kind == "send":
        return _deliver(payload)
    if kind == "trigger":
        return _triggered(payload)
    instance_id = payload.get("instance") or ProcessToken.objects.values_list("instance_id", flat=True).get(
        pk=payload["token"]
    )
    instance = ProcessInstance.objects.select_for_update().get(pk=instance_id)
    # The processes it calls are locked before any write (graph → instance → process rows → audit):
    # a call cannot race their retirement, nor wait for a row while it holds the audit trail.
    nodes = instance.deployment.graph["nodes"].values()
    called = {node["call"]["process"] for node in nodes if (node["call"] or {}).get("process")}
    if called and instance.state == RUNNING:
        list(m.ITProcess.objects.select_for_update().filter(pk__in=called).order_by("pk").values_list("pk"))
    outcome = {}
    if instance.state == SUSPENDED and kind in DEFERRED:  # kept for the resume, in the order it came
        _defer(instance, payload)
        return {"state": SUSPENDED, "deferred": True}
    if instance.state == RUNNING and kind == "leave":
        _retry_leave(instance, payload)
    elif instance.state == RUNNING and kind in {"task", "child", "http", "resolve"}:
        _guarded(instance, payload["token"], _apply, instance, kind, payload)
    elif instance.state == RUNNING and kind in {"timer", "message", "event"}:
        subscription = instance.subscriptions.get(pk=payload["subscription"])
        fired = _guarded(instance, subscription.token_id, _fire, instance, subscription, payload)
        outcome = fired if isinstance(fired, dict) else {}
    elif instance.state in OPEN_STATES and kind == "cancel":
        _terminate(instance)
    elif kind in {"message", "event"}:  # the instance ended before its message or record event
        outcome = {"dropped": payload["subscription"]}
    _run(instance)
    state = ProcessInstance.objects.values_list("state", flat=True).get(pk=instance.pk)
    return {"state": state, **outcome}


def _defer(instance, payload):
    # ponytail: unbounded: one entry per signal while suspended (a timer or call answer each, a message per
    # send), only many messages to one waiting element make it big; cap it with an incident if that shows.
    instance.deferred = [*instance.deferred, payload]
    instance.save(update_fields=["deferred", "updated_at"])


def _retry_leave(instance, payload):
    token = instance.tokens.get(pk=payload["token"])
    if token.state != WAITING or token.wait != ProcessToken.Wait.INCIDENT:
        return
    incidents = token.incidents.filter(details__stage="leave")
    if incidents.filter(state=ProcessIncident.State.OPEN).exists():
        return
    settled = incidents.filter(state=ProcessIncident.State.RESOLVED)
    if incident_id := payload.get("incident"):
        attempt = settled.filter(pk=incident_id, details__retry_pending=True).first()
    else:
        # Older queued or deferred jobs carry only the token. A tracked retry takes precedence.
        if settled.filter(details__retry_pending__isnull=False).exists():
            return
        attempt = settled.first()
    if attempt is None:
        return
    # Consume before the step's savepoint so an INTERNAL incident also ends this attempt.
    attempt.details["retry_pending"] = False
    attempt.save(update_fields=["details", "updated_at"])
    _guarded(instance, token.pk, _leave, token, stage="leave")


def _apply(instance, kind, payload):
    """The signal a waiting token receives: its task closed, its called instance ended, its call
    answered, or its incident resolved."""
    token = instance.tokens.get(pk=payload["token"])
    if kind == "resolve":
        _scope_done(instance, _scope_of(token))
    elif token.state == WAITING and token.wait == ProcessToken.Wait.TASK and kind == "task":
        _task_closed(token)
    elif token.state == WAITING and token.wait == ProcessToken.Wait.CHILD and kind == "child":
        _child_done(token, payload)
    elif token.state == WAITING and token.wait == ProcessToken.Wait.HTTP and kind == "http":
        _http_done(token, payload)


def _guarded(instance, token_id, step, *args, **details):
    """One step in its own savepoint. An unexpected error rolls it back, is logged with its
    traceback and opens an INTERNAL incident on the token, so the job succeeds; a lock wait or
    deadlock (OperationalError) still fails the job, which runs again."""
    try:
        with transaction.atomic():
            return step(*args)
    except OperationalError:
        raise
    except Exception as exc:
        token = instance.tokens.get(pk=token_id)
        if token.state not in LIVE:  # e.g. a resolved incident's token: nothing to hold it on
            raise
        logger.exception("Process instance %s failed unexpectedly at token %s.", instance.pk, token_id)
        instance.refresh_from_db()  # its rolled-back changes
        message = _(
            "An unexpected error stopped this step; the error was logged. Retry, or Resolve to end this path."
        )
        _incident(token, Kind.INTERNAL, message, error=type(exc).__name__, **details)
        return None


def _run(instance):
    active = instance.tokens.filter(state=ACTIVE).order_by("created_at", "pk")
    for _step in range(MAX_STEPS):
        token = active.first() if instance.state == RUNNING else None
        if token is None:
            return
        _guarded(instance, token.pk, _enter, token)
    if instance.state == RUNNING and (token := active.first()):
        _incident(token, Kind.LOOP, _("The instance took 1,000 steps at once; check the model for a loop."))


# Retention ------------------------------------------------------------------------------------


def purge():
    """The daily bpms.purge job: instances that ended ``BPMS_RETENTION_DAYS`` ago lose their variables,
    incident details and wait keys, and the engine's finished jobs and notices of that age go too. The
    instances, their history, the incidents' kind and message and the audit trail stay.

    A finished job only keeps its deduplication key. Each key names its own token, incident, subscription,
    instance, trigger event or time slot, so a live instance never asks for one twice (a later save of a
    closed task asks for its signal again and finds its token gone on: a no-op). Two keys are asked for
    again: a client's Idempotency-Key, remembered for the retention period only, and a date event's
    (``bpms-date:``), which the daily scan asks for on the event day and the six after it. Its first job
    finishes after the event day's midnight and the last scan runs before the seventh midnight after it, so
    the settings refuse a retention under 8 days (seven local days may last an hour more across a daylight
    saving change), and the record and date start once.
    """
    cutoff = timezone.now() - timedelta(days=settings.BPMS_RETENTION_DAYS)
    # ponytail: the updates run as one transaction under the graph lock (300 ended instances took 0.35 s on
    # PostgreSQL) and the deletes load every matching row, because the audit post_delete receiver
    # (``audit_delete``, core/signals.py) disables Django's fast delete; batch by pk if a first run after a
    # long gap, a long backlog or a lowered BPMS_RETENTION_DAYS makes either large.
    with transaction.atomic():
        lock_graph()  # before the instance rows, as every engine write
        ended = ProcessInstance.objects.filter(ended_at__lt=cutoff)
        cleared = {
            "instances": ended.exclude(variables={}).update(variables={}),
            "incidents": ProcessIncident.objects.filter(instance__in=ended)
            .exclude(details={})
            .update(details={}),
            "waits": ProcessSubscription.objects.filter(instance__in=ended)
            .exclude(correlation="")
            .update(correlation=""),
        }
    # After the case data above, so a slow delete never holds it back. The worker runs this outside a
    # transaction, so each delete commits alone and never holds job rows while it waits for the graph
    # lock: the job page's retry takes them in that order.
    jobs = BackgroundJob.objects.filter(
        job_type__startswith="bpms.", status__in=[JobStatus.SUCCEEDED, JobStatus.DEAD], finished_at__lt=cutoff
    ).delete()[0]
    notices = Notification.objects.filter(
        Q(dedup_key__startswith="bpms-") | Q(dedup_key__startswith="bpms:"), created_at__lt=cutoff
    ).delete()[0]
    return {**cleared, "jobs": jobs, "notices": notices}


# Entering and leaving elements ----------------------------------------------------------------


def _graph(token):
    return token.instance.deployment.graph


def _scope_of(token):
    """The enclosing subprocess token, read through the instance so every token shares its object."""
    return token.instance.tokens.get(pk=token.scope_id) if token.scope_id else None


def _scope_values(instance):
    return {**instance.variables, "business_key": instance.business_key, "starter": instance.started_by_id}


def _holds(flow, instance):
    return bool(evaluate(instance.deployment.graph["flows"][flow]["cond"], _scope_values(instance)))


def _enter(token):
    graph = _graph(token)
    try:  # boundaries listen from the moment their activity is entered
        for ident in graph["boundaries"].get(token.element_id, []):
            event = graph["nodes"][ident]["event"]
            if event["type"] in SUBSCRIBE:
                SUBSCRIBE[event["type"]](token, ident, event)
    except ExpressionError as exc:
        _detach(token)
        _incident(token, Kind.EXPRESSION, str(exc))
    else:
        node = graph["nodes"][token.element_id]
        ENTER[node["kind"]](token, node)
    bpms_projection.entered(token)  # after the element: its task and assignee exist


LEAVE_RETAIN = frozenset(
    {
        "userTask",
        "manualTask",
        "serviceTask",
        "sendTask",
        "receiveTask",
        "callActivity",
        "subProcess",
        "intermediateCatchEvent",
        "intermediateThrowEvent",
    }
)


def _leave(token, node=None, *, at=None):
    """Every unconditional flow and every true conditional one, else the default flow."""
    node = node or _graph(token)["nodes"][token.element_id]
    if not node["out"]:
        return _end(token)
    flows = _graph(token)["flows"]
    leave_stage = {"stage": "leave"} if node["kind"] in LEAVE_RETAIN else {}
    try:
        taken = [
            flow
            for flow in node["out"]
            if flow != node["default"] and (not flows[flow]["cond"] or _holds(flow, token.instance))
        ]
    except ExpressionError as exc:
        if leave_stage:
            _detach(token)
        return _incident(token, Kind.EXPRESSION, str(exc), **leave_stage)
    taken = taken or [flow for flow in [node["default"]] if flow]
    if not taken:
        if leave_stage:
            _detach(token)
        return _incident(
            token, Kind.NO_PATH, _("No outgoing flow holds and there is no default flow."), **leave_stage
        )
    _move(token, taken, at=at)


def _move(token, flows, *, at=None):
    graph = _graph(token)
    for flow in flows:
        ProcessToken.objects.create(
            instance=token.instance,
            element_id=graph["flows"][flow]["dst"],
            scope_id=token.scope_id,
            via_flow=flow,
        )
    _close(token, DONE, at=at)


def _close(token, state, *, at=None):
    """The single place a token leaves, completes or is cancelled: its subscriptions end with it."""
    token.state, token.wait, token.left_at = state, "", at or timezone.now()
    if token.note.startswith("sending:"):  # an HTTPS call's marker ends with it
        token.note = ""
    token.save(update_fields=["state", "wait", "left_at", "note", "updated_at"])
    _detach(token)
    bpms_projection.left(token)


def _detach(token):
    token.subscriptions.filter(active=True).update(active=False)


def _wait(token, wait):
    token.state, token.wait = WAITING, wait
    token.save(update_fields=["state", "wait", "updated_at"])


def _pass(token, node):
    _leave(token, node, at=token.entered_at)


def _exclusive(token, node):
    if len(node["out"]) <= 1:  # a merge
        return _leave(token, node)
    try:
        chosen = next(
            (flow for flow in node["out"] if flow != node["default"] and _holds(flow, token.instance)),
            node["default"],
        )
    except ExpressionError as exc:
        return _incident(token, Kind.EXPRESSION, str(exc))
    if not chosen:
        return _incident(token, Kind.NO_PATH, _("No outgoing flow holds and there is no default flow."))
    _move(token, [chosen])


def _parallel(token, node):
    if len(node["in"]) > 1:
        _wait(token, ProcessToken.Wait.JOIN)
        first = {}
        for waiting in token.instance.tokens.filter(
            element_id=token.element_id, scope=token.scope_id, state=WAITING, wait=ProcessToken.Wait.JOIN
        ).order_by("created_at", "pk"):
            first.setdefault(waiting.via_flow, waiting)
        if set(first) != set(node["in"]):
            return
        *joined, token = first.values()
        for done in joined:
            _close(done, DONE)
    _leave(token, node)


def _subprocess(token, node):
    _wait(token, ProcessToken.Wait.SCOPE)
    nodes = _graph(token)["nodes"]
    begin = next(i for i, n in nodes.items() if n["scope"] == token.element_id and n["kind"] == "startEvent")
    ProcessToken.objects.create(instance=token.instance, element_id=begin, scope=token)


def _end(token, node=None):
    event = node and node["event"]
    instance = token.instance
    _close(token, DONE)
    if event and event["type"] == "error":
        return _throw(token, event["error_code"])
    if token.scope_id is None:  # kept for a completion a later job may reach
        instance.end_element = token.element_id
        instance.save(update_fields=["end_element", "updated_at"])
    _scope_done(instance, _scope_of(token))


def _catch(token, node):
    """A catch event or receive task waits for its event; an event-based gateway for each of its
    targets' events, the first to fire winning."""
    graph = _graph(token)
    targets = [token.element_id]
    if node["kind"] == "eventBasedGateway":
        targets = [graph["flows"][flow]["dst"] for flow in node["out"]]
    try:
        for ident in targets:
            event = graph["nodes"][ident]["event"]
            SUBSCRIBE[event["type"]](token, ident, event)
    except ExpressionError as exc:
        _detach(token)
        return _incident(token, Kind.EXPRESSION, str(exc))
    _wait(token, ProcessToken.Wait.EVENT)


def _send(token, node):
    """A message to another process leaves through a job; without a target it is only recorded."""
    send, instance = node["send"], token.instance
    if send and send.get("connector"):
        return _http(token, node)
    if not send:
        token.note = _("Recorded, delivered outside the platform.")
        token.save(update_fields=["note", "updated_at"])
        return _pass(token, node)
    values, event = _scope_values(instance), node["event"]
    try:
        payload = {name: value(text, values) for name, text in node["action"]["params"].items()}
        key = _correlation(instance, event["correlation"], values)
    except ExpressionError as exc:
        return _incident(token, Kind.EXPRESSION, str(exc))
    _enqueue(
        f"bpms-send:{token.pk}",
        kind="send",
        token=str(token.pk),
        process=send["target_process"],
        name=event["message"] or "",
        correlation=key,
        payload=payload,
    )
    _leave(token, node)


def _call(token, node):
    """A called process runs as a child instance the token waits for; a task template as a task."""
    call, instance = node["call"], token.instance
    if call.get("task_template"):
        return _task(token, node)
    if _depth(instance) >= MAX_DEPTH:
        return _incident(token, Kind.CALL, _("Processes call each other more than 10 levels deep."))
    called = m.ITProcess.objects.select_for_update().get(pk=call["process"])  # locked by ``signal``
    if str(called.unit_id) not in unit_line(instance.process.unit_id):  # units move after approval
        return _incident(token, Kind.CALL, OUTSIDE)
    if problem := consent_problem(instance.process.owner, called):  # and owners and rights
        return _incident(token, Kind.CALL, problem)
    # In a project, the child is the project's too: its process must be available for projects there.
    project = instance.project
    deployment, blocker = (
        _project_deployment(called, project) if project else _deployment(called, instance.is_test)
    )
    if blocker:
        return _incident(token, Kind.CALL, blocker)
    # The holders of the responsibilities the child declares too, checked for its steps.
    declared = declared_responsibilities(deployment.graph)
    inherited = declared_responsibilities(instance.deployment.graph)
    try:
        held = _check_responsibilities(
            {
                key: instance.responsibilities.get(key) or inherited[key].get("default")
                for key in declared.keys() & inherited.keys()
            },
            deployment,
            project,
        )
    except ValidationError as exc:
        return _incident(token, Kind.CALL, exc.messages[0])
    nodes = deployment.graph["nodes"]
    begins = [ident for ident in deployment.graph["starts"] if nodes[ident]["event"] is None]
    if len(begins) != 1:
        return _incident(
            token, Kind.CALL, _("The called process needs exactly one start event without a trigger.")
        )
    values = _scope_values(instance)
    try:  # the child gets what the call declares, evaluated here, and nothing else
        variables = {name: value(text, values) for name, text in call["params"].items()}
        check_input(variables)
    except ExpressionError as exc:
        return _incident(token, Kind.EXPRESSION, str(exc))
    except ValidationError as exc:
        return _incident(token, Kind.VARIABLES, exc.messages[0])
    _wait(token, ProcessToken.Wait.CHILD)
    token.child = _start_at(
        deployment,
        begins[0],
        variables=variables,
        business_key=instance.business_key,
        is_test=instance.is_test,
        parent_token=token,
        hops=instance.hops,  # a call and message loop counts its sends across calls
        project=project,
        project_parent=instance.project_parent,
        responsibilities=held,
    )
    token.save(update_fields=["child", "updated_at"])


def _depth(instance):
    """How many instances call this one, counted up to one past the limit."""
    depth, parent = 0, instance.parent_id
    while parent and depth <= MAX_DEPTH:
        depth += 1
        parent = ProcessInstance.objects.values_list("parent_id", flat=True).get(pk=parent)
    return depth


def _child_done(token, payload):
    if payload["state"] == ProcessInstance.State.COMPLETED:
        try:  # only the call's result variable takes anything: the child's variables, as one value
            _store(token.instance, _graph(token)["nodes"][token.element_id]["call"], token.child.variables)
        except ValidationError as exc:
            return _incident(token, Kind.VARIABLES, exc.messages[0])
        return _leave(token)
    if payload["error_code"]:
        return _throw(token, payload["error_code"], raised_by_activity=True)
    _incident(token, Kind.CALL, _("The called process instance was terminated."))


def _merge(instance, values):
    variables = {**instance.variables, **values}
    check_variables_size(variables)
    instance.variables = variables
    instance.save()


# Subscriptions ------------------------------------------------------------------------------


def _timer_text(instance, timer):
    """The timer's ISO 8601 value; what a value computes or fills in is checked as one by ``next_time``."""
    return as_text(value(timer["value"], _scope_values(instance)))


def _schedule(subscription, n):
    _enqueue(
        f"bpms-timer:{subscription.pk}:{n}",
        run_at=subscription.due_at,
        kind="timer",
        instance=str(subscription.instance_id),
        subscription=str(subscription.pk),
        n=n,
        due=subscription.due_at.isoformat(),  # a job delivered again after the next firing is stale
    )


def _check_key(key, error=ValidationError):
    """A correlation key fits a business key: a message start makes it the new instance's."""
    if len(key) > 120:
        raise error(_("A correlation key is limited to 120 characters."))


def _correlation(instance, expression, values=None):
    """A message's correlation key: its expression as text, by default the business key. An expression that
    gives null or nothing raises: no sender can use an empty key, so waiting on one would wait forever."""
    if not expression:
        return instance.business_key
    key = as_text(evaluate(expression, _scope_values(instance) if values is None else values))
    if not key:
        raise ExpressionError(_("The correlation key is empty."))
    return key


def _subscribe_message(token, element_id, event):
    """A message waits for its correlation key, evaluated now; by default the business key."""
    instance = token.instance
    key = _correlation(instance, event["correlation"])
    _check_key(key, ExpressionError)
    ProcessSubscription.objects.create(
        instance=instance,
        token=token,
        element_id=element_id,
        kind=ProcessSubscription.Kind.MESSAGE,
        message_name=event["message"],
        correlation=key,
    )


def _subscribe_timer(token, element_id, event):
    """A timer due at its first time after the subscription is created; a date already passed is due at
    once. A cycle without a start counts every repetition from that creation (``_repeat``)."""
    timer = event["timer"]
    text = _timer_text(token.instance, timer)
    with transaction.atomic():  # a value that is no timer leaves no subscription behind
        subscription = ProcessSubscription.objects.create(
            instance=token.instance, token=token, element_id=element_id, kind=ProcessSubscription.Kind.TIMER
        )
        created = subscription.created_at  # the anchor of every repetition
        subscription.due_at = next_time(timer["kind"], text, created) or created
        if timer["kind"] == "cycle":  # a valid cycle, or the line above has raised
            subscription.repeats_left = int(CYCLE.match(text.strip())["count"])
        subscription.save(update_fields=["due_at", "repeats_left", "updated_at"])
    _schedule(subscription, 0)


def _subscribe_event(token, element_id, event):
    """A record event waits for the record whose id its correlation gives, by default the record the instance
    is about; it must exist and be of the process unit line (a ``createTask`` may put its task in a unit
    above). A record already in the state, or with its person, passes at once, as a conditional event does."""
    instance, object_type = token.instance, event["object_type"]
    if event["correlation"]:
        pk = evaluate(event["correlation"], _scope_values(instance))
    elif instance.subject_type == object_type:
        pk = instance.subject_id
    else:
        raise ExpressionError(
            _("This instance isn't about a record of the type %(type)s: choose the record under Record.")
            % {"type": bpms_events.CATALOG[object_type].label}
        )
    try:
        record = apps.get_model(object_type).objects.filter(pk=str(pk)).first()
    except (ValueError, ValidationError):  # a malformed id
        record = None
    if record is None:
        problem = _("The record to wait for doesn't exist.")
        if instance.is_test:
            problem = f"{problem} {_('A test run creates no records.')}"
        raise ExpressionError(problem)
    if not _sees(instance.process, record.unit_id, line=True):
        raise ExpressionError(
            _("The record is outside the process unit, the units above it and the units below it.")
        )
    subscription = ProcessSubscription.objects.create(
        instance=instance,
        token=token,
        element_id=element_id,
        kind=ProcessSubscription.Kind.EVENT,
        message_name=event["trigger"],
        correlation=f"{object_type}:{record.pk}",  # as the observer names the record
    )
    # No write slips between the record read above and this subscription: every audited write takes the
    # graph lock (``AuditEvent.lock_trail``) before its observer reads the waits, and this job holds it from
    # ``signal`` to its commit. A write committed before is in the record read here; one after finds this.
    if bpms_events.holds(object_type, event["trigger"], serialize_instance(record)):
        _enqueue(
            f"bpms-event:{subscription.pk}:held",
            kind="event",
            instance=str(instance.pk),
            subscription=str(subscription.pk),
            at=timezone.now().isoformat(),
        )


def _fire(instance, subscription, payload):
    """A due timer, a message or a record event of an active subscription: its catch event (or event-based
    gateway) leaves, or its boundary runs. A message or record event that finds nothing to do says so in the
    job result."""
    token = instance.tokens.get(pk=subscription.token_id)
    timer = subscription.kind == ProcessSubscription.Kind.TIMER
    dropped = None if timer else {"dropped": str(subscription.pk)}
    if not subscription.active or token.state != WAITING:
        return dropped
    # Compare instants: the payload keeps the offset its due time was computed in.
    if timer and parse_datetime(payload["due"]) != subscription.due_at:
        return None
    graph = instance.deployment.graph
    node = graph["nodes"][subscription.element_id]
    catch = node["kind"] != "boundaryEvent"
    if catch and token.wait != ProcessToken.Wait.EVENT:
        return dropped
    if not catch and node["cancel"] and token.wait == ProcessToken.Wait.TASK:
        task = Task.objects.get(source_key=_task_key(token))
        limit = subscription.due_at if timer else parse_datetime(payload["at"])
        if task.status == "DONE" and task.closed_at <= limit:  # done before the event; its job lags
            _task_closed(token)
            return dropped
    if subscription.kind == ProcessSubscription.Kind.EVENT:
        if (waiting := _received(instance, subscription, node["event"])) is not None:
            return waiting
    elif not timer:
        try:
            _merge(instance, payload["payload"])
        except ValidationError as exc:  # the message is refused; the token keeps waiting
            return {"refused": exc.messages[0]}
    if catch and token.element_id != subscription.element_id:  # an event-based gateway: first wins
        flow = next(
            f
            for f in graph["nodes"][token.element_id]["out"]
            if graph["flows"][f]["dst"] == subscription.element_id
        )
        _close(token, DONE)  # its other subscriptions end with it
        token = ProcessToken.objects.create(
            instance=instance, element_id=subscription.element_id, scope_id=token.scope_id, via_flow=flow
        )
    if catch:  # the event already happened: the token leaves without waiting again
        _detach(token)
        return _leave(token, node)
    if node["cancel"]:
        _cancel([*_inside(token), token])  # a called instance is cancelled through its own job
    elif timer:
        _repeat(instance, subscription, payload["n"])
    ProcessToken.objects.create(
        instance=instance, element_id=subscription.element_id, scope_id=token.scope_id
    )


def _received(instance, subscription, event):
    """None when the record event still holds for the waited record as saved now (it has the state or the
    person, and passes the condition over the instance and that ``record``): the instance's own record
    becomes its ``record`` variable. Otherwise the job result of a wait that goes on."""
    object_type, _sep, pk = subscription.correlation.partition(":")
    record = apps.get_model(object_type).objects.filter(pk=pk).first()
    if record is None:
        return {"dropped": str(subscription.pk)}
    if not _sees(instance.process, record.unit_id, line=True):  # units move: checked again, as at its start
        return {
            "waiting": _("The record is outside the process unit, the units above it and the units below it.")
        }
    # As saved now, with its label and, for a task, its own template's fields: the condition and the merge.
    values = bpms_events.payload(object_type, record, getattr(record, "template_id", None))
    if not bpms_events.holds(object_type, subscription.message_name, values):
        return {"waiting": _("The record changed again; the event no longer holds.")}
    if event["condition"] and (
        refusal := _condition(
            instance.process,
            subscription.element_id,
            event["condition"],
            {**_scope_values(instance), "record": values},
            WAIT_FAILED,
        )
    ):
        return {"waiting": refusal}
    if (instance.subject_type, instance.subject_id) == (object_type, pk):
        try:  # what a later step reads is the record as its performer left it
            _merge(instance, {"record": values})
        except ValidationError as exc:
            return {"refused": exc.messages[0]}
    return None


def _repeat(instance, subscription, n):
    """A non-interrupting timer: a cycle fires again while repetitions are left, anything else ends."""
    timer = instance.deployment.graph["nodes"][subscription.element_id]["event"]["timer"]
    if subscription.repeats_left:
        subscription.repeats_left -= 1
    try:
        due = subscription.repeats_left and next_time(
            "cycle", _timer_text(instance, timer), subscription.due_at, subscription.created_at
        )
    except ExpressionError:  # ponytail: a cycle expression that no longer evaluates ends the cycle
        due = None
    subscription.active, subscription.due_at = bool(due), due or subscription.due_at
    subscription.save(update_fields=["repeats_left", "active", "due_at", "updated_at"])
    if due:
        _schedule(subscription, n + 1)


SUBSCRIBE = {"timer": _subscribe_timer, "message": _subscribe_message, "conditional": _subscribe_event}


# Scopes, errors and endings -----------------------------------------------------------------


def _scope_done(instance, scope):
    """A scope without live tokens completes: its subprocess token leaves, or the instance ends."""
    if instance.tokens.filter(scope=scope, state__in=LIVE).exists():
        return
    if scope is None:
        _finish(instance, ProcessInstance.State.COMPLETED, end=instance.end_element)
    elif scope.state == WAITING and scope.wait == ProcessToken.Wait.SCOPE:
        _leave(scope)


def _inside(scope):
    tokens = list(scope.instance.tokens.filter(scope=scope, state__in=LIVE))
    return tokens + [
        inner for token in tokens if token.wait == ProcessToken.Wait.SCOPE for inner in _inside(token)
    ]


def _throw(token, code, *, raised_by_activity=False):
    """The nearest error boundary catches ``code``, else the instance fails.

    An error end throws from its scope outward; an activity raising an error (a service task, a
    call activity) is itself the first host whose boundaries are checked.
    """
    instance, graph = token.instance, _graph(token)
    host = token if raised_by_activity else _scope_of(token)
    while host is not None:
        if catches := _catches(graph, host.element_id, code):
            _cancel([*_inside(host), host])
            ProcessToken.objects.create(instance=instance, element_id=catches[0], scope_id=host.scope_id)
            return
        host = _scope_of(host)
    instance.error_code = code
    _cancel(instance.tokens.filter(state__in=LIVE))
    _finish(instance, ProcessInstance.State.FAILED, error=code)  # a called one hands it to its caller
    if instance.parent_token_id is None:
        _open(
            instance,
            token,
            Kind.UNHANDLED_ERROR,
            _("No boundary event catches the error %(code)s.") % {"code": code},
        )


def _catches(graph, element_id, code):
    """The element's error boundaries catching ``code``: those of that code first, then catch-alls."""
    catches = [
        ident
        for ident in graph["boundaries"].get(element_id, [])
        if (event := graph["nodes"][ident]["event"])
        and event["type"] == "error"
        and event["error_code"] in (code, None)
    ]
    return sorted(catches, key=lambda ident: graph["nodes"][ident]["event"]["error_code"] is None)


def _fault(token, code, kind, message, **details):
    """An error the activity raised itself: its own error boundary catching ``code`` takes the path,
    else an incident that a retry runs again."""
    if _catches(_graph(token), token.element_id, code):
        return _throw(token, code, raised_by_activity=True)
    _incident(token, kind, message, **details)


def _cancel(tokens):
    """Cancels the tokens, closing their tasks and incidents; the instances they called are
    terminated by their own jobs (no instance locks another)."""
    tokens = list(tokens)
    for token in tokens:
        # An incident may hold a token whose task is still open (it failed after the task was created).
        had_task = token.wait in (ProcessToken.Wait.TASK, ProcessToken.Wait.INCIDENT)
        _close(token, CANCELLED)
        if had_task and close_source_task(source_key=_task_key(token), cancelled=True):
            # Its notices wait for the commit when this job created the task: they settle after them. A
            # robust callback is logged by its ``__qualname__``, which a ``partial`` lacks.
            about = request_subject(token)
            transaction.on_commit(lambda about=about: settle_requests(about), robust=True)
    for incident in ProcessIncident.objects.filter(token__in=tokens, state=ProcessIncident.State.OPEN):
        incident.state, incident.resolved_at = ProcessIncident.State.RESOLVED, timezone.now()
        incident.details = {**incident.details, "closed": "token cancelled"}
        incident.save()
    for child in ProcessInstance.objects.filter(parent_token__in=tokens, state__in=OPEN_STATES).values_list(
        "pk", flat=True
    ):
        _enqueue(f"bpms-cancel:{child}", kind="cancel", instance=str(child))


ENDINGS = {"COMPLETED": "COMPLETED", "FAILED": "FAILED", "TERMINATED": "CANCELLED"}


def _finish(instance, state, actor=None, **metadata):
    """The single place an instance ends; a called instance signals its calling token from here."""
    instance.state, instance.ended_at, instance.deferred = state, timezone.now(), []  # what it never applied
    instance.save()
    instance.subscriptions.filter(active=True).update(active=False)
    record_transition(instance, actor, f"BPMS_INSTANCE_{ENDINGS[state]}", metadata=metadata)
    bpms_projection.finished(instance)
    if instance.planned:  # the steps its tokens never reached
        for key in Task.objects.filter(source_type=SOURCE, source_object_id=str(instance.pk)).values_list(
            "source_key", flat=True
        ):
            close_source_task(source_key=key, cancelled=True)
        bpms_plan.finished(instance)
    # The record's flow type follows its end, as a flow's: a cancel undoes what its start marked.
    if (flow_type := context_type(instance)) and state in {"COMPLETED", "TERMINATED"}:
        (flow_type.on_complete if state == "COMPLETED" else flow_type.on_cancel)(instance, actor=actor)
    if instance.parent_token_id:
        _enqueue(
            f"bpms-child-done:{instance.pk}",
            kind="child",
            token=str(instance.parent_token_id),
            state=state,
            error_code=instance.error_code,
        )


# Incidents ----------------------------------------------------------------------------------


def _incident(token, kind, message, **details):
    _wait(token, ProcessToken.Wait.INCIDENT)
    _open(token.instance, token, kind, message, **details)


def _notify_after_commit(users, key, *, link, **notice):
    """Notifies ``users``, found now, once the job commits, each under ``key`` and their id, with ``link`` or,
    when it is a function of the recipient, what it gives each of them then: the graph lock covers only the
    engine's own work, and a step rolled back tells nobody. A failure is logged and tells none of them; the
    step stays done.

    ponytail: at most once: if the worker stops between the commit and this callback, the step's notices are
    lost, as the retry of the job does not enter the step again; queue a job of their own inside the step's
    transaction if that ever shows.
    """
    users = [user for user in users if user is not None]
    if not users:
        return

    def send():
        with unit_tree_scope(), transaction.atomic():  # share unit tree & commit step's notices together
            for user in users:
                notify(user, key=f"{key}{user.pk}", link=link(user) if callable(link) else link, **notice)

    transaction.on_commit(send, robust=True)


def _open(instance, token, kind, message, **details):
    incident = ProcessIncident.objects.create(
        instance=instance,
        token=token,
        element_id=token.element_id,
        kind=kind,
        message=message,
        details=details,
    )
    title = format_lazy(
        gettext_lazy("Process incident: {value0}"), value0=display_code(instance.process, token.element_id)
    )
    # ponytail: 11 queries and about 2.6 ms per recipient on PostgreSQL (550 and 130 ms for the 50 at most),
    # after the commit and outside the graph lock but on the worker before its next job, and an incident storm
    # multiplies them; fan the notices out in a job of their own if that ever shows.
    operators = _operators(instance)
    _notify_after_commit(
        operators,
        f"bpms-incident:{incident.pk}:",
        title=title,
        message=message,
        link=instance_url(instance),
        severity=NotificationSeverity.WARNING,
    )
    manager = instance.project.manager if instance.project_id else None
    if (
        manager and is_project_manager(manager, instance.project) and manager not in operators
    ):  # not why: no case data
        _notify_after_commit(
            [manager],
            f"bpms-incident:{incident.pk}:",
            title=title,
            message=gettext_lazy("A process in your project stopped and its operators were told."),
            link=instance_url(instance),
            severity=NotificationSeverity.WARNING,
        )
    return incident


def _operators(instance):
    """Whom an incident is told to: the process owner, then whoever executes processes in the process unit,
    at most 50 in all; a test run's only to the owner and the person who started it (the starter of its notify
    actions), not to the other operators of the unit."""
    process = instance.process
    owner = [process.owner] if process.owner_id else []  # a position line wholly vacant answers for no one
    if instance.is_test:
        starter_id = instance.started_by_id
        if (
            starter_id
            and starter_id != process.owner_id
            and not ServiceAccount.objects.filter(user_id=starter_id).exists()
        ):
            starter = list(get_user_model().objects.filter(pk=starter_id, is_active=True))
            return [*owner, *starter]
        return owner
    others = eligible_users({process.unit_id}, capability=CapabilityCode.PROCESSES_MANAGE, action="execute")
    if process.owner_id:
        others = others.exclude(pk=process.owner_id)
    # ponytail: in pk order, holders of a global role can crowd out the unit's own operators once the 50 cap
    # binds; order the holders of a role at the process unit first if that ever happens.
    return [*owner, *others.order_by("pk")[: MAX_RECIPIENTS - len(owner)]]


# Platform tasks ----------------------------------------------------------------------------


def _task_key(token):
    return f"{SOURCE}:{token.pk}:{token.element_id}"


def _user(value, instance):
    """The id of the person ``value`` names, who must be an active person of the process unit line: a role
    in it or a global role, no technical account."""
    pk = value if isinstance(value, int) and not isinstance(value, bool) else str(value or "")
    if not (str(pk).isascii() and str(pk).isdigit()):
        raise ExpressionError(_("No active user has this id."))
    user = eligible_users(unit_line(instance.process.unit_id)).filter(pk=pk).first()
    if user is None:
        raise ExpressionError(_("This user isn't an active person of this process's units."))
    return user.pk


def _people(performer, instance):
    """SourceTaskSpec fields naming who performs the task."""
    if performer == "starter":  # a service account (an API client) performs nothing: the owner does
        starter = instance.started_by_id
        if starter and not ServiceAccount.objects.filter(user_id=starter).exists():
            return {"assignee_id": starter}
        performer = "owner"
    if performer == "owner":
        if not instance.process.owner_id:  # a position line wholly vacant
            raise ExpressionError(_("No one occupies this position or the seats above it."))
        if instance.process.owner_holder_id and instance.process.owner_holder.position_id:
            return {
                "assignee_id": instance.process.owner_id,
                "assignee_holder_id": instance.process.owner_holder_id,
            }
        return {"assignee_id": instance.process.owner_id}
    if performer.startswith(
        BINDING
    ):  # its holder was checked when set: a team member may be outside the line
        held = _held(performer.removeprefix(BINDING), instance)
        return {"assignee_id": int(held[5:])} if held.startswith("user:") else _people(held, instance)
    if performer.startswith("="):
        return {"assignee_id": _user(evaluate(performer[1:], _scope_values(instance)), instance)}
    kind, _sep, reference = performer.partition(":")
    if kind == "user":
        return {"assignee_id": _user(reference, instance)}
    if kind == "position":  # whoever occupies it, the vacancy passing up the unit line (core.holders)
        try:
            position = (
                Position.objects.filter(pk=reference, active=True).select_related("unit", "occupant").first()
            )
        except (ValueError, ValidationError):
            position = None
        if position and str(position.unit_id) not in unit_line(instance.process.unit_id):
            raise ExpressionError(
                _("The position {position} isn't in this process's units.").format(position=position)
            )
        person = resolve_position(position) if position else None
        if person is None:
            raise ExpressionError(_("No one occupies this position or the seats above it."))
        return {"assignee_id": person, "assignee_holder_id": holder_for(position=position).pk}
    if kind == "role":
        try:
            role = AccessRole.objects.filter(id=reference, active=True).values_list("pk", flat=True).first()
        except (ValueError, ValidationError):
            role = None
        if role is None:
            raise ExpressionError(_("No active access role has this id."))
        return {"required_role_id": role}
    return {"required_capability_id": reference}


def declared_responsibilities(graph):
    """{key: responsibility} a version declares; a version compiled before responsibilities declares none."""
    return {item["key"]: item for item in graph.get("responsibilities", [])}


def _held(key, instance):
    """Who holds the responsibility ``key`` of ``instance``: whoever was set for it, else its default pool."""
    declared = declared_responsibilities(instance.deployment.graph).get(key) or {}
    if held := instance.responsibilities.get(key) or declared.get("default"):
        return held
    raise ExpressionError(
        _("No one was set for %(name)s: set who performs it, then Retry.")
        % {"name": declared.get("name", key)}
    )


def _bound_units(graph, key, default_unit):
    """The units of the tasks the responsibility ``key`` performs (pks)."""
    units = set()
    for node in graph["nodes"].values():
        spec = _task_spec(graph, node)
        if spec.get("performer") == BINDING + key:
            units.add(str(UUID(str(spec.get("unit") or default_unit))))
    return units


def _on_team(project, user_id):
    return user_id == project.manager_id or project.memberships.filter(user_id=user_id).exists()


def _team_units(project):
    return {str(project.unit_id), *(str(pk) for pk in project.memberships.values_list("unit_id", flat=True))}


def _check_holder(deployment, key, value, project=None):
    """``value`` checked as the holder of the responsibility ``key``: a pool (``role:<id>``,
    ``capability:<code>``) or a person (``user:<id>``) who carries out its tasks, of the project team in a
    project, else an active person of the process units. Nothing is granted."""
    name = declared_responsibilities(deployment.graph)[key]["name"]
    kind, _sep, reference = value.partition(":")
    if kind not in {"user", "role", "capability"} or (
        kind == "user" and not (reference.isascii() and reference.isdigit())
    ):
        raise ValidationError(_("Choose a person or a pool for “%(name)s”.") % {"name": name})
    if problem := performer_problem(value):
        raise ValidationError(problem)
    if problem := cannot_perform(value, None):
        raise ValidationError(problem)
    if kind != "user":
        return value
    person = get_user_model().objects.get(pk=reference)
    process = deployment.process
    if project is not None:
        if not _on_team(project, person.pk):
            raise ValidationError(_("Choose someone of the project team for “%(name)s”.") % {"name": name})
    elif ServiceAccount.objects.filter(user=person).exists() or not (
        eligible_users(unit_line(process.unit_id)).filter(pk=person.pk).exists()
    ):
        raise ValidationError(_("This user isn't an active person of this process's units."))
    default_unit = (project.unit_id if project is not None else None) or process.unit_id
    for unit in sorted(_bound_units(deployment.graph, key, default_unit)):
        if not has_action_capability(person, CapabilityCode.TASKS_MANAGE, "execute", unit_id=unit):
            raise ValidationError(
                _("%(person)s can't carry out tasks in %(unit)s.")
                % {"person": person_label(person), "unit": OrganizationUnit.objects.get(pk=unit)}
            )
    return value


def _check_responsibilities(given, deployment, project=None):
    """``given`` ({key: holder}) checked against what ``deployment`` declares: every responsibility without a
    default pool is set, each holder as ``_check_holder`` says."""
    given = {} if given is None else given
    if not isinstance(given, dict):
        raise ValidationError(_("Responsibilities must be a record of named values."))
    declared, cleaned = declared_responsibilities(deployment.graph), {}
    for key, holder in given.items():
        if key not in declared:
            raise ValidationError(_("The process declares no responsibility “%(key)s”.") % {"key": key})
        if holder := str(holder or "").strip():
            cleaned[key] = _check_holder(deployment, key, holder, project)
    for key, item in declared.items():
        if key not in cleaned and not item.get("default"):
            raise ValidationError(_("Choose who performs “%(name)s”.") % {"name": item["name"]})
    return cleaned


def _due(text, values, project=None, since=None):
    """Months count calendar months, days (and weeks) working days after them, of the project's calendar for a
    project instance, else the institutional one; hours move the day past midnight; a day found by months or
    hours moves onto a working day. Counted from now, or from the same time on the day ``since`` (a project
    task's start)."""
    text = as_text(value(text.strip(), values))
    now = timezone.now()
    next_time("duration", text, now)  # validates the duration
    if since is not None:
        now += timedelta(days=(since - timezone.localdate(now)).days)
    calendar = WorkCalendar(project) if project is not None else WorkCalendar.institutional()
    today = timezone.localdate(now)
    # Floats, as ``bpms_expr`` reads a duration: the validation above bounded them to 100 years, and int() of
    # the digits would refuse more than 4,300 of them (leading zeros included).
    parts = {key: float(n) for key, n in DURATION.match(text.strip()).groupdict().items() if n}
    months = int(parts.get("years", 0) * 12 + parts.get("months", 0))
    day = timezone.localdate(add_months(now, months)) if months else today
    day = calendar.add(day, int(parts.get("weeks", 0) * 5 + parts.get("days", 0)))
    offset = timedelta(
        hours=parts.get("hours", 0), minutes=parts.get("minutes", 0), seconds=parts.get("seconds", 0)
    )
    if offset or months:  # the hours move the day as far as they pass midnight, then to a working day
        day = calendar.next_working(day + (timezone.localdate(now + offset) - today))
    return day


class _Stop(Exception):
    """Why a step's task can't be made now: the incident to open (kind, message, details)."""


def _task_fields(instance, element_id, node, *, planning=False, dates=None):
    """The SourceTaskSpec fields (all but ``source_object_id``) of the task of the step ``node``, else _Stop.
    ``dates`` (start, due) are a planned step's: its due without a Due in. ``planning`` (every step's task at
    a planned instance's start) dates it so and leaves out the case data, which the token's arrival sets; it
    gives None for a step whose performer can't be resolved yet, its task then made when its token arrives,
    which opens the incident as any step's."""
    spec = node["task"]
    if spec is None:  # a call activity of a global task template, performed as its lane says
        lane = instance.deployment.graph["lanes"].get(node["lane"]) or {}
        template = node["call"]["task_template"]
        spec = {"performer": lane["performer"], "unit": lane["unit"], "template": template}
        spec |= {"due_in": None, "presets": {}}
    if spec["unit"] and _left_the_line(spec["unit"], instance.process):  # units move after approval
        if planning:
            return None
        raise _Stop(Kind.EXPRESSION, MOVED, {})
    values, doc, project = _scope_values(instance), node.get("doc", ""), instance.project
    # A project instance's task works where its step says, else in the project unit (the record's unit for an
    # instance run for a record).
    flow_type = context_type(instance)
    record = context_subject(instance) if flow_type else None
    unit = (
        spec["unit"]
        or (project and project.unit_id)
        or (record is not None and flow_type.unit_id(record))
        or instance.unit_id
    )
    unit = str(UUID(str(unit)))  # a model's unit id in any spelling
    # A project task starts today, not before the project; its due counts from its start.
    start = max(timezone.localdate(), project.planned_start or timezone.localdate()) if project else None
    if planning:
        start, due, presets = dates[0], None, {}
    try:
        people = _people(spec["performer"], instance)
        if instance.context and instance.planned and spec["performer"] == "starter":
            # Record-flow managers can assign future steps. Keep that assignment when
            # the plan is reprojected or its token arrives; still recheck execution
            # authority and separation below. Dynamic performers/bindings stay owned
            # by their source, and completed iterations never supply an assignee.
            planned_assignee = (
                Task.objects.filter(source_key=_plan_key(instance, element_id), source_snapshot__planned=True)
                .exclude(status__in=[TaskStatus.DONE, TaskStatus.CANCELLED])
                .values_list("assignee_id", flat=True)
                .first()
            )
            if planned_assignee:
                people = {"assignee_id": planned_assignee}
        if not planning:
            due = _due(spec["due_in"], values, project, start) if spec["due_in"] else None
            presets = {name: value(text, values) for name, text in spec["presets"].items()}
    except ExpressionError as exc:
        if planning:
            return None
        raise _Stop(Kind.EXPRESSION, str(exc), {}) from exc
    person = get_user_model().objects.get(pk=people["assignee_id"]) if "assignee_id" in people else None
    if person and (message := _cannot_carry_out(person, unit) or _separation_problem(instance, node, person)):
        if planning:
            return None
        # The details, the operators' and purged with the instance's data, name the person.
        raise _Stop(Kind.EXPRESSION, message, {"performer": person_label(person)})
    if planning and person and project is not None and not _on_team(project, person.pk):
        return None
    placed, deadline = {}, due
    # A planned step without a Due in is due on its planned end: once reached, only with a planned duration
    # (the one-day default only projects); a project's task then falls due on its start, as any.
    if dates is not None and not due and (planning or node.get("duration")):
        due = dates[1]
    if project is not None:
        if message := _project_task_problem(project, instance, unit, person, spec["template"]):
            raise _Stop(Kind.EXPRESSION, message, {"performer": person_label(person)} if person else {})
        placed = {
            "project_id": str(project.pk),
            "parent_id": str(instance.project_parent_id) if instance.project_parent_id else None,
            "start_date": start,
            "deadline": deadline,
        }
        due = max(due or start, start)
    elif planning:
        placed = {"start_date": start}
    try:  # placeholders show the case data the modeler chose
        description = fill(doc, values)
    except ExpressionError:  # past the size limit, filled or not: as written, and the case goes on
        description = doc
    case = instance.title
    title = node["name"] or display_code(instance.process, element_id)
    title = f"{title} · {case}"[: Task._meta.get_field("title").max_length] if case else title
    if node["kind"] == "manualTask":
        prompt = gettext_lazy("Confirm when done outside the platform.")
        description = format_lazy("{}\n\n{}", prompt, description) if description else prompt
    return {
        "source_type": SOURCE,
        "responsibility_key": element_id,
        "title": format_lazy(gettext_lazy("Test · {value0}"), value0=title) if instance.is_test else title,
        "description": description,
        "unit_id": unit,
        # A record's flow step opens at the record, as a flow's.
        "source_url": flow_type.url(record) if record is not None else instance_url(instance),
        "due_date": due,
        "template_id": spec["template"],
        "custom_values": {}
        if planning
        else _prefill(spec["template"], instance) | presets,  # initial values win
        # Who operates the process sees the task too (task adapter).
        # ponytail: the owner is copied when the task is created, so after an ownership transfer the former
        # owner keeps reading the open tasks created before it and the new owner reads them only if they
        # execute processes; resolve the owner through the token's instance instead.
        "snapshot": {
            "process_unit": str(instance.process.unit_id),
            "process_owner": instance.process.owner_id,
            **({"project": str(project.pk)} if project is not None else {}),
            **(
                {"binding": spec["performer"].removeprefix(BINDING)}
                if spec["performer"].startswith(BINDING)
                else {}
            ),
            # A planned instance's tasks: reprojected as they change (``bpms_plan``); "planned" until the token
            # arrives, its gate closed.
            **({"instance": str(instance.pk)} if instance.planned else {}),
            **({"planned": True} if planning else {}),
            # Run for a record: its readers see the tasks, its starter reassigns them (task adapter, permissions).
            **(
                {
                    "context": instance.context,
                    "subject": instance.subject_id.replace("-", ""),
                    "starter": instance.started_by_id,
                }
                if instance.context
                else {}
            ),
        },
        **placed,
        **people,
    }


def _nth_time(times):
    """'(2nd time)', '(3rd time)', '(11th time)': which time a step is reached."""
    if 10 <= times % 100 <= 20:
        return _("(%(times)sth time)") % {"times": times}
    return {
        1: _("(%(times)sst time)"),
        2: _("(%(times)snd time)"),
        3: _("(%(times)srd time)"),
    }.get(times % 10, _("(%(times)sth time)")) % {"times": times}


def _task(token, node):
    instance = token.instance
    # A planned instance's step has its task already (``_plan``): the token takes it on, dated by the plan.
    found = dates = None
    if instance.planned:
        keys = [_plan_key(instance, token.element_id), _task_key(token)]
        found = Task.objects.filter(source_key__in=keys).first()
        # Without it (a step retried after its task was cancelled), dated as planned now.
        dates = (found.start_date, found.due_date) if found else bpms_plan.dates(instance)[token.element_id]
    try:
        fields = _task_fields(instance, token.element_id, node, dates=dates)
    except _Stop as stop:
        kind, message, details = stop.args
        return _incident(token, kind, message, **details)
    # A step reached again after it was done (a return for adjustments) says which time this is: "(2nd time)".
    # A retry's fresh token follows a cancelled one, so it keeps the count.
    if (times := instance.tokens.filter(element_id=token.element_id, state=DONE).count() + 1) > 1:
        suffix = f" {_nth_time(times)}"
        room = Task._meta.get_field("title").max_length - len(suffix)
        fields["title"] = str(fields["title"])[:room] + suffix
    try:
        with transaction.atomic():  # a refused upsert leaves the planned task as it was
            if found and found.source_key != _task_key(token):
                _adopt(token, found, fields)
            task, _state = upsert_source_task(SourceTaskSpec(source_object_id=str(token.pk), **fields))
    except ValidationError as exc:  # presets the template no longer accepts; a project's rule
        kind = Kind.EXPRESSION if instance.project_id else Kind.VARIABLES
        return _incident(token, kind, " ".join(exc.messages))
    case = instance.title
    _wait(token, ProcessToken.Wait.TASK)
    # ponytail: sent after the commit, so a claim (``ProcessTokenAdapter.apply_assignment``) or a close
    # (``_task_closed``, ``_cancel``) that commits between the job's commit and these notices leaves them
    # unsettled. A person is never that fast, but with several workers another job can be: an interrupting
    # boundary event, or a parent terminating the called instance. If it ever shows, re-read the task in the
    # callback and settle what it missed.
    _notify_after_commit(
        _performers(task),
        f"bpms-task:{token.pk}:",
        title=format_lazy(gettext_lazy("Process task: {value0}"), value0=task.title_text),
        message=f"{instance.process.name} · {case}" if case else instance.process.name,
        link=reverse("management:task-detail", args=[task.pk]),
        about=token,
    )


def _plan_key(instance, element_id):
    """The source key of a planned step's task until its token arrives (``_task_key`` afterwards)."""
    return f"{SOURCE}:{instance.pk}:{element_id}"


def _plan(instance):
    """Every step's task of a planned instance, at its start: dated by the plan, its gate closed until its token
    arrives, without whoever can't perform it yet (the arrival tells why); what can't be made at all, the
    incident (kind, message, details) its start token opens. Steps planned before (a retried start) stay."""
    nodes = instance.deployment.graph["nodes"]
    try:
        planned = bpms_plan.dates(instance)
    except ValidationError as exc:
        return Kind.EXPRESSION, " ".join(exc.messages), {}
    made = set(
        Task.objects.filter(source_key__in=[_plan_key(instance, ident) for ident in planned]).values_list(
            "source_key", flat=True
        )
    )
    for ident, dates in planned.items():
        if _plan_key(instance, ident) in made:
            continue
        try:
            fields = _task_fields(instance, ident, nodes[ident], planning=True, dates=dates)
            if fields is not None:
                upsert_source_task(SourceTaskSpec(source_object_id=str(instance.pk), **fields))
        except _Stop as stop:
            kind, message, details = stop.args
            return kind, message, {**details, "step": instance.element_name(ident)}
        except ValidationError as exc:
            kind = Kind.EXPRESSION if instance.project_id else Kind.VARIABLES
            return kind, " ".join(exc.messages), {"step": instance.element_name(ident)}
    bpms_plan.started(instance, planned)
    return None


def _begin(token, node):
    """A start leaves at once; a planned instance's start plans its steps first."""
    if token.instance.planned and token.scope_id is None and (problem := _plan(token.instance)):
        kind, message, details = problem
        return _incident(token, kind, message, **details)
    _leave(token, node)


def _adopt(token, task, fields):
    """The planned task of its step becomes the token's, the same row, keyed by the token: with the case's
    initial values (what was filled in meanwhile wins) and its deadline; the upsert that follows syncs the
    rest."""
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    template = TaskTemplate.objects.filter(pk=fields["template_id"]).first()
    task.custom_values = clean_custom_values(
        task.project,
        fields["custom_values"] | task.custom_values,
        template=template,
        current=task.custom_values,
        enforce_required=False,
    )
    task.source_object_id, task.source_key = str(token.pk), _task_key(token)
    task.deadline = fields.get("deadline")
    task.save(update_fields=["custom_values", "source_object_id", "source_key", "deadline", "updated_at"])


def _separation_problem(instance, node, person):
    """Why ``person`` may not perform ``node``: they performed a step it must be separate from; or ""."""
    separate = node.get("separate_from") or []
    done = instance.tokens.filter(element_id__in=separate, performed_by=person).values_list(
        "element_id", flat=True
    )
    if found := sorted(set(done), key=separate.index):
        return _(
            "This step must be performed by someone other than who performed %(element)s: set another person, "
            "then Retry."
        ) % {"element": ", ".join(instance.element_name(ident) for ident in found)}
    return ""


def _project_task_problem(project, instance, unit, person, template):
    """Why a task of a project instance can't land in ``project`` now (its team or delivery changed since the
    start), or "": each with what to do before Retry."""
    if person and not _on_team(project, person.pk):
        return _("The person this task goes to isn't on the project team: add them to it, then Retry.")
    if unit not in _team_units(project):
        return _(
            "The unit of this task, %(unit)s, isn't represented on the project team: add a member of it, then Retry."
        ) % {"unit": OrganizationUnit.objects.get(pk=unit)}
    if instance.project_parent_id and instance.project_parent.status == TaskStatus.CANCELLED:
        return _("The project delivery this process works under was cancelled: reopen it, then Retry.")
    try:
        definitions(project, TaskTemplate.objects.filter(pk=template).first())
    except ValidationError as exc:
        return _("%(problem)s Rename the project's field, then Retry.") % {"problem": exc.messages[0]}
    return ""


def _cannot_carry_out(person, unit):
    """Why a task in ``unit`` (a pk) can't go to ``person``, or "": whoever completes a task is active and
    carries out tasks in its unit (``can_execute_task``), whoever the performer names (the starter and the owner
    are not checked as a user is). The message, which readers read and the audit trail keeps, never names the
    person."""
    if not person.is_active:
        return _("The person responsible must be active.")
    if not has_action_capability(person, CapabilityCode.TASKS_MANAGE, "execute", unit_id=unit):
        return _(
            "The person this task goes to can't carry out tasks in %(unit)s: grant them that right, then Retry."
        ) % {"unit": OrganizationUnit.objects.get(pk=unit)}
    return ""


def _prefill(template, instance):
    """What a task of ``template`` starts with: each active field takes the variable of its key, else that key
    of the record's ``fields`` (a request's answers), when the field accepts it; never ``record`` itself. A text
    field reads a number or a yes/no as a text does (``12``, ``true``); a record fits no field, and a list only
    a labels field, which takes nothing but a list of texts."""
    if not template:
        return {}
    record = instance.variables.get("record") or {}  # the engine's: a record start's or a wait's
    values = {**record.get("fields", {}), **instance.variables}
    filled = {}
    for field in definitions(None, TaskTemplate.objects.filter(pk=template).first()):
        found, labels = values.get(field.key), field.field_type == "LABELS"
        if field.field_type == "TEXT" and isinstance(found, (bool, int, float)):
            found = as_text(found)
        if isinstance(found, dict) or isinstance(found, list) != labels:
            continue
        if labels and not all(isinstance(label, str) for label in found):
            continue
        try:
            found = _field_value(field, found)
        except ValidationError:  # left for the performer to fill in
            continue
        if found is not None and field.key not in RESERVED_VARIABLES:
            filled[field.key] = found
    return filled


def _performers(task):
    """Whom a new task is announced to: its assignee, else the people who may take it on from its pool when
    the pool is open to self-claim (at most 50)."""
    if task.assignee_id:
        return [task.assignee]
    policy = task_pool_policy(task)
    if not (policy and policy.self_claim_enabled):
        return []
    claimers = eligible_users({task.unit_id}, capability=CapabilityCode.TASKS_MANAGE, action="assign")
    return list(claimers.filter(pk__in=pool_eligible_user_ids(task)).order_by("pk")[:MAX_RECIPIENTS])


def _task_closed(token):
    task = Task.objects.get(source_key=_task_key(token))
    if not task.is_terminal:  # reopened before the job ran
        return None
    settle_requests(request_subject(token))  # its notices: nobody has it to do any more
    if task.status != "DONE":
        return _incident(
            token,
            Kind.TASK_CANCELLED,
            _("The task was cancelled: retry to open it again, or resolve the incident to end this path."),
        )
    # Who moved it to done, and the decision its decision field records: kept when the variables are purged.
    decision = _graph(token)["nodes"][token.element_id].get("decision")
    found = task.custom_values.get(decision) if decision else None
    token.performed_by_id, token.outcome = task.updated_by_id, "" if found is None else str(found)[:120]
    token.save(update_fields=["performed_by", "outcome", "updated_at"])
    # Its template's fields only, not the project's; one named like a reserved variable (added or kept since
    # approval) writes nothing.
    keys = set(task.template.task_fields.values_list("key", flat=True)) if task.template_id else set()
    try:
        _merge(
            token.instance,
            {k: v for k, v in task.custom_values.items() if k in keys and k not in RESERVED_VARIABLES},
        )
    except ValidationError as exc:
        return _incident(token, Kind.VARIABLES, exc.messages[0])
    _leave(token)


# Service tasks and HTTPS calls ---------------------------------------------------------------


def _store(instance, action, value):
    """The ``result`` variable of an action or a call takes ``value``; without one, nothing is kept."""
    if action["result"]:
        _merge(instance, {action["result"]: value})


def _text(params, name, values):
    return as_text(value(params[name], values)) if params.get(name) else ""


def _recipients(performer, instance):
    """Who a notice goes to: one user, or the eligible users of a role or capability in the
    instance unit (at most 50)."""
    people = _people(performer, instance)
    if "assignee_id" in people:
        return list(get_user_model().objects.filter(pk=people["assignee_id"], is_active=True))
    unit = instance.unit_id
    if "required_role_id" in people:
        holders = RoleAssignment.objects.filter(role_id=people["required_role_id"]).filter(
            Q(unit__isnull=True) | Q(unit_id=unit)
        )
        users = eligible_users({unit}).filter(pk__in=holders.values("user_id"))
    else:
        code = people["required_capability_id"]
        users = eligible_users({unit}, capability=code, action=required_capability_action(code))
    return list(users.order_by("pk")[:MAX_RECIPIENTS])


def _set(token, params):
    values = _scope_values(token.instance)
    _merge(token.instance, {name: value(text, values) for name, text in params.items()})


def _notify(token, params):
    """A test run resolves the recipients too, so that a pilot fails where a real run would, but tells
    only its starter. Each notice leads where its recipient may go (``_notice_link``)."""
    instance = token.instance
    values = _scope_values(instance)
    title, message = _text(params, "title", values), _text(params, "message", values)
    recipients = _recipients(params["to"], instance)
    if instance.is_test:
        recipients = _recipients("starter", instance)
    task = _subject_task(instance)
    _notify_after_commit(  # up to 50 of them: once the job commits, outside the graph lock
        recipients,
        f"bpms-notify:{token.pk}:",
        title=title[:180],
        message=message,
        link=lambda user: _notice_link(user, instance, task),
    )


def _subject_task(instance):
    """The task the instance is about (a task event started it), or None."""
    return (
        Task.objects.filter(pk=instance.subject_id).first() if instance.subject_type == "work.task" else None
    )


def _notice_link(user, instance, task):
    """The instance page for whoever reads the process; else the task the instance is about for whoever may
    open it, such as the requester of a request; else none, as the instance page would answer 404.

    Worked out after the step commits, outside the graph lock: four or five reads per recipient (SQLite).
    """
    if authorized_queryset(
        m.ITProcess.objects.filter(pk=instance.process_id),
        user,
        roles=action_capability_candidates(CapabilityCode.PROCESSES_MANAGE, "read"),
    ).exists():
        return instance_url(instance)
    if task is not None and can_view_task(user, task):
        return reverse("management:task-detail", args=[task.pk])
    return ""


def _create_task(token, params):
    """A task of the process owner's making, as a module creates one; a test run creates none. In a project
    instance it is the project's, under its delivery, created as the project manager's (who started the process
    there); the audit trail records that the process created it."""
    instance = token.instance
    values = _scope_values(instance)
    title = _text(params, "title", values)
    people = _people(params["to"], instance)
    project = instance.project
    # A project's task starts today, not before the project, and works in the project unit by default.
    start = max(timezone.localdate(), project.planned_start or timezone.localdate()) if project else None
    due = _due(params["due_in"], values, project, start) if params.get("due_in") else None
    if params.get("unit") and _left_the_line(params["unit"], instance.process):  # units move after approval
        raise ValidationError(MOVED)
    unit = OrganizationUnit.objects.get(
        pk=params.get("unit") or (project and project.unit_id) or instance.unit_id
    )
    assignee = get_user_model().objects.get(pk=people["assignee_id"]) if "assignee_id" in people else None
    if assignee and (message := _cannot_carry_out(assignee, str(unit.pk))):  # who only reads tasks would pass
        raise ValidationError(message)
    template = params.get("template") or None
    if project and (message := _project_task_problem(project, instance, str(unit.pk), assignee, template)):
        raise ValidationError(message)
    if instance.is_test:
        return DRY_RUN
    # ponytail: no ``about``: a request notice settles only when a task sourced from its record
    # closes, and this task is a normal one.
    task = create_task(
        # In a project, created as its manager's, who started the process there: the owner may not see it.
        actor=project.manager if project else instance.process.owner,
        project=project,
        parent=instance.project_parent if project else None,
        start_date=start,
        title=title,
        **({"description": _text(params, "description", values)} if params.get("description") else {}),
        unit=unit,
        template=TaskTemplate.objects.get(pk=template) if template else None,
        due_date=max(due or start, start) if project else due,
        assignee=assignee,
        required_role=AccessRole.objects.get(pk=people["required_role_id"])
        if "required_role_id" in people
        else None,
        required_capability=Capability.objects.get(pk=people["required_capability_id"])
        if "required_capability_id" in people
        else None,
        origin=TaskOrigin.MODULE,
        enforce_required=False,  # generated work: its executor fills the template's required fields
    )
    if people.get("assignee_holder_id"):  # a position's task follows whoever occupies it (core.holders)
        Task.objects.filter(pk=task.pk).update(assignee_holder_id=people["assignee_holder_id"])
    # Whoever create_task names as its creator, the process made it.
    record_transition(
        task, None, "BPMS_TASK_CREATED", metadata={"by_process": True, "instance": str(instance.pk)}
    )
    return str(task.pk)


def _update_record(token, params):
    """Moves the task the instance is about, whoever holds it (approval wants a start on a task event, which
    only operators start by hand): the process owner needs no rights on it, and the move, recorded as theirs,
    keeps every rule of the task's workflow. A test run moves nothing."""
    instance = token.instance
    if (task := _subject_task(instance)) is None:
        raise ValidationError(_("This service task updates only the task its process instance is about."))
    if not _sees(instance.process, task.unit_id):  # units and tasks move: checked again, as at its start
        raise ValidationError(_("The record is outside the process unit and the units below it."))
    values = _scope_values(instance)
    action = value(params["action"], values)
    if not isinstance(action, str) or action not in TASK_ACTIONS:
        raise ValidationError(_("Choose the task action: start, wait, block, done, cancel or reopen."))
    if instance.is_test:
        return DRY_RUN
    justification = _text(params, "justification", values)
    if action in {"done", "cancel"} and not justification:  # what the task's note says closed it
        justification = _("Closed by the process %(code)s.") % {"code": instance.process.code}
    transition_task(
        actor=instance.process.owner, task=task, action=action, justification=justification, authorized=True
    )
    return None


# Module actions --------------------------------------------------------------------------------
# Each is a module's own operation, run as the person who performed the decision step ``performedBy`` names,
# through the module's service and its permission checks: the process owner lends no rights. To add one:
# a function here calling ``_effect``, its name in SERVICES and ``bpms_compile.EFFECTS`` (with its required
# parameters), its panel entries (frontend/bpm-properties.js) and its line in the docs.


def _effect(token, params, action, change):
    """Runs ``change(performer, values)`` as whoever performed ``params["performedBy"]`` in the instance; a
    test run changes nothing. Its key ``bpms-effect:<token>``, recorded (audited) before the module is called
    and rolled back with a refusal, keeps one change per token."""
    instance = token.instance
    step = params["performedBy"]
    node = _graph(token)["nodes"].get(step) or {}
    label = element_label(step, node.get("name"))
    done = (
        instance.tokens.filter(element_id=step, performed_by__isnull=False)
        .select_related("performed_by")
        .order_by("-entered_at", "-pk")
        .first()
    )
    if done is None:
        raise ValidationError(
            _("No one has performed %(element)s in this instance yet.") % {"element": label}
        )
    performer = done.performed_by
    if not performer.is_active:
        raise ValidationError(
            _("%(person)s, who performed %(element)s, is no longer active.")
            % {"person": person_label(performer), "element": label}
        )
    if instance.is_test:
        return DRY_RUN
    key = f"bpms-effect:{token.pk}"
    if AuditEvent.objects.filter(
        object_type=ProcessInstance._meta.label_lower,
        object_id=str(instance.pk),
        action="WORKFLOW_BPMS_EFFECT",
        metadata__key=key,
    ).exists():
        return None
    record_transition(
        instance, performer, "BPMS_EFFECT", metadata={"key": key, "action": action, "element": step}
    )
    reset = audit_actor_id.set(performer.pk)  # the module's own audited writes are the performer's
    try:
        return change(performer, _scope_values(instance))
    finally:
        audit_actor_id.reset(reset)


def _uuid(text):
    try:
        return UUID(as_text(text).strip())
    except ValueError:
        return None


def _mark_milestone_done(token, params):
    """Marks done the milestone (not cancelled) of the instance's project named by its title (any case) or id."""
    project = token.instance.project
    if project is None:
        raise ValidationError(_("Mark milestone done runs only in a process instance of a project."))

    def change(performer, values):
        wanted = as_text(value(params["milestone"], values)).strip()
        milestones = project.tasks.filter(structure_type=TaskStructure.MILESTONE).exclude(
            status=TaskStatus.CANCELLED
        )
        named = Q(title__iexact=wanted) | (Q(pk=found) if (found := _uuid(wanted)) else Q())
        matches = list(milestones.filter(named)[:2])
        if len(matches) != 1:
            message = (
                _("The project has no milestone “%(milestone)s”.")
                if not matches
                else _("Several milestones of the project are called “%(milestone)s”.")
            )
            raise ValidationError(message % {"milestone": wanted})
        if matches[0].status == TaskStatus.DONE:
            return None
        justification = _text(params, "justification", values) or _("Closed by the process %(code)s.") % {
            "code": token.instance.process.code
        }
        transition_task(actor=performer, task=matches[0], action="done", justification=justification)
        return None

    return _effect(token, params, "markMilestoneDone", change)


def _accept_release_delivery(token, params):
    """Accepts a release delivery through the releases module: the one ``delivery`` names (an id), else the
    release delivery, not yet accepted, of the project delivery the instance works under."""
    from governance.services.releases import accept_delivery
    from work.release_models import ReleaseDelivery

    instance = token.instance
    project = instance.project

    def change(performer, values):
        deliveries = ReleaseDelivery.objects.select_related("contribution")
        if params.get("delivery"):
            found = _uuid(value(params["delivery"], values))
            delivery = deliveries.filter(pk=found).first() if found else None
        elif project is not None and instance.project_parent_id:
            matches = list(
                deliveries.filter(
                    contribution__project=project,
                    task_id=instance.project_parent_id,
                    accepted_at__isnull=True,
                )[:2]
            )
            delivery = matches[0] if len(matches) == 1 else None
        else:
            delivery = None
        if delivery is None or (project is not None and delivery.contribution.project_id != project.pk):
            raise ValidationError(_("No release delivery of this project to accept was found."))
        if delivery.accepted_at is None:
            accept_delivery(actor=performer, delivery=delivery, notes=_text(params, "notes", values))
        return None

    return _effect(token, params, "acceptReleaseDelivery", change)


SERVICES = {
    "set": _set,
    "notify": _notify,
    "createTask": _create_task,
    "updateRecord": _update_record,
    "markMilestoneDone": _mark_milestone_done,
    "acceptReleaseDelivery": _accept_release_delivery,
}


def _service(token, node):
    """An internal action runs in its own savepoint; its failure is the error SERVICE."""
    action = node["action"]
    if action["type"] == "http":
        return _http(token, node)
    try:
        with transaction.atomic():
            value = SERVICES[action["type"]](token, action["params"])
            if value is not None:
                _store(token.instance, action, value)
    except (PermissionDenied, ValidationError, ExpressionError, ObjectDoesNotExist) as exc:
        return _fault(token, "SERVICE", Kind.SERVICE, _reason(exc))
    _leave(token, node)


def _reason(exc):
    return " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc) or type(exc).__name__


def _http(token, node):
    """A call through a connector waits for its job; a test run calls nothing and goes on."""
    instance = token.instance
    if instance.is_test:
        try:
            _store(instance, node["action"], DRY_RUN)
        except ValidationError as exc:
            return _incident(token, Kind.VARIABLES, exc.messages[0])
        return _leave(token, node)
    # Each retry of an incident here is a new, explicit attempt (and Idempotency-Key).
    attempt = ProcessIncident.objects.filter(
        instance=instance, element_id=token.element_id, kind=Kind.HTTP
    ).count()
    _wait(token, ProcessToken.Wait.HTTP)
    BackgroundJob.enqueue(
        HTTP_JOB, {"token": str(token.pk), "attempt": attempt}, unique_key=f"bpms-http:{token.pk}:{attempt}"
    )


def http_call(payload):
    """The bpms.http job: one HTTPS call outside the instance lock, its outcome handed to a signal.

    It never raises: the queue retries a raised job, which would send the call again.
    """
    token = ProcessToken.objects.select_related("instance__deployment", "instance__process").get(
        pk=payload["token"]
    )
    if token.state != WAITING or token.wait != ProcessToken.Wait.HTTP:
        return {"skipped": True}
    # A suspended instance sends nothing: the call goes at its resume.
    # ponytail: an instance suspended between this check and the send still sends it (its answer then waits
    # for the resume); hold the instance row through the send if that window ever matters.
    with transaction.atomic():
        lock_graph()
        instance = ProcessInstance.objects.select_for_update().get(pk=token.instance_id)
        if instance.state == SUSPENDED:
            _defer(instance, {"kind": "call", "token": str(token.pk), "attempt": payload["attempt"]})
            return {"deferred": True}
        if instance.state != RUNNING:
            return {"skipped": True}
    attempt = payload["attempt"]
    marker = f"sending:{attempt}"
    if token.note == marker:  # a crash or an expired lease ran this job again: maybe sent already
        status, body = None, _("The call may have been received; check the receiver, then retry.")
    else:
        # Claim the initially read note atomically and commit before sending. An overlapping
        # handler that read the same token loses this claim and must not dispatch or replace its result.
        waiting = ProcessToken.objects.filter(
            pk=token.pk, state=WAITING, wait=ProcessToken.Wait.HTTP, note=token.note
        )
        if not waiting.update(note=marker):  # cancelled or claimed since it was read
            return {"skipped": True}
        try:
            status, body = _request(token, attempt)
        except Exception as exc:  # network, timeout, refused destination, expression: all reported
            status, body = None, _reason(exc)
    body = str(body).replace("\x00", "\ufffd")
    _enqueue(
        f"bpms-http-done:{token.pk}:{attempt}",
        kind="http",
        token=str(token.pk),
        attempt=attempt,
        status=status,
        body=body,
    )
    return {"status": status}


def signature(secret, method, target, timestamp, key, process, body):
    """``sha256=`` and the HMAC-SHA256 of ``method``, the request target, the timestamp, the
    Idempotency-Key and the process id, one per line, then the exact body: a receiver checks what was
    asked of it, which attempt and for which process, not only the body."""
    message = f"{method}\n{target}\n{timestamp}\n{key}\n{process}\n".encode() + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _target(url):
    """The request target httpx sends: the encoded path with its query."""
    return httpx.URL(url).raw_path.decode("ascii")


def _request(token, attempt):
    instance = token.instance
    node = instance.deployment.graph["nodes"][token.element_id]
    action = node["action"]
    connector = usable_connectors(instance.process.unit_id).filter(code=action["connector"]).first()
    if connector is None:
        raise ValidationError(
            _("The connector is disabled, no longer exists or no longer belongs to the process unit.")
        )
    values = _scope_values(instance)
    data = {name: value(text, values) for name, text in action["params"].items()}
    if node["kind"] != "serviceTask":  # a message sent through the connector
        event = node["event"]
        key = _correlation(instance, event["correlation"], values)
        data |= {"message": event["message"] or "", "correlation_key": key}
    method, path = action["method"] or "POST", action["path"] or ""
    url = connector.base_url.rstrip("/") + "/" + path.lstrip("/") if path else connector.base_url
    bare = url.split("?", 1)[0]  # origins take no query
    if normalized_origin(bare) != normalized_origin(connector.base_url):
        raise ValidationError(_("The path leaves the connector's origin."))
    address = resolve_destination(
        bare, allowed=settings.BPMS_ALLOWED_ORIGINS, private=settings.BPMS_ALLOWED_PRIVATE_ORIGINS
    )
    # ponytail: GET and DELETE carry no body (their parameters are not sent); add a query from them if needed.
    body = (
        b""
        if method in {"GET", "DELETE"}
        else json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    )
    timestamp, process = str(int(time.time())), str(instance.process_id)
    idempotency_key = f"{instance.pk}:{token.pk}:{attempt}"
    pinned_url, host_headers, extensions = pinned_request(url, address)
    received = b""
    deadline = monotonic() + HTTP_SECONDS  # httpx's timeout bounds each phase, not the call
    # Slow response headers are bounded only by httpx's per-phase timeout; the marker prevents re-sends.
    with (
        httpx.Client(timeout=HTTP_SECONDS, follow_redirects=False, trust_env=False) as client,
        client.stream(
            method,
            pinned_url,
            content=body,
            extensions=extensions,
            headers={
                **host_headers,
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",  # the size cap counts the bytes received
                "Idempotency-Key": idempotency_key,
                "X-GovTIC-Process": process,
                "X-GovTIC-Timestamp": timestamp,
                "X-GovTIC-Signature": signature(
                    connector.secret, method, _target(url), timestamp, idempotency_key, process, body
                ),
            },
        ) as response,
    ):
        declared = response.headers.get("Content-Length", "")
        if declared and not (declared.isascii() and declared.isdigit()):
            raise ValidationError(_("The response declared an invalid length."))
        if declared and int(declared) > MAX_RESPONSE:
            raise ValidationError(_("The response exceeds 64 KB."))
        _in_time(deadline)
        for chunk in response.iter_raw():
            received += chunk
            if len(received) > MAX_RESPONSE:
                raise ValidationError(_("The response exceeds 64 KB."))
            _in_time(deadline)
    return response.status_code, received.decode(errors="replace").replace("\x00", "\ufffd")


def _in_time(deadline):
    if monotonic() > deadline:
        raise ValidationError(_("The call took longer than 10 seconds."))


def _http_done(token, payload):
    """A 2xx answer fills the result variable (JSON, else text); any other is the error HTTP_<status>
    (HTTP_ERROR when no answer came)."""
    status, body = payload["status"], payload["body"]
    node = _graph(token)["nodes"][token.element_id]
    token.note = ""  # the sending marker: the outcome arrived
    token.save(update_fields=["note", "updated_at"])
    if status and 200 <= status < 300:
        try:
            value = json.loads(body)
        except (ValueError, RecursionError):
            value = body
        try:
            _store(token.instance, node["action"], value)
        except ValidationError as exc:
            return _incident(token, Kind.VARIABLES, exc.messages[0])
        return _leave(token, node)
    # An answer stays in the incident's details only, since the message is notified to the operators and read
    # by every reader; a call that got no answer has none: its message gives the reason, the platform's text.
    response = body[:500]
    message = (
        _("The call answered HTTP %(status)s.") % {"status": status}
        if status
        else _("The call failed: %(reason)s") % {"reason": response}
    )
    _fault(
        token,
        f"HTTP_{status}" if status else "HTTP_ERROR",
        Kind.HTTP,
        message,
        status=status,
        response=response,
    )


ENTER = {
    "startEvent": _begin,
    "boundaryEvent": _leave,
    "task": _pass,
    "userTask": _task,
    "manualTask": _task,
    "exclusiveGateway": _exclusive,
    "parallelGateway": _parallel,
    "subProcess": _subprocess,
    "endEvent": _end,
    "sendTask": _send,
    "receiveTask": _catch,
    "callActivity": _call,
    "intermediateCatchEvent": _catch,
    "intermediateThrowEvent": _send,
    "eventBasedGateway": _catch,
    "serviceTask": _service,
}
