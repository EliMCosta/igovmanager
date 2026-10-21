from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, ModuleConfiguration, Notification, Role, RoleAssignment
from tests.support.client import without_analysis, without_analysis_html
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work.forms import TaskForm
from work.models import ManagementMembership, Program, ProjectMember
from work.permissions import (
    can_view_project_detail,
    can_view_task,
    project_queryset_for_user,
    task_queryset_for_user,
)
from work.project_services import can_decide_change, change_deciders, decide_change, save_resource
from work.services import create_task, transition_project

pytestmark = pytest.mark.django_db
project_setup = _fixture_project_setup


def change_request(actor, project):
    return save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Scope request",
            "justification": "Need",
            "scope_impact": "Small",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Revised scope",
        },
    )


@pytest.mark.parametrize("decision", ["requested", "rejected", "cancelled"])
def test_change_notifications_link_to_accessible_records(project_setup, user_factory, client, decision):
    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    change = change_request(member, project)
    if decision == "requested":
        recipient, key = actor, f"work:change:{change.pk}:requested:{actor.pk}"
    else:
        if decision == "rejected":
            decide_change(actor=actor, change=change, approve=False, justification="No budget")
        else:
            transition_project(actor=actor, project=project, target_status="CANCELLED", justification="End")
        recipient, key = member, f"work:change:{change.pk}:decided"
    notification = Notification.objects.get(recipient=recipient, dedup_key=key)
    assert notification.link == reverse("management:project-records", args=[project.pk, "changes"])
    assert f"{project.code} · {project.title}" in notification.message
    client.force_login(recipient)
    response = client.get(notification.link)
    assert response.status_code == 200
    assert change.title in response.content.decode()
    legacy = client.get(reverse("management:project-workspace", args=[project.pk, "changes"]))
    assert legacy.status_code == 302
    assert without_analysis(legacy.url) == notification.link


@pytest.mark.parametrize("api", [False, True])
@pytest.mark.parametrize("approve", [False, True])
def test_nonmember_approver_can_review_and_decide_only_changes(
    project_setup, user_factory, client, api, approve
):
    actor, project = project_setup
    save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "Need", "scope": "Original", "sponsor": "Board", "success_criteria": "OK"},
    )
    role = AccessRole.objects.create(code="RECORD_APPROVER", name="Approver")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.approve"])
    )
    approver = user_factory(role=role)
    change = change_request(actor, project)
    assert can_decide_change(approver, change)
    assert approver in change_deciders(change)
    assert not can_view_project_detail(approver, project)
    client.force_login(approver)
    base = f"/api/v1/portfolio/projects/{project.pk}/"
    records_url = (
        base + "changes/" if api else reverse("management:project-records", args=[project.pk, "changes"])
    )
    response = client.get(records_url)
    assert response.status_code == 200
    assert change.title in response.content.decode()
    if not api:
        html = without_analysis_html(response.content.decode())
        assert 'value="approve"' in html
        assert "data-project-tabs" not in html
    assert client.get(reverse("management:project-workspace", args=[project.pk, "work"])).status_code == 404
    assert client.get(reverse("management:project-records", args=[project.pk, "costs"])).status_code == 404
    assert client.get(base + "costs/").status_code == 403
    if api:
        response = client.post(
            base + f"changes/{change.pk}/decide/",
            {"approve": approve, "justification": "Reviewed"},
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
    else:
        response = client.post(
            reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
            {"action": "approve" if approve else "reject", "justification": "Reviewed"},
        )
        assert response.status_code == 302
        assert without_analysis(response.url) == records_url
    change.refresh_from_db()
    assert change.state == ("APPROVED" if approve else "REJECTED")
    project.charter.refresh_from_db()
    assert project.charter.scope == ("Revised scope" if approve else "Original")
    # Revoking approval removes the exception; project read alone never grants record access.
    role.capabilities.remove(Capability.objects.get(code="portfolio.projects.approve"))
    assert client.get(records_url).status_code == (403 if api else 404)


def test_program_manager_reads_the_program_projects_but_creates_no_tasks_in_them(
    project_setup, user_factory, client
):
    actor, project = project_setup
    task = task_for(actor, project, "Team task")
    reader_role = AccessRole.objects.create(code="PROGRAM_READER", name="Program reader")
    reader_role.capabilities.add(
        *Capability.objects.filter(
            code__in=["portfolio.projects.read", "management.tasks.read", "portfolio.programs.read"]
        )
    )
    overseer = user_factory(role=reader_role)
    manager = user_factory(role=Role.PROJECT_MANAGER)
    detail = reverse("management:project-detail", args=[project.pk])
    assert not can_view_project_detail(overseer, project)

    today = timezone.localdate()
    for person in (overseer, manager):
        program = Program.objects.create(
            code=f"PRG-{person.pk}",
            title="Program",
            description="Grouped work",
            objective="Deliver",
            manager=person,
            created_by=person,
            planned_start=today,
            planned_end=today + timedelta(days=90),
        )
        ManagementMembership.objects.create(program=program, project=project, created_by=person)

    # The program's manager reads the project and its tasks, on the page and the API.
    assert can_view_project_detail(overseer, project) and can_view_task(overseer, task)
    assert project in project_queryset_for_user(overseer, detail=True)
    assert project not in project_queryset_for_user(overseer, participant=True)
    assert task in task_queryset_for_user(overseer)
    client.force_login(overseer)
    assert client.get(detail).context["detailed"]
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/").status_code == 200

    # Creating its tasks stays with who works in it, even holding task creation.
    with pytest.raises(PermissionDenied):
        create_task(actor=manager, project=project, assignee=manager, title="Program task")
    client.force_login(manager)
    assert client.get(reverse("management:project-task-create", args=[project.pk])).status_code == 403
    assert project not in TaskForm(actor=manager).fields["project"].queryset
    response = client.post(
        "/api/v1/tasks/",
        {"title": "Program task", "project": str(project.pk), "assignee": manager.pk},
        content_type="application/json",
    )
    assert response.status_code in {400, 403}
    assert not project.tasks.filter(title="Program task").exists()

    # With programs switched off, the link gives nothing.
    ModuleConfiguration.objects.create(disabled_keys=["ppm"])
    assert not can_view_project_detail(overseer, project)
    assert task not in task_queryset_for_user(overseer)


def test_approver_in_other_unit_cannot_read_or_decide_changes(project_setup, user_factory, client, unit):
    actor, project = project_setup
    role = AccessRole.objects.create(code="OTHER_APPROVER", name="Other unit approver")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.approve"])
    )
    approver = user_factory(role=role, unit=unit)
    change = change_request(actor, project)
    client.force_login(approver)
    assert not can_decide_change(approver, change)
    assert client.get(reverse("management:project-records", args=[project.pk, "changes"])).status_code == 404
    response = client.post(
        reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
        {"action": "reject", "justification": "Outside scope"},
    )
    assert response.status_code == 404
    change.refresh_from_db()
    assert change.state == "PENDING"


def test_cost_edit_and_totals_follow_delivery_visibility(project_setup, client, unit):
    actor, project = project_setup
    membership = project.memberships.get(user=actor)
    membership.unit = unit
    membership.save()
    costs = []
    for title, delivery_unit, estimated, actual in [
        ("Visible licenses", unit, "100.12", "40.50"),
        ("Confidential licenses", None, "9173.12", "2314.50"),
    ]:
        package = task_for(actor, project, title, structure_type="PACKAGE", unit=delivery_unit)
        costs.append(
            save_resource(
                actor=actor,
                project=project,
                kind="costs",
                values={
                    "delivery": package,
                    "description": title,
                    "estimated": Decimal(estimated),
                    "actual": Decimal(actual),
                },
            )
        )
    visible, hidden = costs
    actor.role_assignments.get().role.capabilities.set(
        Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.update"])
    )
    role = AccessRole.objects.create(code="UNIT_TASK_READER", name="Unit task reader")
    role.capabilities.add(Capability.objects.get(code="management.tasks.read"))
    assignment = RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    assert can_view_task(actor, visible.delivery)
    assert not can_view_task(actor, hidden.delivery)
    client.force_login(actor)
    edit_url = reverse("management:project-resource-edit", args=[project.pk, "costs", hidden.pk])
    assert client.get(edit_url).status_code == 404
    assert (
        client.post(edit_url, {"description": "Changed", "delivery": visible.delivery_id}).status_code == 404
    )
    hidden.refresh_from_db()
    assert hidden.description == "Confidential licenses"
    response = client.get(reverse("management:project-resource-edit", args=[project.pk, "costs", visible.pk]))
    assert response.status_code == 200
    assert response.context["form"].initial["estimated"] == Decimal("100.12")
    url = reverse("management:project-workspace", args=[project.pk, "management"])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["cost_totals"] == {"estimated": Decimal("100.12"), "actual": Decimal("40.50")}
    assignment.delete()
    response = client.get(url)
    assert response.context["cost_totals"] == {"estimated": 0, "actual": 0}


def test_task_assignment_notification_names_the_project(project_setup, user_factory):
    from django.utils import timezone

    from work.services import create_task

    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    task = create_task(
        actor=actor,
        project=project,
        assignee=member,
        title="Draft the rollout plan",
        parent=project.tasks.get(title="Main delivery", structure_type="PACKAGE", parent__isnull=True),
        start_date=timezone.localdate(),
        due_date=timezone.localdate(),
    )
    notification = Notification.objects.get(
        recipient=member, dedup_key__startswith=f"work:task:{task.pk}:assigned:"
    )
    assert notification.message == f"{project.code} · {project.title} · Draft the rollout plan"
