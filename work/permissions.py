from __future__ import annotations

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from core.models import CapabilityCode, Role, RoleAssignment
from core.permissions import action_capability_candidates, has_action_capability, scope_queryset

from .adapters import source_can_view
from .models import (
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectStatus,
    Task,
    TaskOrigin,
    TaskPoolPolicy,
)
from .project_configuration import is_portfolio_participant


def _scope_value(unit_id) -> str:
    return str(unit_id) if unit_id else ""


def required_capability_action(capability: str) -> str:
    return {
        "manage": "update",
        "prepare": "update",
        "contribute": "create",
        "monitor": "read",
        "view": "read",
        "retry": "execute",
        "access": "read",
    }.get(str(capability).rsplit(".", 1)[-1], str(capability).rsplit(".", 1)[-1])


def project_objective_queryset(user=None, *, current_id=None):
    from governance.models import InstitutionalObjective

    objectives = InstitutionalObjective.objects.filter(
        document__current_revision__isnull=False,
        versions__document_revision_id=F("document__current_revision_id"),
    )
    if user is not None:
        objectives = scope_queryset(objectives, user, field="document__unit_id")
    # An existing link may be retained after its approval or the editor's access changes.
    if current_id:
        objectives = InstitutionalObjective.objects.filter(
            Q(pk__in=objectives.values("pk")) | Q(pk=current_id)
        )
    return objectives.distinct().order_by("code")


def can_manage_project(user, project: Project, *, action: str = "update") -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        has_action_capability(
            user,
            CapabilityCode.PROJECTS_MANAGE,
            action,
            unit_id=_scope_value(project.unit_id),
        )
        and user.pk in {project.created_by_id, project.manager_id}
    )


def can_configure_project(user, project: Project) -> bool:
    return any(can_manage_project(user, project, action=action) for action in ("update", "assign", "execute"))


def can_view_project_detail(user, project: Project) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        has_action_capability(
            user,
            CapabilityCode.PROJECTS_MANAGE,
            "read",
            unit_id=_scope_value(project.unit_id),
        )
        and (
            user.pk in {project.created_by_id, project.manager_id}
            or project.memberships.filter(user=user).exists()
            or is_portfolio_participant(user, project)
        )
    )


def can_view_project_summary(user, project: Project) -> bool:
    if not has_action_capability(
        user,
        CapabilityCode.PROJECTS_MANAGE,
        "read",
        unit_id=_scope_value(project.unit_id),
    ):
        return False
    if can_view_project_detail(user, project):
        return True
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if project.unit_id:
        return assignments.filter(Q(unit__isnull=True) | Q(unit_id=project.unit_id)).exists()
    return assignments.filter(unit__isnull=True).exists()


def can_view_ppm(user, project: Project | None = None) -> bool:
    """Whether ``user`` may open the programs/portfolios (PPM) dashboards.

    Shared by the project list's Gantt/PPM toggle and the project header link.
    The check is global (module availability + a PPM capability), not scoped
    to ``project``; the parameter lets both call sites share one signature.
    """
    from core.module_access import current_availability

    if not current_availability().enabled("ppm"):
        return False
    return any(
        has_action_capability(user, capability, "read")
        for capability in (
            CapabilityCode.PROJECTS_MANAGE,
            CapabilityCode.PROGRAMS_MANAGE,
            CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
        )
    )


def project_queryset_for_user(user, *, detail: bool = False) -> QuerySet[Project]:
    queryset = Project.objects.select_related("unit", "manager")
    if detail and (not user.is_authenticated or not user.is_active):
        return queryset.none()
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if detail:
        assignments = assignments.exclude(role_id=Role.ADMIN)
    assignments = assignments.filter(
        role__capabilities__code__in=action_capability_candidates(CapabilityCode.PROJECTS_MANAGE, "read")
    )
    if assignments.filter(unit__isnull=True).exists():
        candidate = queryset
    else:
        candidate = queryset.filter(
            unit_id__in=assignments.filter(unit__isnull=False).values("unit_id")
        ).distinct()
    if detail:
        visible = (
            candidate.filter(
                Q(created_by=user)
                | Q(manager=user)
                | Q(memberships__user=user)
                | Q(products__owner=user)
                | Q(services__owner=user)
            )
            .order_by()
            .values("pk")
        )
        # Keep the outer queryset free of DISTINCT so callers can still lock
        # project rows with SELECT FOR UPDATE on PostgreSQL.
        return queryset.filter(pk__in=visible)
    return candidate


def user_meets_task_requirement(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    if task.required_role_id:
        scope = Q(unit__isnull=True)
        if task.unit_id:
            scope |= Q(unit_id=task.unit_id)
        eligible = RoleAssignment.objects.filter(
            scope,
            user=user,
            role_id=task.required_role_id,
            role__active=True,
        ).exists()
    elif task.required_capability_id:
        eligible = has_action_capability(
            user,
            task.required_capability_id,
            required_capability_action(task.required_capability_id),
            unit_id=_scope_value(task.unit_id),
        )
    else:
        eligible = bool(task.project_id and task.project.is_agile and not task.source_managed)
    if not eligible or not task.project_id:
        return eligible
    return task.project.memberships.filter(user=user, unit_id=task.unit_id).exists()


def pool_eligible_user_ids(
    task: Task,
    *,
    exclude_user_id: int | None = None,
    exclude_role_id: str | None = None,
    exclude_assignment_id=None,
    exclude_membership_id=None,
    only_user_id: int | None = None,
) -> set[int]:
    """Return users who would remain eligible for a task's functional requirement."""
    if not (task.required_role_id or task.required_capability_id):
        return set()
    assignments = RoleAssignment.objects.filter(user__is_active=True, role__active=True)
    if task.unit_id:
        assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id=task.unit_id))
    else:
        assignments = assignments.filter(unit__isnull=True)
    if task.required_role_id:
        assignments = assignments.filter(role_id=task.required_role_id)
    else:
        assignments = assignments.filter(role__capabilities__code=task.required_capability_id)
    if exclude_assignment_id:
        assignments = assignments.exclude(pk=exclude_assignment_id)
    if exclude_role_id:
        assignments = assignments.exclude(role_id=exclude_role_id)
    if exclude_user_id:
        assignments = assignments.exclude(user_id=exclude_user_id)
    if only_user_id:
        assignments = assignments.filter(user_id=only_user_id)
    eligible = set(assignments.values_list("user_id", flat=True).distinct())

    if task.project_id:
        memberships = task.project.memberships.filter(unit_id=task.unit_id)
        if exclude_membership_id:
            memberships = memberships.exclude(pk=exclude_membership_id)
        eligible.intersection_update(memberships.values_list("user_id", flat=True))
    return eligible


def task_pool_policy(task: Task) -> TaskPoolPolicy | None:
    filters = {"unit_id": task.unit_id}
    if task.required_role_id:
        filters["required_role_id"] = task.required_role_id
    elif task.required_capability_id:
        filters["required_capability_id"] = task.required_capability_id
    else:
        return None
    return TaskPoolPolicy.objects.filter(**filters).first()


def can_claim_task(user, task: Task) -> bool:
    if task.structure_type != "ACTIVITY":
        return False
    if not has_action_capability(
        user,
        CapabilityCode.TASKS_MANAGE,
        "assign",
        unit_id=_scope_value(task.unit_id),
    ):
        return False
    if task.assignee_id or task.status in TERMINAL_TASK_STATUSES:
        return False
    if task.project_id and task.project.status != ProjectStatus.ACTIVE:
        return False
    policy = task_pool_policy(task)
    if (
        task.project_id
        and task.project.is_agile
        and not task.source_managed
        and not (task.required_role_id or task.required_capability_id)
    ):
        return user_meets_task_requirement(user, task)
    return bool(policy and policy.self_claim_enabled and user_meets_task_requirement(user, task))


def can_manage_task(user, task: Task, *, action: str = "update") -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    manager = has_action_capability(
        user,
        CapabilityCode.TASKS_MANAGE,
        action,
        unit_id=_scope_value(task.unit_id),
    )
    return manager and source_can_view(user=user, task=task)


def can_execute_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        has_action_capability(
            user,
            CapabilityCode.TASKS_MANAGE,
            "execute",
            unit_id=_scope_value(task.unit_id),
        )
        and source_can_view(user=user, task=task)
        and (task.assignee_id == user.pk or (task.project_id and can_manage_project(user, task.project)))
    )


def can_be_assigned(user, task: Task) -> bool:
    """The assignee must be able to open the task once it is theirs."""
    return bool(
        user.is_active
        and has_action_capability(
            user, CapabilityCode.TASKS_MANAGE, "read", unit_id=_scope_value(task.unit_id)
        )
        and source_can_view(user=user, task=task)
    )


def eligible_users(unit_ids=None, *, capability=None, action="read", include=()):
    """Active users with a role in the units (or globally); None means any unit.

    Pickers use this to stay short; the services still validate the chosen person.
    """
    from django.contrib.auth import get_user_model

    assignments = RoleAssignment.objects.filter(user=OuterRef("pk"), role__active=True)
    if unit_ids is not None:
        assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))
    if capability is not None:
        assignments = assignments.filter(
            role__capabilities__code__in=action_capability_candidates(capability, action)
        ).exclude(role_id=Role.ADMIN)
    include = [pk for pk in include if pk]
    return (
        get_user_model()
        .objects.filter(Q(is_active=True, pk__in=Subquery(assignments.values("user_id"))) | Q(pk__in=include))
        .order_by("first_name", "last_name", "username")
    )


def task_assignee_queryset(task: Task):
    """Active users holding task read in the task unit; source rules are checked on save."""
    return eligible_users(
        {task.unit_id} if task.unit_id else set(),
        capability=CapabilityCode.TASKS_MANAGE,
        include=[task.assignee_id],
    )


def can_reassign_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        has_action_capability(
            user,
            CapabilityCode.TASKS_MANAGE,
            "reassign",
            unit_id=_scope_value(task.unit_id),
        )
        and source_can_view(user=user, task=task)
    )


def can_view_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    source_access = source_can_view(user=user, task=task)
    if not source_access or not has_action_capability(
        user,
        CapabilityCode.TASKS_MANAGE,
        "read",
        unit_id=_scope_value(task.unit_id),
    ):
        return False
    if task.origin == TaskOrigin.OPERATION:
        return True
    if task.assignee_id == user.pk:
        return True
    if can_manage_task(user, task):
        return True
    if task.followers.filter(user=user).exists():
        return True
    if task.project_id and (
        task.project.manager_id == user.pk
        or task.project.memberships.filter(user=user).exists()
        or is_portfolio_participant(user, task.project)
    ):
        return True
    return can_claim_task(user, task)


def task_queryset_for_user(
    user,
    queryset: QuerySet[Task] | None = None,
    *,
    claimable_only: bool = False,
    managed_only: bool = False,
) -> QuerySet[Task]:
    """Filter ordinary access in SQL; keep pool and source rules with their owners."""
    if queryset is None:
        queryset = Task.objects.all()
    queryset = queryset.select_related(
        "project",
        "project__manager",
        "unit",
        "assignee",
        "required_role",
        "required_capability",
    ).prefetch_related("project__memberships", "followers")
    if not user.is_authenticated or not user.is_active:
        return queryset.none()
    if not has_action_capability(
        user, CapabilityCode.TASKS_MANAGE, "read", unit_id=""
    ) and not has_action_capability(user, CapabilityCode.TASKS_MANAGE, "read"):
        return queryset.none()
    if not claimable_only and has_action_capability(user, CapabilityCode.TASKS_MANAGE, "update", unit_id=""):
        # Global read/update authority proves access to every manual task.
        # Avoid participation joins and nested ID subqueries for this common
        # management view; source-owned tasks still require their adapter.
        allowed_ids = [
            task.pk
            for task in queryset.filter(source_managed=True).iterator(chunk_size=200)
            if source_can_view(user=user, task=task)
        ]
        return queryset.filter(Q(source_managed=False) | Q(pk__in=allowed_ids))
    managed = Q(project__manager=user) | Q(project__created_by=user)
    management_assignments = RoleAssignment.objects.filter(
        Q(unit__isnull=True) | Q(unit_id=OuterRef("unit_id")),
        user=user,
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(CapabilityCode.TASKS_MANAGE, "update"),
    ).exclude(role_id=Role.ADMIN)
    managed |= Q(Exists(management_assignments))
    direct = (
        Q(assignee=user)
        | Q(followers__user=user)
        | Q(project__memberships__user=user)
        | Q(project__products__owner=user)
        | Q(project__services__owner=user)
        | Q(origin=TaskOrigin.OPERATION)
        | managed
    )
    pools = Q(assignee__isnull=True) & ~Q(status__in=TERMINAL_TASK_STATUSES)
    if claimable_only:
        candidates = queryset.filter(pools, structure_type="ACTIVITY").distinct()
        direct = Q(pk__in=[])
    elif managed_only:
        candidates = queryset.filter(managed).distinct()
        direct = managed
    else:
        candidates = queryset.filter(direct | pools).distinct()

    # Manual tasks with direct participation can be authorized entirely in SQL.
    # Keep the explicit task-read scope in the query so assignment, followership,
    # or project participation never grants data access by itself.
    read_assignments = RoleAssignment.objects.filter(
        user=user,
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(CapabilityCode.TASKS_MANAGE, "read"),
    ).exclude(role_id=Role.ADMIN)
    if read_assignments.filter(unit__isnull=True).exists():
        authorized_scope = Q()
    else:
        authorized_scope = Q(unit_id__in=read_assignments.filter(unit__isnull=False).values("unit_id"))
    manual_management = Q(source_managed=False) & authorized_scope & Q(Exists(management_assignments))
    if claimable_only:
        automatic_access = Q(pk__in=[])
    elif managed_only:
        automatic_access = manual_management
    else:
        automatic_access = (
            Q(source_managed=False)
            & authorized_scope
            & (
                Q(assignee=user)
                | Q(followers__user=user)
                | Q(project__manager=user)
                | Q(project__created_by=user)
                | Q(project__memberships__user=user)
                | Q(project__products__owner=user)
                | Q(project__services__owner=user)
            )
        )
        # Manual tasks have no additional source authorization. An explicit
        # read/update assignment therefore proves management access in SQL,
        # just as can_view_task -> can_manage_task does for a single object.
        automatic_access |= manual_management
    automatic_ids = candidates.filter(automatic_access).values("pk")
    checked = candidates.exclude(pk__in=automatic_ids)
    allowed_ids = []
    for task in checked.iterator(chunk_size=200):
        if claimable_only:
            allowed = can_claim_task(user, task) and source_can_view(user=user, task=task)
        elif managed_only:
            allowed = can_manage_task(user, task)
        else:
            allowed = can_view_task(user, task)
        if allowed:
            allowed_ids.append(task.pk)
    return candidates.filter(Q(pk__in=automatic_ids) | Q(pk__in=allowed_ids))
