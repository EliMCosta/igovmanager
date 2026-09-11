from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse
from django.utils import timezone

from core.models import Capability, Role
from tests.test_work import grant_work_management
from work.models import (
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
    response = client.get("/api/v1/tarefas/")
    assert [task["priority"] for task in response.json()["results"]] == expected


@pytest.mark.django_db
def test_manual_task_authorization_does_not_materialize_history(user_factory):
    user = user_factory()
    other = user_factory()
    Task.objects.bulk_create(
        [
            Task(title=f"Tarefa {index}", assignee=assignee)
            for index in range(100)
            for assignee in (user, other)
        ]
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
        title="Projeto",
        description="Teste de acesso",
        manager=owner,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    ProjectMember.objects.create(project=project, user=executor, unit=unit, added_by=admin)
    tasks = [
        Task(title="Pessoal", assignee=owner, unit=unit),
        Task(title="Outra unidade", assignee=outsider, unit=other_unit),
        Task(title="Projeto", assignee=owner, unit=unit, project=project),
        Task(title="Pool", required_role=role, unit=unit),
        Task(title="Pool aguardando", required_role=role, unit=unit, status=TaskStatus.WAITING),
        Task(title="Pool sem política", required_role=role, unit=other_unit),
        Task(title="Projeto planejado", required_role=role, unit=unit, project=project),
        Task(
            title="Origem autorizada",
            assignee=owner,
            source_managed=True,
            source_type="governance",
            source_key="query-allowed",
            unit=unit,
            source_snapshot={"participant_ids": [owner.pk]},
            origin=TaskOrigin.MODULE,
        ),
        Task(
            title="Origem negada ao seguidor",
            assignee=owner,
            source_managed=True,
            source_type="governance",
            source_key="query-denied",
            unit=unit,
            origin=TaskOrigin.MODULE,
        ),
        Task(
            title="Operação",
            required_capability_id="operation.jobs.execute",
            source_managed=True,
            source_type="operation",
            source_key="query-operation",
            source_snapshot={"access_capability": "operation.jobs.execute"},
            origin=TaskOrigin.OPERATION,
        ),
        Task(
            title="Origem desconhecida",
            assignee=owner,
            source_managed=True,
            source_type="unknown",
            source_key="query-unknown",
            unit=unit,
            source_snapshot={"participant_ids": [follower.pk]},
            origin=TaskOrigin.MODULE,
        ),
        Task(title="Pool capacidade", required_capability_id="governance.strategy.execute", unit=unit),
    ]
    delivery = project.tasks.get()
    for task in tasks:
        if task.project_id:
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
    tasks.append(delivery)
    for user in (admin, owner, follower, executor, outsider, auditor):
        expected = {task.pk for task in tasks if can_view_task(user, task)}
        assert set(task_queryset_for_user(user).values_list("pk", flat=True)) == expected
        assert set(task_queryset_for_user(user, managed_only=True).values_list("pk", flat=True)) == {
            task.pk for task in tasks if can_manage_task(user, task)
        }
        assert set(task_queryset_for_user(user, claimable_only=True).values_list("pk", flat=True)) == {
            task.pk for task in tasks if can_claim_task(user, task) and can_view_task(user, task)
        }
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
