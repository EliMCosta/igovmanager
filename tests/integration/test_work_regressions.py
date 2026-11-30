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


def test_personal_task_export_ignores_global_analysis_scope(client, unit, other_unit, user_factory):
    from core.unit_scope import parse_scope
    from governance.models import ExportFormat, ExportRequest
    from governance.services.exports import generate_export, request_export

    owner = user_factory(role=Role.ADMIN)
    grant_work_management(owner)
    in_unit = create_task(actor=owner, title="Task in unit A", unit=unit, assignee=owner)
    in_other = create_task(actor=owner, title="Task in unit B", unit=other_unit, assignee=owner)
    scope, _ = parse_scope(owner, {"scope_unit": str(unit.pk), "scope_mode": "own"})
    export, _ = request_export(
        actor=owner,
        format=ExportFormat.CSV,
        resource="TASKS",
        scope=scope,
        filters={"tab": "mine", "view": "list"},
    )
    content = bytes(generate_export(export).content).decode("utf-8-sig")
    assert in_unit.title in content and in_other.title in content
    assert export.parameters["analysis_scope"]["unit_id"] == "all"
    assert export.parameters["analysis_scope"]["label"] == "All units in my scope"

    client.force_login(owner)
    action = f"{reverse('management:export-create', args=['CSV'])}?scope_unit={unit.pk}&scope_mode=own"
    response = client.post(
        action,
        {
            "resource": "TASKS",
            "tab": "mine",
            "view": "list",
            "personal_unit": other_unit.pk,
            "personal_mode": "own",
        },
    )
    assert response.status_code == 302
    narrowed = ExportRequest.objects.exclude(pk=export.pk).get()
    assert narrowed.parameters["analysis_scope"]["unit_ids"] == [str(other_unit.pk)]
    assert narrowed.parameters["analysis_scope"]["mode"] == "own"
    narrowed_content = bytes(generate_export(narrowed).content).decode("utf-8-sig")
    assert in_other.title in narrowed_content and in_unit.title not in narrowed_content
    assert f"Analysis scope</strong>: {other_unit.code} only" in client.get(response.url).text


@pytest.mark.parametrize("legacy", [False, True])
def test_following_export_uses_source_authorization_across_units(
    client, unit, other_unit, user_factory, legacy
):
    from core.unit_scope import parse_scope
    from governance.models import ExportFormat, ExportRequest
    from governance.services.exports import generate_export, regeneration_scope, request_export
    from tests.support.risk_governance import create_risk
    from work.models import Task
    from work.services import follow_task

    follower = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(follower)
    assignee = user_factory(role=None)
    grant_work_management(assignee)
    risk = create_risk(other_unit, follower)
    task = create_task(
        actor=follower, title="Follow risk in another unit", unit=other_unit, assignee=assignee
    )
    Task.objects.filter(pk=task.pk).update(
        source_managed=True, source_type="governance.governancerisk", source_object_id=str(risk.pk)
    )
    follow_task(actor=follower, task=task)

    filters = {
        "tab": "following",
        "view": "list",
        "personal_unit": str(other_unit.pk),
        "personal_mode": "own",
    }
    global_scope = {"scope_unit": str(unit.pk), "scope_mode": "own"}
    client.force_login(follower)
    response = client.get(reverse("management:task-list"), {**filters, **global_scope})
    assert [row.pk for row in response.context["page"]] == [task.pk]

    if legacy:
        export = ExportRequest.objects.create(
            requested_by=follower,
            resource="TASKS",
            format=ExportFormat.CSV,
            parameters={
                "filters": filters,
                "analysis_scope": {"unit_id": str(unit.pk), "unit_ids": [str(unit.pk)], "mode": "own"},
            },
        )
    else:
        scope, _ = parse_scope(follower, global_scope)
        export, _ = request_export(
            actor=follower, resource="TASKS", format=ExportFormat.CSV, scope=scope, filters=filters
        )
    assert regeneration_scope(export, follower).unit_id == str(other_unit.pk)
    generated = generate_export(ExportRequest.objects.get(pk=export.pk))
    assert generated.parameters["exported_ids"] == [str(task.pk)]
    assert generated.parameters["analysis_scope"]["label"] == f"{other_unit.code} only"


def test_closed_pool_banner_honors_analysis_unit_scope(client, unit, other_unit, user_factory):
    from core.models import AccessRole

    manager = user_factory(role=Role.ADMIN)
    grant_work_management(manager)
    role = AccessRole.objects.get(code=Role.PROJECT_MANAGER)
    worker = user_factory(role=Role.PROJECT_MANAGER)
    create_task(actor=manager, title="Pool A", unit=unit, required_role=role)
    create_task(actor=manager, title="Pool B", unit=other_unit, required_role=role)
    client.force_login(worker)
    response = client.get(
        reverse("management:task-list"),
        {"tab": "pools", "scope_unit": str(unit.pk), "scope_mode": "own"},
    )
    assert response.status_code == 200
    assert response.context["closed_pool_count"] == 1
    assert unit.code in response.context["closed_pools"]
    assert other_unit.code not in response.context["closed_pools"]


def test_saved_filters_and_header_links_preserve_context_and_chips(client, unit, other_unit, user_factory):
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from work.models import SavedTaskFilter, TaskPoolPolicy
    from work.services import configure_pool_policy

    manager = user_factory(role=Role.ADMIN)
    grant_work_management(manager)
    RoleAssignment.objects.create(user=manager, role=AccessRole.objects.get(code=Role.CONTRACT_MANAGER))
    alpha = create_task(actor=manager, title="Alpha docs", unit=unit, assignee=manager, priority="HIGH")
    create_task(actor=manager, title="Beta docs", unit=other_unit, assignee=manager, priority="URGENT")
    client.force_login(manager)

    # Saved filter save/click/delete preserve tab, view and scope_unit.
    list_url = reverse("management:task-list")
    current = f"{list_url}?tab=managed&view=list&query=title+~+docs&scope_unit={unit.pk}&scope_mode=own"
    save_response = client.post(
        reverse("management:task-filter-save"),
        {"name": "Docs", "query": "title ~ docs", "next": current},
    )
    assert save_response.status_code == 302
    assert save_response.url.startswith(current)
    saved = SavedTaskFilter.objects.get(owner=manager, name="Docs")

    import re
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    managed = client.get(
        list_url,
        {"tab": "managed", "view": "list", "scope_unit": str(unit.pk), "scope_mode": "own"},
    )
    html = managed.content.decode()
    saved_link = re.search(r'<a href="([^"]+)"[^>]*>Docs</a>', html)
    assert saved_link is not None
    saved_params = parse_qs(urlsplit(unescape(saved_link.group(1))).query)
    assert saved_params["tab"] == ["managed"]
    assert saved_params["view"] == ["list"]
    assert saved_params["query"] == ["title ~ docs"]
    assert saved_params["scope_unit"] == [str(unit.pk)]
    assert f"{reverse('management:routine-list')}?scope_unit={unit.pk}" in html
    assert f"{reverse('management:flow-run-list')}?scope_unit={unit.pk}" in html

    personal = client.get(
        list_url, {"tab": "mine", "view": "list", "personal_unit": str(unit.pk), "personal_mode": "own"}
    )
    saved_link = re.search(r'<a href="([^"]+)"[^>]*>Docs</a>', personal.text)
    assert saved_link is not None
    filtered = client.get(unescape(saved_link.group(1)))
    assert filtered.context["personal_scope"].mode == "own"
    assert [task.pk for task in filtered.context["page"]] == [alpha.pk]

    delete_response = client.post(
        reverse("management:task-filter-delete", args=[saved.pk]),
        {"next": current},
    )
    assert delete_response.status_code == 302
    assert delete_response.url.startswith(current)

    # Personal unit filter renders its own chip; multi-select filters render all server-side chips.
    personal = client.get(
        list_url,
        {"tab": "mine", "personal_unit": str(unit.pk), "priority": ["HIGH", "URGENT"]},
    )
    personal_html = personal.content.decode()
    assert 'data-filter-param="personal_unit"' in personal_html
    assert personal_html.count('data-filter-param="priority"') == 2

    # Routine executor without create permission still sees the Routines button.
    executor_role = AccessRole.objects.create(code="ROUTINE_EXEC", name="Routine executor", active=True)
    executor_role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                f"{CapabilityCode.TASKS_MANAGE[:-7]}.read",
                f"{CapabilityCode.TASKS_MANAGE[:-7]}.execute",
            ]
        )
    )
    executor = user_factory(role=None)
    RoleAssignment.objects.create(user=executor, role=executor_role, unit=unit)
    client.force_login(executor)
    assert reverse("management:routine-list") in client.get(list_url).content.decode()

    # pool_policy_list honors claim even with a trailing empty value.
    configure_pool_policy(
        actor=manager,
        unit=unit,
        required_role=AccessRole.objects.get(code=Role.PROJECT_MANAGER),
        self_claim_enabled=True,
    )
    configure_pool_policy(
        actor=manager,
        unit=other_unit,
        required_role=AccessRole.objects.get(code=Role.PROJECT_MANAGER),
        self_claim_enabled=False,
    )
    client.force_login(manager)
    policies = client.get(reverse("management:pool-policy-list"), {"claim": ["open", ""]})
    assert list(policies.context["page"]) == list(TaskPoolPolicy.objects.filter(self_claim_enabled=True))


def test_task_detail_sidebar_and_attachments_edge_cases(client, unit, user_factory, tmp_path, settings):
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from work.models import Task
    from work.services import add_attachment, add_comment, configure_pool_policy, remove_attachment

    settings.PRIVATE_MEDIA_ROOT = tmp_path
    manager = user_factory(role=Role.ADMIN)
    grant_work_management(manager)
    role = AccessRole.objects.create(code="POOL_CLAIMER", name="Pool claimer", active=True)
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                f"{CapabilityCode.TASKS_MANAGE[:-7]}.read",
                f"{CapabilityCode.TASKS_MANAGE[:-7]}.assign",
            ]
        )
    )
    configure_pool_policy(actor=manager, unit=unit, required_role=role, self_claim_enabled=True)
    worker = user_factory(role=None)
    RoleAssignment.objects.create(user=worker, role=role, unit=unit)
    pool_task = create_task(actor=manager, title="Claimable pool task", unit=unit, required_role=role)

    # A claim-only user gets Claim in Next Action, not an empty Actions sidebar card.
    client.force_login(worker)
    detail = client.get(reverse("management:task-detail", args=[pool_task.pk]))
    assert detail.status_code == 200
    assert detail.context["can_claim"]
    assert not detail.context["has_sidebar_actions"]
    assert "panel task-actions" not in detail.content.decode()

    # Withdrawn-only task-level attachments show the empty message instead of a blank list.
    owned = create_task(actor=manager, title="Withdrawn attachment", unit=unit, assignee=manager)
    attachment = add_attachment(
        actor=manager,
        task=owned,
        upload=SimpleUploadedFile("proof.txt", b"proof", content_type="text/plain"),
    )
    remove_attachment(actor=manager, attachment=attachment)
    client.force_login(manager)
    owned_detail = client.get(reverse("management:task-detail", args=[owned.pk]))
    assert owned_detail.context["task_level_attachments"] == []
    assert "No attachments." in owned_detail.content.decode()

    # Source-managed tasks hide comment attachment upload alongside task-level attachments.
    add_comment(actor=manager, task=owned, body="Status note")
    Task.objects.filter(pk=owned.pk).update(source_managed=True, source_type="governance.risk")
    source_detail = client.get(reverse("management:task-detail", args=[owned.pk]))
    assert source_detail.context["task"].completion_managed_by_source
    assert not any(c.can_attach for c in source_detail.context["task"].comments.all())
