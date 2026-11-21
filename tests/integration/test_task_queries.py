from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import BackgroundJob, Capability, JobStatus, Role
from tests.support.work import grant_work_management as grant_work_management
from work.models import (
    Project,
    ProjectMember,
    Task,
    TaskFollower,
    TaskOrigin,
    TaskPoolPolicy,
    TaskStatus,
    WorkPriority,
)
from work.permissions import can_claim_task, can_manage_task, can_view_task, task_queryset_for_user
from work.services import create_project


@pytest.mark.django_db
def test_task_priority_order_in_queryset_page_and_api(client, user_factory):
    user = user_factory()
    today = timezone.localdate()
    Task.objects.bulk_create(
        [
            Task(title=priority, assignee=user, priority=priority, due_date=today)
            for priority in WorkPriority.values
        ]
    )
    expected = [WorkPriority.URGENT, WorkPriority.HIGH, WorkPriority.NORMAL, WorkPriority.LOW]
    assert list(Task.objects.values_list("priority", flat=True)) == expected
    client.force_login(user)
    page = client.get(reverse("management:task-list"))
    assert [task.priority for task in page.context["page"]] == expected
    response = client.get("/api/v1/tasks/")
    assert [task["priority"] for task in response.json()["results"]] == expected


@pytest.mark.django_db
def test_task_list_sort_by_priority_follows_severity_rank(client, user_factory):
    user = user_factory()
    today = timezone.localdate()
    Task.objects.bulk_create(
        [
            Task(title=priority, assignee=user, priority=priority, due_date=today)
            for priority in WorkPriority.values
        ]
    )
    client.force_login(user)
    expected = [WorkPriority.URGENT, WorkPriority.HIGH, WorkPriority.NORMAL, WorkPriority.LOW]
    ascending = client.get(reverse("management:task-list"), {"sort": "priority"})
    assert [task.priority for task in ascending.context["page"]] == expected
    descending = client.get(reverse("management:task-list"), {"sort": "-priority"})
    assert [task.priority for task in descending.context["page"]] == list(reversed(expected))


@pytest.mark.django_db
def test_task_list_sort_by_status_follows_lifecycle_rank(client, user_factory):
    user = user_factory()
    lifecycle = [TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING, TaskStatus.BLOCKED]
    Task.objects.bulk_create(
        [Task(title=status, assignee=user, status=status) for status in reversed(lifecycle)]
    )
    client.force_login(user)
    response = client.get(reverse("management:task-list"), {"sort": "status"})
    assert [task.status for task in response.context["page"]] == lifecycle


@pytest.mark.django_db
def test_task_list_sort_orders_by_due_date_and_ignores_unknown_keys(client, user_factory):
    user = user_factory()
    today = timezone.localdate()
    tasks = Task.objects.bulk_create(
        [
            Task(
                title=f"Sortable {offset}",
                assignee=user,
                priority=WorkPriority.NORMAL,
                due_date=today + timedelta(days=offset),
            )
            for offset in (3, 1, 2)
        ]
    )
    client.force_login(user)

    descending = client.get(reverse("management:task-list"), {"sort": "-due"})
    assert [task.due_date for task in descending.context["page"]] == sorted(
        (task.due_date for task in tasks), reverse=True
    )

    default_order = [task.pk for task in client.get(reverse("management:task-list")).context["page"]]
    unknown_key = client.get(reverse("management:task-list"), {"sort": "not-a-field"})
    assert [task.pk for task in unknown_key.context["page"]] == default_order


@pytest.mark.django_db
def test_task_list_deadline_filter_is_independent_from_due_date(client, user_factory):
    user = user_factory()
    today = timezone.localdate()
    overdue = Task.objects.create(title="Overdue deadline", assignee=user, deadline=today - timedelta(days=1))
    soon = Task.objects.create(title="Deadline soon", assignee=user, deadline=today + timedelta(days=3))
    Task.objects.create(title="No deadline", assignee=user, due_date=today)
    client.force_login(user)

    overdue_page = client.get(reverse("management:task-list"), {"deadline": "overdue"})
    assert [task.pk for task in overdue_page.context["page"]] == [overdue.pk]

    soon_page = client.get(reverse("management:task-list"), {"deadline": "soon"})
    assert [task.pk for task in soon_page.context["page"]] == [soon.pk]

    html = soon_page.content.decode()
    assert "Deadline:" in html


@pytest.mark.django_db
def test_manual_task_authorization_does_not_materialize_history(user_factory):
    user = user_factory()
    other = user_factory()
    Task.objects.bulk_create(
        [Task(title=f"Task {index}", assignee=assignee) for index in range(100) for assignee in (user, other)]
    )
    with patch.object(Task, "from_db", side_effect=AssertionError("Loaded task before pagination")):
        queryset = task_queryset_for_user(user)
        assert queryset.count() == 100
    assert len(list(queryset[:10])) == 10


@pytest.mark.django_db
def test_task_query_matches_object_permissions(unit, other_unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    owner = user_factory(unit=unit)
    follower = user_factory(unit=other_unit)
    executor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    grant_work_management(executor, unit=unit)
    grant_work_management(outsider, unit=other_unit)
    auditor = user_factory(role=Role.AUDITOR)
    role = executor.role_assignments.get(role=Role.GOVERNANCE_MANAGER).role
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="QUERY",
        title="Project",
        description="Access test",
        manager=owner,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    ProjectMember.objects.create(project=project, user=executor, unit=unit, added_by=admin)
    tasks = [
        Task(title="Personal", assignee=owner, unit=unit),
        Task(title="Other unit", assignee=outsider, unit=other_unit),
        Task(title="Project", assignee=owner, unit=unit, project=project),
        Task(title="Pool", required_role=role, unit=unit),
        Task(title="Waiting pool", required_role=role, unit=unit, status=TaskStatus.WAITING),
        Task(title="Pool without policy", required_role=role, unit=other_unit),
        Task(title="Planned project", required_role=role, unit=unit, project=project),
        Task(
            title="Authorized source",
            assignee=owner,
            source_managed=True,
            source_type="governance",
            source_key="query-allowed",
            unit=unit,
            source_snapshot={"participant_ids": [owner.pk]},
            origin=TaskOrigin.MODULE,
        ),
        Task(
            title="Source denied to follower",
            assignee=owner,
            source_managed=True,
            source_type="governance",
            source_key="query-denied",
            unit=unit,
            origin=TaskOrigin.MODULE,
        ),
        Task(
            title="Operation",
            required_capability_id="operation.jobs.execute",
            source_managed=True,
            source_type="operation",
            source_key="query-operation",
            source_snapshot={"access_capability": "operation.jobs.execute"},
            origin=TaskOrigin.OPERATION,
        ),
        Task(
            title="Unknown source",
            assignee=owner,
            source_managed=True,
            source_type="unknown",
            source_key="query-unknown",
            unit=unit,
            source_snapshot={"participant_ids": [follower.pk]},
            origin=TaskOrigin.MODULE,
        ),
        Task(title="Capability pool", required_capability_id="governance.strategy.execute", unit=unit),
    ]
    # Process tasks: their operators (owner or process executors of the process unit) and performers.
    for title, process_unit, process_owner in (
        ("Process task", other_unit, owner),
        ("Owned process task", unit, follower),
    ):
        tasks.append(
            Task(
                title=title,
                assignee=executor,
                source_managed=True,
                source_type="governance.processtoken",
                source_key=f"query-{title}",
                unit=other_unit,
                source_snapshot={"process_unit": str(process_unit.pk), "process_owner": process_owner.pk},
                origin=TaskOrigin.MODULE,
            )
        )
    # Source rows decided in SQL (domain scope) and per object (dead jobs, planning needs).
    job = BackgroundJob.objects.create(job_type="query.fixture", status=JobStatus.DEAD)
    for index, (domain, scope) in enumerate((("decisoes", unit), ("decisoes", other_unit), ("", unit))):
        tasks.append(
            Task(
                title=f"Governance {index}",
                assignee=executor,
                source_managed=True,
                source_type="governance",
                source_key=f"query-domain-{index}",
                unit=scope,
                source_snapshot={"domain_key": domain},
            )
        )
    tasks += [
        Task(
            title="Governance pool",
            required_role=role,
            source_managed=True,
            source_type="governance",
            source_key="query-domain-pool",
            unit=unit,
            source_snapshot={"domain_key": "decisoes"},
        ),
        Task(
            title="Restricted need",
            assignee=executor,
            source_managed=True,
            source_type="governance",
            source_key="query-planning-need",
            source_object_id="00000000-0000-0000-0000-000000000000",
            unit=unit,
            source_snapshot={"domain_key": "planejamento", "model_label": "governance.planningneed"},
        ),
    ]
    # An active Scrum project: pools without a requirement are open to unit members.
    agile = create_project(
        actor=admin,
        code="QUERY-AGILE",
        title="Agile",
        description="Access test",
        manager=owner,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    Project.objects.filter(pk=agile.pk).update(approach="SCRUM", manager_role="SCRUM_MASTER", status="ACTIVE")
    ProjectMember.objects.create(project=agile, user=executor, unit=unit, added_by=admin)
    agile_delivery = agile.tasks.get()
    tasks += [
        Task(title="Open agile", unit=unit, project=agile, parent=agile_delivery),
        Task(title="Agile with role", required_role=role, unit=unit, project=agile, parent=agile_delivery),
        Task(title="Agile other unit", unit=other_unit, project=agile, parent=agile_delivery),
    ]
    delivery = project.tasks.get()
    for task in tasks:
        if task.project_id == project.pk:
            task.parent = delivery
    Task.objects.bulk_create(tasks)
    TaskFollower.objects.bulk_create([TaskFollower(task=task, user=follower) for task in tasks])
    TaskPoolPolicy.objects.create(unit=unit, required_role=role, self_claim_enabled=True, configured_by=admin)
    TaskPoolPolicy.objects.create(
        unit=unit,
        required_capability=Capability.objects.get(pk="governance.strategy.execute"),
        self_claim_enabled=True,
        configured_by=admin,
    )
    # Saving the dead job already opened its alert task.
    tasks += [delivery, agile_delivery, Task.objects.get(source_key=f"operation:{job.pk}:dead-job")]
    tasks = Task.objects.filter(pk__in=[task.pk for task in tasks])  # fresh rows, as the views load them

    def titles(queryset):
        return set(queryset.values_list("title", flat=True))

    for user in (admin, owner, follower, executor, outsider, auditor):
        visible = {t.title for t in tasks if can_view_task(user, t)}
        assert titles(task_queryset_for_user(user)) == visible, user
        assert titles(task_queryset_for_user(user, managed_only=True)) == {
            t.title for t in tasks if can_manage_task(user, t)
        }, user
        assert titles(task_queryset_for_user(user, claimable_only=True)) == {
            t.title for t in tasks if can_claim_task(user, t) and can_view_task(user, t)
        }, user
    # Reading processes no longer shows them (the follower reads them in other_unit): owning or executing does.
    process_tasks = tasks.filter(source_type="governance.processtoken")
    assert [
        titles(task_queryset_for_user(user, process_tasks)) for user in (follower, outsider, auditor)
    ] == [
        {"Owned process task"},
        {"Process task"},
        set(),
    ]
    assert not task_queryset_for_user(AnonymousUser()).exists()
    owner.is_active = False
    assert not task_queryset_for_user(owner).exists()


@pytest.mark.django_db
def test_task_filters_limit_source_checks(user_factory):
    user = user_factory()
    tasks = [
        Task(title=title, assignee=user, source_managed=True, source_type="unknown", source_key=title)
        for title in ("selected", "excluded")
    ]
    Task.objects.bulk_create(tasks)
    with patch("work.permissions.can_view_task", wraps=can_view_task) as check:
        queryset = task_queryset_for_user(user, Task.objects.filter(title="selected"))
        assert list(queryset.values_list("title", flat=True)) == ["selected"]
    assert check.call_count == 1
    assert check.call_args.args[1].title == "selected"


@pytest.mark.django_db
@pytest.mark.parametrize("managed_only", [False, True])
def test_manual_manager_authorization_is_bounded_before_pagination(
    user_factory, django_assert_max_num_queries, managed_only
):
    manager = user_factory()
    other = user_factory()
    grant_work_management(manager)
    Task.objects.bulk_create([Task(title=f"Other person's task {i}", assignee=other) for i in range(40)])

    # Pool steps of processes are decided in SQL too, however many there are.
    def pool_steps(start):
        Task.objects.bulk_create(
            [
                Task(
                    title=f"Pool step {i}",
                    source_managed=True,
                    source_type="governance.processtoken",
                    source_key=f"pool-step-{i}",
                    required_role_id=Role.CONTRACT_MANAGER,
                )
                for i in range(start, start + 40)
            ]
        )

    def queries():
        with CaptureQueriesContext(connection) as captured:
            list(task_queryset_for_user(manager, managed_only=managed_only)[:10])
        return len(captured)

    pool_steps(0)
    few = queries()
    pool_steps(40)
    assert queries() == few
    # A manager with read/update authority can see these manual tasks, without
    # loading the whole result set to repeat the same authorization per row (flow steps resolve
    # the flow records and pool capabilities the manager reads once; one more finds the kinds of record processes
    # run for, none here).
    with django_assert_max_num_queries(11):
        result = list(task_queryset_for_user(manager, managed_only=managed_only)[:10])
    assert len(result) == 10
    assert all(can_view_task(manager, task) and can_manage_task(manager, task) for task in result)


@pytest.mark.django_db
def test_sql_manual_manager_path_preserves_unit_and_source_boundaries(unit, other_unit, user_factory):
    manager = user_factory()
    owner = user_factory()
    grant_work_management(manager, unit=unit)
    local = Task.objects.create(title="Local", assignee=owner, unit=unit)
    foreign = Task.objects.create(title="Foreign", assignee=owner, unit=other_unit)
    source = Task.objects.create(
        title="Restricted source",
        assignee=owner,
        unit=unit,
        source_managed=True,
        source_type="unknown",
        source_key="perf-restricted",
    )
    for managed_only in (False, True):
        assert set(
            task_queryset_for_user(manager, managed_only=managed_only).values_list("pk", flat=True)
        ) == {local.pk}
    assert can_view_task(manager, local)
    assert not can_view_task(manager, foreign)
    assert not can_view_task(manager, source)


@pytest.mark.django_db
def test_project_detail_queryset_matches_object_permissions_without_per_project_queries(
    unit, other_unit, user_factory, django_assert_max_num_queries
):
    from work.permissions import can_view_project_detail, project_queryset_for_user

    manager = user_factory()
    outsider = user_factory()
    grant_work_management(manager)
    grant_work_management(outsider)
    today = timezone.localdate()
    projects = [
        create_project(
            actor=outsider,
            manager=outsider,
            unit=unit if i % 2 else other_unit,
            code=f"PERF-{i}",
            title=f"Project {i}",
            description="Query growth regression",
            planned_start=today,
            planned_end=today + timedelta(days=30),
        )
        for i in range(12)
    ]
    ProjectMember.objects.create(project=projects[0], user=manager, unit=projects[0].unit, added_by=outsider)
    expected = {p.pk for p in projects if can_view_project_detail(manager, p)}
    # Grants, the PPM module switch (program managers read their projects) and the list: none per project.
    with django_assert_max_num_queries(3):
        actual = set(project_queryset_for_user(manager, detail=True).values_list("pk", flat=True))
    assert actual == expected == {projects[0].pk}
    manager.is_active = False
    assert not project_queryset_for_user(manager, detail=True).exists()


@pytest.mark.django_db
def test_sql_manager_path_does_not_use_legacy_admin_business_grants(unit, other_unit, user_factory):
    from core.models import AccessRole, RoleAssignment

    viewer = user_factory()
    other = user_factory()
    grant_work_management(viewer, unit=unit)
    RoleAssignment.objects.create(user=viewer, role=Role.ADMIN)
    # Emulate an old persisted row; the normal role editor correctly rejects it.
    AccessRole.capabilities.through.objects.get_or_create(
        accessrole_id=Role.ADMIN, capability_id="management.tasks.update"
    )
    foreign = Task.objects.create(title="Outside managed unit", assignee=other, unit=other_unit)
    assert not can_manage_task(viewer, foreign)
    assert not task_queryset_for_user(viewer, managed_only=True).filter(pk=foreign.pk).exists()


@pytest.mark.django_db
def test_task_api_list_rows_match_detail_with_flat_queries(client, user_factory):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from work.project_services import save_dependency
    from work.services import create_task

    manager = user_factory()
    grant_work_management(manager)
    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="API-LIST",
        title="List",
        description="Test",
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=90),
    )

    def add(count):
        previous = None
        for index in range(count):
            task = create_task(
                actor=manager,
                title=f"Task {Task.objects.count()}",
                assignee=manager,
                project=project,
                start_date=today + timedelta(days=index * 3),
                due_date=today + timedelta(days=index * 3 + 1),
            )
            if previous:
                save_dependency(actor=manager, predecessor=previous, successor=task)
            previous = task

    client.force_login(manager)
    client.get("/api/v1/tasks/")  # creates the settings singleton once
    counts = []
    for batch in (3, 9):
        add(batch)
        with CaptureQueriesContext(connection) as queries:
            rows = client.get("/api/v1/tasks/").json()["results"]
        counts.append(len(queries))
    assert counts[0] == counts[1]
    assert len(rows) == 12
    for row in rows:
        assert row == client.get(f"/api/v1/tasks/{row['id']}/").json()


@pytest.mark.django_db
def test_process_task_team_visibility_matches_its_sql_twin(unit, other_unit, user_factory):
    from core.models import AccessRole, RoleAssignment
    from core.permissions import CapabilityGrants
    from tests.support.planning_helpers import link_project_product
    from work.adapters import get_adapter

    manager, member, creator, owner, outsider, insider, doer, boss = (
        user_factory(role=None) for _ in range(8)
    )
    for user in (manager, member, creator, owner, outsider):
        grant_work_management(user, unit=unit)
    grant_work_management(boss)
    reader = AccessRole.objects.create(code="TASK_READER", name="Task reader")
    reader.capabilities.add(Capability.objects.get(code="management.tasks.read"))
    RoleAssignment.objects.create(user=insider, role=reader, unit=unit)  # on the team, can't read projects
    today = timezone.localdate()
    projects = [
        create_project(
            actor=creator if scope == unit else boss,
            code=f"TEAM-{index}",
            title="Project",
            description="Team visibility",
            manager=manager if scope == unit else boss,
            unit=scope,
            planned_start=today,
            planned_end=today + timedelta(days=30),
        )
        for index, scope in enumerate((unit, other_unit))
    ]
    for project in projects:
        for user in (member, insider):
            ProjectMember.objects.create(project=project, user=user, unit=unit, added_by=creator)
        link_project_product(project, owner=owner)
    snapshot = {"process_unit": str(other_unit.pk), "process_owner": doer.pk}  # nobody here operates it
    tasks = Task.objects.bulk_create(
        Task(
            title=f"Step {index}",
            assignee=doer,
            unit=unit,
            project=project,
            parent=project.tasks.get() if project else None,
            source_managed=True,
            source_type="governance.processtoken",
            source_key=f"team-{index}",
            source_snapshot=snapshot,
            origin=TaskOrigin.MODULE,
        )
        for index, project in enumerate((*projects, None))
    )
    adapter = get_adapter("governance.processtoken")
    seen = {}
    for user in (manager, member, creator, owner, outsider, insider):
        visible, _undecided = adapter.visibility_q(user=user, grants=CapabilityGrants(user))
        rows = Task.objects.filter(pk__in=[task.pk for task in tasks])
        expected = {task.title for task in rows if adapter.can_view(user=user, task=task)}
        assert set(rows.filter(visible).values_list("title", flat=True)) == expected, user
        seen[user] = expected
    # The team reads the step of the project in the unit it reads; nobody reads one outside projects.
    assert [seen[user] for user in (manager, member, creator, owner, outsider, insider)] == [
        {"Step 0"},
        {"Step 0"},
        {"Step 0"},
        {"Step 0"},
        set(),
        set(),
    ]


@pytest.mark.django_db
def test_task_list_ignores_out_of_range_integer_assignee_without_crashing(client, user_factory):
    from work.task_filters import MAX_DB_INT, bounded_pk

    user = user_factory()
    grant_work_management(user)
    task = Task.objects.create(title="Visible task", assignee=user)

    assert bounded_pk("9" * 5000) is None
    assert bounded_pk("0" * 5000) is None
    assert bounded_pk("0" * 5000 + str(user.pk)) == user.pk
    assert bounded_pk(str(MAX_DB_INT)) == MAX_DB_INT
    assert bounded_pk(str(MAX_DB_INT + 1)) is None

    client.force_login(user)
    response = client.get(
        reverse("management:task-list"),
        {"tab": "managed", "assignee": "999999999999999999999999999999"},
    )
    assert response.status_code == 200
    assert [row.pk for row in response.context["page"]] == [task.pk]

    huge_response = client.get(
        reverse("management:task-list"),
        {"tab": "managed", "assignee": "9" * 5000},
        follow=True,
    )
    assert huge_response.status_code == 200
    assert [row.pk for row in huge_response.context["page"]] == [task.pk]

    bulk_response = client.post(
        reverse("management:task-bulk"),
        {"action": "assign", "ids": [str(task.pk)], "assignee": "9" * 5000, "justification": "Valid reason"},
    )
    assert bulk_response.status_code == 302
    task.refresh_from_db()
    assert task.assignee_id == user.pk
