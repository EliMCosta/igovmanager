from __future__ import annotations

import re
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import number_format
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext_lazy

from compliance.services.evidence import inspect_evidence_file
from core.forms import person_label
from core.localization import freeze_text, localized_choice_label, localized_date, organization_settings
from core.models import (
    DEFAULT_TASK_DUE_SOON_DAYS,
    CapabilityCode,
    Notification,
    NotificationEventType,
    NotificationSeverity,
    NotificationUserSettings,
    RoleAssignment,
)
from core.permissions import action_capability_candidates, authorized_queryset, has_action_capability
from work.models import SchedulingMode, TaskKind, TaskStructure, WorkPriority

from .adapters import (
    PROJECT_DATES,
    SourceTaskSpec,
    apply_source_assignment,
    can_plan_source_dates,
    require_completion_note,
    source_editable_fields,
    source_transition_blocker,
)
from .models import (
    PROJECT_TRANSITIONS,
    TERMINAL_PROJECT_STATUSES,
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectActivity,
    ProjectMember,
    ProjectStatus,
    Task,
    TaskActivity,
    TaskAttachment,
    TaskChecklistItem,
    TaskComment,
    TaskFollower,
    TaskOrigin,
    TaskPoolPolicy,
    TaskStatus,
    TaskTimeEntry,
)
from .permissions import (
    can_be_assigned,
    can_claim_task,
    can_configure_pools,
    can_execute_task,
    can_log_time,
    can_manage_project,
    can_manage_task,
    can_reassign_task,
    can_view_task,
    is_project_participant,
    project_objective_queryset,
    user_meets_task_requirement,
)
from .project_services import deferred_rollup, lock_graph

# A handle never ends with a dot, so "@ana.silva." at the end of a sentence mentions "ana.silva".
MENTION_RE = re.compile(r"(?<![\w@])@([\w.@+-]{0,149}[\w@+-])", re.UNICODE)


class TaskClaimConflict(ValidationError):
    """Raised when another worker won a pool claim race."""


@dataclass
class ReconciliationResult:
    created: int = 0
    updated: int = 0
    reopened: int = 0
    closed: int = 0
    failures: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "updated": self.updated,
            "reopened": self.reopened,
            "closed": self.closed,
            "failures": self.failures,
        }


def _scope_value(unit_id) -> str:
    return str(unit_id) if unit_id else ""


def _task_link(task: Task) -> str:
    return reverse("management:task-detail", args=[task.pk])


def _task_message(task: Task) -> str:
    # Name the project: a bare task title doesn't say where the work is.
    # The lazy title keeps a generated title in each reader's language.
    if task.project_id:
        return format_lazy("{} · {} · {}", task.project.code, task.project.title, task.title_text)
    return task.title_text


def _granular_capability_id(capability: str | None) -> str | None:
    if not capability:
        return capability
    resource, action = str(capability).rsplit(".", 1)
    action = {
        "manage": "update",
        "prepare": "update",
        "contribute": "create",
        "monitor": "read",
        "view": "read",
        "retry": "execute",
        "access": "read",
    }.get(action, action)
    return f"{resource}.{action}"


def _notify(
    recipient,
    *,
    key: str,
    title: str,
    message: str,
    link: str,
    severity: str = NotificationSeverity.INFO,
    actor=None,
    about=None,
    event_type: str | None = None,
) -> Notification | None:
    from core.review import notify as _review_support_notify

    return _review_support_notify(
        recipient,
        key=key,
        title=title,
        message=message,
        link=link,
        severity=severity,
        actor=actor,
        about=about,
        event_type=event_type,
    )


def _activity_metadata(description, metadata) -> dict:
    """Keep the recipe of a lazy description so the history renders in the reader's language."""
    metadata = dict(metadata or {})
    if isinstance(node := freeze_text(description), dict):
        metadata["i18n"] = node
    return metadata


def _task_activity(
    task: Task,
    actor,
    event_type: str,
    description: str,
    *,
    metadata: dict | None = None,
) -> TaskActivity:
    if event_type in {
        "STATUS_CHANGED",
        "SOURCE_CREATED",
        "SOURCE_REOPENED",
        "SOURCE_UPDATED",
        "SOURCE_CLOSED",
        "SOURCE_REASSIGNED",
    }:
        from .scheduling import mark_schedule_dirty

        mark_schedule_dirty(task)
    return TaskActivity.objects.create(
        task=task,
        actor=actor,
        event_type=event_type,
        description=str(description)[:500],
        metadata=_activity_metadata(description, metadata),
    )


def _project_activity(
    project: Project,
    actor,
    event_type: str,
    description: str,
    *,
    metadata: dict | None = None,
) -> ProjectActivity:
    return ProjectActivity.objects.create(
        project=project,
        actor=actor,
        event_type=event_type,
        description=str(description)[:500],
        metadata=_activity_metadata(description, metadata),
    )


def _require_task_access(actor, task: Task) -> None:
    if not can_view_task(actor, task):
        raise PermissionDenied(gettext("You can't access this task."))


def _require_task_editor(actor, task: Task, *, action: str = "update") -> None:
    if task.is_terminal:
        raise ValidationError(gettext("Closed tasks are immutable."))
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        action,
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied(gettext("You do not have permission to edit this task."))
    if task.assignee_id != actor.pk and not can_manage_task(actor, task, action=action):
        raise PermissionDenied(gettext("You can't change this task."))


def _require_task_worker(actor, task: Task) -> None:
    """Checking off and commenting are part of executing: the person who executes the task may do them."""
    if task.is_terminal or not can_execute_task(actor, task):
        _require_task_editor(actor, task)


def _set_project_portfolio(actor, project, name, items):
    from .catalog_links import module_enabled

    relation = getattr(project, name)
    items = list(items)
    visible = authorized_queryset(relation.model.objects.all(), actor)
    if not module_enabled(name):
        visible = visible.none()
    requested = {item.pk for item in items}
    if requested - set(visible.filter(pk__in=requested).values_list("pk", flat=True)):
        raise PermissionDenied(gettext("A linked portfolio item is out of your scope."))
    # Preserve links outside the editor's scope instead of silently deleting them.
    relation.remove(*relation.filter(pk__in=visible.values("pk")).exclude(pk__in=requested))
    relation.add(*items)


def _project_configuration_snapshot(project):
    from .catalog_links import snapshot

    fields = (
        "title",
        "description",
        "manager_id",
        "manager_role",
        "priority",
        "planned_start",
        "planned_end",
        "default_scheduling_mode",
        "institutional_objective_id",
        "approach",
        "gantt_enabled",
        "kanban_enabled",
        "kanban_wip_limits",
        "scrum_enabled",
    )
    return {
        "task_workflow": project.task_workflow,
        "task_workflow_version": project.task_workflow_version,
        "version_links": snapshot(project),
        **{name: str(getattr(project, name)) for name in fields},
        **{
            name: sorted(str(pk) for pk in getattr(project, name).values_list("pk", flat=True))
            for name in ("products", "services")
        },
    }


def _validate_project_objective(actor, objective):
    if objective is not None and not project_objective_queryset(actor).filter(pk=objective.pk).exists():
        raise ValidationError(
            {
                "institutional_objective": gettext(
                    "Select an approved organizational objective within your access."
                )
            }
        )


def _validate_project_manager(manager, unit_id):
    """The lead owner must at least be able to open the project in its unit."""
    if manager is not None and not has_action_capability(
        manager, CapabilityCode.PROJECTS_MANAGE, "read", unit_id=_scope_value(unit_id)
    ):
        raise ValidationError({"manager": gettext("The lead owner needs access to projects in this unit.")})


@transaction.atomic
def create_project(
    *,
    actor,
    code: str,
    title: str,
    description: str,
    manager,
    planned_start,
    planned_end,
    unit=None,
    priority="NORMAL",
    institutional_objective=None,
    approach="TRADITIONAL",
    scrum_enabled=False,
    manager_role="PROJECT_MANAGER",
    services=(),
    products=(),
    version_links=None,
    task_workflow=None,
    task_workflow_version=1,
    default_scheduling_mode=None,
    gantt_enabled=None,
    kanban_enabled=None,
    kanban_wip_limits=None,
    preview_token=None,
    template=None,
) -> Project:
    """``template``: an active ProjectTemplate whose WBS, charter, stakeholders, risks and costs seed
    the project; callers fill the project fields from ``template.project_defaults()`` beforehand."""
    from .catalog_links import lock_catalog_links, replace_links, validate_memberships

    if preview_token:
        raise ValidationError(gettext("Preview tokens apply to existing project edits."))
    lock_graph()
    lock_catalog_links()
    if not has_action_capability(
        actor,
        CapabilityCode.PROJECTS_MANAGE,
        "create",
        unit_id=_scope_value(getattr(unit, "pk", unit)),
    ):
        raise PermissionDenied(gettext("You cannot create projects in this scope."))
    _validate_project_objective(actor, institutional_objective)
    _validate_project_manager(manager, getattr(unit, "pk", unit))
    from .project_configuration import approach_defaults
    from .task_workflow import default_task_workflow

    defaults = approach_defaults(approach)

    if task_workflow_version != 1:
        raise ValidationError(gettext("A new task workflow must start at version 1."))
    project = Project(
        default_scheduling_mode=defaults["default_scheduling_mode"]
        if default_scheduling_mode is None
        else default_scheduling_mode,
        gantt_enabled=defaults["gantt_enabled"] if gantt_enabled is None else gantt_enabled,
        kanban_enabled=defaults["kanban_enabled"] if kanban_enabled is None else kanban_enabled,
        kanban_wip_limits={} if kanban_wip_limits is None else kanban_wip_limits,
        task_workflow=default_task_workflow() if task_workflow is None else task_workflow,
        code=code,
        title=title,
        description=description,
        manager=manager,
        manager_role=manager_role,
        planned_start=planned_start,
        planned_end=planned_end,
        unit=unit,
        priority=priority,
        institutional_objective=institutional_objective,
        approach=approach,
        scrum_enabled=scrum_enabled,
        created_by=actor,
        updated_by=actor,
        template=template,
    )
    if template is not None:
        if not template.active:
            raise ValidationError({"template": gettext("This project template is inactive.")})
        project._skip_main_delivery = template.items.filter(
            parent__isnull=True, structure_type=TaskStructure.PACKAGE
        ).exists()
    project.full_clean()
    project.save()
    _set_project_portfolio(actor, project, "products", products)
    _set_project_portfolio(actor, project, "services", services)
    if version_links is not None and version_links != []:
        replace_links(actor=actor, project=project, links=version_links)
    validate_memberships(project)
    ProjectMember.objects.get_or_create(
        project=project,
        user=manager,
        defaults={"unit": unit, "added_by": actor},
    )
    metadata = {"after": _project_configuration_snapshot(project)}
    if template is not None:
        from .project_templates import apply_template

        apply_template(actor=actor, project=project, template=template)
        metadata["template"] = template.name
    _project_activity(project, actor, "CREATED", gettext_lazy("Project created."), metadata=metadata)
    return project


_change_approved = ContextVar("project_change_approved", default=None)


@contextmanager
def approved_change(project):
    """Applying a change request already authorized for this project may move its baseline dates."""
    token = _change_approved.set(project.pk)
    try:
        yield
    finally:
        _change_approved.reset(token)


def change_approved_for(project) -> bool:
    return _change_approved.get() == project.pk


def baseline_dates_locked(project) -> bool:
    """An active or paused project's planned dates move only through an approved change request."""
    return project.status in {ProjectStatus.ACTIVE, ProjectStatus.PAUSED} and not change_approved_for(project)


@transaction.atomic
def update_project(*, actor, project: Project, **changes) -> Project:
    from .catalog_links import lock_catalog_links, replace_links, validate_memberships

    lock_graph()
    lock_catalog_links()
    project = Project.objects.select_for_update().get(pk=project.pk)
    # A decided change request was authorized by decide_change (portfolio approvers included).
    if not change_approved_for(project) and not can_manage_project(actor, project, action="update"):
        raise PermissionDenied(gettext("You can't run this project."))
    require_open_project(project)
    if (
        "institutional_objective" in changes
        and changes["institutional_objective"] != project.institutional_objective
    ):
        _validate_project_objective(actor, changes["institutional_objective"])
        from .planning import aligned_objective_ids

        allowed = aligned_objective_ids(project)
        chosen = changes["institutional_objective"]
        if allowed and chosen is not None and chosen.pk not in allowed:
            raise ValidationError(
                gettext(
                    "The organizational objective must match the alignment of the plan actions of this project."
                )
            )
    controlled = {
        "gantt_enabled",
        "kanban_enabled",
        "default_scheduling_mode",
        "title",
        "description",
        "manager",
        "manager_role",
        "priority",
        "planned_start",
        "planned_end",
        "institutional_objective",
        "approach",
        "scrum_enabled",
        "kanban_wip_limits",
    }
    if "product_manager" in changes:
        raise ValidationError({"product_manager": gettext("Owners are now defined in the portfolio.")})
    if baseline_dates_locked(project):
        for field in ("planned_start", "planned_end"):
            if field in changes and changes[field] != getattr(project, field):
                raise ValidationError(
                    {field: gettext("The project is active: request a change to move its planned dates.")}
                )
    preview_token = changes.pop("preview_token", None)
    before = _project_configuration_snapshot(project)
    if "approach" in changes and changes["approach"] != project.approach:
        from .project_configuration import approach_defaults

        changes.update(approach_defaults(changes["approach"]))
    if "task_workflow" in changes:
        from .project_services import ProjectConflict
        from .task_workflow import validate_task_workflow

        if "task_workflow_version" not in changes:
            raise ValidationError(gettext("Supply the workflow with its version."))
        if changes["task_workflow_version"] != project.task_workflow_version:
            raise ProjectConflict(gettext("The task workflow has changed. Reload settings before saving."))
        validate_task_workflow(changes["task_workflow"])
        project.task_workflow = changes["task_workflow"]
        project.task_workflow_version += 1
    elif "task_workflow_version" in changes:
        raise ValidationError(gettext("Supply the workflow with its version."))
    before_manager, before_unit = project.manager_id, project.unit_id

    from .scheduling import persist_calculation, review_mutation

    calculation = None
    if preview_token or any(
        name in changes and changes[name] != getattr(project, name)
        for name in ("planned_start", "planned_end")
    ):
        candidate = copy(project)
        for name in ("planned_start", "planned_end"):
            if name in changes:
                setattr(candidate, name, changes[name])
        candidate.full_clean()
        calculation = review_mutation(
            actor=actor,
            project=project,
            project_override=candidate,
            preview_token=preview_token,
            request_values=changes,
        )
    # Authorize catalog edits against the locked project before transferring ownership.
    if "version_links" in changes:
        replace_links(actor=actor, project=project, links=changes["version_links"])
    for field, value in changes.items():
        if field in controlled:
            setattr(project, field, value)
    if project.manager_id != before_manager or project.unit_id != before_unit:
        _validate_project_manager(project.manager, project.unit_id)
    project.updated_by = actor
    project.full_clean()
    project.save()
    for name in ("products", "services"):
        if name in changes:
            _set_project_portfolio(actor, project, name, changes[name])
    validate_memberships(project)
    persist_calculation(actor, project, calculation)
    after = _project_configuration_snapshot(project)
    if project.status == ProjectStatus.ACTIVE and any(
        before[name] != after[name] for name in ("products", "services")
    ):
        from .project_configuration import require_portfolio_ready

        require_portfolio_ready(project, actor)
    if before_manager != project.manager_id:
        ProjectMember.objects.get_or_create(
            project=project,
            user=project.manager,
            defaults={"unit": project.unit, "added_by": actor},
        )
    _project_activity(
        project,
        actor,
        "UPDATED",
        gettext_lazy("Project data updated."),
        metadata={"before": before, "after": after},
    )
    return project


def open_project_tasks(project: Project):
    """Open leaf tasks: the ones closed directly; parent statuses roll up from them."""
    return (
        project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(children__isnull=True)
        .exclude(structure_type="PACKAGE")
        .order_by("title", "pk")
    )


def project_close_issues(project: Project) -> list:
    """Everything that blocks completing the project at once, each linked to where it is resolved."""
    from core.issues import Issue

    issues = []
    charter = getattr(project, "charter", None)
    if charter and not (charter.acceptance.strip() and charter.lessons_learned.strip()):
        issues.append(
            Issue(
                gettext("Register the accepted and lessons learned at the closing term."),
                url=reverse("management:project-resource-edit", args=[project.pk, "charter", charter.pk]),
            )
        )
    # Leaf tasks include milestones, which the task lists do not show: link each one directly.
    issues.extend(
        Issue(
            gettext("Close the task: {value0}").format(value0=task.title),
            url=reverse("management:task-detail", args=[task.pk]),
        )
        for task in open_project_tasks(project)
    )
    # Never cancelled on their own: the manager decides whether to wait or to cancel the project.
    issues.extend(
        Issue(
            still_running(instance),
            url=reverse("management:process-instance-detail", args=[instance.pk]),
        )
        for instance in running_processes(project)
    )
    return issues


def running_processes(project: Project):
    return (
        project.process_instances.filter(state__in=["RUNNING", "SUSPENDED"])
        .select_related("process")
        .order_by("started_at", "pk")
    )


def process_label(instance) -> str:
    return f"{instance.process.name} · {instance.business_key}"


def still_running(instance) -> str:
    return gettext("Process %(process)s is still running.") % {"process": process_label(instance)}


def _task_titles(tasks, limit: int = 5) -> str:
    titles = [task.title for task in tasks[: limit + 1]]
    text = ", ".join(titles[:limit])
    if len(titles) > limit:
        text += gettext(" and others")
    return text


def _cancel_open_project_tasks(*, actor, project: Project, justification: str) -> None:
    from core.bulk import error_text

    open_tasks = open_project_tasks(project)
    managed = open_tasks.filter(source_managed=True)
    if managed.exists():
        raise ValidationError(
            gettext("Close these tasks in their source module first: {titles}.").format(
                titles=_task_titles(managed)
            )
        )
    failures = []
    for task in open_tasks:
        try:
            with transaction.atomic():
                transition_task(
                    actor=actor, task=task, target_status=TaskStatus.CANCELLED, justification=justification
                )
        except (ValidationError, PermissionDenied) as exc:
            failures.append(f"{task.title}: {error_text(exc)}")
    if failures:
        raise ValidationError(failures)


@transaction.atomic
@deferred_rollup()
def transition_project(
    *,
    actor,
    project: Project,
    target_status: str,
    justification: str = "",
    cancel_open_tasks: bool = False,
) -> Project:
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_manage_project(actor, project, action="execute"):
        raise PermissionDenied(gettext("You can't run this project."))
    if target_status == ProjectStatus.ACTIVE:
        from .project_configuration import require_portfolio_ready

        require_portfolio_ready(project, actor)
    if target_status == ProjectStatus.COMPLETED and (issues := project_close_issues(project)):
        raise ValidationError(issues)
    reopening = project.status == ProjectStatus.COMPLETED and target_status == ProjectStatus.ACTIVE
    if target_status not in PROJECT_TRANSITIONS.get(project.status, set()):
        raise ValidationError(gettext("Invalid project transition."))
    if (
        target_status in {ProjectStatus.CANCELLED, ProjectStatus.PAUSED} or reopening
    ) and not justification.strip():
        raise ValidationError(gettext("Please state the justification for this transition."))
    if target_status == ProjectStatus.CANCELLED and cancel_open_tasks:
        from governance.services.bpms_engine import terminate_for_project

        # Its processes end first, closing their tasks; a failure below rolls them back too.
        terminate_for_project(project, actor, reason=justification.strip())
        _cancel_open_project_tasks(actor=actor, project=project, justification=justification.strip())
    elif target_status == ProjectStatus.CANCELLED and (running := list(running_processes(project))):
        raise ValidationError([still_running(instance) for instance in running])
    # Its processes pause and resume with it: their steps wait, and what reached them meanwhile applies then.
    if target_status == ProjectStatus.PAUSED:
        from governance.services.bpms_engine import suspend_for_project

        suspend_for_project(project, actor, reason=justification.strip())
    elif target_status == ProjectStatus.ACTIVE and project.status == ProjectStatus.PAUSED:
        from governance.services.bpms_engine import resume_for_project

        resume_for_project(project, actor)
    if target_status in TERMINAL_PROJECT_STATUSES:
        # Empty structural records have no executable work to close separately.
        from .project_services import flush_rollup
        from .scrum_services import finish_sprint

        empty_packages = project.tasks.select_for_update(of=("self",)).filter(
            structure_type="PACKAGE", children__isnull=True
        )
        for package in empty_packages.exclude(status__in=TERMINAL_TASK_STATUSES):
            previous_status = package.status
            package.status = "DONE" if target_status == ProjectStatus.COMPLETED else "CANCELLED"
            package.closed_at = timezone.now()
            package.updated_by = actor
            package.full_clean()
            package.save()
            _task_activity(
                package,
                actor,
                "STATUS_CHANGED",
                gettext_lazy("Empty package closed with the project."),
                metadata={"from": previous_status, "to": package.status},
            )
        flush_rollup(project)
        for sprint in project.sprints.select_for_update().filter(state="PLANNED"):
            finish_sprint(
                sprint,
                cancel=True,
                justification=justification.strip()
                or gettext("Cancelled automatically: the project was closed."),
            )
            sprint.full_clean()
            sprint.save()
    if (
        target_status in TERMINAL_PROJECT_STATUSES
        and project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
    ):
        blockers = [gettext("Close all tasks before closing the project.")]
        if titles := _task_titles(open_project_tasks(project)):
            blockers.append(gettext("Still open: {titles}.").format(titles=titles))
        raise ValidationError(blockers)
    first_activation = target_status == ProjectStatus.ACTIVE and project.status == ProjectStatus.PLANNED
    previous = project.status
    project.status = target_status
    project.status_note = justification.strip()
    project.completed_at = timezone.now() if target_status in TERMINAL_PROJECT_STATUSES else None
    project.updated_by = actor
    project.full_clean()
    project.save()
    if target_status in TERMINAL_PROJECT_STATUSES:
        from governance.services.planning_value import initiative_ended

        initiative_ended(project, actor)
        for change in project.change_requests.select_for_update().filter(state="PENDING"):
            change.state = "REJECTED"
            change.decision_note = (
                gettext("Rejected automatically: the project was completed.")
                if target_status == ProjectStatus.COMPLETED
                else gettext("Rejected automatically: the project was cancelled.")
            )
            change.decided_by = actor
            change.decided_at = timezone.now()
            change.save()
            _project_activity(
                project,
                actor,
                "CHANGE_DECIDED",
                gettext_lazy("Change request decided."),
                metadata={
                    "change": str(change.pk),
                    "state": change.state,
                    "justification": change.decision_note,
                },
            )
            _notify(
                change.created_by,
                key=f"work:change:{change.pk}:decided",
                title=gettext_lazy("Change request decided."),
                message=format_lazy(
                    "{} · {} · {}: {}",
                    project.code,
                    project.title,
                    change.title,
                    localized_choice_label(change, "state"),
                ),
                link=reverse("management:project-records", args=[project.pk, "changes"]),
            )
    _project_activity(
        project,
        actor,
        "STATUS_CHANGED",
        format_lazy(
            gettext_lazy("Status changed from {value0} to {value1}."),
            value0=ProjectStatus(previous).label,
            value1=ProjectStatus(project.status).label,
        ),
        metadata={"from": previous, "to": target_status, "justification": justification.strip()},
    )
    if first_activation and not project.schedule_baselines.exists():
        _activation_baseline(actor, project)
    return project


def _activation_baseline(actor, project) -> None:
    """Record the approved plan as the first schedule baseline, so later variance has a reference."""
    from .project_services import create_baseline

    try:
        with transaction.atomic():
            create_baseline(
                actor=actor,
                project=project,
                title=gettext("Activation baseline"),
                justification=gettext("Recorded automatically when the project was activated."),
            )
    except (ValidationError, PermissionDenied):
        # The activator may not see every task; a manager can still record the baseline by hand.
        pass


@transaction.atomic
def add_project_member(*, actor, project: Project, user, unit, allocation_percent=100) -> ProjectMember:
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_manage_project(actor, project, action="assign"):
        raise PermissionDenied(gettext("You cannot manage the team of this project."))
    require_open_project(project)
    member = ProjectMember(
        project=project, user=user, unit=unit, added_by=actor, allocation_percent=allocation_percent
    )
    member.full_clean()
    try:
        member.save()
    except IntegrityError as exc:
        raise ValidationError(gettext("This user already integrates the project.")) from exc
    _project_activity(
        project,
        actor,
        "MEMBER_ADDED",
        format_lazy(gettext_lazy("{value0} was included in the team."), value0=person_label(user)),
        metadata={"user_id": user.pk, "unit_id": str(getattr(unit, "pk", "") or "")},
    )
    return member


@transaction.atomic
def remove_project_member(*, actor, member: ProjectMember) -> None:
    lock_graph()
    member = (
        ProjectMember.objects.select_for_update(of=("self", "project"))
        .select_related("project", "user")
        .get(pk=member.pk)
    )
    if not can_manage_project(actor, member.project, action="assign"):
        raise PermissionDenied(gettext("You cannot manage the team of this project."))
    require_open_project(member.project)
    project = member.project
    name = person_label(member.user)
    user_id = member.user_id
    member.delete()
    if not project.memberships.filter(user_id=user_id).exists():
        # Risks they owned fall back to the project manager.
        project.project_risks.filter(risk_owner_id=user_id).update(risk_owner=None)
    _project_activity(
        project,
        actor,
        "MEMBER_REMOVED",
        format_lazy(gettext_lazy("{value0} has been removed from the team."), value0=name),
    )


def require_open_project(project: Project) -> None:
    if project.status in TERMINAL_PROJECT_STATUSES:
        raise ValidationError(gettext("Closed projects only allow consultation."))


def _require_assignable(task: Task) -> None:
    if task.assignee and not can_be_assigned(task.assignee, task):
        raise ValidationError(
            {"assignee": gettext("The person responsible cannot access tasks in this unit.")}
        )


def _can_create_task_for(actor, *, project, unit) -> bool:
    # Only who works in the project adds its tasks; a program's manager reads it.
    if project and not is_project_participant(actor, project):
        return False
    return has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(getattr(unit, "pk", unit)),
    )


# create_task: the caller gave nothing, so the template's default (or the plain one) applies.
NOT_GIVEN = object()


def _apply_template_checklist(task: Task, actor) -> None:
    """A new task created from a template starts with the template's checklist."""
    if task.template_id is None:
        return
    TaskChecklistItem.objects.bulk_create(
        TaskChecklistItem(task=task, title=title, position=position)
        for position, title in enumerate(task.template.checklist_items, start=1)
    )
    _task_activity(
        task,
        actor,
        "TEMPLATE_APPLIED",
        format_lazy(gettext_lazy("Created from the template {value0}."), value0=task.template.name),
    )


@transaction.atomic
def create_task(
    *,
    actor,
    title: str,
    assignee=None,
    project: Project | None = None,
    unit=None,
    description=NOT_GIVEN,
    priority=NOT_GIVEN,
    kind=NOT_GIVEN,
    start_date=None,
    due_date=None,
    required_role=None,
    required_capability=None,
    parent=None,
    structure_type="ACTIVITY",
    position=0,
    acceptance_criteria=NOT_GIVEN,
    scheduling_mode=None,
    working_duration=None,
    earliest_start=None,
    deadline=None,
    preview_token=None,
    estimated_hours=NOT_GIVEN,
    percent_complete=0,
    custom_values=None,
    about=None,
    origin=TaskOrigin.MANUAL,
    notice_title=None,
    template=None,
    enforce_required=True,
) -> Task:
    """``about``: the record the assignee is asked to act on; their notice is then a request (core.review.notify).

    ``notice_title`` names that request in the assignee's notice instead of "New assigned task".
    ``template``: a TaskTemplate; it adds its custom fields and checklist, and its defaults fill the
    description, acceptance criteria, kind, priority and estimate the caller did not pass (a value
    passed blank stays blank). Choosing only active ones is up to the caller: routines and flows keep
    generating from one deactivated later.
    ``enforce_required`` False: generated work, whose executor fills required fields before completing."""
    lock_graph()
    defaults = {
        "description": "",
        "acceptance_criteria": "",
        "kind": TaskKind.EXECUTE,
        "priority": WorkPriority.NORMAL,
        "estimated_hours": None,
    } | (template.task_defaults() if template else {})
    description, acceptance_criteria, kind, priority, estimated_hours = (
        defaults[name] if value is NOT_GIVEN else value
        for name, value in (
            ("description", description),
            ("acceptance_criteria", acceptance_criteria),
            ("kind", kind),
            ("priority", priority),
            ("estimated_hours", estimated_hours),
        )
    )
    if project:
        project = Project.objects.select_for_update().get(pk=project.pk)
        if project.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError(gettext("Tasks cannot be created in a closed project."))
        if unit is None:
            unit = project.unit
    if not _can_create_task_for(actor, project=project, unit=unit):
        raise PermissionDenied(gettext("You can't create this task."))
    if structure_type == TaskStructure.MILESTONE:
        # A milestone is a single day: one given date sets both.
        start_date, due_date = start_date or due_date, due_date or start_date
    # A generated (lazy) title or description keeps its recipe, so each reader sees it in their
    # language (Task.display_title); the stored text is in the organization language.
    snapshot = {}
    with translation.override(organization_settings().default_language):
        for key, value in (("title", title), ("description", description)):
            if isinstance(node := freeze_text(value), dict):
                snapshot |= {f"{key}_i18n": node, f"{key}_i18n_text": str(value)}
        title, description = str(title), str(description)
    task = Task(
        project=project,
        unit=unit,
        title=title,
        description=description,
        source_snapshot=snapshot,
        priority=priority,
        kind=kind,
        scheduling_mode=scheduling_mode or (project.default_scheduling_mode if project else "MANUAL"),
        working_duration=working_duration,
        earliest_start=earliest_start,
        deadline=deadline,
        start_date=start_date,
        due_date=due_date,
        estimated_hours=estimated_hours,
        percent_complete=percent_complete,
        assignee=assignee,
        required_role=required_role,
        required_capability=required_capability,
        origin=origin,
        parent=parent,
        structure_type=structure_type,
        position=position,
        acceptance_criteria=acceptance_criteria,
        created_by=actor,
        updated_by=actor,
    )
    from .hierarchy import resolve_parent

    resolve_parent(task, actor)
    from .project_services import WorkCalendar, calculate_schedule
    from .scheduling import normalize_task

    values = {"start_date": start_date} if start_date else {}
    if due_date is not None:
        values["due_date"] = due_date
    if (
        project
        and task.scheduling_mode == SchedulingMode.AUTO
        and task.start_date is None
        and due_date is not None
    ):
        task.start_date = WorkCalendar(project).next_working(earliest_start or project.planned_start)
    if working_duration is not None:
        values["working_duration"] = working_duration
    if earliest_start is not None:
        values["earliest_start"] = earliest_start
    if (
        task.scheduling_mode == SchedulingMode.AUTO
        and working_duration is None
        and not (task.start_date and task.due_date)
    ):
        task.working_duration = 1 if task.structure_type != TaskStructure.MILESTONE else 0
    normalize_task(task, values, creating=True)
    if project and task.structure_type != TaskStructure.PACKAGE:
        calculated, conflicts, _ = calculate_schedule(
            projects=[project], tasks={str(task.pk): task}, dependencies=[], changes={}
        )
        if conflicts:
            raise ValidationError(conflicts)
        if calculated:
            from datetime import date

            task.start_date = date.fromisoformat(calculated[0]["start"])
            task.due_date = date.fromisoformat(calculated[0]["end"])
    from .custom_fields import clean_custom_values

    task.template = template
    task.custom_values = clean_custom_values(
        project, custom_values, template=template, enforce_required=enforce_required
    )
    _require_assignable(task)
    task.full_clean()
    task.save()
    _task_activity(task, actor, "CREATED", gettext_lazy("Task created."))
    _apply_template_checklist(task, actor)
    if not assignee or assignee.pk != actor.pk:
        TaskFollower.objects.get_or_create(task=task, user=actor)
    if task.structure_type == TaskStructure.ACTIVITY and assignee and assignee.pk != actor.pk:
        _notify(
            assignee,
            key="work:task:{value0}:assigned:{value1}".format(
                value0=f"{task.pk}", value1=f"{task.updated_at.isoformat()}"
            ),
            title=notice_title or gettext_lazy("New assigned task"),
            message=_task_message(task),
            link=_task_link(task),
            about=about,
        )
    return task


def _can_refine_scrum_backlog_task(actor, task: Task) -> bool:
    from .models import BacklogItem, ProjectApproach
    from .permissions import can_view_project_detail
    from .scrum_services import owns_product

    if (
        task.project_id is None
        or task.structure_type != TaskStructure.PACKAGE
        or task.source_managed
        or not task.project.scrum_enabled
        or task.project.approach != ProjectApproach.SCRUM
        or task.project.status in TERMINAL_PROJECT_STATUSES
    ):
        return False
    return (
        can_view_project_detail(actor, task.project)
        and can_view_task(actor, task)
        and owns_product(actor, task.project)
        and BacklogItem.objects.filter(
            project_id=task.project_id,
            delivery_id=task.pk,
            state="PENDING",
        ).exists()
    )


def may_edit_task(actor, task: Task) -> bool:
    """Whether update_task lets ``actor`` make some edit to ``task``: its custom values as executor, a process
    step's dates as project manager, or its fields with edit permission. Asked before validating an edit, so
    a refused person learns that first rather than how to correct data they may not change."""
    if task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES:
        return False
    if can_execute_task(actor, task):
        return True
    if task.source_managed and can_plan_source_dates(actor, task):
        return True
    if _can_refine_scrum_backlog_task(actor, task):
        return True
    self_owned = task.project_id is None and task.created_by_id == actor.pk and task.assignee_id == actor.pk
    return has_action_capability(
        actor, CapabilityCode.TASKS_MANAGE, "update", unit_id=_scope_value(task.unit_id)
    ) and (self_owned or can_manage_task(actor, task))


@transaction.atomic
def update_task(*, actor, task: Task, **changes) -> Task:
    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if changes.get("project") is not None:
        # Approach may have changed since the form or serializer loaded its choices.
        changes["project"] = Project.objects.select_for_update().get(pk=changes["project"].pk)
    if task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES:
        raise ValidationError(gettext("Closed project tasks are immutable."))
    if task.is_terminal and task.structure_type != TaskStructure.PACKAGE:
        raise ValidationError(gettext("Closed tasks are immutable."))
    # Custom field values belong to the task, not to its source: whoever carries it out fills them.
    values_only = set(changes) == {"custom_values"}
    # A source may leave some fields (a process step's dates) to the project's manager.
    source_fields = set(changes) - {"custom_values", "preview_token"}
    source_date_plan = False
    if task.source_managed and not values_only:
        # Nothing but a preview token (or nothing) is no edit a source leaves to anyone: still its fields.
        if not source_fields or not source_fields <= source_editable_fields(task):
            raise ValidationError(gettext("Fields of this task are controlled by the source module."))
        if not can_plan_source_dates(actor, task):
            raise PermissionDenied(gettext("Only the project manager plans the dates of a process step."))
        source_date_plan = True
    self_owned = bool(
        task.project_id is None and task.created_by_id == actor.pk and task.assignee_id == actor.pk
    )
    backlog_fields = {"title", "description", "acceptance_criteria"}
    backlog_refinement = bool(
        "custom_values" not in changes
        and "preview_token" not in changes
        and bool(source_fields)
        and source_fields <= backlog_fields
        and _can_refine_scrum_backlog_task(actor, task)
    )
    if (
        not (values_only and can_execute_task(actor, task))
        and not backlog_refinement
        and not (source_date_plan and ("custom_values" not in changes or can_execute_task(actor, task)))
    ):
        if not has_action_capability(
            actor,
            CapabilityCode.TASKS_MANAGE,
            "update",
            unit_id=_scope_value(task.unit_id),
        ):
            raise PermissionDenied(gettext("You do not have permission to edit this task."))
        if not self_owned and not can_manage_task(actor, task):
            raise PermissionDenied(gettext("You cannot edit this task."))
    from .scheduling import FIELDS, normalize_task, persist_calculation, review_mutation

    preview_token = changes.pop("preview_token", None)
    original_mode = task.scheduling_mode
    editable = FIELDS | {
        "project",
        "unit",
        "title",
        "description",
        "priority",
        "kind",
        "start_date",
        "due_date",
        "parent",
        "structure_type",
        "position",
        "acceptance_criteria",
        "estimated_hours",
        "percent_complete",
        "custom_values",
    }
    if "custom_values" in changes:
        from .custom_fields import clean_custom_values

        changes["custom_values"] = clean_custom_values(
            changes.get("project", task.project),
            changes["custom_values"],
            template=task.template,
            current=task.custom_values,
            enforce_required=False,  # required values are enforced when the task is completed
        )
    actual_changes = {
        field: value
        for field, value in changes.items()
        if field in editable and getattr(task, field) != value
    }
    previous_project_id = task.project_id
    previous_unit_id = task.unit_id
    previous_dates = {field: getattr(task, field) for field in ("start_date", "due_date")}
    for field, value in changes.items():
        if field in editable:
            setattr(task, field, value)
    if (task.project_id, task.unit_id) != (previous_project_id, previous_unit_id):
        if not _can_create_task_for(actor, project=task.project, unit=task.unit):
            raise PermissionDenied(gettext("You cannot move this task to that scope."))
        if task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError(gettext("Tasks cannot be moved to a closed project."))
        if (
            previous_project_id
            and previous_project_id != task.project_id
            and Project.objects.filter(pk=previous_project_id, status__in=TERMINAL_PROJECT_STATUSES).exists()
        ):
            raise ValidationError(gettext("Tasks cannot be moved out of a closed project."))
        _require_assignable(task)
    from .project_services import is_group, rollup

    dates_changed = any(
        field in changes and changes[field] != value for field, value in previous_dates.items()
    )
    if is_group(task) and dates_changed:
        raise ValidationError(gettext("Group dates are calculated by the children."))
    if task.source_managed and dates_changed:
        task.source_snapshot = {**task.source_snapshot, PROJECT_DATES: True}  # its source keeps them now
    calculation = None
    calendar_changed = "project" in actual_changes and task.scheduling_mode == SchedulingMode.AUTO
    scheduling_changed = dates_changed or calendar_changed or any(field in actual_changes for field in FIELDS)
    if scheduling_changed or preview_token:
        if task.project_id and (task.status != TaskStatus.TODO or is_group(task)):
            raise ValidationError(gettext("Only uninitiated leaf tasks can be rescheduled."))
        normalize_task(task, actual_changes, previous_dates=previous_dates)
    if (scheduling_changed or preview_token) and task.project_id:
        calculation = review_mutation(
            actor=actor,
            project=task.project,
            candidate=task,
            preview_token=preview_token,
            request_values={"task": str(task.pk), **changes},
            force=original_mode != task.scheduling_mode and task.scheduling_mode == SchedulingMode.AUTO,
        )
    task.updated_by = actor
    from .hierarchy import resolve_parent

    resolve_parent(task, actor)
    task.full_clean()
    task.save()
    if "kind" in actual_changes:
        from .execution import task_link_kind

        task.planning_action_links.update(kind=task_link_kind(task))
    if previous_project_id and previous_project_id != task.project_id:
        rollup(Project.objects.get(pk=previous_project_id))
    persist_calculation(actor, task.project, calculation)
    task.refresh_from_db()
    _task_activity(task, actor, "UPDATED", gettext_lazy("Task data updated."))
    return task


@transaction.atomic
def assign_task(*, actor, task: Task, assignee, reason: str = "") -> Task:
    lock_graph()
    task = (
        Task.objects.select_for_update(of=("self",))
        .select_related("project", "required_role", "required_capability")
        .get(pk=task.pk)
    )
    if task.is_terminal:
        raise ValidationError(gettext("Unable to assign completed task."))
    if not can_reassign_task(actor, task):
        raise PermissionDenied(gettext("You can't assign this task."))
    if assignee is None:
        raise ValidationError(gettext("Use the return-to-pool action and state the justification."))
    previous = task.assignee
    task.assignee = assignee
    task.assignee_holder = None  # assigned by hand: no longer follows a position (core.holders)
    task.claimed_at = None
    task.updated_by = actor
    _require_assignable(task)
    task.full_clean()
    task.save()
    reason = reason.strip()
    apply_source_assignment(task=task, assignee=assignee, actor=actor, reason=reason)
    _task_activity(
        task,
        actor,
        "ASSIGNED" if assignee else "UNASSIGNED",
        format_lazy(
            gettext_lazy("Responsible person changed to {value0}."),
            value0=person_label(assignee) if assignee else gettext_lazy("task pool"),
        ),
        metadata={
            "from": getattr(previous, "pk", None),
            "to": getattr(assignee, "pk", None),
            "reason": reason,
        },
    )
    if assignee and assignee != previous:
        _notify(
            assignee,
            key="work:task:{value0}:assigned:{value1}".format(
                value0=f"{task.pk}", value1=f"{task.updated_at.isoformat()}"
            ),
            title=gettext_lazy("Task assigned"),
            message=_task_message(task),
            link=_task_link(task),
            actor=actor,
        )
    return task


@transaction.atomic
def claim_task(*, actor, task: Task) -> Task:
    lock_graph()
    task = (
        Task.objects.select_for_update(of=("self",))
        .select_related("project", "required_role", "required_capability")
        .get(pk=task.pk)
    )
    if task.assignee_id:
        raise TaskClaimConflict(gettext("This task has already been taken on by someone else."))
    if not can_claim_task(actor, task):
        raise PermissionDenied(gettext("You can't take on this task."))
    if not user_meets_task_requirement(actor, task):
        raise PermissionDenied(gettext("You do not have the required function."))
    task.assignee = actor
    task.assignee_holder = None
    task.claimed_at = timezone.now()
    task.updated_by = actor
    task.full_clean()
    task.save()
    apply_source_assignment(task=task, assignee=actor, actor=actor)
    _task_activity(task, actor, "CLAIMED", gettext_lazy("Task claimed from the pool."))
    return task


@transaction.atomic
def return_task_to_pool(*, actor, task: Task, justification: str) -> Task:
    lock_graph()
    justification = justification.strip()
    if not justification:
        raise ValidationError(gettext("Please state the justification for the return."))
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if task.is_terminal:
        raise ValidationError(gettext("Completed tasks cannot return to the pool."))
    if not (task.required_role_id or task.required_capability_id):
        raise ValidationError(gettext("This task has no task pool role registered."))
    if not task.assignee_id:
        raise ValidationError(gettext("This task is already in the task pool."))
    if task.assignee_id != actor.pk and not can_reassign_task(actor, task):
        raise PermissionDenied(gettext("You can't return this task."))
    from .project_services import guard_execution_reset

    previous_status = task.status
    if task.project_id:
        from .project_services import execution_not_started, execution_start

        if task.status != TaskStatus.TODO:
            prepare_task_transition(
                actor=actor,
                task=task,
                target_status=TaskStatus.TODO,
                justification=justification,
                authorized=True,
            )
        else:
            task._gantt_execution_start = execution_start(task)
            task._gantt_execution_unstarted = execution_not_started(task)
    else:
        if task.status != TaskStatus.TODO and (
            blocker := source_transition_blocker(task, TaskStatus.TODO, actor)
        ):
            raise ValidationError(blocker)
        guard_execution_reset(task)
    previous = task.assignee
    task.assignee = None
    task.assignee_holder = None
    task.status = TaskStatus.TODO
    task.status_note = justification
    task.claimed_at = None
    task.closed_at = None
    task.updated_by = actor
    task.full_clean()
    task.save()
    apply_source_assignment(task=task, assignee=None, actor=actor)
    _task_activity(
        task,
        actor,
        "RETURNED_TO_POOL",
        gettext_lazy("Task returned to the pool."),
        metadata={
            "from": getattr(previous, "pk", None),
            "justification": justification,
            **(
                {
                    "from": previous_status,
                    "to": task.status,
                    "previous_assignee": getattr(previous, "pk", None),
                    "policy_version": task.project.task_workflow_version,
                    "execution_start": task._gantt_execution_start.isoformat()
                    if task._gantt_execution_start
                    else None,
                    "execution_unstarted": task._gantt_execution_unstarted,
                }
                if task.project_id
                else {}
            ),
        },
    )
    for recipient in {follower.user for follower in task.followers.select_related("user")} - {actor}:
        if not can_view_task(recipient, task):
            continue
        _notify(
            recipient,
            key="work:task:{value0}:returned:{value1}:{value2}".format(
                value0=f"{task.pk}", value1=f"{task.updated_at.isoformat()}", value2=f"{recipient.pk}"
            ),
            title=gettext_lazy("Task returned to the pool"),
            message=f"{task.title}: {justification}",
            link=_task_link(task),
            severity=NotificationSeverity.WARNING,
        )
    return task


def _require_task_executor(actor, task: Task) -> None:
    if not can_execute_task(actor, task):
        raise PermissionDenied(
            gettext("Only the current person responsible or the project manager can perform this action.")
        )


def _require_task_planning(task: Task) -> None:
    from .execution import require_task_start

    require_task_start(task)
    if not task.project_id:
        return
    from .project_services import execution_not_started

    started = not execution_not_started(task)
    if not started:
        from governance.services.pdca import require_project

        if task.project.status != ProjectStatus.ACTIVE and not task.is_terminal:
            raise ValidationError(gettext("Activate the project before performing the task."))
        require_project(task.project)


def mitigation_wait(task: Task, *, lock: bool = False):
    """What a mitigation action waits for before it starts or ends, or None.

    It waits for its risk's external decision, which the risk owner obtains.
    """
    from governance.models import GovernanceRisk, RiskTreatmentAction
    from governance.services.institutional_risks import awaiting_decision, treatment_issues

    link = RiskTreatmentAction.objects.filter(task=task).first()
    if link is None:
        return None
    if lock:
        lock_graph()
    risks = GovernanceRisk.objects.select_for_update() if lock else GovernanceRisk.objects
    risk = risks.get(pk=link.risk_id)
    return awaiting_decision(risk) if treatment_issues(risk) else None


def _require_mitigation_decision(task: Task, *, lock: bool = True) -> None:
    if wait := mitigation_wait(task, lock=lock):
        raise ValidationError(wait)


def _require_custom_values(task: Task) -> None:
    from .custom_fields import missing_required

    if missing := missing_required(task):
        raise ValidationError(
            gettext("Fill in the required fields before completing: %(fields)s.")
            % {"fields": ", ".join(missing)}
        )


def prepare_task_transition(
    *,
    actor,
    task,
    action="",
    target_status=None,
    justification="",
    dependencies=None,
    grouped=None,
    authorized=False,
    lock=True,
):
    """Validate and change an in-memory task; persistence belongs to the caller.

    ``authorized``: the caller decided that ``actor`` may make this move (a process moving the task its
    instance is about, whoever holds it): the actor's permission and executor checks give way, every rule of
    the task's workflow stays. ``lock=False`` is only for displaying options on a copy: execution
    callers keep the default and validate the current mitigation decision under lock."""
    action = action.strip().casefold()
    justification = justification.strip()
    from .task_workflow import ACTIONS, resolve_target

    if action and target_status:
        resolve_target(action, target_status)
    if task.project_id:
        from .project_services import execution_not_started, execution_start, validate_draft_task
        from .task_workflow import TERMINAL, evaluate_project_transition

        target = resolve_target(action, target_status)
        cycle_start = execution_start(task)
        unstarted = execution_not_started(task)
        task.transition_warnings = evaluate_project_transition(
            actor=actor,
            task=task,
            target=target,
            justification=justification,
            dependencies=dependencies,
            grouped=grouped,
            authorized=authorized,
        )
        if target in {"IN_PROGRESS", "DONE"}:
            _require_mitigation_decision(task, lock=lock)
        if target == "DONE":
            require_completion_note(task, justification)
            _require_custom_values(task)
        if target == "TODO" and task.source_type == "governance.processtoken":
            # Back to do, a process step goes back to its pool (its source refused one without a pool).
            task.assignee, task.claimed_at = None, None
        task._gantt_execution_start = cycle_start or (
            timezone.localdate() if unstarted and target in {"IN_PROGRESS", "DONE"} else None
        )
        task._gantt_execution_unstarted = unstarted and target not in {"IN_PROGRESS", "DONE"}
        task.status = target
        task.status_note = justification
        task.closed_at = timezone.now() if target in TERMINAL else None
        task.updated_by = actor
        if dependencies is None:
            task.full_clean()
        else:
            validate_draft_task(task, dependencies)
        return task
    if target_status:
        action = next(
            key for key, value in ACTIONS.items() if value == resolve_target(target_status=target_status)
        )
    permission_action = {
        "start": "execute",
        "wait": "execute",
        "block": "execute",
        "done": "execute",
        "cancel": "delete",
        "reopen": "update",
    }.get(action)
    if permission_action is None or not (
        authorized
        or has_action_capability(
            actor,
            CapabilityCode.TASKS_MANAGE,
            permission_action,
            unit_id=_scope_value(task.unit_id),
        )
    ):
        raise PermissionDenied(gettext("You do not have the permission for this task action."))

    def require_executor():
        if not authorized:
            _require_task_executor(actor, task)

    from .project_services import guard_transition

    guard_transition(task, action, dependencies=dependencies, grouped=grouped)
    from .project_services import execution_not_started, execution_start

    cycle_start = execution_start(task)
    cycle_unstarted = execution_not_started(task)
    if action in {"start", "done"}:
        _require_mitigation_decision(task, lock=lock)
    if action == "done":
        # The source asks what was done (a mitigation action): the note reaches its owner.
        require_completion_note(task, justification)

    if action == "start":
        require_executor()
        if task.project_id and task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError(gettext("Activate the project before starting the task."))
        if task.status not in {TaskStatus.TODO, TaskStatus.WAITING, TaskStatus.BLOCKED}:
            raise ValidationError(gettext("Only pending tasks can be started or resumed."))
        _require_task_planning(task)
        task.status = TaskStatus.IN_PROGRESS
        task.status_note = ""
    elif action == "wait":
        require_executor()
        if task.status != TaskStatus.IN_PROGRESS:
            raise ValidationError(gettext("Only task in progress can stand by."))
        if not justification:
            raise ValidationError(gettext("Provide a reason for putting the task on hold."))
        task.status = TaskStatus.WAITING
        task.status_note = justification
    elif action == "block":
        require_executor()
        if task.status not in {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING}:
            raise ValidationError(gettext("This task cannot be blocked."))
        if not justification:
            raise ValidationError(gettext("Report the hindrance."))
        task.status = TaskStatus.BLOCKED
        task.status_note = justification
    elif action == "done":
        require_executor()
        if task.completion_managed_by_source:
            raise ValidationError(gettext("Complete this task in the source module."))
        if task.project_id and task.status == TaskStatus.TODO and task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError(gettext("Activate the project before performing the task."))
        if task.status not in {
            TaskStatus.IN_PROGRESS,
            TaskStatus.WAITING,
            TaskStatus.BLOCKED,
            TaskStatus.TODO,
        }:
            raise ValidationError(gettext("This task cannot be completed."))
        if task.checklist.filter(completed_at__isnull=True, not_applicable_reason="").exists():
            raise ValidationError(gettext("Complete all items in the checklist."))
        _require_custom_values(task)
        _require_task_planning(task)
        task.status = TaskStatus.DONE
        task.closed_at = timezone.now()
        task.status_note = justification
    elif action == "cancel":
        if not (authorized or can_manage_task(actor, task, action="delete")):
            raise PermissionDenied(gettext("You can't cancel this task."))
        if task.source_managed:
            raise ValidationError(gettext("Cancel this task in the source module."))
        if task.is_terminal:
            raise ValidationError(gettext("The task is already over."))
        if not justification:
            raise ValidationError(gettext("Give the reason for the cancellation."))
        task.status = TaskStatus.CANCELLED
        task.closed_at = timezone.now()
        task.status_note = justification
    elif action == "reopen":
        task.planning_started_at = None
        if not (authorized or can_manage_task(actor, task)):
            raise PermissionDenied(gettext("You can't reopen this task."))
        if task.source_managed:
            raise ValidationError(gettext("The reopening shall occur in the source module."))
        if not task.is_terminal:
            raise ValidationError(gettext("Only completed task can be reopened."))
        if task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError(gettext("Unable to reopen closed project task."))
        if not justification:
            raise ValidationError(gettext("Provide a reason for reopening the task."))
        task.status = TaskStatus.TODO
        task.closed_at = None
        task.status_note = justification
    else:
        raise ValidationError(gettext("Invalid task action."))

    if dependencies is not None:
        task._gantt_execution_unstarted = action == "reopen" or (
            cycle_unstarted and action not in {"start", "done"}
        )
        task._gantt_execution_start = (
            None
            if action == "reopen"
            else cycle_start
            or (timezone.localdate() if cycle_unstarted and action in {"start", "done"} else None)
        )
    if blocker := source_transition_blocker(task, task.status, actor, authorized):
        raise ValidationError(blocker)
    task.updated_by = actor
    if dependencies is None:
        task.full_clean()
    else:
        from .project_services import validate_draft_task

        validate_draft_task(task, dependencies)
    return task


@transaction.atomic
def transition_task(
    *, actor, task: Task, action: str = "", target_status=None, justification: str = "", authorized=False
) -> Task:
    """``authorized``: see ``prepare_task_transition``; the move is recorded as ``actor``'s all the same."""
    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    previous = task.status
    previous_closed = task.closed_at
    previous_assignee = task.assignee_id
    action = action.strip().casefold()
    justification = justification.strip()
    prepare_task_transition(
        actor=actor,
        task=task,
        action=action,
        target_status=target_status,
        justification=justification,
        authorized=authorized,
    )
    if previous == task.status:
        return task
    task.save()
    if previous_assignee and not task.assignee_id:  # a process step back in its pool
        apply_source_assignment(task=task, assignee=None, actor=actor)
    _task_activity(
        task,
        actor,
        "STATUS_CHANGED",
        format_lazy(
            gettext_lazy("Status changed from {value0} to {value1}."),
            value0=TaskStatus(previous).label,
            value1=TaskStatus(task.status).label,
        ),
        metadata={
            "from": previous,
            "to": task.status,
            "justification": justification,
            **(
                {
                    "policy_version": task.project.task_workflow_version,
                    "execution_start": task._gantt_execution_start.isoformat()
                    if task._gantt_execution_start
                    else None,
                    "execution_unstarted": task._gantt_execution_unstarted,
                    "previous_closed_at": previous_closed.isoformat() if previous_closed else None,
                    "closed_at": task.closed_at.isoformat() if task.closed_at else None,
                }
                if task.project_id
                else {}
            ),
            **(
                {"previous_assignee": previous_assignee} if previous_assignee and not task.assignee_id else {}
            ),
        },
    )
    if (
        previous in TERMINAL_TASK_STATUSES
        and task.status not in TERMINAL_TASK_STATUSES
        and task.status != TaskStatus.BLOCKED
    ):
        outcome_notice = ("reopened", gettext_lazy("Task reopened"), NotificationSeverity.WARNING)
    else:
        outcome_notice = {
            TaskStatus.BLOCKED: ("blocked", gettext_lazy("Task blocked"), NotificationSeverity.WARNING),
            TaskStatus.DONE: ("done", gettext_lazy("Task completed"), NotificationSeverity.INFO),
            TaskStatus.CANCELLED: ("cancelled", gettext_lazy("Task cancelled"), NotificationSeverity.WARNING),
        }.get(task.status)
    if outcome_notice:
        tag, title, severity = outcome_notice
        recipients = {follower.user for follower in task.followers.select_related("user")}
        if task.status == TaskStatus.BLOCKED:
            recipients.update(_task_managers(task))
        for recipient in recipients - {actor}:
            if not can_view_task(recipient, task):
                continue
            _notify(
                recipient,
                key=(
                    "work:task:{value0}:{value1}:{value2}:{value3}".format(
                        value0=f"{task.pk}",
                        value1=f"{tag}",
                        value2=f"{task.updated_at.isoformat()}",
                        value3=f"{recipient.pk}",
                    )
                ),
                title=title,
                # The reader-language title, as elsewhere (R6-PLAN-08).
                message=format_lazy("{}: {}", task.title_text, justification)
                if justification
                else task.title_text,
                link=_task_link(task),
                severity=severity,
            )
    return task


@transaction.atomic
def log_time(*, actor, task: Task, spent_on, hours, note: str = "") -> TaskTimeEntry:
    """Record the actor's own time spent on a task."""
    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if task.status == TaskStatus.CANCELLED:
        raise ValidationError(gettext("Time cannot be logged on a cancelled task."))
    if not can_log_time(actor, task):
        raise PermissionDenied(
            gettext("Only people executing or managing this open task can log time on it.")
        )
    if spent_on > timezone.localdate():
        raise ValidationError(gettext("Time cannot be logged for a future date."))
    if spent_on < timezone.localdate(task.created_at):
        raise ValidationError(gettext("Time cannot be logged before the task was created."))
    same_day = (
        TaskTimeEntry.objects.filter(user=actor, spent_on=spent_on).aggregate(total=Sum("hours"))["total"]
        or 0
    )
    if same_day + hours > 24:
        raise ValidationError(gettext("More than 24 hours cannot be logged for one day."))
    entry = TaskTimeEntry(task=task, user=actor, spent_on=spent_on, hours=hours, note=note.strip())
    entry.save()
    _task_activity(
        task,
        actor,
        "TIME_LOGGED",
        format_lazy(
            gettext_lazy("{value0} h logged on {value1}."),
            value0=number_format(hours),
            value1=localized_date(spent_on),
        ),
        metadata={"hours": str(hours), "spent_on": spent_on.isoformat()},
    )
    return entry


@transaction.atomic
def add_checklist_item(*, actor, task: Task, title: str) -> TaskChecklistItem:
    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_editor(actor, task, action="create")
    position = (task.checklist.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    item = TaskChecklistItem(task=task, title=title.strip(), position=position)
    if not item.title:
        raise ValidationError(gettext("Enter the checklist item."))
    item.full_clean()
    item.save()
    _task_activity(
        task, actor, "CHECKLIST_ADDED", format_lazy(gettext_lazy("Item added: {value0}"), value0=item.title)
    )
    return item


@transaction.atomic
def toggle_checklist_item(*, actor, item: TaskChecklistItem) -> TaskChecklistItem:
    lock_graph()
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_worker(actor, item.task)
    if item.completed_at:
        item.completed_at = None
        item.completed_by = None
        description = gettext("Item reopened: {value0}").format(value0=f"{item.title}")
    else:
        item.completed_at = timezone.now()
        item.completed_by = actor
        description = gettext("Item completed: {value0}").format(value0=f"{item.title}")
    item.full_clean()
    item.save()
    _task_activity(item.task, actor, "CHECKLIST_TOGGLED", description)
    return item


@transaction.atomic
def edit_checklist_item(*, actor, item: TaskChecklistItem, title: str) -> TaskChecklistItem:
    lock_graph()
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_editor(actor, item.task)
    title = title.strip()
    if not title:
        raise ValidationError(gettext("Enter the checklist item."))
    item.title = title
    item.full_clean()
    item.save()
    _task_activity(
        item.task,
        actor,
        "CHECKLIST_EDITED",
        format_lazy(gettext_lazy("Item edited: {value0}"), value0=item.title),
    )
    return item


@transaction.atomic
def remove_checklist_item(*, actor, item: TaskChecklistItem) -> None:
    lock_graph()
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_editor(actor, item.task, action="delete")
    task, title = item.task, item.title
    item.delete()
    _task_activity(
        task, actor, "CHECKLIST_REMOVED", format_lazy(gettext_lazy("Item removed: {value0}"), value0=title)
    )


@transaction.atomic
def move_checklist_item(*, actor, item: TaskChecklistItem, direction: str) -> TaskChecklistItem:
    if direction not in {"up", "down"}:
        raise ValidationError(gettext("Invalid move direction."))
    lock_graph()
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_editor(actor, item.task)
    siblings = list(item.task.checklist.select_for_update().order_by("position"))
    index = next(i for i, sibling in enumerate(siblings) if sibling.pk == item.pk)
    target = index - 1 if direction == "up" else index + 1
    if not 0 <= target < len(siblings):
        raise ValidationError(gettext("The item is already at the edge of the checklist."))
    other = siblings[target]
    item_position, other_position = item.position, other.position
    # A temporary out-of-range position avoids a transient (task, position) collision.
    TaskChecklistItem.objects.filter(pk=item.pk).update(position=item_position + 10_000)
    TaskChecklistItem.objects.filter(pk=other.pk).update(position=item_position)
    TaskChecklistItem.objects.filter(pk=item.pk).update(position=other_position)
    _task_activity(
        item.task,
        actor,
        "CHECKLIST_REORDERED",
        format_lazy(gettext_lazy("Item moved: {value0}"), value0=item.title),
    )
    item.refresh_from_db()
    return item


@transaction.atomic
def set_checklist_item_not_applicable(
    *, actor, item: TaskChecklistItem, not_applicable: bool, reason: str = ""
) -> TaskChecklistItem:
    lock_graph()
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_worker(actor, item.task)
    if not_applicable:
        reason = reason.strip()
        if not reason:
            raise ValidationError(gettext("Explain why the item does not apply."))
        item.not_applicable_reason = reason
        item.completed_at = None
        item.completed_by = None
        description = gettext("Item marked not applicable: {value0}").format(value0=f"{item.title}")
    else:
        item.not_applicable_reason = ""
        description = gettext("Item applicability restored: {value0}").format(value0=f"{item.title}")
    item.full_clean()
    item.save()
    _task_activity(item.task, actor, "CHECKLIST_NOT_APPLICABLE", description)
    return item


@transaction.atomic
def follow_task(*, actor, task: Task, enabled: bool = True) -> None:
    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_access(actor, task)
    if enabled:
        TaskFollower.objects.get_or_create(task=task, user=actor)
    else:
        TaskFollower.objects.filter(task=task, user=actor).delete()


@transaction.atomic
def add_comment(*, actor, task: Task, body: str) -> TaskComment:
    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_access(actor, task)
    if not can_execute_task(actor, task) and not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied(gettext("You are not allowed to comment on this task."))
    comment = TaskComment(task=task, author=actor, body=body)
    comment.save()
    TaskFollower.objects.get_or_create(task=task, user=actor)
    _task_activity(task, actor, "COMMENTED", gettext_lazy("Comment added."))
    comment.unnotified_mentions = notify_comment(
        actor=actor,
        body=comment.body,
        followers=[follower.user for follower in task.followers.select_related("user")],
        can_read=lambda user: can_view_task(user, task),
        key=f"work:task:{task.pk}:comment:{comment.pk}",
        link=_task_link(task),
        message=f"{person_label(actor)}: {comment.body[:300]}",
        mention_title=gettext_lazy("You were mentioned in a task"),
        follower_title=gettext_lazy("New comment on a task you follow"),
    )
    return comment


def notify_comment(
    *, actor, body, followers, can_read, key, link, message, mention_title, follower_title
) -> list[str]:
    """Tell the people a comment mentions, then the other followers who may still read the subject.

    Returns the mentioned handles nobody was told about.
    """
    handles = set(MENTION_RE.findall(body))
    users = {
        user.username: user for user in get_user_model().objects.filter(username__in=handles, is_active=True)
    }
    mentioned_ids = set()
    # Unknown users and users without access are reported together, without revealing which is which.
    unnotified = []
    for handle in sorted(handles):
        user = users.get(handle)
        if user is None or not can_read(user):
            unnotified.append(handle)
            continue
        mentioned_ids.add(user.pk)
        _notify(user, key=f"{key}:mention:{user.pk}", title=mention_title, message=message, link=link)
    for follower in followers:
        if follower.pk == actor.pk or follower.pk in mentioned_ids or not can_read(follower):
            continue
        _notify(
            follower, key=f"{key}:follower:{follower.pk}", title=follower_title, message=message, link=link
        )
    return unnotified


def _check_attachment_access(actor, task: Task, comment: TaskComment | None) -> None:
    if task.is_terminal:
        raise ValidationError(gettext("Closed task attachments are immutable."))
    _require_task_access(actor, task)
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied(gettext("You do not have permission to attach files to this task."))
    if comment and comment.task_id != task.pk:
        raise ValidationError(gettext("The comment does not belong to this task."))
    if comment is None or (
        comment.author_id != actor.pk and task.assignee_id != actor.pk and not can_manage_task(actor, task)
    ):
        _require_task_editor(actor, task, action="create")


def add_attachment(
    *,
    actor,
    task: Task,
    upload,
    comment: TaskComment | None = None,
    _verified_metadata: tuple[str, int, str, str] | None = None,
) -> TaskAttachment:
    # Pre-check authorization and scan up to 20 MiB evidence files outside global advisory locks.
    _check_attachment_access(actor, task, comment)
    if _verified_metadata is None:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
    else:
        original_name, size, mime_type, digest = _verified_metadata
    with transaction.atomic():
        lock_graph()
        task = Task.objects.select_for_update().get(pk=task.pk)
        _check_attachment_access(actor, task, comment)
        attachment = TaskAttachment(
            task=task,
            comment=comment,
            file=upload,
            original_name=original_name,
            mime_type=mime_type,
            size=size,
            sha256=digest,
            uploaded_by=actor,
        )
        attachment.full_clean()
        attachment.save()
        _task_activity(
            task,
            actor,
            "ATTACHMENT_ADDED",
            format_lazy(gettext_lazy("Annex added: {value0}"), value0=original_name),
        )
        return attachment


def share_attachment(*, actor, attachment: TaskAttachment, target_task: Task) -> TaskAttachment:
    """Copy evidence the actor may read into another task they may attach to, with provenance.

    The copy is a new attachment on the target (its own file, hash and audit trail), so the
    recipient reads it under the target task's access rules without opening the source task.
    Sharing never grants access to the source task itself.
    """
    import hashlib

    from django.core.files.base import ContentFile

    # Read and verify integrity of the stored file outside the global advisory lock.
    _require_task_access(actor, attachment.task)
    if attachment.removed_at or not attachment.file:
        raise ValidationError(gettext("This attachment is no longer available."))
    if target_task.pk == attachment.task_id:
        raise ValidationError(gettext("Choose a different task to share this evidence with."))
    _require_task_access(actor, target_task)
    try:
        with attachment.file.open("rb") as stored:
            content = stored.read()
    except FileNotFoundError as exc:
        raise ValidationError(gettext("This attachment is no longer available.")) from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != attachment.sha256:
        raise ValidationError(gettext("The shared copy does not match the original evidence."))
    verified = (
        attachment.original_name,
        len(content),
        attachment.mime_type,
        digest,
    )
    with transaction.atomic():
        lock_graph()
        attachment = (
            TaskAttachment.objects.select_for_update()
            .select_related("task", "uploaded_by")
            .get(pk=attachment.pk)
        )
        source = attachment.task
        _require_task_access(actor, source)
        if attachment.removed_at or not attachment.file:
            raise ValidationError(gettext("This attachment is no longer available."))
        if digest != attachment.sha256:
            raise ValidationError(gettext("The shared copy does not match the original evidence."))
        target = Task.objects.select_for_update().get(pk=target_task.pk)
        if target.pk == source.pk:
            raise ValidationError(gettext("Choose a different task to share this evidence with."))
        _require_task_access(actor, target)
        shared = add_attachment(
            actor=actor,
            task=target,
            upload=ContentFile(content, name=attachment.original_name),
            _verified_metadata=verified,
        )
        try:
            if shared.sha256 != attachment.sha256:
                raise ValidationError(gettext("The shared copy does not match the original evidence."))
            comment = add_comment(
                actor=actor,
                task=target,
                body=gettext(
                    'Evidence shared from task "%(source)s" by %(person)s: %(name)s (SHA-256 %(hash)s). '
                    "The copy attached to this comment is identical to the original; sharing it grants no "
                    "access to the source task."
                )
                % {
                    "source": _task_message(source),
                    "person": person_label(actor),
                    "name": attachment.original_name,
                    "hash": attachment.sha256,
                },
            )
            shared.comment = comment
            shared.save(update_fields=["comment", "updated_at"])
        except Exception:
            if shared.file:
                shared.file.storage.delete(shared.file.name)
            raise
        if target.assignee_id and target.assignee_id != actor.pk:
            _notify(
                target.assignee,
                key=f"work:task:{target.pk}:shared-evidence:{shared.pk}",
                title=gettext_lazy("Evidence shared with your task"),
                message=format_lazy(
                    gettext_lazy("{value0} shared {value1} from another task."),
                    value0=person_label(actor),
                    value1=attachment.original_name,
                ),
                link=_task_link(target),
                actor=actor,
                about=target,
            )
        return shared


@transaction.atomic
def remove_attachment(*, actor, attachment: TaskAttachment) -> TaskAttachment:
    lock_graph()
    attachment = TaskAttachment.objects.select_for_update().select_related("task").get(pk=attachment.pk)
    task = attachment.task
    if task.is_terminal:
        raise ValidationError(gettext("Closed task attachments are immutable."))
    _require_task_access(actor, task)
    if attachment.removed_at:
        raise ValidationError(gettext("This annex has already been removed."))
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "delete",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied(gettext("You do not have permission to remove attachments from this task."))
    if attachment.uploaded_by_id != actor.pk and not can_manage_task(
        actor,
        task,
        action="delete",
    ):
        raise PermissionDenied(gettext("You can't remove this annex."))
    storage = attachment.file.storage
    stored_name = attachment.file.name
    attachment.removed_at = timezone.now()
    attachment.removed_by = actor
    attachment.file = ""
    attachment.full_clean()
    attachment.save()
    transaction.on_commit(lambda: storage.delete(stored_name))
    _task_activity(
        task,
        actor,
        "ATTACHMENT_REMOVED",
        format_lazy(gettext_lazy("Annex withdrawn: {value0}"), value0=attachment.original_name),
    )
    return attachment


@transaction.atomic
def configure_pool_policy(
    *, actor, unit=None, required_role=None, required_capability=None, self_claim_enabled=False
) -> TaskPoolPolicy:
    lock_graph()
    if not can_configure_pools(actor, _scope_value(getattr(unit, "pk", unit))):
        raise PermissionDenied(gettext("You cannot configure task pools in this scope."))
    if bool(required_role) == bool(required_capability):
        raise ValidationError(gettext("Select exactly a role or permission."))
    lookup = {"unit": unit}
    if required_role:
        lookup["required_role"] = required_role
    else:
        lookup["required_capability"] = required_capability
    policy, _ = TaskPoolPolicy.objects.select_for_update().get_or_create(
        **lookup,
        defaults={"configured_by": actor, "self_claim_enabled": self_claim_enabled},
    )
    policy.self_claim_enabled = self_claim_enabled
    policy.configured_by = actor
    policy.full_clean()
    policy.save()
    return policy


def _source_defaults(spec: SourceTaskSpec) -> dict:
    from core.audit import json_value

    # Stored in the organization language so a sync never rewrites it per reader; the recipe
    # renders the title in each reader's language (Task.display_title).
    with translation.override(organization_settings().default_language):
        title, description = str(spec.title)[:240], str(spec.description)
        snapshot = dict(json_value(spec.snapshot))
    # Recipes of generated texts, so the description and source status render in each reader's language.
    for key, value in (
        ("title", spec.title),
        ("description", spec.description),
        ("state", spec.snapshot.get("state")),
    ):
        if isinstance(node := freeze_text(value), dict):
            snapshot[f"{key}_i18n"] = node
        else:
            # A plain value replaces the recipe the previous sync may have left in the snapshot.
            snapshot.pop(f"{key}_i18n", None)
    defaults = {
        "title": title,
        "description": description,
        "unit_id": spec.unit_id,
        "assignee_id": spec.assignee_id,
        "assignee_holder_id": spec.assignee_holder_id,
        "required_role_id": spec.required_role_id,
        "required_capability_id": _granular_capability_id(spec.required_capability_id),
        "priority": spec.priority,
        "kind": spec.kind,
        "origin": spec.origin,
        "domain": spec.domain,
        "due_date": spec.due_date,
        "source_type": spec.source_type,
        "source_object_id": spec.source_object_id,
        "source_url": spec.source_url,
        "source_managed": True,
        "source_snapshot": snapshot,
    }
    if spec.start_date is not None:
        defaults["start_date"] = spec.start_date
    return defaults


def _same_source_value(field: str, current, value) -> bool:
    if field.endswith("_id") and current is not None and value is not None:
        return str(current) == str(value)
    return current == value


def source_task_unchanged(task: Task, spec: SourceTaskSpec) -> bool:
    """True when upsert_source_task would leave this open task untouched."""
    return (
        task.source_key == spec.source_key
        and not task.is_terminal
        and all(_same_source_value(f, getattr(task, f), v) for f, v in _source_defaults(spec).items())
    )


def upsert_source_task(spec: SourceTaskSpec, *, actor=None, existing: Task | None = None) -> tuple[Task, str]:
    if existing is not None and source_task_unchanged(existing, spec):
        return existing, "unchanged"
    with transaction.atomic():
        return _upsert_source_task_locked(spec, actor=actor)


def _upsert_source_task_locked(spec: SourceTaskSpec, *, actor=None) -> tuple[Task, str]:
    lock_graph()
    if spec.required_role_id and spec.required_capability_id:
        raise ValidationError(gettext("Responsibility requires role or permission, never both."))
    if not spec.assignee_id and not (spec.required_role_id or spec.required_capability_id):
        raise ValidationError(gettext("The origin responsibility has no addressee."))
    task = Task.objects.select_for_update().filter(source_key=spec.source_key).first()
    defaults = _source_defaults(spec)
    if task is not None and task.source_snapshot.get(PROJECT_DATES):
        # Its project planned its dates: they stay the project's.
        defaults.pop("start_date", None)
        defaults.pop("due_date")
        defaults["source_snapshot"][PROJECT_DATES] = True
    if task is None:
        task = Task(
            source_key=spec.source_key,
            created_by=actor,
            updated_by=actor,
            project_id=spec.project_id,
            parent_id=spec.parent_id,
            deadline=spec.deadline,
            **defaults,
        )
        if spec.template_id:
            from .custom_fields import clean_custom_values
            from .models import TaskTemplate

            task.template = template = TaskTemplate.objects.get(pk=spec.template_id)
            # Title, description, kind and priority are synced from the spec: the adapter derives
            # them; the template sets only what the source never touches.
            defaults = template.task_defaults()
            task.acceptance_criteria = defaults["acceptance_criteria"]
            task.estimated_hours = defaults["estimated_hours"]
            task.custom_values = clean_custom_values(
                None, spec.custom_values, template=template, enforce_required=False
            )
        task.full_clean()
        task.save()
        _task_activity(task, actor, "SOURCE_CREATED", gettext_lazy("Task materialized by the source module."))
        _apply_template_checklist(task, actor)
        return task, "created"
    was_terminal = task.is_terminal
    same_open_pool = bool(
        not was_terminal
        and spec.assignee_id is None
        and (spec.required_role_id or spec.required_capability_id)
        and task.required_role_id == spec.required_role_id
        and task.required_capability_id == defaults["required_capability_id"]
        and task.kind == spec.kind
        and str(task.unit_id or "") == str(spec.unit_id or "")
    )
    if same_open_pool:
        # The source controls the functional requirement; pool claiming is local state.
        defaults["assignee_id"] = task.assignee_id
    previous_responsibility = (
        task.assignee_id,
        task.required_role_id,
        task.required_capability_id,
        task.kind,
    )
    changed = False
    for field, value in defaults.items():
        if not _same_source_value(field, getattr(task, field), value):
            setattr(task, field, value)
            changed = True
    current_responsibility = (
        task.assignee_id,
        task.required_role_id,
        task.required_capability_id,
        task.kind,
    )
    responsibility_changed = current_responsibility != previous_responsibility
    if was_terminal or responsibility_changed:
        task.planning_started_at = None
        from .project_services import guard_execution_reset

        guard_execution_reset(task)
        task.status = TaskStatus.TODO
        task.closed_at = None
        task.status_note = ""
        task.claimed_at = None
        changed = True
    if not changed:
        return task, "unchanged"
    task.updated_by = actor
    task.full_clean()
    task.save()
    from .execution import task_link_kind

    task.planning_action_links.update(kind=task_link_kind(task))
    if was_terminal:
        _task_activity(
            task, actor, "SOURCE_REOPENED", gettext_lazy("Reopened: its source record needs this task again.")
        )
        return task, "reopened"
    if responsibility_changed:
        previous = previous_responsibility[0]
        # A partial sync only sees some candidates: someone still sharing the task keeps their requests.
        if previous not in (None, task.assignee_id, *task.source_snapshot.get("participant_ids", [])):
            # The work moved on: what was asked of the previous assignee is no longer theirs to do.
            settle_task_requests(task, {previous})
        _task_activity(
            task,
            actor,
            "SOURCE_REASSIGNED",
            gettext_lazy("Next responsibility synchronized by the source module."),
        )
        return task, "updated"
    _task_activity(task, actor, "SOURCE_UPDATED", gettext_lazy("Task synchronized with source module."))
    return task, "updated"


@transaction.atomic
def close_source_task(*, source_key: str, cancelled: bool = False, actor=None, reason: str = "") -> bool:
    lock_graph()
    task = Task.objects.select_for_update().filter(source_key=source_key).first()
    if task is None or task.is_terminal:
        return False
    previous = task.status
    task.status = TaskStatus.CANCELLED if cancelled else TaskStatus.DONE
    task.closed_at = timezone.now()
    task.status_note = reason or gettext("Closed by the source module.")
    task.updated_by = actor
    # Close the persisted responsibility without revalidating its historical holder's
    # current eligibility. No assignment or other task data changes on this path.
    task.save(update_fields=["status", "closed_at", "status_note", "updated_by", "updated_at"])
    _task_activity(
        task,
        actor,
        "SOURCE_CLOSED",
        reason or gettext_lazy("Closed by the source module."),
        metadata={"from": previous, "to": task.status},
    )
    # A pool task answers every recipient of its request; a personal one, whoever held it.
    pool = not task.assignee_id or task.required_role_id or task.required_capability_id
    holders = {task.assignee_id, *task.source_snapshot.get("participant_ids", [])}
    settle_task_requests(task, None if pool else holders)
    return True


@transaction.atomic
def reassign_source_task(
    *, task: Task, actor, assignee_id=None, required_role_id=None, required_capability_id=None
) -> Task:
    """The source hands an open task it manages to another person or pool, as its sync would (the new
    responsibility starts from to do), at the request of ``actor``, whom the source authorized: the change is
    theirs, through the adapter's assignment rules."""
    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if task.is_terminal:
        return task
    previous = task.assignee_id
    task.assignee_id, task.required_role_id = assignee_id, required_role_id
    task.assignee_holder = None
    task.required_capability_id = _granular_capability_id(required_capability_id)
    if task.status != TaskStatus.TODO:
        from .project_services import guard_execution_reset

        guard_execution_reset(task)
        task.status, task.planning_started_at = TaskStatus.TODO, None
    task.status_note, task.claimed_at, task.updated_by = "", None, actor
    task.full_clean()
    task.save()
    if previous not in (None, assignee_id):
        settle_task_requests(task, {previous})
    assignee = get_user_model().objects.get(pk=assignee_id) if assignee_id else None
    apply_source_assignment(task=task, assignee=assignee, actor=actor)
    _task_activity(
        task,
        actor,
        "SOURCE_REASSIGNED",
        gettext_lazy("Next responsibility synchronized by the source module."),
        metadata={"from": previous, "to": assignee_id},
    )
    return task


def settle_task_requests(task: Task, recipient_ids) -> None:
    """Mark read the notices that asked these users (anyone, if None) to act on the task's record."""
    from core.review import settle_requests

    if not task.source_object_id:
        return
    # source_type is the model label itself for tasks the modules open one by one.
    about = f"{task.source_snapshot.get('model_label') or task.source_type}:{task.source_object_id}"
    settle_requests(about, recipient_ids=recipient_ids)


def _task_managers(task: Task) -> Iterable:
    if task.project_id:
        if can_manage_task(task.project.manager, task):
            yield task.project.manager
        return
    assignments = RoleAssignment.objects.filter(
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(CapabilityCode.TASKS_MANAGE, "update"),
        user__is_active=True,
    ).select_related("user")
    if task.unit_id:
        assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id=task.unit_id))
    else:
        assignments = assignments.filter(unit__isnull=True)
    seen = set()
    for assignment in assignments:
        if assignment.user_id not in seen and can_manage_task(assignment.user, task):
            seen.add(assignment.user_id)
            yield assignment.user


def _due_soon_title(days: int):
    if days == 1:
        return gettext_lazy("Task due tomorrow")
    if days == 3:
        return gettext_lazy("Task time in three days")
    return format_lazy(
        ngettext_lazy("Task due in {days} day", "Task due in {days} days", days),
        days=days,
    )


def _emit_field_deadline_alerts(*, field: str, today) -> int:
    sent = 0
    user_lead_days = dict(NotificationUserSettings.objects.values_list("user_id", "task_due_soon_days"))
    active_lead_days = set(user_lead_days.values()) | {DEFAULT_TASK_DUE_SOON_DAYS}
    target_dates = {today + timedelta(days=days) for days in active_lead_days} | {
        today,
        today - timedelta(days=1),
    }
    tasks = (
        Task.objects.filter(structure_type="ACTIVITY")
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(**{f"{field}__in": target_dates})
        .select_related("assignee", "project__manager")
    )
    for task in tasks:
        due = getattr(task, field)
        delta = (due - today).days
        recipients = (
            [task.assignee]
            if task.assignee_id and can_view_task(task.assignee, task)
            else list(_task_managers(task))
        )
        if delta == -1:
            recipients = list(recipients) + [
                manager for manager in _task_managers(task) if manager not in recipients
            ]
        for recipient in recipients:
            if delta > 0:
                preferred_days = user_lead_days.get(recipient.pk, DEFAULT_TASK_DUE_SOON_DAYS)
                if delta != preferred_days:
                    continue
                moment = f"D-{delta}"
                title = _due_soon_title(delta)
                severity = NotificationSeverity.WARNING
                event_type = NotificationEventType.WORK_TASK_DUE_SOON
            elif delta == 0:
                moment = "DUE"
                title = gettext_lazy("Task deadline expires today")
                severity = NotificationSeverity.WARNING
                event_type = NotificationEventType.WORK_TASK_OVERDUE
            else:
                moment = "D+1"
                title = gettext_lazy("Overdue task")
                severity = NotificationSeverity.CRITICAL
                event_type = NotificationEventType.WORK_TASK_OVERDUE
            dedup_key = "work:{value_field}:{value0}:{value1}:{value2}:{value3}".format(
                value_field=field,
                value0=f"{task.pk}",
                value1=f"{due.isoformat()}",
                value2=f"{moment}",
                value3=f"{recipient.pk}",
            )
            existed = Notification.objects.filter(dedup_key=dedup_key).exists()
            notification = _notify(
                recipient,
                key=dedup_key,
                title=title,
                message=task.title_text,
                link=_task_link(task),
                severity=severity,
                event_type=event_type,
            )
            sent += int(notification is not None and not existed)
    return sent


@transaction.atomic
def emit_deadline_alerts(*, today=None) -> dict[str, int]:
    from compliance.lifecycle import reconcile_archived_programs

    lock_graph()
    reconcile_archived_programs()
    today = today or timezone.localdate()
    sent = _emit_field_deadline_alerts(field="due_date", today=today)
    sent += _emit_field_deadline_alerts(field="deadline", today=today)
    return {"sent": sent}
