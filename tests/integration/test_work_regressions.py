import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils.translation import gettext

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
    task = create_task(actor=admin, title="Pool contention", unit=unit, required_role=role)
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
    # Independent work needs no plan action, so the form does not ask for a link.
    assert response.context["description"] == gettext(
        "The task may be personal, distributed or intended for a task pool."
    )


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
        "unit",
        "assignee",
        "priority",
        "due_date",
    }
    assert layout["sections"][0]["secondary"] is False
    assert str(layout["sections"][1]["title"]) == "Assignment requirements"
    assert layout["sections"][1]["secondary"] is True
    assert layout["sections"][2]["secondary"] is True
    # Every visible field has a named section; no generic leftover tab.
    assert len(layout["sections"]) == 3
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
    task = create_task(actor=owner, assignee=owner, unit=unit, title="Personal task")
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
    task = create_task(actor=owner, assignee=owner, title="Attachment with comment")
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
    response = client.post("/api/v1/tasks/", {"title": "Delivery", "assignee": owner.pk})
    assert response.status_code == 201
    task = Task.objects.get(pk=response.json()["id"])
    url = f"/api/v1/tasks/{task.pk}/"
    assert client.patch(url, {"description": "Details"}, content_type="application/json").status_code == 200
    assert client.post(url + "follow/", {"enabled": True}).status_code == 204
    comment = client.post(url + "comments/", {"body": "Execution evidence"})
    assert comment.status_code == 201
    attachment = client.post(
        url + "attachments/",
        {
            "comment": comment.json()["id"],
            "file": SimpleUploadedFile("evidence.txt", b"Result confirmed", content_type="text/plain"),
        },
    )
    assert attachment.status_code == 201
    attachment_url = url + f"attachments/{attachment.json()['id']}/"
    download = client.get(attachment_url + "download/")
    assert download.status_code == 200
    assert b"".join(download.streaming_content) == b"Result confirmed"
    assert download["Cache-Control"] == "private, no-store"
    item = client.post(url + "checklist/", {"title": "Validate"})
    assert item.status_code == 201
    assert client.post(url + "done/").status_code == 400
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    for action, payload in [
        ("start", {}),
        ("wait", {"justification": "Waiting"}),
        ("start", {}),
        ("block", {"justification": "Impediment"}),
        ("start", {}),
    ]:
        assert client.post(url + action + "/", payload).status_code == 200
    assert client.post(url + f"checklist/{item.json()['id']}/toggle/").status_code == 200
    assert client.post(url + "done/").status_code == 200
    assert client.delete(attachment_url).status_code == 400
    assert client.post(url + "reopen/", {"justification": "New review"}).status_code == 200
    assert client.delete(attachment_url).status_code == 204
    assert client.get(attachment_url + "download/").status_code == 404
    assert client.post(url + "cancel/", {"justification": "Superseded"}).status_code == 200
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
    assert client.post(url + "return-to-pool/", {"justification": "Reallocation"}).status_code == 200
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
            "title": "Delivery",
            "description": "Project via API",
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
    task = create_task(actor=admin, title="Delivery", project=project, assignee=admin)
    before = project.activities.count()
    assert client.post(url + "complete/").status_code == 400
    assert project.activities.count() == before
    assert client.post(url + "pause/", {"justification": "Replanning"}).status_code == 200
    assert client.post(f"/api/v1/tasks/{task.pk}/start/").status_code == 400
    plan_execution(project=project)
    assert client.post(url + "activate/").status_code == 200
    assert client.post(f"/api/v1/tasks/{task.pk}/done/").status_code == 200
    assert client.post(url + "complete/").status_code == 200
    project.refresh_from_db()
    assert project.status == ProjectStatus.COMPLETED
    assert client.post(f"/api/v1/tasks/{task.pk}/reopen/", {"justification": "Try again"}).status_code == 400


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
        create_task(actor=manager, title="Outside the unit", unit=unit, assignee=foreign)
    task = create_task(actor=manager, title="Inside the unit", unit=unit, assignee=manager)
    with pytest.raises(ValidationError, match="assignee"):
        assign_task(actor=manager, task=task, assignee=foreign, reason="Reallocation")
    choices = set(TaskAssignmentForm(task=task).fields["assignee"].queryset)
    assert {manager, local} <= choices and foreign not in choices
    assert assign_task(actor=manager, task=task, assignee=local, reason="Reallocation").assignee == local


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
        title="Pickers",
        description="Pickers",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    managers = set(ProjectForm(instance=project, actor=manager).fields["manager"].queryset)
    assert manager in managers and foreign not in managers and roleless not in managers
    members = set(ProjectMemberForm().fields["user"].queryset)
    assert {manager, foreign} <= members and roleless not in members
    # Members work project tasks: a reader could never be assigned one.
    assert user_factory(role=Role.VIEWER, unit=unit) not in set(ProjectMemberForm().fields["user"].queryset)


def test_new_pool_policy_form_accepts_scope_and_requirement(client, unit, user_factory):
    from core.models import AccessRole
    from work.models import TaskPoolPolicy

    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    client.force_login(admin)
    url = reverse("management:pool-policy-create")
    page = client.get(url).content.decode()
    assert 'name="required_role" disabled' not in page and 'disabled name="required_role"' not in page
    role = AccessRole.objects.get(code=Role.SERVICE_ARCHITECT)
    missing = client.post(url, {"unit": unit.pk, "self_claim_enabled": "on"})
    assert "work_pool_exact_requirement" not in missing.content.decode()
    response = client.post(url, {"unit": unit.pk, "required_role": role.pk, "self_claim_enabled": "on"})
    assert response.status_code == 302
    assert TaskPoolPolicy.objects.get(unit=unit, required_role=role).self_claim_enabled


def test_project_lead_must_manage_projects_and_picker_shows_names(client, unit, user_factory):
    from datetime import timedelta

    from django.core.exceptions import ValidationError
    from django.utils import timezone

    from work.services import create_project

    manager, auditor = user_factory(role=Role.PROJECT_MANAGER), user_factory(role=Role.EDITOR)
    for user, (first, last) in ((manager, ("Pat", "Lead")), (auditor, ("Aud", "Itor"))):
        user.first_name, user.last_name = first, last
        user.save(update_fields=["first_name", "last_name"])
    values = {
        "code": "LEAD",
        "title": "Lead check",
        "description": "Scope",
        "unit": unit,
        "planned_start": timezone.localdate(),
        "planned_end": timezone.localdate() + timedelta(days=10),
    }
    with pytest.raises(ValidationError, match="needs access to projects"):
        create_project(actor=manager, manager=auditor, **values)
    client.force_login(manager)
    response = client.get(reverse("management:project-create"))
    page = response.content.decode()
    assert "Pat Lead" in page and "Aud Itor" not in page
    # Whoever registers the project is offered as its lead.
    assert response.context["form"]["manager"].value() == manager.pk


def test_assignee_picker_only_offers_people_meeting_the_requirement(unit, user_factory):
    from work.permissions import task_assignee_queryset

    admin = user_factory(role=Role.ADMIN)
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    grant_work_management(admin)
    grant_work_management(architect, unit=unit)
    grant_work_management(reader, unit=unit)
    role = architect.role_assignments.get(role=Role.SERVICE_ARCHITECT).role
    task = create_task(actor=admin, title="Pool review", unit=unit, required_role=role)
    offered = set(task_assignee_queryset(task))
    assert architect in offered and reader not in offered


def test_eligible_person_learns_why_a_pool_task_cannot_be_claimed(client, unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(admin)
    grant_work_management(architect, unit=unit)
    role = architect.role_assignments.get(role=Role.SERVICE_ARCHITECT).role
    task = create_task(actor=admin, title="Pool review", unit=unit, required_role=role)
    client.force_login(architect)
    page = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "no task pool policy allows taking on tasks" in page


def test_new_task_action_only_shows_to_people_who_can_create(client, user_factory):
    reader = user_factory(role=Role.VIEWER)
    client.force_login(reader)
    page = client.get(reverse("management:task-list")).content.decode()
    assert reverse("management:task-create") not in page
    manager = user_factory(role=Role.PROJECT_MANAGER)
    client.force_login(manager)
    assert reverse("management:task-create") in client.get(reverse("management:task-list")).content.decode()


def _module_pool_task(unit, role=None, capability=None):
    from work.models import Task, TaskOrigin

    return Task.objects.create(
        title="Module work",
        unit=unit,
        required_role=role,
        required_capability_id=capability,
        origin=TaskOrigin.MODULE,
        source_managed=True,
        source_key=f"test:pool:{capability or role.pk}",
    )


@pytest.mark.parametrize("requirement_kind", ["role", "capability"])
def test_pool_policy_edit_action_names_the_available_requirement(
    client, unit, user_factory, requirement_kind
):
    from core.models import AccessRole, Capability
    from tests.support.frontend import Elements
    from work.services import configure_pool_policy

    manager = user_factory(role=Role.VIEWER)
    grant_work_management(manager, unit=unit)
    requirement = (
        AccessRole.objects.get(code=Role.SERVICE_ARCHITECT)
        if requirement_kind == "role"
        else Capability.objects.get(code="governance.planning.update")
    )
    policy = configure_pool_policy(actor=manager, unit=unit, **{f"required_{requirement_kind}": requirement})
    client.force_login(manager)
    response = client.get(reverse("management:pool-policy-list"))
    assert response.status_code == 200
    edit = reverse("management:pool-policy-edit", args=[policy.pk])
    links = [
        attrs
        for tag, attrs in Elements(response.text).elements
        if tag == "a" and attrs.get("href", "").startswith(edit)
    ]
    assert len(links) == 1
    assert requirement.display_name in links[0]["aria-label"]
    assert str(unit) in links[0]["aria-label"]


def test_administrator_lists_and_edits_pool_policies(client, unit, other_unit, user_factory):
    from core.models import AccessRole
    from work.models import TaskPoolPolicy
    from work.services import configure_pool_policy

    manager = user_factory(role=Role.VIEWER)
    grant_work_management(manager, unit=unit)
    role = AccessRole.objects.get(code=Role.SERVICE_ARCHITECT)
    policy = configure_pool_policy(actor=manager, unit=unit, required_role=role)
    _module_pool_task(other_unit, capability="governance.planning.update")
    # The Administrator holds configuration only: the settings permission opens the pools.
    administrator = user_factory(role=Role.ADMIN)
    client.force_login(administrator)
    assert reverse("management:pool-policy-list") in client.get(reverse("management:settings-overview")).text
    listing = client.get(reverse("management:pool-policy-list"))
    assert listing.status_code == 200 and policy in listing.context["page"]
    assert [pool["unit"] for pool in listing.context["unconfigured_pools"]] == [other_unit.code]
    page = client.get(reverse("management:pool-policy-create"))
    assert set(page.context["form"].fields["unit"].queryset) >= {unit, other_unit}
    edit = reverse("management:pool-policy-edit", args=[policy.pk])
    assert client.get(edit).status_code == 200
    assert client.post(edit, {"self_claim_enabled": "on"}).status_code == 302
    policy.refresh_from_db()
    assert policy.self_claim_enabled and policy.configured_by == administrator
    created = client.post(
        reverse("management:pool-policy-create"),
        {"unit": other_unit.pk, "required_role": role.pk, "self_claim_enabled": "on"},
    )
    assert created.status_code == 302 and TaskPoolPolicy.objects.filter(unit=other_unit).exists()
    # A reader gets in nowhere; a task manager of another unit cannot edit this unit's policy.
    client.force_login(user_factory(role=Role.VIEWER))
    assert client.get(reverse("management:pool-policy-list")).status_code == 403
    assert client.get(edit).status_code == 403
    other_manager = user_factory(role=Role.VIEWER)
    grant_work_management(other_manager, unit=other_unit)
    client.force_login(other_manager)
    assert client.get(reverse("management:pool-policy-list")).status_code == 200
    assert client.get(edit).status_code == 403


def test_waiting_pool_warning_follows_analysis_scope(client, unit, other_unit, user_factory):
    from core.models import AccessRole

    client.force_login(user_factory(role=Role.PROJECT_MANAGER))
    _module_pool_task(unit, role=AccessRole.objects.get(code=Role.VIEWER))
    _module_pool_task(other_unit, capability="governance.planning.update")

    listing = client.get(reverse("management:pool-policy-list"), {"scope_unit": unit.pk, "scope_mode": "own"})
    assert listing.status_code == 200
    [pool] = listing.context["unconfigured_pools"]
    assert (pool["unit"], pool["total"]) == (unit.code, 1)


def test_pool_policy_shortcut_prechecks_self_claim_and_the_row_waits_while_closed(client, unit, user_factory):
    from core.models import AccessRole
    from work.models import TaskPoolPolicy

    manager = user_factory(role=Role.VIEWER)
    grant_work_management(manager, unit=unit)
    role = AccessRole.objects.get(code=Role.SERVICE_ARCHITECT)
    _module_pool_task(unit, role=role)
    client.force_login(manager)
    listing = reverse("management:pool-policy-list")
    first = client.get(listing)
    [pool] = first.context["unconfigured_pools"]
    assert "without a pool policy" in first.content.decode()
    shortcut = client.get(pool["create_url"])
    assert shortcut.context["form"]["self_claim_enabled"].value() is True
    assert "checked" in str(shortcut.context["form"]["self_claim_enabled"])
    # The manager's plain "new policy" form stays closed by default.
    plain = client.get(reverse("management:pool-policy-create"))
    assert not plain.context["form"]["self_claim_enabled"].value()
    # A policy that leaves the pool closed does not settle it: the row stays, now editing that policy.
    client.post(pool["create_url"], {"unit": unit.pk, "required_role": role.pk})
    assert not TaskPoolPolicy.objects.get(unit=unit, required_role=role).self_claim_enabled
    row = client.get(listing)
    [waiting] = row.context["unconfigured_pools"]
    # It is not "without a policy": the policy exists and keeps the pool closed.
    assert "pool closed by its policy" in row.content.decode()
    assert "without a pool policy" not in row.content.decode()
    policy = TaskPoolPolicy.objects.get(unit=unit, required_role=role)
    assert waiting["edit_url"] == reverse("management:pool-policy-edit", args=[policy.pk])
    client.post(waiting["edit_url"], {"self_claim_enabled": "on"})
    assert not client.get(listing).context["unconfigured_pools"]


def test_closed_pool_messages_name_the_pool_and_who_configures_it(client, unit, user_factory):
    from core.models import AccessRole

    admin = user_factory(role=Role.ADMIN)
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(admin)
    grant_work_management(architect, unit=unit)
    role = architect.role_assignments.get(role=Role.SERVICE_ARCHITECT).role
    task = create_task(actor=admin, title="Pool review", unit=unit, required_role=role)
    client.force_login(architect)
    label = f"{unit.code} · {AccessRole.objects.get(code=Role.SERVICE_ARCHITECT).display_name}"
    listing = " ".join(client.get(reverse("management:task-list"), {"tab": "pools"}).content.decode().split())
    assert f"({label})" in listing
    assert "a task manager of the unit or an administrator (Settings → Task pool policies)" in listing
    detail = " ".join(client.get(reverse("management:task-detail", args=[task.pk])).content.decode().split())
    assert f"in the pool {label}" in detail
    assert "an administrator under Settings → Task pool policies" in detail


def test_execute_only_assignee_completes_checklist_comments_and_finishes(client, unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from core.models import AccessRole, Capability, RoleAssignment
    from work.services import (
        add_checklist_item,
        add_comment,
        toggle_checklist_item,
        transition_task,
    )

    manager = user_factory(role=None)
    grant_work_management(manager, unit=unit)
    role = AccessRole.objects.create(code="TASK_EXECUTOR", name="Task executor")
    role.capabilities.add(
        *Capability.objects.filter(code__in={"management.tasks.read", "management.tasks.execute"})
    )
    executor, bystander = user_factory(role=None), user_factory(role=None)
    for person in (executor, bystander):
        RoleAssignment.objects.create(user=person, role=role, unit=unit)
    task = create_task(actor=manager, title="Executor work", unit=unit, assignee=executor)
    done_item = add_checklist_item(actor=manager, task=task, title="Do it")
    skipped_item = add_checklist_item(actor=manager, task=task, title="Skip it")

    with pytest.raises(PermissionDenied):
        toggle_checklist_item(actor=bystander, item=done_item)
    with pytest.raises(PermissionDenied):
        add_comment(actor=bystander, task=task, body="Not my task")

    task = transition_task(actor=executor, task=task, action="start")
    client.force_login(executor)
    detail = reverse("management:task-detail", args=[task.pk])
    applicability = reverse("management:task-checklist-not-applicable", args=[task.pk, skipped_item.pk])
    page = client.get(detail).text
    assert reverse("management:task-checklist-toggle", args=[task.pk, done_item.pk]) in page
    assert reverse("management:task-checklist-remove", args=[task.pk, done_item.pk]) not in page
    assert reverse("management:task-comment", args=[task.pk]) in page
    assert applicability in page
    toggle_checklist_item(actor=executor, item=done_item)
    page = client.post(applicability, {"reason": "Not needed"}, follow=True)
    assert applicability in page.text and 'name="restore" value="1"' in page.text
    skipped_item.refresh_from_db()
    assert skipped_item.not_applicable
    assert client.post(applicability, {"restore": "1"}).status_code == 302
    skipped_item.refresh_from_db()
    assert not skipped_item.not_applicable
    assert client.post(applicability, {"reason": "Still not needed"}).status_code == 302
    add_comment(actor=executor, task=task, body="Done and checked")
    with pytest.raises(PermissionDenied):
        add_checklist_item(actor=executor, task=task, title="Executors don't plan")
    task = transition_task(actor=executor, task=task, action="done")
    assert task.status == "DONE"


def test_a_task_outside_projects_lists_its_moves_with_reasons(client, unit, user_factory):
    from work.services import add_checklist_item

    owner = user_factory(role=None)
    grant_work_management(owner, unit=unit)
    task = create_task(actor=owner, title="Local work", unit=unit, assignee=owner)
    add_checklist_item(actor=owner, task=task, title="Check")
    client.force_login(owner)
    moves = {
        move["target_status"]: move for move in client.get(f"/api/v1/tasks/{task.pk}/").json()["transitions"]
    }
    assert moves["IN_PROGRESS"]["allowed"] and not moves["IN_PROGRESS"]["reason_required"]
    assert not moves["DONE"]["allowed"] and moves["DONE"]["reason"] == gettext(
        "Complete all items in the checklist."
    )
    assert moves["BLOCKED"]["reason_required"] and "TODO" not in moves  # its current status
    task.refresh_from_db()
    assert task.status == "TODO"  # trying the moves changed nothing


def test_an_edit_by_someone_who_cannot_edit_is_refused_before_its_data_is_checked(client, unit, user_factory):
    from work.models import TaskFollower

    owner = user_factory(role=None)
    grant_work_management(owner, unit=unit)
    task = create_task(actor=owner, title="Owned work", unit=unit, assignee=owner)
    reader = user_factory(role=Role.VIEWER)
    TaskFollower.objects.create(task=task, user=reader)  # following lets the reader see the task
    client.force_login(reader)
    assert client.get(f"/api/v1/tasks/{task.pk}/").status_code == 200
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/", {"due_date": "not a date"}, content_type="application/json"
    )
    assert response.status_code == 403
    client.force_login(owner)
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/", {"due_date": "not a date"}, content_type="application/json"
    )
    assert response.status_code == 400
