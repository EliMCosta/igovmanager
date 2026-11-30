from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from core.models import CapabilityCode, Role, RoleAssignment
from core.people import people
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    is_configuration_capability,
    read_capability_snapshot,
    unit_tree,
)
from work.models import TaskStructure

from .adapters import source_can_view, source_visibility_q
from .models import (
    TERMINAL_TASK_STATUSES,
    ManagementMembership,
    Project,
    ProjectStatus,
    Task,
    TaskOrigin,
    TaskPoolPolicy,
    TaskStatus,
)
from .project_configuration import is_portfolio_participant

PROCESS_SOURCE = "governance.processtoken"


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
        objectives = authorized_queryset(objectives, user, field="document__unit_id")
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


def is_project_manager(user, project: Project) -> bool:
    """The project manager of its processes (start, cancel, who performs, step dates, variables, notices): its
    manager holding PROJECTS_MANAGE "execute" in the project unit. Its creator gets nothing extra."""
    return (
        bool(project.manager_id)
        and user.pk == project.manager_id
        and can_manage_project(user, project, action="execute")
    )


def can_configure_project(user, project: Project) -> bool:
    return any(can_manage_project(user, project, action=action) for action in ("update", "assign", "execute"))


def _takes_part(user, project: Project) -> bool:
    return (
        user.pk in {project.created_by_id, project.manager_id}
        # .all() reuses a list's prefetch; a project has few members.
        or any(member.user_id == user.pk for member in project.memberships.all())
        or is_portfolio_participant(user, project)
    )


def _ppm_enabled() -> bool:
    from core.module_access import current_availability

    return current_availability().enabled("ppm")


def is_program_overseer(user, project: Project) -> bool:
    """The manager of a program grouping the project reads it without taking part, while PPM is on."""
    return (
        ManagementMembership.objects.filter(project=project, program__manager=user).exists()
        and _ppm_enabled()
    )


def _reads_projects(user, project: Project) -> bool:
    return (
        user.is_authenticated
        and user.is_active
        and has_action_capability(
            user,
            CapabilityCode.PROJECTS_MANAGE,
            "read",
            unit_id=_scope_value(project.unit_id),
        )
    )


def is_project_participant(user, project: Project) -> bool:
    """Who works in the project (creates its tasks): creator, manager, members and portfolio item owners."""
    return bool(_reads_projects(user, project) and _takes_part(user, project))


def can_view_project_detail(user, project: Project) -> bool:
    """Its participants, and the manager of a program grouping it, who only reads."""
    return bool(
        _reads_projects(user, project) and (_takes_part(user, project) or is_program_overseer(user, project))
    )


def program_overseer_q(user):
    """SQL twin of is_program_overseer for the rows' project."""
    if not _ppm_enabled():
        return CapabilityGrants.NONE
    return Exists(
        ManagementMembership.objects.filter(project_id=OuterRef("project_id"), program__manager=user)
    )


def can_view_project_changes(user, project: Project) -> bool:
    """Portfolio approvers may review changes without gaining project-detail access."""
    if not user.is_authenticated or not user.is_active:
        return False
    return can_view_project_detail(user, project) or has_action_capability(
        user, CapabilityCode.PROJECTS_MANAGE, "approve", unit_id=_scope_value(project.unit_id)
    )


def can_view_project_summary(user, project: Project) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return has_action_capability(
        user,
        CapabilityCode.PROJECTS_MANAGE,
        "read",
        unit_id=_scope_value(project.unit_id),
    )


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


def project_queryset_for_user(user, *, detail: bool = False, participant: bool = False) -> QuerySet[Project]:
    """``detail``: the projects ``user`` sees in detail; ``participant``: only those they work in."""
    queryset = Project.objects.select_related("unit", "manager")
    detail = detail or participant
    if not user.is_authenticated or not user.is_active:
        return queryset.none()
    candidate = queryset.filter(CapabilityGrants(user).scope_q(CapabilityCode.PROJECTS_MANAGE, "read"))
    if detail:
        team = (
            Q(created_by=user)
            | Q(manager=user)
            | Q(memberships__user=user)
            | Q(products__owner=user)
            | Q(services__owner=user)
        )
        if not participant and _ppm_enabled():
            team |= Q(management_memberships__program__manager=user)
        visible = candidate.filter(team).order_by().values("pk")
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
    base = RoleAssignment.objects.filter(user__is_active=True, role__active=True)
    if exclude_assignment_id:
        base = base.exclude(pk=exclude_assignment_id)
    if exclude_role_id:
        base = base.exclude(role_id=exclude_role_id)
    if exclude_user_id:
        base = base.exclude(user_id=exclude_user_id)
    if only_user_id:
        base = base.filter(user_id=only_user_id)

    def _for_codes(codes, *, inherit_ancestors: bool) -> set[int]:
        qs = base
        if task.unit_id:
            units = [task.unit_id] + (unit_tree().ancestor_ids(task.unit_id) if inherit_ancestors else [])
            qs = qs.filter(Q(unit__isnull=True) | Q(unit_id__in=units))
        else:
            qs = qs.filter(unit__isnull=True)
        qs = qs.filter(role__capabilities__code__in=codes)
        if any(not is_configuration_capability(code) for code in codes):
            qs = qs.exclude(role_id=Role.ADMIN)
        return set(qs.values_list("user_id", flat=True).distinct())

    if task.required_role_id:
        assignments = base
        if task.unit_id:
            assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id=task.unit_id))
        else:
            assignments = assignments.filter(unit__isnull=True)
        eligible = set(
            assignments.filter(role_id=task.required_role_id).values_list("user_id", flat=True).distinct()
        )
    else:
        action = required_capability_action(task.required_capability_id)
        candidates = action_capability_candidates(task.required_capability_id, action)
        eligible = _for_codes(candidates, inherit_ancestors=action == "read")
        if action != "read" and eligible:
            read_candidates = action_capability_candidates(task.required_capability_id, "read")
            eligible.intersection_update(_for_codes(read_candidates, inherit_ancestors=True))

    if task.project_id:
        memberships = task.project.memberships.filter(unit_id=task.unit_id)
        if exclude_membership_id:
            memberships = memberships.exclude(pk=exclude_membership_id)
        eligible.intersection_update(memberships.values_list("user_id", flat=True))
    return eligible


def can_configure_pools(user, unit_id=None) -> bool:
    """Task managers configure the pools of their units; the Administrator does so through Settings.

    ``unit_id`` None asks about any scope, "" about the global one (as ``has_action_capability``).
    """
    return has_action_capability(
        user, CapabilityCode.TASKS_MANAGE, "update", unit_id=unit_id
    ) or has_action_capability(user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id="")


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
    if task.structure_type != TaskStructure.ACTIVITY:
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


def can_log_time(user, task: Task) -> bool:
    """People who work the task log their own time; closed work only takes a manager's correction."""
    if task.status == TaskStatus.CANCELLED:
        return False
    if task.project_id and task.project.status in {ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}:
        return False
    if can_manage_task(user, task):
        return True
    return not task.is_terminal and can_execute_task(user, task)


def assignee_action(task: Task) -> str:
    # Project and process steps must be executable by their assignee; structural packages and ordinary work only require reading.
    if task.structure_type == TaskStructure.PACKAGE:
        return "read"
    return "execute" if task.project_id or task.source_type == PROCESS_SOURCE else "read"


def _runs_flow(user, task: Task) -> bool:
    """The person who started a process for a record answers for its steps: sees them and moves a stuck one (its
    tasks keep the starter, ``bpms_engine.start_in_context``)."""
    return (
        task.source_type == PROCESS_SOURCE
        and bool(task.source_snapshot.get("context"))
        and task.source_snapshot.get("starter") == user.pk
    )


def can_be_assigned(user, task: Task) -> bool:
    """The assignee must be able to open the task and execute it when it belongs to a project or process."""
    return bool(
        user.is_active
        and has_action_capability(
            user, CapabilityCode.TASKS_MANAGE, assignee_action(task), unit_id=_scope_value(task.unit_id)
        )
        and source_can_view(user=user, task=task)
    )


def eligible_users(
    unit_ids=None, *, capability=None, action="read", include=(), inherit=True, people_only=True
):
    """Active users with a role in the units (or globally); None means any unit.

    Pickers use this to stay short; the services still validate the chosen person.
    Like has_action_capability, read reaches down from ancestors (unless ``inherit``
    is off) and other actions need a grant at the unit; roles carry read with every
    action, so the read prerequisite holds on the same assignment.
    """
    assignments = RoleAssignment.objects.filter(user=OuterRef("pk"), role__active=True)
    if unit_ids is not None:
        if capability is not None and action == "read" and inherit:
            # Read held at an ancestor reaches the units too, as in can_be_assigned.
            if isinstance(unit_ids, QuerySet):
                unit_ids = unit_ids.values_list("pk", flat=True)
            tree = unit_tree()
            unit_ids = {
                unit
                for unit_id in unit_ids
                if unit_id
                for unit in (str(unit_id), *tree.ancestor_ids(unit_id))
            }
        assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))
    if capability is not None:
        candidates = action_capability_candidates(capability, action)
        assignments = assignments.filter(role__capabilities__code__in=candidates)
        # As in has_action_capability: the administrator role grants configuration, never business work.
        if not all(is_configuration_capability(code) for code in candidates):
            assignments = assignments.exclude(role_id=Role.ADMIN)
    include = [pk for pk in include if pk]
    users = get_user_model().objects.filter(
        Q(is_active=True, pk__in=Subquery(assignments.values("user_id"))) | Q(pk__in=include)
    )
    # Technical accounts are not offered, except the ``include`` people (a record's current value);
    # reconciliation sets pass people_only=False: responsibility rules still give them their tasks.
    return (people(users, include) if people_only else users).order_by("first_name", "last_name", "username")


def task_assignee_queryset(task: Task):
    """Active users ``can_be_assigned`` accepts in the task unit; source rules are checked on save.

    A project task offers only its team (Task.clean() requires it), and a task with a role or
    permission requirement only offers people who meet it."""
    users = eligible_users(
        {task.unit_id} if task.unit_id else set(),
        capability=CapabilityCode.TASKS_MANAGE,
        action=assignee_action(task),
        include=[task.assignee_id],
    )
    if task.project_id:
        team = [task.project.manager_id, *task.project.memberships.values_list("user_id", flat=True)]
        users = users.filter(Q(pk__in=team) | Q(pk=task.assignee_id))
    if task.required_role_id or task.required_capability_id:
        users = users.filter(Q(pk__in=pool_eligible_user_ids(task)) | Q(pk=task.assignee_id))
    return users


def can_reassign_task(user, task: Task) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(
        (
            has_action_capability(
                user,
                CapabilityCode.TASKS_MANAGE,
                "reassign",
                unit_id=_scope_value(task.unit_id),
            )
            or _runs_flow(user, task)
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
    if can_manage_task(user, task) or _runs_flow(user, task):
        return True
    prefetched_followers = getattr(task, "_prefetched_objects_cache", {}).get("followers")
    if (
        any(follower.user_id == user.pk for follower in prefetched_followers)
        if prefetched_followers is not None
        else task.followers.filter(user=user).exists()
    ):
        return True
    if task.project_id:
        prefetched_members = getattr(task.project, "_prefetched_objects_cache", {}).get("memberships")
        is_member = (
            any(member.user_id == user.pk for member in prefetched_members)
            if prefetched_members is not None
            else task.project.memberships.filter(user=user).exists()
        )
        if (
            task.project.created_by_id == user.pk
            or task.project.manager_id == user.pk
            or is_member
            or is_portfolio_participant(user, task.project)
            or is_program_overseer(user, task.project)
        ):
            return True
    return can_claim_task(user, task)


def can_view_tasks(user, tasks) -> bool:
    """Load grants once for the set; they are read at call time, so write paths still see live state."""
    with read_capability_snapshot(user):
        # Managing a local task implies seeing it, and depends only on its unit: decide once per unit.
        managed = {}
        for task in tasks:
            if not task.source_managed:
                if task.unit_id not in managed:
                    managed[task.unit_id] = can_manage_task(user, task)
                if managed[task.unit_id]:
                    continue
            if not can_view_task(user, task):
                return False
        return True


def _unit_match(model_queryset, field="unit_id"):
    """Exists() twin of ``filter(unit_id=task.unit_id)``, where a null unit matches null."""
    return (Q(unit__isnull=False) & Exists(model_queryset.filter(**{field: OuterRef("unit_id")}))) | (
        Q(unit__isnull=True) & Exists(model_queryset.filter(**{f"{field.removesuffix('_id')}__isnull": True}))
    )


def _claim_q(user, grants) -> Q:
    """SQL twin of can_claim_task."""
    from .models import ProjectApproach, ProjectMember

    policies = TaskPoolPolicy.objects.filter(self_claim_enabled=True)
    role_holder = RoleAssignment.objects.filter(
        Q(unit__isnull=True) | Q(unit_id=OuterRef("unit_id")),
        user=user,
        role_id=OuterRef("required_role_id"),
        role__active=True,
    )
    by_role = (
        Q(required_role__isnull=False)
        & _unit_match(policies.filter(required_role_id=OuterRef("required_role_id")))
        & Exists(role_holder)
    )
    from core import cache_epochs

    by_capability = CapabilityGrants.NONE
    pool_caps = cache_epochs.get_or_load(
        "work_pool_caps",
        lambda: tuple(
            policies.filter(required_capability__isnull=False)
            .order_by()
            .values_list("required_capability_id", flat=True)
            .distinct()
        ),
    )
    for capability in pool_caps:
        by_capability |= Q(required_capability_id=capability) & grants.scope_q(
            capability, required_capability_action(capability)
        )
    by_capability = (
        Q(required_role__isnull=True, required_capability__isnull=False)
        & _unit_match(policies.filter(required_capability_id=OuterRef("required_capability_id")))
        & by_capability
    )
    agile = Q(
        project__approach=ProjectApproach.SCRUM,
        source_managed=False,
        required_role__isnull=True,
        required_capability__isnull=True,
    )
    member = Q(project__isnull=True) | _unit_match(
        ProjectMember.objects.filter(project_id=OuterRef("project_id"), user=user)
    )
    return (
        Q(structure_type="ACTIVITY", assignee__isnull=True)
        & ~Q(status__in=TERMINAL_TASK_STATUSES)
        & (Q(project__isnull=True) | Q(project__status=ProjectStatus.ACTIVE))
        & grants.scope_q(CapabilityCode.TASKS_MANAGE, "assign")
        & (by_role | by_capability | agile)
        & member
    )


def task_queryset_for_user(
    user,
    queryset: QuerySet[Task] | None = None,
    *,
    claimable_only: bool = False,
    managed_only: bool = False,
) -> QuerySet[Task]:
    """Filter access in SQL, mirroring can_view/can_manage/can_claim_task row by row.

    Only source rows whose adapter cannot express its rule in SQL are checked
    one by one (restricted planning records, dead-job alerts, GRC/release
    sources); the parity test in tests/integration/test_task_queries.py keeps
    both paths equal.
    """
    from .models import ProjectMember, TaskFollower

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
    # The adapters read the same grants for each kind of record (flows and processes run for records): once.
    with read_capability_snapshot(user):
        grants = CapabilityGrants(user)
        readable = grants.scope_q(CapabilityCode.TASKS_MANAGE, "read")
        if readable is CapabilityGrants.NONE:
            return queryset.none()
        manageable = grants.scope_q(CapabilityCode.TASKS_MANAGE, "update")
        source_visible, source_undecided = source_visibility_q(user, grants)
    source_ok = Q(source_managed=False) | (Q(source_managed=True) & source_visible)
    undecided = Q(source_managed=True) & source_undecided
    if claimable_only:
        eligible = readable & _claim_q(user, grants)
        check = lambda task: can_claim_task(user, task) and can_view_task(user, task)  # noqa: E731
    elif managed_only:
        eligible = manageable
        check = lambda task: can_manage_task(user, task)  # noqa: E731
    else:
        participant = (
            Q(origin=TaskOrigin.OPERATION)
            | Q(assignee=user)
            | manageable
            | Exists(TaskFollower.objects.filter(task_id=OuterRef("pk"), user=user))
            | (
                Q(
                    source_type=PROCESS_SOURCE,
                    source_snapshot__has_key="context",
                    source_snapshot__starter=user.pk,
                )
                & ~Q(source_snapshot__context="")
                & ~Q(source_snapshot__context=None)
            )
            | Q(project__created_by=user)
            | Q(project__manager=user)
            | Exists(ProjectMember.objects.filter(project_id=OuterRef("project_id"), user=user))
            | Exists(
                Project.products.through.objects.filter(
                    project_id=OuterRef("project_id"), product__owner=user
                )
            )
            | Exists(
                Project.services.through.objects.filter(
                    project_id=OuterRef("project_id"), service__owner=user
                )
            )
            | program_overseer_q(user)
            | _claim_q(user, grants)
        )
        eligible = readable & participant
        check = lambda task: can_view_task(user, task)  # noqa: E731
    # ponytail: the undecided rows are checked per object; give their adapter a
    # visibility_q if one source type grows large.
    allowed_ids = [
        task.pk
        for task in queryset.filter(eligible & undecided).order_by().iterator(chunk_size=200)
        if check(task)
    ]
    return queryset.filter((eligible & source_ok) | Q(pk__in=allowed_ids))
