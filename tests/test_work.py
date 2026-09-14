from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from core.permissions import has_capability
from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind
from tests.planning_helpers import plan_execution
from work.models import ProjectStatus, Task, TaskOrigin, TaskStatus
from work.services import (
    TaskClaimConflict,
    add_checklist_item,
    claim_task,
    configure_pool_policy,
    create_project,
    create_task,
    return_task_to_pool,
    transition_project,
    transition_task,
)


def grant_work_management(user, *, unit=None) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="TEST_WORK_MANAGER",
        defaults={"name": "Gestor de projetos e tarefas para testes"},
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=unit)


@pytest.mark.django_db
def test_admin_has_no_work_capabilities_by_default(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    assert not has_capability(admin, CapabilityCode.PROJECTS_MANAGE, unit_id="")
    assert not has_capability(admin, CapabilityCode.TASKS_MANAGE, unit_id="")
    assert not has_capability(manager, CapabilityCode.PROJECTS_MANAGE, unit_id=str(unit.pk))
    assert not has_capability(manager, CapabilityCode.TASKS_MANAGE, unit_id=str(unit.pk))


@pytest.mark.django_db
def test_project_task_checklist_and_terminal_rules(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="prj-1",
        title="Implantação integrada",
        description="Projeto de teste.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Preparar entrega",
        assignee=manager,
        start_date=today,
        due_date=today + timedelta(days=5),
    )
    from tests.test_task_workflow import policy

    policy(admin, project, require_checklist=True)
    item = add_checklist_item(actor=manager, task=task, title="Validar aceite")

    with pytest.raises(ValidationError, match="checklist"):
        transition_task(actor=manager, task=task, action="done")

    item.completed_at = timezone.now()
    item.completed_by = manager
    item.save()
    transition_task(actor=manager, task=task, action="done")
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE
    assert project.progress_percent == 100


@pytest.mark.django_db(transaction=True)
def test_pool_claim_is_single_winner(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(first, unit=unit)
    grant_work_management(second, unit=unit)
    role = first.role_assignments.get(role=Role.GOVERNANCE_MANAGER).role
    task = create_task(
        actor=admin,
        title="Atividade do pool",
        unit=unit,
        required_role=role,
    )
    configure_pool_policy(
        actor=admin,
        unit=unit,
        required_role=role,
        self_claim_enabled=True,
    )

    claim_task(actor=first, task=task)
    with pytest.raises(TaskClaimConflict):
        claim_task(actor=second, task=task)

    task.refresh_from_db()
    assert task.assignee == first
    assert task.required_role == role

    with pytest.raises(ValidationError, match="justificativa"):
        return_task_to_pool(actor=first, task=task, justification="")
    return_task_to_pool(actor=first, task=task, justification="Prioridade redistribuída.")
    task.refresh_from_db()
    assert task.assignee is None
    assert task.status == TaskStatus.TODO
    assert task.required_role == role


@pytest.mark.django_db
def test_governance_responsibility_is_materialized_and_source_managed(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    change_type = ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL")
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-WORK",
        title="Mudança sincronizada",
        description="Validar a materialização.",
        unit=unit,
        change_type=change_type,
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
    )

    task = Task.objects.get(source_type="governance", source_object_id=str(change.pk))
    assert task.assignee == owner
    assert task.origin == TaskOrigin.MODULE
    assert task.source_managed
    with pytest.raises(ValidationError, match="módulo de origem"):
        transition_task(actor=owner, task=task, action="done")


@pytest.mark.django_db
def test_work_routes_and_api_are_authenticated(client, unit, user_factory):
    assert client.get("/management/pendencias/").status_code == 404
    assert client.get(reverse("management:project-list")).status_code == 302
    assert client.get("/api/v1/projects/").status_code in {401, 403}

    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert client.get(reverse("management:project-list")).status_code == 200
    assert client.get(reverse("management:task-list")).status_code == 200
    assert client.get("/api/v1/projects/").status_code == 200
    assert client.get("/api/v1/tasks/").status_code == 200
    assert client.get("/api/v1/pool-policies/").status_code == 200
