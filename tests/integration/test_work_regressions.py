import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from core.models import Role
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from tests.support.work_regressions import make_project as make_project
from work.models import ProjectMember, TaskAttachment
from work.services import create_task

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("interface", ["create", "assign", "api"])
def test_direct_assignment_requires_exact_capability(client, unit, user_factory, interface):
    from django.core.exceptions import ValidationError

    from core.models import AccessRole, Capability, RoleAssignment
    from work.models import Task
    from work.permissions import user_meets_task_requirement
    from work.services import assign_task

    manager = user_factory(role=None)
    grant_work_management(manager, unit=unit)
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="INDICATOR_READER", name="Indicator reader")
    role.capabilities.add(
        *Capability.objects.filter(code__in={"governance.indicators.read", "management.tasks.read"})
    )
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    requirement = Capability.objects.get(code="governance.indicators.update")
    values = {
        "actor": manager,
        "title": "Requires indicator update",
        "unit": unit,
        "required_capability": requirement,
    }
    task = create_task(**values)
    assert not user_meets_task_requirement(reader, task)
    client.force_login(manager)

    def assign():
        if interface == "create":
            return create_task(**values, assignee=reader)
        if interface == "api":
            return client.post(f"/api/v1/tasks/{task.pk}/assign/", {"assignee": reader.pk})
        return assign_task(actor=manager, task=task, assignee=reader)

    before = Task.objects.count()
    if interface == "api":
        assert assign().status_code == 400
    else:
        with pytest.raises(ValidationError, match="assignee"):
            assign()
    task.refresh_from_db()
    assert task.assignee is None
    assert Task.objects.count() == before
    assert not task.activities.filter(event_type="ASSIGNED").exists()

    role.capabilities.add(requirement)
    assert user_meets_task_requirement(reader, task)
    result = assign()
    if interface == "api":
        assert result.status_code == 200
        task.refresh_from_db()
        assert task.assignee == reader
    else:
        assert result.assignee == reader


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_pool_claim_has_one_winner(unit, user_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    from work.models import TaskActivity
    from work.services import TaskClaimConflict, claim_task, configure_pool_policy

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent row locks require PostgreSQL")
    admin = user_factory(role=Role.ADMIN)
    members = [user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(2)]
    grant_work_management(admin)
    for member in members:
        grant_work_management(member, unit=unit)
    role = members[0].role_assignments.get(role_id="TEST_WORK_MANAGER").role
    task = create_task(actor=admin, title="Disputa pelo pool", unit=unit, required_role=role)
    configure_pool_policy(actor=admin, unit=unit, required_role=role, self_claim_enabled=True)
    barrier = Barrier(2)

    def claim(user_id):
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=user_id)
            barrier.wait(timeout=10)
            try:
                claim_task(actor=actor, task=task)
                return "claimed"
            except TaskClaimConflict:
                return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim, member.pk) for member in members]
        assert sorted(future.result(timeout=20) for future in futures) == ["claimed", "conflict"]
    task.refresh_from_db()
    assert task.assignee in members
    assert TaskActivity.objects.filter(task=task, event_type="CLAIMED").count() == 1


def test_new_personal_task_defaults_to_current_user(client, user_factory):
    owner = user_factory(role=Role.VIEWER)
    grant_work_management(owner)
    client.force_login(owner)
    response = client.get(reverse("management:task-create"))
    assert response.status_code == 200
    assert str(response.context["form"]["assignee"].value()) == str(owner.pk)


def test_new_personal_task_form_uses_short_layout_without_a_project(client, user_factory):
    from core.form_presentation import form_layout

    owner = user_factory(role=Role.VIEWER)
    grant_work_management(owner)
    client.force_login(owner)
    response = client.get(reverse("management:task-create"))
    form = response.context["form"]
    layout = form_layout(form)
    assert {field.name for field in layout["sections"][0]["fields"]} == {
        "title",
        "description",
        "assignee",
        "priority",
        "due_date",
    }
    assert layout["sections"][0]["secondary"] is False
    assert str(layout["sections"][1]["title"]) == "Requisitos de atribuição"
    assert layout["sections"][1]["secondary"] is True
    assert layout["sections"][2]["secondary"] is True
    hidden_names = {field.name for field in form.hidden_fields()}
    assert {"parent", "position", "scheduling_mode", "working_duration", "earliest_start"} <= hidden_names


def test_api_adds_institutional_project_member_without_optional_unit(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    member = user_factory(role=Role.VIEWER)
    project = make_project(admin)
    client.force_login(admin)
    response = client.post(f"/api/v1/portfolio/projects/{project.pk}/team/", {"user": member.pk})
    assert response.status_code == 201
    assert ProjectMember.objects.get(project=project, user=member).unit is None


def test_task_edit_does_not_disclose_other_units_projects(client, unit, other_unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    owner = user_factory(role=Role.VIEWER, unit=unit)
    grant_work_management(admin)
    grant_work_management(owner, unit=unit)
    project = make_project(admin, unit=other_unit)
    task = create_task(actor=owner, assignee=owner, unit=unit, title="Tarefa pessoal")
    client.force_login(owner)
    response = client.get(reverse("management:task-edit", args=[task.pk]))
    assert response.status_code == 200
    assert project not in response.context["form"].fields["project"].queryset
    assert project.title not in response.content.decode()


def test_task_list_rejects_malformed_project_filter(client, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.get(reverse("management:task-list"), {"project": "invalid-uuid"})
    assert response.status_code == 400


@pytest.mark.parametrize("interface", ["api", "html"])
def test_attachment_rejects_malformed_comment_without_writes(client, user_factory, interface):
    owner = user_factory(role=Role.VIEWER)
    grant_work_management(owner)
    task = create_task(actor=owner, assignee=owner, title="Anexo com comentário")
    client.force_login(owner)
    url = (
        f"/api/v1/tasks/{task.pk}/attachments/"
        if interface == "api"
        else reverse("management:task-attachment-add", args=[task.pk])
    )
    response = client.post(
        url,
        {
            "comment": "invalid-uuid",
            "file": SimpleUploadedFile("evidence.txt", b"evidence"),
        },
    )
    assert response.status_code == 400
    assert not TaskAttachment.objects.filter(task=task).exists()


def test_task_api_lifecycle_checklist_comments_and_attachments(client, user_factory, tmp_path, settings):
    from work.models import Task, TaskStatus

    settings.PRIVATE_MEDIA_ROOT = tmp_path
    owner = user_factory(role=Role.ADMIN)
    grant_work_management(owner)
    client.force_login(owner)
    response = client.post("/api/v1/tasks/", {"title": "Entrega", "assignee": owner.pk})
    assert response.status_code == 201
    task = Task.objects.get(pk=response.json()["id"])
    url = f"/api/v1/tasks/{task.pk}/"
    assert client.patch(url, {"description": "Detalhes"}, content_type="application/json").status_code == 200
    assert client.post(url + "follow/", {"enabled": True}).status_code == 204
    comment = client.post(url + "comments/", {"body": "Evidência de execução"})
    assert comment.status_code == 201
    attachment = client.post(
        url + "attachments/",
        {
            "comment": comment.json()["id"],
            "file": SimpleUploadedFile("evidence.txt", b"Resultado confirmado", content_type="text/plain"),
        },
    )
    assert attachment.status_code == 201
    attachment_url = url + f"attachments/{attachment.json()['id']}/"
    download = client.get(attachment_url + "download/")
    assert download.status_code == 200
    assert b"".join(download.streaming_content) == b"Resultado confirmado"
    assert download["Cache-Control"] == "private, no-store"
    item = client.post(url + "checklist/", {"title": "Validar"})
    assert item.status_code == 201
    assert client.post(url + "done/").status_code == 400
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    for action, payload in [
        ("start", {}),
        ("wait", {"justification": "Aguardando"}),
        ("start", {}),
        ("block", {"justification": "Impedimento"}),
        ("start", {}),
    ]:
        assert client.post(url + action + "/", payload).status_code == 200
    assert client.post(url + f"checklist/{item.json()['id']}/toggle/").status_code == 200
    assert client.post(url + "done/").status_code == 200
    assert client.delete(attachment_url).status_code == 400
    assert client.post(url + "reopen/", {"justification": "Nova conferência"}).status_code == 200
    assert client.delete(attachment_url).status_code == 204
    assert client.get(attachment_url + "download/").status_code == 404
    assert client.post(url + "cancel/", {"justification": "Substituída"}).status_code == 200
    assert client.delete(url).status_code == 405
    task.refresh_from_db()
    assert task.status == TaskStatus.CANCELLED


def test_task_api_pool_handoff_rejects_invalid_and_duplicate_claims(client, unit, user_factory):
    from work.models import Task, TaskStatus
    from work.services import configure_pool_policy

    admin = user_factory(role=Role.ADMIN)
    first = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    second = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(admin)
    grant_work_management(first, unit=unit)
    grant_work_management(second, unit=unit)
    role = first.role_assignments.get(role=Role.SERVICE_ARCHITECT).role
    configure_pool_policy(actor=admin, unit=unit, required_role=role, self_claim_enabled=True)
    task = create_task(actor=admin, title="Pool", unit=unit, required_role=role)
    url = f"/api/v1/tasks/{task.pk}/"
    client.force_login(first)
    assert client.post(url + "claim/").status_code == 200
    assert client.post(url + "claim/").status_code == 409
    assert client.post(url + "return-to-pool/", {"justification": ""}).status_code == 400
    assert Task.objects.get(pk=task.pk).assignee == first
    assert client.post(url + "return-to-pool/", {"justification": "Redistribuição"}).status_code == 200
    client.force_login(second)
    assert client.post(url + "claim/").status_code == 200
    client.force_login(admin)
    assert client.post(url + "assign/", {"assignee": first.pk}).status_code == 200
    task.refresh_from_db()
    assert task.assignee == first
    assert task.status == TaskStatus.TODO


def test_project_api_requires_completed_tasks_and_preserves_failed_transition(client, user_factory):
    from work.models import Project, ProjectStatus

    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    client.force_login(admin)
    response = client.post(
        "/api/v1/portfolio/projects/",
        {
            "code": "API-REVIEW",
            "title": "Entrega",
            "description": "Projeto via API",
            "manager": admin.pk,
            "planned_start": "2026-01-01",
            "planned_end": "2027-12-31",
        },
    )
    assert response.status_code == 201
    project = Project.objects.get(pk=response.json()["id"])
    url = f"/api/v1/portfolio/projects/{project.pk}/"
    plan_execution(project=project)
    assert client.post(url + "activate/").status_code == 200
    task = create_task(actor=admin, title="Entrega", project=project, assignee=admin)
    before = project.activities.count()
    assert client.post(url + "complete/").status_code == 400
    assert project.activities.count() == before
    assert client.post(url + "pause/", {"justification": "Replanejamento"}).status_code == 200
    assert client.post(f"/api/v1/tasks/{task.pk}/start/").status_code == 400
    plan_execution(project=project)
    assert client.post(url + "activate/").status_code == 200
    assert client.post(f"/api/v1/tasks/{task.pk}/done/").status_code == 200
    assert client.post(url + "complete/").status_code == 200
    project.refresh_from_db()
    assert project.status == ProjectStatus.COMPLETED
    assert (
        client.post(f"/api/v1/tasks/{task.pk}/reopen/", {"justification": "Tentar novamente"}).status_code
        == 400
    )


def test_pool_policy_form_offers_only_units_the_manager_can_update(client, unit, other_unit, user_factory):
    from django.urls import reverse

    from tests.support.work import grant_work_management

    manager = user_factory(role=None)
    grant_work_management(manager, unit=unit)
    client.force_login(manager)
    page = client.get(reverse("management:pool-policy-create"))
    assert list(page.context["form"].fields["unit"].queryset) == [unit]


def test_assignee_must_read_tasks_in_the_unit_and_picker_lists_only_readers(unit, other_unit, user_factory):
    from django.core.exceptions import ValidationError

    from work.forms import TaskAssignmentForm
    from work.services import assign_task

    manager = user_factory(role=None)
    grant_work_management(manager, unit=unit)
    local, foreign = user_factory(role=None), user_factory(role=None)
    grant_work_management(local, unit=unit)
    grant_work_management(foreign, unit=other_unit)
    with pytest.raises(ValidationError, match="assignee"):
        create_task(actor=manager, title="Fora da unidade", unit=unit, assignee=foreign)
    task = create_task(actor=manager, title="Na unidade", unit=unit, assignee=manager)
    with pytest.raises(ValidationError, match="assignee"):
        assign_task(actor=manager, task=task, assignee=foreign, reason="Redistribuição")
    choices = set(TaskAssignmentForm(task=task).fields["assignee"].queryset)
    assert {manager, local} <= choices and foreign not in choices
    assert assign_task(actor=manager, task=task, assignee=local, reason="Redistribuição").assignee == local


def test_project_and_member_pickers_list_only_people_with_a_role(unit, other_unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from work.forms import ProjectForm, ProjectMemberForm
    from work.services import create_project

    manager = user_factory(role=None)
    grant_work_management(manager, unit=unit)
    foreign, roleless = user_factory(role=None), user_factory(role=None)
    grant_work_management(foreign, unit=other_unit)
    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="PICK",
        title="Seletores",
        description="Seletores",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    managers = set(ProjectForm(instance=project, actor=manager).fields["manager"].queryset)
    assert manager in managers and foreign not in managers and roleless not in managers
    members = set(ProjectMemberForm().fields["user"].queryset)
    assert {manager, foreign} <= members and roleless not in members
