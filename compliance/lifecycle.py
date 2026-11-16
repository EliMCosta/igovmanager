"""Program ownership and the write boundary for archived compliance history.

Ownership is deliberately direct: an institutional program's unit programs remain
independent. Reports are derived exports and may still be generated after archive.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import signature

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext

PROGRAM_PATHS = {
    "complianceprogram": "",
    "baselinerevision": "program",
    "baselinerequirementsnapshot": "baseline__program",
    "baselinedirectcontrol": "baseline__program",
    "programcontrol": "baseline__program",
    "controlresponsibility": "program_control__baseline__program",
    "controlexception": "program_control__baseline__program",
    "controltest": "program_control__baseline__program",
    "controltestrevision": "test__program_control__baseline__program",
    "procedurereuse": "test__program_control__baseline__program",
    "assessmentcampaign": "program",
    "controlassessment": "campaign__program",
    "testexecution": "assessment__campaign__program",
    "evidenceartifact": "program",
    "externalauditengagement": "program",
    "externalauditdiligence": "engagement__program",
    "externalauditdiligenceartifact": "diligence__engagement__program",
    "externalauditdiligenceresponse": "diligence__engagement__program",
    "externalauditdiligenceextension": "diligence__engagement__program",
    "externalauditreport": "program",
    "compliancefinding": "program",
    "findingaction": "finding__program",
    "findingretest": "assessment__campaign__program",
    "findingconfirmation": "finding__program",
    "findingresponse": "finding__program",
    "findingdeadlineextension": "finding__program",
    "findingdisposition": "finding__program",
    "compliancereport": "program",
}
_locked_programs = ContextVar("compliance_locked_programs", default=frozenset())


class ProgramArchived(ValidationError):
    def __init__(self):
        super().__init__(gettext("Read only — program archived."), code="program_archived")


def program_path(model):
    if model._meta.app_label == "compliance":
        return PROGRAM_PATHS.get(model._meta.model_name)
    return None


def owning_program(instance):
    path = program_path(type(instance))
    if path is None:
        return None
    for part in path.split("__") if path else ():
        instance = getattr(instance, part, None)
        if instance is None:
            return None
    return instance


def program_status_lookup(model):
    path = program_path(model)
    return f"{path}__status" if path else "status"


def operational(queryset):
    return queryset.exclude(**{program_status_lookup(queryset.model): "ARCHIVED"})


def archived(instance):
    program = owning_program(instance)
    return bool(program and program.status == "ARCHIVED")


def ensure_program_mutable(*instances):
    for item in instances:
        if item is not None and (archived(item) or getattr(item, "is_archived", False)):
            raise ProgramArchived()
    with writable_programs(*instances):
        return


def _program_ids(instance):
    """Check both stored ownership and the proposed ownership, including stale objects."""
    path = program_path(type(instance))
    if path is None:
        return set()
    program = owning_program(instance)
    ids = {program.pk} if program and program.pk else set()
    if instance.pk and not instance._state.adding:
        stored = (
            type(instance)
            ._base_manager.filter(pk=instance.pk)
            .values_list(f"{path}__pk" if path else "pk", flat=True)
            .first()
        )
        if stored:
            ids.add(stored)
    return ids


@contextmanager
def writable_programs(*instances):
    from compliance.models import ComplianceProgram
    from core.models import AuditEvent
    from work.project_services import lock_graph

    with transaction.atomic():
        # The graph is also held by recurrence and task reconciliation. Acquire it
        # before ANY dependent row, including model saves invoked outside services.
        lock_graph()
        ids = set().union(*(_program_ids(item) for item in instances if item is not None))
        fresh_ids = ids - _locked_programs.get()
        programs = list(ComplianceProgram.objects.select_for_update().filter(pk__in=fresh_ids).order_by("pk"))
        if any(program.status == "ARCHIVED" for program in programs):
            raise ProgramArchived()
        AuditEvent.lock_trail()
        token = _locked_programs.set(_locked_programs.get() | ids)
        try:
            yield
        finally:
            _locked_programs.reset(token)


def program_write(*arguments):
    """Lock the owning program before a service/model locks its dependent rows."""

    def decorate(function):
        parameters = signature(function)

        @wraps(function)
        def wrapped(*args, **kwargs):
            bound = parameters.bind(*args, **kwargs)
            with writable_programs(*(bound.arguments.get(name) for name in arguments)):
                return function(*args, **kwargs)

        return wrapped

    return decorate


def archive_filter(queryset, params, *, default="false"):
    from core.list_filters import filter_values

    values = filter_values(
        params,
        "program_archived",
        "true" if params.get("status") == "ARCHIVED" else default,
        allowed=("true", "false"),
    )
    value = values[0] if len(values) == 1 else ""
    if value == "true":
        return queryset.filter(**{program_status_lookup(queryset.model): "ARCHIVED"})
    if value == "false":
        return operational(queryset)
    return queryset


def archive_filter_control(params):
    from core.list_filters import choice_filter

    return choice_filter(
        "program_archived",
        gettext("Programs"),
        params.get("program_archived", "true" if params.get("status") == "ARCHIVED" else "false"),
        [("false", gettext("Not archived")), ("true", gettext("Archived"))],
        empty_label=gettext("All programs"),
    )


def archive_impact(program):
    from compliance.models import (
        CLOSED_ASSESSMENT_STATES,
        AssessmentCampaign,
        ComplianceFinding,
        ControlAssessment,
        ControlException,
        ControlTestRevision,
        ExternalAuditDiligence,
        ExternalAuditEngagement,
        FindingAction,
    )

    sources = [
        (
            gettext("Campaigns"),
            AssessmentCampaign.objects.filter(program=program, status__in=["DRAFT", "ACTIVE"]),
        ),
        (
            gettext("Assessments"),
            ControlAssessment.objects.filter(campaign__program=program).exclude(
                state__in=CLOSED_ASSESSMENT_STATES
            ),
        ),
        (
            gettext("External audits"),
            ExternalAuditEngagement.objects.filter(program=program).exclude(status="CLOSED"),
        ),
        (
            gettext("Diligences"),
            ExternalAuditDiligence.objects.filter(engagement__program=program).exclude(status="CLOSED"),
        ),
        (gettext("Findings"), ComplianceFinding.objects.filter(program=program)),
        (
            gettext("Finding actions"),
            FindingAction.objects.filter(finding__program=program).exclude(
                status__in=["COMPLETED", "CANCELLED"]
            ),
        ),
        (
            gettext("Exception requests"),
            ControlException.objects.filter(program_control__baseline__program=program, status="REQUESTED"),
        ),
        (
            gettext("Procedure reviews"),
            ControlTestRevision.objects.filter(
                test__program_control__baseline__program=program, state="REVIEW"
            ),
        ),
    ]
    return [(label, queryset.count()) for label, queryset in sources]


@transaction.atomic
def reconcile_archived_programs(program=None, *, actor=None):
    """Cancel only generated work; never complete or cancel its business source."""
    from django.apps import apps

    from compliance.models import ComplianceProgram
    from core.models import AuditEvent
    from work.models import TERMINAL_TASK_STATUSES, Task
    from work.project_services import lock_graph
    from work.services import close_source_task

    lock_graph()
    programs = ComplianceProgram.objects.filter(status="ARCHIVED")
    if program is not None:
        programs = programs.filter(pk=program.pk)
    programs = list(programs.select_for_update().order_by("pk"))
    if not programs:
        return 0
    AuditEvent.lock_trail()
    from collections import defaultdict
    from uuid import UUID

    from core.models import Notification

    by_id = {program.pk: program for program in programs}
    tasks = list(
        Task.objects.filter(source_managed=True)
        .filter(Q(source_type="compliance") | Q(source_type__startswith="compliance."))
        .exclude(status__in=TERMINAL_TASK_STATUSES)
    )
    # Older scheduler reminders predate Notification.about. Resolve only the
    # explicit source-key formats owned by compliance, never by a title or URL.
    legacy_notices = {
        "baseline-planned": "baselinerevision",
        "compliance-exception-expired": "controlexception",
        "compliance-exception-expiring": "controlexception",
        "external-audit-diligence-due": "externalauditdiligence",
        "external-audit-diligence-escalation": "externalauditdiligence",
        "external-audit-report-overdue": "externalauditengagement",
        "compliance-finding-response": "compliancefinding",
        "compliance-finding-response-escalation": "compliancefinding",
        "compliance-finding-action": "findingaction",
        "compliance-overdue": "controlassessment",
        "compliance-planning-required": "baselinerevision",
        "procedure-required": "programcontrol",
        "compliance-due": "controlassessment",
    }
    notice_query = Q(about__startswith="compliance.")
    for prefix in legacy_notices:
        notice_query |= Q(dedup_key__startswith=f"{prefix}:")
    unread = list(
        Notification.objects.filter(notice_query, read_at__isnull=True).values("pk", "about", "dedup_key")
    )
    subjects = {}
    for notice in unread:
        subject = notice["about"]
        if not subject.startswith("compliance."):
            parts = notice["dedup_key"].split(":")
            if len(parts) < 2 or parts[0] not in legacy_notices:
                continue
            subject = f"compliance.{legacy_notices[parts[0]]}:{parts[1]}"
        subjects[notice["pk"]] = subject
    candidates = defaultdict(set)

    def add_candidate(label, identity):
        if not label.startswith("compliance.") or label.split(".", 1)[1] not in PROGRAM_PATHS:
            return
        if label == "compliance.compliancereport":
            return  # Export jobs and their ready/download notifications remain available.
        try:
            candidates[label].add(UUID(str(identity)))
        except (ValueError, TypeError, AttributeError):
            return

    for task in tasks:
        label = (
            task.source_snapshot.get("model_label", "")
            if task.source_type == "compliance"
            else task.source_type
        )
        add_candidate(label, task.source_object_id)
    for subject in subjects.values():
        label, _, identity = subject.rpartition(":")
        add_candidate(label, identity)
    frozen = {}
    for label, ids in candidates.items():
        model = apps.get_model(label)
        path = program_path(model)
        records = model.objects.filter(pk__in=ids).filter(**{f"{path}__in" if path else "pk__in": by_id})
        for pk, program_id in records.values_list("pk", f"{path}__pk" if path else "pk"):
            frozen[f"{label}:{pk}"] = by_id[program_id]
    closed = 0
    for task in tasks:
        label = (
            task.source_snapshot.get("model_label", "")
            if task.source_type == "compliance"
            else task.source_type
        )
        program = frozen.get(f"{label}:{task.source_object_id}")
        if program is None:
            continue
        reason = gettext("Read only — program archived.") + " " + program.archive_reason
        if close_source_task(source_key=task.source_key, cancelled=True, actor=actor, reason=reason):
            closed += 1
    from django.utils import timezone

    now = timezone.now()
    Notification.objects.filter(
        pk__in=[pk for pk, subject in subjects.items() if subject in frozen], read_at__isnull=True
    ).update(read_at=now, updated_at=now)
    return closed
