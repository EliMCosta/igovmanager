import re
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.models import Capability, Role, RoleAssignment
from tests.support.client import without_analysis, without_analysis_html
from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import ProjectMember, TaskDependency
from work.project_services import create_baseline, decide_change, save_resource, simulate_schedule
from work.services import create_project, transition_project, transition_task, update_task

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def _hand_over_to_requester(change):
    """Changes are decided by someone other than their requester: record another requester."""
    from django.contrib.auth import get_user_model

    requester = get_user_model().objects.create(username=f"requester.{change.pk.hex[:8]}")
    type(change).objects.filter(pk=change.pk).update(created_by=requester)
    change.refresh_from_db()
    return requester


def test_change_approval_applies_concrete_scope_cost_and_preserves_baseline(project_setup):
    actor, project = project_setup
    delivery = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={
            "justification": "Need",
            "scope": "Initial scope",
            "sponsor": "Board",
            "success_criteria": "Acceptance",
        },
    )
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": "Service",
            "estimated": Decimal(100),
            "actual": Decimal(0),
        },
    )
    baseline = create_baseline(
        actor=actor, project=project, title="Original", justification="Initial approval"
    )
    snapshot = baseline.snapshot.copy()
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Expand",
            "justification": "Demand",
            "scope_impact": "Expansion",
            "schedule_impact": "No impact",
            "cost_impact": "Plus 50",
            "proposed_scope": "Expanded scope",
            "cost": cost,
            "proposed_estimated": Decimal(150),
        },
    )
    _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=True, justification="Approved")
    charter.refresh_from_db()
    cost.refresh_from_db()
    baseline.refresh_from_db()
    assert charter.scope == "Expanded scope"
    assert cost.estimated == 150
    assert baseline.snapshot == snapshot
    with pytest.raises(ValidationError):
        decide_change(actor=actor, change=change, approve=False, justification="Rejected")


def test_change_decision_notifies_requester(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Adjust scope",
            "justification": "Need",
            "scope_impact": "Small",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Revised scope",
        },
    )
    requester = _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=False, justification="No budget")
    assert Notification.objects.filter(
        recipient=requester, dedup_key=f"work:change:{change.pk}:decided"
    ).exists()


def test_project_reopen_requires_justification(project_setup):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    project.refresh_from_db()
    assert project.status == "COMPLETED"
    project = transition_project(
        actor=actor, project=project, target_status="ACTIVE", justification="Resumed due to new demand"
    )
    assert project.status == "ACTIVE"


def test_completing_project_rejects_pending_changes_and_notifies(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Broaden scope",
            "justification": "Need",
            "scope_impact": "Medium",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Expanded scope",
        },
    )
    transition_project(actor=actor, project=project, target_status="COMPLETED")
    change.refresh_from_db()
    assert change.state == "REJECTED"
    assert change.decided_by_id == actor.pk
    assert change.decision_note == gettext("Rejected automatically: the project was completed.")
    assert Notification.objects.filter(recipient=actor, dedup_key=f"work:change:{change.pk}:decided").exists()


def test_project_close_lists_every_blocker_with_its_link(project_setup, client):
    actor, project = project_setup
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "Need", "scope": "Scope", "sponsor": "Board", "success_criteria": "Done"},
    )
    milestone = task_for(actor, project, "Go-live", structure_type="MILESTONE", due_date=timezone.localdate())
    with pytest.raises(ValidationError) as error:
        transition_project(actor=actor, project=project, target_status="COMPLETED")
    # The closing term and the milestone are reported together, not one after the other.
    assert len(error.value.messages) == 2 and "Go-live" in error.value.messages[1]
    client.force_login(actor)
    html = client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    assert reverse("management:task-detail", args=[milestone.pk]) in html
    assert reverse("management:project-resource-edit", args=[project.pk, "charter", charter.pk]) in html
    assert 'aria-describedby="project-close-issues"' in html


def test_project_change_rejects_effective_end_before_start(project_setup):
    actor, project = project_setup
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor,
            project=project,
            kind="changes",
            values={
                "title": "Invalid deadline",
                "justification": "Test",
                "scope_impact": "None",
                "schedule_impact": "Delay",
                "cost_impact": "None",
                "planned_start": project.planned_end,
                "planned_end": project.planned_start,
            },
        )


def test_resource_forms_and_api_create(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    for kind in (
        "calendar",
        "charter",
        "stakeholders",
        "costs",
        "risks",
        "changes",
    ):
        assert (
            client.get(reverse("management:project-resource-create", args=[project.pk, kind])).status_code
            == 200
        )
        assert client.get(reverse("management:project-records", args=[project.pk, kind])).status_code == 200
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/stakeholders/",
        {"name": "API", "role": "User", "expectations": "Delivery"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["name"] == "API"
    response = client.post(
        reverse("management:project-resource-create", args=[project.pk, "stakeholders"]),
        {"name": "Form", "role": "User", "expectations": "Delivery"},
    )
    assert response.status_code == 302, response.content


def test_invalid_resource_forms_return_errors_and_scope_is_enforced(project_setup, client, user_factory):
    actor, project = project_setup
    client.force_login(actor)
    for kind in ("stakeholders", "costs", "risks"):
        response = client.post(
            reverse("management:project-resource-create", args=[project.pk, kind]), {"title": "Incomplete"}
        )
        assert response.status_code == 200
        assert response.context["form"].errors
    other = user_factory()
    ProjectMember.objects.create(project=project, user=other, added_by=actor)
    client.force_login(other)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/calendar/",
        {"date": timezone.localdate().isoformat(), "working": False, "label": "Improper"},
        content_type="application/json",
    )
    assert response.status_code == 403


def test_task_changes_preserve_delivery_cost_links(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Delivery with cost", structure_type="PACKAGE")
    save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": package, "description": "Service", "estimated": Decimal(100)},
    )
    with pytest.raises(ValidationError, match="cost"):
        update_task(
            actor=actor,
            task=package,
            structure_type="ACTIVITY",
            parent=project.tasks.get(title="Main delivery"),
        )


@pytest.mark.parametrize("transport", ["form", "api"])
def test_project_risk_create_and_edit_without_owner(project_setup, client, user_factory, transport):
    from work.models import ProjectRisk

    actor, project = project_setup
    other = user_factory()
    client.force_login(actor)
    values = {"title": "Delivery delay", "assessment": "High probability", "response": "Replan"}
    if transport == "form":
        values.update(probability=4, impact=5, status="OPEN")
        url = reverse("management:project-resource-create", args=[project.pk, "risks"])
        page = client.get(url)
        form = page.context["form"]
        assert "owner" not in form.fields
        assert "adjustment_reason" not in form.fields
        assert "ui-input" in form.fields["assessment"].widget.attrs["class"]
        assert "ui-select" in form.fields["institutional_risk"].widget.attrs["class"]
        assert "MANAGEMENT &gt; Risks" in without_analysis_html(page.content.decode())
        assert client.post(url, {}).context["form"].errors
        response = client.post(url, values)
        assert response.status_code == 302
    else:
        url = f"/api/v1/portfolio/projects/{project.pk}/risks/"
        response = client.post(url, values, content_type="application/json")
        assert response.status_code == 201, response.content
        assert response.json()["owner"] == actor.pk
    risk = ProjectRisk.objects.get(project=project)
    assert risk.owner == actor
    assert risk.exposure == (20 if transport == "form" else 9)
    values.update(title="Revised delay", owner=other.pk)
    if transport == "form":
        response = client.post(
            reverse("management:project-resource-edit", args=[project.pk, "risks", risk.pk]), values
        )
        assert response.status_code == 302
    else:
        response = client.patch(f"{url}{risk.pk}/", values, content_type="application/json")
        assert response.status_code == 200, response.content
        assert response.json()["owner"] == actor.pk
    risk.refresh_from_db()
    assert risk.title == "Revised delay"
    assert risk.owner_id == actor.pk


@pytest.mark.parametrize(
    "approach,role",
    [
        ("TRADITIONAL", "PROJECT_MANAGER"),
        ("SCRUM", "SCRUM_MASTER"),
        ("SCRUM", "TECHNICAL_LEAD"),
    ],
)
def test_project_risk_follows_current_manager(project_setup, user_factory, approach, role):
    from work.models import ProjectRisk
    from work.project_serializers import RECORD_SERIALIZERS

    actor, project = project_setup
    replacement = user_factory(role="ADMIN")
    product_manager = user_factory(role="ADMIN")
    project.approach, project.manager_role = approach, role
    from tests.support.planning_helpers import link_project_product

    link_project_product(project, product_manager)
    project.save()
    risk = save_resource(
        actor=actor,
        project=project,
        kind="risks",
        values={
            "title": "Delay",
            "assessment": "High",
            "response": "Mitigate",
            "owner": product_manager,
        },
    )
    assert risk.owner == actor
    project.manager = replacement
    project.save()
    risk = ProjectRisk.objects.get(pk=risk.pk)
    assert risk.owner == replacement
    assert RECORD_SERIALIZERS["risks"](risk).data["owner"] == replacement.pk


def test_project_risk_institutional_reference_permissions(project_setup, unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from tests.support.risk_governance import create_risk
    from work.project_forms import record_form

    actor, project = project_setup
    institutional = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    values = {
        "title": "Delay",
        "assessment": "High",
        "response": "Mitigate",
        "institutional_risk": institutional,
    }
    governance_assignment = RoleAssignment.objects.create(
        user=actor,
        role=Role.GOVERNANCE_MANAGER,
    )
    risk = save_resource(actor=actor, project=project, kind="risks", values=values)
    assert risk.institutional_risk == institutional
    governance_assignment.delete()
    restricted = actor
    form = record_form("risks", actor=restricted, project=project)
    assert institutional not in form.fields["institutional_risk"].queryset
    with pytest.raises(PermissionDenied, match="Organizational reference"):
        save_resource(actor=restricted, project=project, kind="risks", values=values)


@pytest.mark.parametrize("approach", ["TRADITIONAL", "SCRUM"])
def test_scope_separates_deliverables_from_schedule(project_setup, client, approach):
    actor, project = project_setup
    project.approach = approach
    project.manager_role = "SCRUM_MASTER" if approach == "SCRUM" else "PROJECT_MANAGER"
    project.save(update_fields=["approach", "manager_role"])
    delivery = update_task(
        actor=actor, task=project.tasks.get(title="Main delivery"), title="System deployed"
    )
    package = task_for(
        actor, project, "Staging environment approved", structure_type="PACKAGE", parent=delivery
    )
    activity = task_for(actor, project, "Configure environment", parent=package)
    child = task_for(actor, project, "Configure access", parent=activity)
    milestone = task_for(
        actor,
        project,
        "Staging completed",
        structure_type="MILESTONE",
        parent=package,
        due_date=timezone.localdate(),
    )
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "work"])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["scope_rows"] == []
    scope = client.get(reverse("management:project-workspace", args=[project.pk, "management"])).context[
        "scope_rows"
    ]
    execution = response.context["execution_rows"]
    assert [(row["id"], row["structure_label"]) for row in scope] == [
        (str(delivery.pk), "Delivery/Phase"),
        (str(package.pk), "Work package"),
    ]
    by_id = {row["id"]: row for row in execution}
    assert set(by_id) == {str(activity.pk), str(child.pk), str(milestone.pk)}
    assert by_id[str(activity.pk)]["structure_label"] == "Task"
    assert by_id[str(activity.pk)]["ancestors"] == ""
    assert by_id[str(activity.pk)]["depth"] == 0
    assert by_id[str(activity.pk)]["parent_title"] == package.title
    assert by_id[str(child.pk)]["structure_label"] == "Subtask"
    assert by_id[str(child.pk)]["ancestors"] == str(activity.pk)
    assert by_id[str(child.pk)]["depth"] == 1
    assert by_id[str(milestone.pk)]["structure_label"] == "Milestone"
    html = without_analysis_html(response.content.decode())
    assert 'aria-label="Work breakdown structure"' not in html
    assert activity.title in html and milestone.title in html
    eap_url = reverse("management:project-workspace", args=[project.pk, "management"])
    assert ">EAP</a>" not in html
    response = client.get(eap_url)
    assert response.status_code == 200
    eap_html = without_analysis_html(response.content.decode())
    assert 'aria-current="page" href="' + eap_url + '">Management</a>' in eap_html
    assert 'aria-label="Tasks and milestones"' not in eap_html
    eap = eap_html.split('aria-label="Work breakdown structure"')[1].split("</section>")[0]
    assert delivery.title in eap and package.title in eap
    assert activity.title not in eap and milestone.title not in eap
    edit_url = reverse("management:task-edit", args=[package.pk])
    assert edit_url in eap
    overview = client.get(reverse("management:project-detail", args=[project.pk]))
    assert overview.status_code == 200
    overview_html = without_analysis_html(overview.content.decode())
    readonly_eap = overview_html.split('aria-label="Work breakdown structure"')[1].split("</section>")[0]
    assert delivery.title in readonly_eap and package.title in readonly_eap
    assert activity.title not in readonly_eap and milestone.title not in readonly_eap
    assert "<a " not in readonly_eap and "<form" not in readonly_eap
    assert "project-scope-actions" not in readonly_eap
    assert "<h2>Tasks</h2>" not in overview_html
    gantt_url = reverse("management:project-workspace", args=[project.pk, "gantt"])
    assert f'href="{gantt_url}"' in html and ">Gantt</span></a>" in html
    # Filtering a delivery includes its entire decomposition, without changing its classification.
    response = client.get(url, {"delivery": str(delivery.pk)})
    assert response.context["scope_rows"] == []
    assert len(response.context["execution_rows"]) == 3
    response = client.get(url, {"q": delivery.title})
    assert response.context["scope_rows"] == []
    assert response.context["execution_rows"] == []


def test_scope_row_marks_delivery_by_structure_role_in_pt_and_en(project_setup, client):
    from core.models import UserIdentity

    actor, project = project_setup
    delivery = project.tasks.get(title="Main delivery")
    task_for(actor, project, "Support package", structure_type="PACKAGE")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "management"])
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row

    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row
    assert "Delivery/Phase" in delivery_row


def test_optional_package_costs_can_be_created_edited_and_viewed_from_scope(project_setup, client):
    actor, project = project_setup
    package = task_for(actor, project, "Package with budget", structure_type="PACKAGE")
    empty = task_for(actor, project, "Package without budget", structure_type="PACKAGE")
    client.force_login(actor)
    workspace_url = reverse("management:project-workspace", args=[project.pk, "management"])
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    response = client.get(workspace_url)
    assert "No costs recorded" in without_analysis_html(response.content.decode())
    assert f"{create_url}?delivery={package.pk}" in without_analysis_html(response.content.decode())
    form = client.get(create_url, {"delivery": package.pk}).context["form"]
    assert form["delivery"].value() == package.pk
    assert "adjustment_reason" not in form.fields
    values = {"delivery": str(package.pk), "description": "Licenses", "estimated": "1200.50", "actual": "0"}
    response = client.post(create_url, values)
    assert response.status_code == 302
    assert without_analysis(response.url) == f"{list_url}?delivery={package.pk}"
    cost = package.costs.get()
    edit_url = reverse("management:project-resource-edit", args=[project.pk, "costs", cost.pk])
    assert client.post(edit_url, {**values, "actual": "350.25"}).status_code == 302
    assert (
        client.post(
            create_url, {**values, "description": "Support", "estimated": "200", "actual": "50"}
        ).status_code
        == 302
    )
    response = client.get(workspace_url)
    rows = {row["id"]: row for row in response.context["scope_rows"]}
    assert rows[str(package.pk)]["costs"]["estimated"] == Decimal("1400.50")
    assert rows[str(package.pk)]["costs"]["actual"] == Decimal("400.25")
    assert rows[str(empty.pk)]["costs"] is None
    assert not empty.costs.exists()
    response = client.get(list_url, {"delivery": empty.pk})
    assert response.context["records"] == []
    assert client.get(list_url, {"delivery": package.pk}).context["records"]
    response = client.post(create_url, {**values, "estimated": "-1"})
    assert "estimated" in response.context["form"].errors
    assert package.costs.count() == 2


def test_cost_package_selection_rejects_invalid_activity_and_foreign_project(project_setup, client):
    actor, project = project_setup
    activity = task_for(actor, project, "Task")
    other = create_project(
        actor=actor,
        code="OTHER-COST",
        title="Other project",
        description="Project to validate cost isolation.",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    foreign = task_for(actor, other, "Package from another project", structure_type="PACKAGE")
    client.force_login(actor)
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    for invalid in ("invalid", str(activity.pk), str(foreign.pk)):
        assert client.get(create_url, {"delivery": invalid}).status_code == 404
        assert client.get(list_url, {"delivery": invalid}).status_code == 404
    for invalid in (activity, foreign):
        response = client.post(
            create_url,
            {
                "delivery": str(invalid.pk),
                "description": "Invalid",
                "estimated": "100",
                "actual": "0",
            },
        )
        assert "delivery" in response.context["form"].errors
    assert not project.costs.exists()


def test_cancelled_project_is_read_only_and_closes_pending_work(project_setup, user_factory):
    from work.services import add_project_member, update_project

    actor, project = project_setup
    package = task_for(actor, project, "Empty delivery", structure_type="PACKAGE")
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Broaden scope",
            "justification": "Need",
            "scope_impact": "Medium",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Expanded scope",
        },
    )
    project = transition_project(
        actor=actor, project=project, target_status="CANCELLED", justification="No funds"
    )
    change.refresh_from_db()
    package.refresh_from_db()
    assert change.state == "REJECTED"
    assert package.status == "CANCELLED"
    assert package.activities.filter(event_type="STATUS_CHANGED").exists()
    with pytest.raises(ValidationError, match="only allow consultation"):
        update_project(actor=actor, project=project, title="Other")
    with pytest.raises(ValidationError, match="only allow consultation"):
        add_project_member(actor=actor, project=project, user=user_factory(role=None), unit=project.unit)


def test_closed_linked_project_is_an_anchor_and_can_be_unlinked(project_setup):
    actor, project = project_setup
    other = create_project(
        actor=actor,
        code="ANCORA",
        title="Closed project",
        description="Closed project",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    a = task_for(actor, other, "Predecessor")
    b = task_for(actor, project, "Successor")
    dependency = save_dependency(actor=actor, predecessor=a, successor=b)
    transition_task(actor=actor, task=a, action="cancel", justification="Out of scope")
    transition_project(actor=actor, project=other, target_status="CANCELLED", justification="Closed")
    assert simulate_schedule(actor=actor, project=project, changes={})["conflicts"] == []
    save_dependency(
        actor=actor,
        predecessor=a,
        successor=b,
        instance=dependency,
        remove=True,
        justification="Source project closed",
    )
    assert not TaskDependency.objects.filter(pk=dependency.pk).exists()


def test_project_risks_list_by_exposure_with_their_owner(project_setup, client):
    from work.models import ProjectRisk

    actor, project = project_setup
    low = ProjectRisk.objects.create(project=project, title="Low", probability=1, impact=2, response="Watch")
    high = ProjectRisk.objects.create(project=project, title="High", probability=5, impact=4, response="Act")
    closed = ProjectRisk.objects.create(
        project=project, title="Closed", probability=5, impact=5, response="Done", status="CLOSED"
    )
    client.force_login(actor)
    page = client.get(reverse("management:project-records", args=[project.pk, "risks"]))
    assert [obj for obj, _values in page.context["records"]] == [high, low, closed]
    values = dict(page.context["records"][0][1])
    assert 20 in values.values()
    assert high.owner == project.manager


def test_project_risk_owner_must_be_an_active_member(project_setup, client, user_factory):
    actor, project = project_setup
    outsider = user_factory()
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/risks/",
        {"title": "x", "response": "y", "risk_owner": outsider.pk},
        content_type="application/json",
    )
    assert response.status_code == 400


def test_active_project_baseline_changes_only_through_a_decided_request(project_setup, user_factory):
    from work.models import ProjectMember
    from work.project_services import decide_change, save_resource
    from work.services import update_project

    actor, project = project_setup
    assert project.status == "ACTIVE"
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, planned_end=project.planned_end + timedelta(days=30))
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "N", "scope": "Initial", "sponsor": "Board", "success_criteria": "OK"},
    )
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor, project=project, kind="charter", instance=charter, values={"scope": "Wider"}
        )

    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    change = save_resource(
        actor=member,
        project=project,
        kind="changes",
        values={
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    with pytest.raises(PermissionDenied):
        decide_change(actor=member, change=change, approve=True, justification="Self")
    decide_change(actor=actor, change=change, approve=True, justification="Agreed")
    charter.refresh_from_db()
    assert charter.scope == "Wider"


def _change_request(actor, project, **values):
    return save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Move the finish",
            "justification": "Demand",
            "scope_impact": "None",
            "schedule_impact": "Later",
            "cost_impact": "None",
            **values,
        },
    )


def test_portfolio_approver_applies_a_date_change(project_setup, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=["portfolio.projects.read", "portfolio.projects.approve", "management.tasks.read"]
        )
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    # A team member who approves, but doesn't manage the project; the schedule preview needs task access.
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    target = project.planned_end + timedelta(days=30)
    change = _change_request(actor, project, planned_end=target)
    decide_change(actor=approver, change=change, approve=True, justification="Agreed")
    project.refresh_from_db()
    assert project.planned_end == target


def test_members_request_changes_and_only_deciders_see_decision_buttons(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    client.force_login(member)
    records = reverse("management:project-records", args=[project.pk, "changes"])
    create = reverse("management:project-resource-create", args=[project.pk, "changes"])
    assert create in client.get(records).content.decode()
    response = client.post(
        create,
        {
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    assert response.status_code == 302
    assert 'value="approve"' not in client.get(records).content.decode()
    client.force_login(actor)
    assert 'value="approve"' in client.get(records).content.decode()
    _change_request(actor, project, proposed_scope="Narrower")
    assert client.get(records).content.decode().count('value="approve"') == 1


def test_approver_without_schedule_access_gets_a_message_not_a_403(project_setup, client, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    # A dependency on another team's project the approver doesn't manage or see.
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Other",
        description="Other",
        manager=user_factory(),
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    save_dependency(
        actor=actor,
        predecessor=task_for(actor, other, "Secret"),
        successor=task_for(actor, project, "Activity"),
    )
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.approve"])
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    change = _change_request(actor, project, planned_end=project.planned_end + timedelta(days=30))
    client.force_login(approver)
    response = client.post(
        reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
        {"action": "approve", "justification": "Agreed"},
    )
    assert response.status_code == 302
    assert [m.level_tag for m in get_messages(response.wsgi_request)] == ["error"]
    change.refresh_from_db()
    assert change.state == "PENDING"


def test_cost_api_hides_costs_of_restricted_deliveries(project_setup, client, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, CapabilityCode

    actor, project = project_setup
    package = task_for(actor, project, "Budgeted package", structure_type="PACKAGE")
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": package, "description": "Licenses", "estimated": Decimal("0"), "actual": 0},
    )
    role = AccessRole.objects.create(code="TEST_PROJECT_READER", name="Project reader")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE))
    )
    viewer = user_factory(role=role)
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/costs/"
    client.force_login(actor)
    assert [row["id"] for row in client.get(url).json()] == [str(cost.pk)]
    client.force_login(viewer)
    response = client.get(url)
    assert response.status_code == 200, response.content
    assert response.json() == []
    assert (
        client.patch(f"{url}{cost.pk}/", {"description": "Leak"}, content_type="application/json").status_code
        == 404
    )


def test_active_cost_baseline_locks_delivery_and_cancelled_tasks_reject_new_links(project_setup):
    actor, project = project_setup
    first, second = [task_for(actor, project, title, structure_type="PACKAGE") for title in ("P1", "P2")]
    values = {"delivery": first, "description": "Service", "estimated": Decimal(100), "actual": Decimal(0)}
    cost = save_resource(actor=actor, project=project, kind="costs", values=values)
    with pytest.raises(ValidationError) as error:
        save_resource(actor=actor, project=project, kind="costs", instance=cost, values={"delivery": second})
    assert "delivery" in error.value.message_dict
    a, b = task_for(actor, project, "A"), task_for(actor, project, "B")
    transition_task(actor=actor, task=a, action="cancel", justification="Cancelled")
    with pytest.raises(ValidationError, match="cancelled tasks"):
        save_dependency(actor=actor, predecessor=a, successor=b)


def test_decider_sees_current_and_proposed_values_and_a_confirmation(project_setup, client, user_factory):
    from core.localization import format_date, format_money

    actor, project = project_setup
    delivery = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": delivery, "description": "Servers", "estimated": Decimal(100), "actual": 0},
    )
    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    target = project.planned_end + timedelta(days=30)
    change = _change_request(member, project, planned_end=target, cost=cost, proposed_estimated=Decimal(150))
    client.force_login(actor)
    records = reverse("management:project-records", args=[project.pk, "changes"])

    page = client.get(records).content.decode()

    assert f"{format_date(project.planned_end)} → {format_date(target)}" in page
    assert f"{format_money(100)} → {format_money(150)}" in page
    assert "150.0000" not in page
    response = client.post(
        reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
        {"action": "approve", "justification": "Agreed"},
        follow=True,
    )
    assert "Change approved and applied." in response.content.decode()


def test_active_project_charter_locks_scope_in_the_form_and_saves_the_rest(project_setup, client):
    actor, project = project_setup
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "N", "scope": "Initial", "sponsor": "Board", "success_criteria": "OK"},
    )
    client.force_login(actor)
    url = reverse("management:project-resource-edit", args=[project.pk, "charter", charter.pk])

    page = client.get(url).content.decode()

    assert re.search(r'<textarea[^>]*name="scope"[^>]*disabled', page)
    assert reverse("management:project-resource-create", args=[project.pk, "changes"]) in page
    response = client.post(
        url,
        {
            "justification": "N",
            "scope": "Wider",
            "sponsor": "Board",
            "success_criteria": "OK",
            "lessons_learned": "Plan the migration window earlier.",
        },
    )
    assert response.status_code == 302
    charter.refresh_from_db()
    assert (charter.scope, charter.lessons_learned) == ("Initial", "Plan the migration window earlier.")
