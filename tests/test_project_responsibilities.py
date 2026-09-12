from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from tests.test_work import grant_work_management
from work.forms import ProjectForm
from work.models import Project
from work.permissions import can_view_project_detail
from work.services import create_project, update_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_values(user_factory):
    actor = user_factory(role="ADMIN")
    grant_work_management(actor)
    return {
        "actor": actor,
        "manager": actor,
        "code": "ROLES",
        "title": "Responsáveis por abordagem",
        "description": "Projeto de teste",
        "planned_start": date(2026, 1, 1),
        "planned_end": date(2026, 12, 31),
    }


@pytest.mark.parametrize(
    ("approach", "manager_role", "valid"),
    [
        ("TRADITIONAL", "PROJECT_MANAGER", True),
        ("HYBRID", "PROJECT_MANAGER", True),
        ("SCRUM", "SCRUM_MASTER", True),
        ("SCRUM", "TECHNICAL_LEAD", True),
        ("SCRUM", "PROJECT_MANAGER", False),
        ("TRADITIONAL", "SCRUM_MASTER", False),
        ("HYBRID", "TECHNICAL_LEAD", False),
    ],
)
def test_project_roles_in_service_form_and_api(client, project_values, approach, manager_role, valid):
    values = {**project_values, "approach": approach, "manager_role": manager_role}
    payload = {key: value for key, value in values.items() if key != "actor"}
    payload["manager"] = values["manager"].pk
    payload["priority"] = "NORMAL"
    form = ProjectForm(data=payload)
    assert form.is_valid() is valid, form.errors
    client.force_login(values["actor"])
    response = client.post("/api/v1/projetos/", payload)
    assert response.status_code == (201 if valid else 400), response.content
    values["code"] = "SERVICE-ROLES"
    if valid:
        project = create_project(**values)
        assert project.manager_role == manager_role
        assert project.product_manager is None
        assert project.memberships.filter(user=values["manager"]).exists()
    else:
        with pytest.raises(ValidationError, match="manager_role"):
            create_project(**values)


@pytest.mark.parametrize(
    "approach,manager_role",
    [
        ("TRADITIONAL", "PROJECT_MANAGER"),
        ("HYBRID", "PROJECT_MANAGER"),
        ("SCRUM", "SCRUM_MASTER"),
        ("SCRUM", "TECHNICAL_LEAD"),
    ],
)
def test_principal_is_always_required(project_values, approach, manager_role):
    with pytest.raises(ValidationError, match="manager"):
        create_project(
            **{**project_values, "manager": None, "approach": approach, "manager_role": manager_role}
        )


def test_product_manager_membership_and_validation(project_values, user_factory):
    product_manager = user_factory(role="VIEWER")
    project = create_project(**project_values, product_manager=product_manager)
    assert can_view_project_detail(product_manager, project)
    membership = project.memberships.get(user=product_manager)
    with pytest.raises(ValidationError, match="responsável"):
        membership.delete()
    with pytest.raises(ValidationError, match="responsável"), transaction.atomic():
        project.memberships.filter(pk=membership.pk).delete()
    product_manager.is_active = False
    with pytest.raises(ValidationError, match="gestão"):
        product_manager.save()
    project = update_project(actor=project_values["actor"], project=project, product_manager=None)
    membership.refresh_from_db()
    membership.delete()
    product_manager.save()
    with pytest.raises(ValidationError, match="product_manager"):
        update_project(actor=project_values["actor"], project=project, product_manager=product_manager)


def test_changing_approach_requires_matching_role(client, project_values):
    project = create_project(**project_values)
    client.force_login(project_values["actor"])
    url = f"/api/v1/projetos/{project.pk}/"
    response = client.patch(url, {"approach": "SCRUM"}, content_type="application/json")
    assert response.status_code == 400
    project.refresh_from_db()
    assert project.approach == "TRADITIONAL"
    response = client.patch(
        url,
        {
            "approach": "SCRUM",
            "manager_role": "TECHNICAL_LEAD",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["manager_role"] == "TECHNICAL_LEAD"
    with transaction.atomic(), pytest.raises(IntegrityError):
        Project.objects.filter(pk=project.pk).update(manager_role="PROJECT_MANAGER")


def test_project_management_is_limited_to_creator_or_principal(client, user_factory, unit):
    from django.core.exceptions import PermissionDenied
    from django.urls import reverse

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode
    from work.permissions import can_manage_project, can_view_task, task_queryset_for_user
    from work.project_services import create_baseline, save_resource
    from work.services import add_project_member, create_task

    role = AccessRole.objects.create(code="PROJECT_CREATOR", name="Gestor de projetos")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    creator = user_factory(role=role, unit=unit)
    manager = user_factory(unit=unit)
    manager.role_assignments.create(role=role, unit=unit)
    outsider = user_factory(role=role, unit=unit)
    product_manager = user_factory(unit=unit)
    project = create_project(
        actor=creator,
        manager=manager,
        product_manager=product_manager,
        unit=unit,
        code="OWNER-ACCESS",
        title="Projeto com gestão delimitada",
        description="Permissões por projeto",
        planned_start=date(2026, 1, 1),
        planned_end=date(2026, 12, 31),
    )
    add_project_member(actor=creator, project=project, user=outsider, unit=unit)
    package = create_task(
        actor=creator,
        project=project,
        assignee=manager,
        title="Pacote",
        structure_type="PACKAGE",
    )
    assert not project.memberships.filter(user=creator).exists()
    cost_url = reverse("management:project-resource-create", args=[project.pk, "custos"])
    cost_values = {"delivery": str(package.pk), "description": "Suporte", "estimated": "100", "actual": "0"}
    for user in (creator, manager):
        assert can_manage_project(user, project)
        assert can_view_task(user, package)
        assert task_queryset_for_user(user, managed_only=True).filter(pk=package.pk).exists()
        client.force_login(user)
        assert (
            client.patch(
                f"/api/v1/projetos/{project.pk}/",
                {"title": f"Atualizado por {user.pk}"},
                content_type="application/json",
            ).status_code
            == 200
        )
        assert client.post(cost_url, cost_values).status_code == 302
        assert client.get(reverse("management:project-edit", args=[project.pk])).status_code == 200
    for user in (outsider, product_manager):
        assert not can_manage_project(user, project)
        client.force_login(user)
        assert (
            client.patch(
                f"/api/v1/projetos/{project.pk}/",
                {"title": "Alteração indevida"},
                content_type="application/json",
            ).status_code
            == 403
        )
        assert client.post(cost_url, cost_values).status_code == 403
        assert client.get(reverse("management:project-edit", args=[project.pk])).status_code == 403
        with pytest.raises(PermissionDenied):
            update_project(actor=user, project=project, title="Alteração indevida")
        with pytest.raises(PermissionDenied):
            save_resource(
                actor=user, project=project, kind="custos", values={**cost_values, "delivery": package}
            )
        with pytest.raises(PermissionDenied):
            create_baseline(actor=user, project=project, title="Indevida", justification="Teste")
    assert project.costs.count() == 2
    project.refresh_from_db()
    assert project.title != "Alteração indevida"


def test_reassigning_principal_revokes_old_manager_but_preserves_creator(project_values, user_factory):
    from work.permissions import can_manage_project

    creator = project_values["actor"]
    first = user_factory()
    second = user_factory()
    grant_work_management(first)
    grant_work_management(second)
    project = create_project(**{**project_values, "manager": first})
    # Responsibility does not replace an explicit project permission.
    creator.role_assignments.all().delete()
    assert not can_manage_project(creator, project)
    assert can_manage_project(first, project)
    project = update_project(actor=first, project=project, manager=second)
    assert not can_manage_project(first, project)
    assert can_view_project_detail(first, project)
    assert can_manage_project(second, project)
    assert not can_manage_project(creator, project)
    first.is_active = False
    creator.is_active = False
    second.is_active = False
    assert not any(can_manage_project(user, project) for user in (first, creator, second))


def test_project_management_requires_responsibility_even_with_permission(
    project_values, user_factory, unit, other_unit
):
    from work.permissions import can_manage_project

    project_values["manager"] = user_factory(unit=unit)
    grant_work_management(project_values["manager"], unit=unit)
    project = create_project(**project_values, unit=unit)
    local_admin = user_factory(role=None)
    other_admin = user_factory(role=None)
    global_admin = user_factory(role="ADMIN")
    superuser = user_factory(superuser=True)
    grant_work_management(local_admin, unit=unit)
    grant_work_management(other_admin, unit=other_unit)
    grant_work_management(global_admin)
    grant_work_management(superuser)
    assert not can_manage_project(local_admin, project)
    assert not can_manage_project(other_admin, project)
    assert not can_manage_project(global_admin, project)
    assert not can_manage_project(superuser, project)
    superuser.is_active = False
    assert not can_manage_project(superuser, project)


def test_project_manager_edits_and_executes_member_task(client, project_values, user_factory):
    from django.urls import reverse

    from tests.planning_helpers import plan_execution
    from work.permissions import can_execute_task
    from work.project_services import move_card
    from work.services import add_project_member, create_task, transition_project

    manager = project_values["actor"]
    member = user_factory()
    project = create_project(**project_values)
    plan_execution(project=project)
    project = transition_project(actor=manager, project=project, target_status="ACTIVE")
    add_project_member(actor=manager, project=project, user=member, unit=project.unit)
    task = create_task(actor=manager, project=project, assignee=member, title="Entrega do integrante")
    assert can_execute_task(manager, task)
    client.force_login(manager)
    detail = client.get(reverse("management:task-detail", args=[task.pk]))
    assert detail.context["can_edit_task"]
    assert detail.context["can_execute"]
    response = client.patch(
        f"/api/v1/tarefas/{task.pk}/",
        {"title": "Entrega revisada pelo gestor"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    task.refresh_from_db()
    assert task.title == "Entrega revisada pelo gestor"
    move_card(actor=manager, task=task, version=task.updated_at.isoformat(), action="start")
    for action, status in [
        ("wait", "WAITING"),
        ("block", "BLOCKED"),
        ("start", "IN_PROGRESS"),
        ("done", "DONE"),
    ]:
        response = client.post(
            f"/api/v1/tarefas/{task.pk}/{action}/", {"justification": "Atualização pelo gestor"}
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.status == status
        assert task.assignee_id == member.pk
        assert task.updated_by_id == manager.pk


def test_task_execution_does_not_extend_to_other_members_or_read_only_managers(project_values, user_factory):
    from django.core.exceptions import PermissionDenied

    from core.models import Capability
    from work.permissions import can_execute_task
    from work.services import add_project_member, create_task, transition_task

    manager = project_values["actor"]
    member = user_factory()
    outsider = user_factory()
    grant_work_management(outsider)
    project = create_project(**project_values)
    add_project_member(actor=manager, project=project, user=outsider, unit=project.unit)
    add_project_member(actor=manager, project=project, user=member, unit=project.unit)
    task = create_task(actor=manager, project=project, assignee=member, title="Entrega restrita")
    assert not can_execute_task(outsider, task)
    with pytest.raises(PermissionDenied):
        transition_task(actor=outsider, task=task, action="block", justification="Indevido")
    role = manager.role_assignments.get(role_id="TEST_WORK_MANAGER").role
    role.capabilities.remove(Capability.objects.get(pk="management.tasks.execute"))
    assert not can_execute_task(manager, task)
    with pytest.raises(PermissionDenied):
        transition_task(actor=manager, task=task, action="block", justification="Sem permissão")
