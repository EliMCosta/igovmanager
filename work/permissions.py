from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q, QuerySet

from core.models import CapabilityCode, Role, RoleAssignment
from core.permissions import has_capability, has_role

from .adapters import source_can_view
from .models import (
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectStatus,
    Task,
    TaskOrigin,
    TaskPoolPolicy,
)


def _scope_value(unit_id) -> str:
    return str(unit_id) if unit_id else ""


def can_manage_project(user, project: Project) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        user.is_superuser
        or has_role(user, Role.ADMIN, unit_id=_scope_value(project.unit_id))
        or user.pk in {project.created_by_id, project.manager_id}
    )


def can_create_project(user, unit_id) -> bool:
    return bool(
        user.is_authenticated
        and user.is_active
        and has_capability(
            user,
            CapabilityCode.PROJECTS_MANAGE,
            unit_id=_scope_value(unit_id),
        )
    )


def can_view_project_detail(user, project: Project) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(can_manage_project(user, project) or project.memberships.filter(user=user).exists())


def can_view_project_summary(user, project: Project) -> bool:
    if can_view_project_detail(user, project):
        return True
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if project.unit_id:
        return assignments.filter(Q(unit__isnull=True) | Q(unit_id=project.unit_id)).exists()
    return assignments.filter(unit__isnull=True).exists()


def project_queryset_for_user(user, *, detail: bool = False) -> QuerySet[Project]:
    queryset = Project.objects.select_related("unit", "manager")
    if user.is_superuser:
        return queryset
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if assignments.filter(unit__isnull=True).exists():
        candidate = queryset
    else:
        candidate = queryset.filter(
            Q(manager=user)
            | Q(created_by=user)
            | Q(memberships__user=user)
            | Q(unit_id__in=assignments.filter(unit__isnull=False).values("unit_id"))
        ).distinct()
    if detail:
        ids = [project.pk for project in candidate if can_view_project_detail(user, project)]
        return queryset.filter(pk__in=ids)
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
        eligible = has_capability(
            user,
            task.required_capability_id,
            unit_id=_scope_value(task.unit_id),
        )
    else:
        eligible = False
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

    if task.required_capability_id:
        superusers = get_user_model().objects.filter(is_active=True, is_superuser=True)
        if exclude_user_id:
            superusers = superusers.exclude(pk=exclude_user_id)
        if only_user_id:
            superusers = superusers.filter(pk=only_user_id)
        eligible.update(superusers.values_list("pk", flat=True))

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
    if task.assignee_id or task.status in TERMINAL_TASK_STATUSES:
        return False
    if task.project_id and task.project.status != ProjectStatus.ACTIVE:
        return False
    policy = task_pool_policy(task)
    return bool(policy and policy.self_claim_enabled and user_meets_task_requirement(user, task))


def can_manage_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    manager = bool(
        user.is_superuser
        or (task.project_id and can_manage_project(user, task.project))
        or has_capability(
            user,
            CapabilityCode.TASKS_MANAGE,
            unit_id=_scope_value(task.unit_id),
        )
    )
    return manager and source_can_view(user=user, task=task)


def can_view_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    source_access = source_can_view(user=user, task=task)
    if not source_access:
        return False
    if task.origin == TaskOrigin.OPERATION:
        return True
    if user.is_superuser or task.assignee_id == user.pk:
        return True
    if task.followers.filter(user=user).exists():
        return True
    if task.project_id and (
        task.project.manager_id == user.pk or task.project.memberships.filter(user=user).exists()
    ):
        return True
    return can_manage_task(user, task) or can_claim_task(user, task)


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
    if user.is_superuser and not (claimable_only or managed_only):
        return queryset

    managed = Q(project__manager=user) | Q(project__created_by=user)
    if user.is_superuser:
        managed = Q(pk__isnull=False)
    else:
        management_assignments = RoleAssignment.objects.filter(
            Q(unit__isnull=True) | Q(unit_id=OuterRef("unit_id")),
            user=user,
            role__active=True,
            role__capabilities__code=CapabilityCode.TASKS_MANAGE,
        )
        project_admin_assignments = RoleAssignment.objects.filter(
            Q(unit__isnull=True) | Q(unit_id=OuterRef("project__unit_id")),
            user=user,
            role_id=Role.ADMIN,
            role__active=True,
        )
        managed |= Q(Exists(management_assignments)) | (
            Q(project__isnull=False) & Q(Exists(project_admin_assignments))
        )
    direct = (
        Q(assignee=user)
        | Q(followers__user=user)
        | Q(project__memberships__user=user)
        | Q(origin=TaskOrigin.OPERATION)
        | managed
    )
    pools = Q(assignee__isnull=True) & ~Q(status__in=TERMINAL_TASK_STATUSES)
    if claimable_only:
        candidates = queryset.filter(pools).distinct()
        direct = Q(pk__in=[])
    elif managed_only:
        candidates = queryset.filter(managed).distinct()
        direct = managed
    else:
        candidates = queryset.filter(direct | pools).distinct()

    # Manual tasks with direct access remain lazy and are paginated by the database.
    # Only source-managed tasks and unclaimed pools need per-object checks.
    automatic_access = direct & Q(source_managed=False)
    checked = candidates.exclude(automatic_access)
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
    return candidates.filter(automatic_access | Q(pk__in=allowed_ids))
