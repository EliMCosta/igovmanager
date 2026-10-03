from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    Notification,
    Role,
    RoleAssignment,
)
from governance.models import (
    GovernanceBody,
    ICTPlanKind,
    ICTPlanRevisionState,
    PlanningBudgetItem,
    PlanningMilestone,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningPersonnelAction,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_plan_revision,
    ensure_need_alignment_editor,
    plan_content_issues,
    schedule_planning_alerts,
    set_need_disposition,
    submit_need,
    submit_plan_revision,
    triage_need,
    withdraw_plan_revision,
)
from governance.services.planning_access import ensure_need_campaign_collecting
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning import _tactical_plan as _tactical_plan
from tests.support.planning_workspace import _grant_planning_portfolio as _grant_planning_portfolio
from tests.support.planning_workspace import _grant_work_management as _grant_work_management
from tests.support.planning_workspace import add_team_member
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from work.models import PlanningActionProjectLink, Task
from work.planning import create_linked_project, link_project
from work.reconciliation import reconcile_responsibilities

planning_case = _fixture_planning_case


@pytest.mark.django_db
@pytest.mark.parametrize("perspective,section", [("strategy", "strategy"), ("tactical", "actions")])
@pytest.mark.parametrize("state", ["DRAFT", "APPROVED"])
def test_open_revision_from_overview_displays_plan(client, planning_case, perspective, section, state):
    from tests.support.frontend import Elements

    manager, _, _, _, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state=state)
    client.force_login(manager)
    url = reverse(f"management:planning-{perspective}-detail", args=[revision.plan_id])
    overview = client.get(url, {"tab": "overview", "revision": str(revision.pk), "q": "retained"})
    assert overview.status_code == 200
    # Submit the rendered revision selector, including its hidden navigation fields.
    html = overview.content.decode()
    selector_start = html.index('id="planning-revision"')
    form_start = html.rfind("<form", 0, selector_start)
    form_end = html.index("</form>", selector_start)
    elements = Elements(html[form_start:form_end]).elements
    params = {
        attrs["name"]: attrs.get("value", "")
        for tag, attrs in elements
        if tag == "input" and attrs.get("type") == "hidden"
    }
    params["revision"] = next(
        attrs["value"] for tag, attrs in elements if tag == "option" and "selected" in attrs
    )
    opened = client.get(url, params)
    assert opened.status_code == 200
    assert opened.context["revision"].pk == revision.pk
    assert opened.context["tab"] == "plan"
    assert opened.context["section"] == section
    assert ("q", "retained") in opened.context["list_filters"]
    assert "management/_planning_plan.html" in [template.name for template in opened.templates]


@pytest.mark.django_db
def test_collection_closes_with_drafts_and_triage_continues(planning_case):
    manager, _, _, foundation, need, _, _ = planning_case
    # Reconstruct a collecting campaign for this transition test without replaying unrelated gates.
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    campaign = need.campaign
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="OPEN")
    campaign.refresh_from_db()
    draft = PlanningNeed.objects.create(
        campaign=campaign,
        code="DRAFT",
        unit=need.unit,
        requester=manager,
        category=need.category,
        title="Not submitted",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    sent = PlanningNeed.objects.create(
        campaign=campaign,
        code="SENT",
        unit=need.unit,
        requester=manager,
        category=need.category,
        title="Submitted without institutional objective",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    submit_need(sent, manager)
    sent.refresh_from_db()
    assert sent.state == "SUBMITTED"
    first_submission = sent.submitted_at
    close_need_campaign(campaign, manager)
    campaign.refresh_from_db()
    with pytest.raises(ValidationError):
        ensure_need_campaign_collecting(campaign, need=draft)
    with pytest.raises(ValidationError, match="outstanding needs"):
        consolidate_need_campaign(campaign, manager)
    sent.refresh_from_db()
    ensure_need_alignment_editor(manager, sent)
    source = need.institutional_alignments.first()
    PlanningNeedAlignment.objects.create(
        need=sent,
        institutional_objective_version=source.institutional_objective_version,
        rationale="Institutional contribution",
    )
    triage_need(sent, manager, outcome="RETURNED", reason="Complete the benefit")
    sent.refresh_from_db()
    ensure_need_campaign_collecting(campaign, need=sent)
    submit_need(sent, manager)
    triage_need(sent, manager, outcome="ACCEPTED")
    sent.refresh_from_db()
    assert sent.submitted_at == first_submission
    from core.models import Notification

    assert (
        Notification.objects.filter(dedup_key__startswith=f"planning-need-submitted:{sent.pk}:").count() == 2
    )
    draft.refresh_from_db()
    assert draft.state == "DRAFT"


@pytest.mark.django_db
def test_dispositions_resource_declarations_and_frozen_snapshot(planning_case):
    manager, approver, _, _, need, revision, action = planning_case
    set_need_disposition(revision, need, manager, state="PENDING")
    # PL4: an action covering the need includes it; only an uncovered need needs a decision.
    assert not any("Define the destination" in x for x in plan_content_issues(revision))
    action.needs.remove(need)
    assert any(
        "Define the destination" in x and getattr(x, "section", None) == "actions"
        for x in plan_content_issues(revision)
    )
    action.needs.add(need)
    with pytest.raises(ValidationError, match="Justify the delay"):
        set_need_disposition(revision, need, manager, state="DEFERRED")
    set_need_disposition(revision, need, manager, state="DEFERRED", reason="No capacity this fiscal year")
    assert any(
        "postponed" in x and getattr(x, "section", None) == "actions" for x in plan_content_issues(revision)
    )
    set_need_disposition(revision, need, manager, state="INCLUDED")
    PlanningPersonnelAction.objects.filter(plan_revision=revision).delete()
    PlanningBudgetItem.objects.filter(plan_revision=revision).delete()
    revision.no_personnel_reason = "Existing team is sufficient"
    revision.no_budget_reason = "Execution with existing resources"
    revision.save()
    assert plan_content_issues(revision) == []
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-WORKSPACE"))
    revision.refresh_from_db()
    assert revision.snapshot["restricted"]["need_dispositions"][0]["state"] == "INCLUDED"
    assert (
        revision.snapshot["restricted"]["resource_declarations"]["personnel"] == revision.no_personnel_reason
    )
    with pytest.raises(ValidationError):
        set_need_disposition(revision, need, manager, state="DEFERRED", reason="Later change")
    revision.no_budget_reason = "Improper change"
    with pytest.raises(ValidationError):
        revision.save()


@pytest.mark.django_db
def test_plan_content_issues_link_to_the_tab_where_they_are_fixed(client, planning_case):
    # PL6: a goal issue must route to "Goals and actions" (not "Strategy"), and a
    # need-disposition issue must route to "Goals and actions" too, not the "Approvals"
    # fallback — both are edited under the tactical "actions" section.
    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    action.goal.indicator_commitments.clear()
    set_need_disposition(revision, need, manager, state="DEFERRED", reason="No capacity this fiscal year")
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).update(reason="")

    issues = plan_content_issues(revision)
    goal_issue = next(
        issue for issue in issues if action.goal.code in issue and "Justify the delay" not in issue
    )
    delay_issue = next(issue for issue in issues if "Justify the delay" in issue)
    assert goal_issue.section == "actions"
    assert delay_issue.section == "actions"

    client.force_login(manager)
    url = reverse("management:planning-tactical-detail", args=[revision.plan_id])
    response = client.get(url, {"tab": "overview", "revision": str(revision.pk)})
    assert response.status_code == 200
    pending = {item["message"]: item["url"] for item in response.context["overview_pending"]}
    assert "tab=plan" in pending[goal_issue] and "section=actions" in pending[goal_issue]
    assert "tab=plan" in pending[delay_issue] and "section=actions" in pending[delay_issue]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("foundation_state", "revision_state", "phase", "label"),
    [
        ("PREPARATION_DRAFT", "DRAFT", "preparation", "Preparation"),
        ("PREPARATION_REVIEW", "DRAFT", "preparation", "Preparation"),
        ("PREPARATION_RETURNED", "DRAFT", "preparation", "Preparation"),
        ("DIAGNOSIS_DRAFT", "DRAFT", "needs", "Needs"),
        ("INVENTORY_REVIEW", "DRAFT", "needs", "Needs"),
        ("INVENTORY_RETURNED", "DRAFT", "needs", "Needs"),
        ("READY", "DRAFT", "plan", "Plan"),
        ("READY", "REVIEW", "plan", "Plan"),
        ("READY", "RETURNED", "plan", "Plan"),
        ("READY", "APPROVED", "overview", "Monitoring"),
    ],
)
def test_workspace_opens_current_phase_and_keeps_it_bold(
    client, planning_case, foundation_state, revision_state, phase, label
):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state=foundation_state)
    type(revision).objects.filter(pk=revision.pk).update(state=revision_state)
    if revision_state == "APPROVED":
        type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    for params in ({}, {"revision": revision.pk}, {"tab": "overview"}):
        response = client.get(url, params)
        assert response.status_code == 200
        assert response.context["tab"] == params.get("tab", phase)
        assert f"<strong>{label}</strong>" in response.content.decode()


@pytest.mark.django_db
def test_workspace_six_tabs_and_every_content_group_is_reachable(client, planning_case):
    manager, _, cycle, _, _, revision, action = planning_case
    client.force_login(manager)
    for tab in ("overview", "preparation", "needs", "execution", "versions"):
        result = client.get(
            reverse("management:planning-cycle-detail", args=[cycle.pk]),
            {"tab": tab, "revision": revision.pk},
        )
        assert result.status_code == 200
        assert len(result.context["phase_links"]) == 6
        assert result.context["revision"].pk == revision.pk
    for section in ("strategy", "actions", "resources", "approvals"):
        result = client.get(
            reverse("management:planning-cycle-detail", args=[cycle.pk]),
            {"tab": "plan", "section": section, "revision": revision.pk},
        )
        assert result.status_code == 200
        if section == "actions":
            assert "Action execution" in result.content.decode()
    response = client.get(
        reverse("management:planning-content-create", args=["action", revision.pk]), {"goal": action.goal_id}
    )
    assert str(response.context["form"]["goal"].value()) == str(action.goal_id)


@pytest.mark.django_db
def test_plan_publication_preparation_uses_editor_permissions(client, planning_case):
    from core.permissions import has_action_capability

    manager, _, cycle, _, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state="APPROVED")
    type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    assert not client.get(url, {"tab": "versions"}).context["can_publish"]
    RoleAssignment.objects.create(user=manager, role_id=Role.EDITOR, unit=None)
    assert not has_action_capability(manager, CapabilityCode.PUBLICATIONS_PREPARE, "publish", unit_id="")
    response = client.get(url, {"tab": "versions"})
    assert response.context["can_publish"]
    assert (
        reverse("management:publication-prepare", args=["PLAN", revision.plan_id])
        in response.content.decode()
    )


@pytest.mark.django_db
def test_disposition_form_limits_needs_and_rejects_out_of_scope_posts(client, planning_case):
    manager, approver, _, _, need, revision, _ = planning_case
    other_cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="OTHER")
    _, other_need = _approved_foundation(other_cycle, manager, approver, need.unit)
    PlanningNeed.objects.filter(pk=other_need.pk).update(visibility="RESTRICTED")
    draft = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=need.unit,
        requester=manager,
        code="UNSUBMITTED",
        category=need.category,
        title="Not submitted yet",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    client.force_login(manager)
    endpoint = reverse("management:planning-content-create", args=["disposition", revision.pk])
    response = client.get(endpoint)
    assert response.status_code == 200
    assert list(response.context["form"].fields["need"].queryset) == [need]
    for invalid_need in (other_need, draft):
        response = client.post(
            endpoint,
            {"need": invalid_need.pk, "state": "INCLUDED", "visibility": "INTERNAL", "sort_order": 100},
        )
        assert response.status_code == 200
        assert "need" in response.context["form"].errors
        assert not invalid_need.dispositions.filter(plan_revision=revision).exists()


@pytest.mark.django_db
def test_content_need_choices_hide_restricted_needs(planning_case, user_factory, rf):
    from django.forms import modelform_factory

    from governance.management_views.planning import _limit_planning_content_form
    from governance.models import PlanningAction, PlanningNeedDisposition

    _, _, _, _, need, revision, _ = planning_case
    PlanningNeed.objects.filter(pk=need.pk).update(visibility="RESTRICTED")
    request = rf.get("/")
    request.user = user_factory(role=None)
    for model, field in ((PlanningNeedDisposition, "need"), (PlanningAction, "needs")):
        form = modelform_factory(model, fields=[field])()
        _limit_planning_content_form(form, revision, "plan_revision", request)
        assert not form.fields[field].queryset.exists()


@pytest.mark.django_db
def test_personnel_action_need_choices_are_staff_needs(planning_case, rf):
    from django.forms import modelform_factory

    from governance.management_views.planning import _limit_planning_content_form
    from governance.models import PlanningPersonnelAction

    manager, _, _, _, need, revision, _ = planning_case
    request = rf.get("/")
    request.user = manager
    form = modelform_factory(PlanningPersonnelAction, fields=["needs"])()
    _limit_planning_content_form(form, revision, "plan_revision", request)
    choices = form.fields["needs"].queryset
    assert not choices.filter(pk=need.pk).exists()
    PlanningNeed.objects.filter(pk=need.pk).update(category="PERSONNEL")
    assert choices.filter(pk=need.pk).exists()


@pytest.mark.django_db
def test_restricted_need_task_requires_restricted_planning_access(planning_case, user_factory, unit):
    from work.models import Task
    from work.permissions import can_view_task, task_queryset_for_user
    from work.reconciliation import reconcile_responsibilities

    manager, _, _, _, need, _, _ = planning_case
    PlanningNeed.objects.filter(pk=need.pk).update(state="RETURNED", visibility="RESTRICTED")
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="TASK_PLANNING_READER", name="Task planning reader")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={"management.tasks.read", "management.tasks.update", "governance.planning.read"}
        )
    )
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    assert reconcile_responsibilities({manager.pk})["failures"] == 0
    task = Task.objects.get(source_type="governance", source_object_id=str(need.pk))
    assert not can_view_task(reader, task)
    assert not task_queryset_for_user(reader).filter(pk=task.pk).exists()
    assert can_view_task(manager, task)


@pytest.mark.django_db
def test_default_legacy_workspace_preserves_approved_foundation(client, planning_case):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(origin="LEGACY", state="APPROVED", foundation=None)
    type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    endpoint = reverse("management:planning-cycle-detail", args=[cycle.pk])
    response = client.get(endpoint, {"tab": "overview"})
    assert response.status_code == 200
    assert response.context["foundation"] == foundation
    assert (
        reverse("management:planning-plan-revision-create", args=[revision.plan_id])
        in response.content.decode()
    )
    assert "Start Preparation" not in response.content.decode()
    # Explicit historical selection must not attach a newer foundation to the legacy document.
    response = client.get(endpoint, {"tab": "overview", "revision": revision.pk})
    assert response.status_code == 200
    assert response.context["foundation"] is None


@pytest.mark.django_db
def test_linked_projects_are_operational_idempotent_and_scope_checked(client, planning_case, user_factory):
    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-LINK"))
    revision.refresh_from_db()
    snapshot = revision.snapshot
    project = create_linked_project(
        actor=manager,
        action=action,
        code="EXEC",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1
    revision.refresh_from_db()
    assert revision.snapshot == snapshot
    outsider = user_factory(role=None)
    with pytest.raises((PermissionDenied, Http404)):
        link_project(actor=outsider, action=action, project=project)
    client.force_login(manager)
    assert client.get(reverse("management:planning-action-projects", args=[action.pk])).status_code == 200
    assert (
        client.get(reverse("management:planning-action-project-create", args=[action.pk])).status_code == 200
    )
    assert (
        "Links with ICT planning"
        in client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    assert not PlanningActionProjectLink.objects.filter(action=action).exists()


@pytest.mark.django_db
def test_in_cycle_plan_revision_carries_project_links(planning_case):
    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-INCYCLE"))
    revision.refresh_from_db()
    project = create_linked_project(
        actor=manager,
        action=action,
        code="INCYCLE",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    next_revision = create_plan_revision(revision.plan, manager)
    next_action = PlanningAction.objects.get(plan_revision=next_revision, predecessor_action=action)
    assert PlanningActionProjectLink.objects.filter(action=next_action, project=project).exists()


@pytest.mark.django_db
def test_plan_revision_carries_personnel_action_needs(planning_case):
    from governance.services.planning import create_plan_revision, plan_payload

    manager, approver, _, _, need, revision, _ = planning_case
    PlanningNeed.objects.filter(pk=need.pk).update(category="PERSONNEL")
    PlanningPersonnelAction.objects.get(plan_revision=revision, code="PES-001").needs.add(need)
    assert plan_payload(revision)["personnel"][0]["needs"] == [need.code]
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-STAFF"))
    next_revision = create_plan_revision(revision.plan, manager)
    staff = PlanningPersonnelAction.objects.get(plan_revision=next_revision, code="PES-001")
    assert list(staff.needs.all()) == [need]


@pytest.mark.django_db
def test_monitoring_lists_pending_items_and_edits_existing_updates(client, planning_case):
    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-MONITOR"))
    period = revision.monitoring_periods.first()
    client.force_login(manager)
    result = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert result.status_code == 200
    assert "Update pending" in result.content.decode()
    assert len(result.context["monitoring_groups"]) == 6
    url = reverse("management:planning-monitoring-update-create", args=[period.pk, "action"])
    result = client.get(url, {"target": action.pk})
    assert str(result.context["form"]["action"].value()) == str(action.pk)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_project_link_concurrency_is_idempotent(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent locks require PostgreSQL.")
    manager, _, _, _, _, _, action = planning_case
    project = create_linked_project(
        actor=manager,
        action=action,
        code="RACE",
        title="Concurrent execution",
        description="Project",
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    barrier = Barrier(2)

    def connect():
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=manager.pk)
            barrier.wait(timeout=10)
            link_project(actor=actor, action=action, project=project)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(connect) for _ in range(2)]
        for future in futures:
            future.result(timeout=20)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1


@pytest.mark.django_db
def test_api_disposition_validation_and_project_links(planning_case):
    from rest_framework.test import APIClient

    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    api = APIClient()
    api.force_authenticate(manager)
    disposition = PlanningNeedDisposition.objects.get(plan_revision=revision, need=need)
    endpoint = f"/api/v1/management/planning/dispositions/{disposition.pk}/"
    assert api.patch(endpoint, {"state": "DEFERRED", "reason": ""}, format="json").status_code == 400
    assert (
        api.patch(endpoint, {"state": "DEFERRED", "reason": "Wait for capacity"}, format="json").status_code
        == 200
    )
    creation = api.post(
        f"/api/v1/management/planning/actions/{action.pk}/create-project/",
        {
            "code": "API-EXEC",
            "title": action.title,
            "description": action.description,
            "manager": manager.pk,
            "planned_start": action.planned_start.isoformat(),
            "planned_end": action.planned_end.isoformat(),
        },
        format="json",
    )
    assert creation.status_code == 201, creation.data
    links = f"/api/v1/management/planning/actions/{action.pk}/projects/"
    assert len(api.get(links).data) == 1
    assert api.post(links, {"project": creation.data["id"]}, format="json").status_code == 200
    assert PlanningActionProjectLink.objects.filter(action=action).count() == 1


@pytest.mark.django_db
def test_annual_revision_carries_deferred_needs_and_explicit_project_reuse(planning_case):
    from governance.models import PlanningAction, PlanningNeedDisposition
    from governance.services.planning import clone_annual_cycle

    manager, approver, cycle, foundation, need, revision, action = planning_case
    # A second accepted need can stay in the portfolio without becoming an execution commitment.
    deferred = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=need.unit,
        requester=manager,
        code="NEXT",
        category=need.category,
        title="Next fiscal year",
        description="Valid need",
        justification="Future benefit",
        expected_outcome="Result",
    )
    PlanningNeedAlignment.objects.bulk_create(
        [
            PlanningNeedAlignment(
                need=deferred,
                institutional_objective_version=need.institutional_alignments.first().institutional_objective_version,
                rationale="Continuity",
            )
        ]
    )
    PlanningNeed.objects.filter(pk=deferred.pk).update(state="ACCEPTED")
    deferred.refresh_from_db()
    set_need_disposition(
        revision, deferred, manager, state="DEFERRED", reason="Reassess in the next fiscal year"
    )
    PlanningPersonnelAction.objects.filter(plan_revision=revision).delete()
    revision.no_personnel_reason = "Current team is sufficient"
    revision.save()
    project = create_linked_project(
        actor=manager,
        action=action,
        code="ANNUAL",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ANUAL"))
    revision.refresh_from_db()
    frozen_hash = revision.content_hash
    _, revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    successor = revisions[0]
    decision = PlanningNeedDisposition.objects.get(plan_revision=successor, need__code="NEXT")
    assert decision.state == "DEFERRED"
    assert decision.reason == "Reassess in the next fiscal year"
    assert successor.no_personnel_reason == "Current team is sufficient"
    next_action = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    assert not PlanningActionProjectLink.objects.filter(action=next_action).exists()
    link_project(actor=manager, action=next_action, project=project)
    assert PlanningActionProjectLink.objects.filter(project=project).count() == 2
    action.title = "Change with a stale object"
    with pytest.raises(ValidationError, match="cannot be changed"):
        action.save()
    revision.refresh_from_db()
    assert revision.content_hash == frozen_hash


@pytest.mark.django_db
def test_project_link_rejects_outside_cycle_units_and_restricted_action(unit, other_unit, user_factory):
    from core.models import Role
    from work.planning import action_for_user
    from work.services import create_project

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="X")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, need, manager)
    outside = create_project(
        actor=manager,
        code="OUTSIDE",
        title="Other scope",
        description="Project",
        unit=other_unit,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    with pytest.raises(PermissionDenied):
        link_project(actor=manager, action=action, project=outside)
    viewer = user_factory(role=Role.VIEWER, unit=need.unit)
    action.visibility = "RESTRICTED"
    action.save()
    with pytest.raises((PermissionDenied, Http404)):
        action_for_user(viewer, action.pk)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_collection_close_and_submission_serialize(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent transitions require PostgreSQL.")
    manager, _, _, foundation, need, _, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    campaign = need.campaign
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="OPEN")
    pending = PlanningNeed.objects.create(
        campaign=campaign,
        unit=need.unit,
        requester=manager,
        code="RACE-SEND",
        category=need.category,
        title="Concurrent submission",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    barrier = Barrier(2)

    def perform(operation):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                operation()
                return "ok"
            except ValidationError:
                return "closed"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(perform, lambda: submit_need(pending, manager))
        closing = pool.submit(perform, lambda: close_need_campaign(campaign, manager))
        outcome = sending.result(timeout=20)
        assert closing.result(timeout=20) == "ok"
    pending.refresh_from_db()
    campaign.refresh_from_db()
    assert campaign.state == "CLOSED"
    assert pending.state == ("SUBMITTED" if outcome == "ok" else "DRAFT")


@pytest.mark.django_db
def test_diagnosis_sections_and_review_sources_preserve_context(client, planning_case):
    from governance.models import PlanningFoundationSection, PlanningTemplateSection

    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    section = PlanningTemplateSection.objects.create(
        template=cycle.template, code="DIAG-TEXT", title="Supplementary survey", phase="DIAGNOSIS"
    )
    client.force_login(manager)
    endpoint = (
        reverse("management:planning-content-create", args=["foundation-section", foundation.pk])
        + "?phase=diagnosis"
    )
    form_page = client.get(endpoint)
    assert list(form_page.context["form"].fields["template_section"].queryset) == [section]
    response = client.post(
        endpoint,
        {
            "template_section": section.pk,
            "title": "Supplementary diagnosis",
            "body": "Service status",
            "visibility": "PUBLIC",
            "sort_order": 100,
        },
    )
    assert response.status_code == 302
    assert "tab=needs" in response.url
    assert str(foundation.pk) in response.url
    item = PlanningFoundationSection.objects.get(foundation=foundation, template_section=section)
    response = client.get(response.url)
    assert item.title in response.content.decode()
    source = foundation.planningguidingdocuments.first()
    source_page = client.get(
        reverse("management:guiding-document-detail", args=[source.document_revision.document_id]),
        {"revision": source.document_revision_id},
    )
    assert source_page.context["selected_revision"].pk == source.document_revision_id
    assert len(source_page.context["revisions"]) == 1


@pytest.mark.django_db
def test_decision_file_download_requires_full_cycle_access(
    client, planning_case, user_factory, tmp_path, settings
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from governance.models import PlanningDecision

    manager, approver, _, foundation, _, _, _ = planning_case
    settings.MEDIA_ROOT = tmp_path
    decision = PlanningDecision.objects.create(
        foundation=foundation,
        gate="WORK_PLAN",
        body=foundation.cycle.preparation_body,
        outcome="APPROVED",
        reference="EVIDENCIA",
        decided_on=timezone.localdate(),
        opinion="Approval recorded",
        submitted_by=manager,
        recorded_by=approver,
        snapshot_hash="abc",
        evidence=SimpleUploadedFile("minutes.pdf", b"%PDF-1.4\ncontent"),
        evidence_name="minutes.pdf",
    )
    url = reverse("management:planning-decision-evidence", args=[decision.pk])
    client.force_login(manager)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert b"".join(response.streaming_content).startswith(b"%PDF")
    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(url).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,context_field", [("goal", "strategic_objective"), ("action", "goal"), ("milestone", "action")]
)
def test_planning_defaults_follow_scoped_context_without_saving(client, planning_case, kind, context_field):
    manager, _, _, _, _, revision, action = planning_case
    client.force_login(manager)
    context = {"goal": action.strategic_objective, "action": action.goal, "milestone": action}[kind]
    response = client.get(
        reverse("management:planning-content-create", args=[kind, revision.pk]), {context_field: context.pk}
    )
    assert response.status_code == 200
    form = response.context["form"]
    assert str(form[context_field].value()) == str(context.pk)
    if kind == "goal":
        assert form["target_date"].value() == min(context.target_date, revision.end_date)
        assert form["owner"].value() == context.owner_id
    elif kind == "action":
        assert form["planned_start"].value() == revision.start_date
        assert form["planned_end"].value() == context.target_date
        assert form["owner"].value() == context.owner_id
    else:
        assert form["due_date"].value() == context.planned_end
    assert form.instance._state.adding
    assert "Review before saving" in response.content.decode()


@pytest.mark.django_db
def test_planning_defaults_do_not_override_edits_posts_or_invalid_context(client, planning_case):
    manager, _, _, _, _, revision, action = planning_case
    client.force_login(manager)
    create_url = reverse("management:planning-content-create", args=["action", revision.pk])
    form = client.get(create_url).context["form"]
    assert not form["goal"].value()  # Optional since actions hang from operational objectives.
    # Alignment is explicit; every authorized level remains available.
    assert not form["operational_objective"].value()
    assert {value for value, _label in form.fields["alignment_level"].choices} == {
        "STRATEGIC",
        "TACTICAL",
        "OPERATIONAL",
    }
    for invalid in ["not-a-uuid", "00000000-0000-0000-0000-000000000001"]:
        form = client.get(create_url, {"goal": invalid}).context["form"]
        assert not form["goal"].value()
        assert not form["planned_end"].value()  # No deadline from an invalid goal.
    form = client.post(
        create_url + f"?goal={action.goal_id}", {"title": "Preserve", "goal": "", "owner": ""}
    ).context["form"]
    assert form["title"].value() == "Preserve"
    assert not form["owner"].value()
    assert "__all__" in form.errors
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    form = client.get(edit, {"goal": "00000000-0000-0000-0000-000000000001"}).context["form"]
    assert str(form["goal"].value()) == str(action.goal_id)
    assert form["planned_start"].value() == action.planned_start


@pytest.mark.django_db
def test_tactical_portfolio_creation_is_reviewable_atomic_and_unique(client, planning_case):
    from work.models import ManagementPortfolio

    manager, _, cycle, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    client.force_login(manager)
    plan = revision.plan
    url = reverse("management:ppm-create", args=["portfolio"]) + f"?plan={plan.pk}"
    form = client.get(url).context["form"]
    assert form["title"].value() == plan.title
    assert form["planned_start"].value() == revision.start_date
    assert form["planned_end"].value() == revision.end_date
    assert not ManagementPortfolio.objects.filter(planning_plan=plan).exists()
    values = {
        "code": "",
        "title": plan.title,
        "description": form["description"].value(),
        "objective": form["objective"].value(),
        "manager": manager.pk,
        "planned_start": str(revision.start_date),
        "planned_end": str(revision.end_date),
        "status": "PLANNED",
    }
    response = client.post(url, values)
    assert response.status_code == 302, response.content.decode()
    portfolio = ManagementPortfolio.objects.get(planning_plan=plan)
    assert portfolio.title == plan.title
    assert portfolio.unit_id is None
    assert client.post(url, values).status_code == 302
    assert ManagementPortfolio.objects.filter(planning_plan=plan).count() == 1
    overview = client.get(reverse("management:planning-cycle-detail", args=[cycle.pk]))
    assert reverse("management:ppm-detail", args=["portfolio", portfolio.pk]) in overview.content.decode()
    assert "Associated tactical IT plan" in client.get(response.url).content.decode()
    assert client.get(reverse("management:planning-portfolio", args=[plan.pk])).url == response.url


@pytest.mark.django_db
def test_tactical_portfolio_existing_link_and_projects_are_automatic(client, planning_case):
    from work.models import ManagementMembership
    from work.ppm_queries import ManagementData
    from work.ppm_services import associate, save_group
    from work.services import create_project

    manager, _, _, _, _, revision, action = planning_case
    _grant_planning_portfolio(manager)
    client.force_login(manager)
    values = dict(
        title=revision.plan.title,
        description="Execution",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    portfolio = save_group(
        actor=manager, kind="portfolio", values={**values, "objective": "Execute the tactical plan"}
    )
    project = create_project(actor=manager, code="TACT-AUTO", **values)
    url = reverse("management:planning-portfolio", args=[revision.plan_id])
    response = client.get(url)
    assert str(response.context["form"]["portfolio"].value()) == str(portfolio.pk)
    assert not portfolio.planning_plan_id
    assert client.post(url, {"portfolio": portfolio.pk}).status_code == 302
    portfolio.refresh_from_db()
    link_project(actor=manager, action=action, project=project)
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}
    from work.ppm_services import suggested_group_dates

    assert suggested_group_dates(manager, portfolio) == {
        "start": str(project.planned_start),
        "end": str(project.planned_end),
    }
    assert not ManagementMembership.objects.filter(portfolio=portfolio, project=project).exists()
    associate(actor=manager, parent=portfolio, child=project)
    assert ManagementData(manager).row(portfolio)["metrics"]["projects"] == 1
    # Removing the action link preserves an independently created association.
    link_project(actor=manager, action=action, project=project, remove=True)
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}
    ManagementMembership.objects.filter(portfolio=portfolio).delete()
    assert ManagementData(manager).project_ids(portfolio) == set()


@pytest.mark.django_db
def test_tactical_portfolio_requires_both_permissions_and_rejects_conflicts(
    client, planning_case, user_factory, unit
):
    from work.models import ManagementPortfolio
    from work.planning import link_plan_portfolio
    from work.ppm_services import save_group

    manager, _, _, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    values = dict(
        title=revision.plan.title,
        description="Execution",
        objective="Execute",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    first = save_group(actor=manager, kind="portfolio", values=values)
    second = save_group(actor=manager, kind="portfolio", values=values)
    link_plan_portfolio(actor=manager, plan=revision.plan, portfolio=first)
    with pytest.raises(ValidationError, match="already has an association"):
        link_plan_portfolio(actor=manager, plan=revision.plan, portfolio=second)
    with pytest.raises(ValidationError):
        save_group(actor=manager, kind="portfolio", values=values, planning_plan=revision.plan)
    assert ManagementPortfolio.objects.count() == 2
    outsider = user_factory()
    client.force_login(outsider)
    assert client.get(reverse("management:planning-portfolio", args=[revision.plan_id])).status_code in {
        403,
        404,
    }
    with pytest.raises((PermissionDenied, Http404)):
        link_plan_portfolio(actor=outsider, plan=revision.plan, portfolio=second)


@pytest.mark.django_db
def test_planning_project_unit_is_selected_only_when_unambiguous(client, planning_case, unit, other_unit):
    from governance.models import PlanningCycle, Product

    manager, _, cycle, _, _, _, action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    # Reconstruct the pre-existing scope without changing a live initialized cycle.
    membership = PlanningCycle.covered_units.through
    membership.objects.bulk_create(
        [
            membership(planningcycle=cycle, organizationunit=unit),
            membership(planningcycle=cycle, organizationunit=other_unit),
        ]
    )
    product = Product.objects.create(
        name="Plan product",
        unit=unit,
        owner=manager,
        description="Product",
        purpose="Execute the plan",
        expected_results="Deliveries",
    )
    action.products.add(product)
    role = AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PRODUCTS_MANAGE))
    )
    client.force_login(manager)
    url = reverse("management:planning-action-project-create", args=[action.pk])
    response = client.get(url)
    form = response.context["form"]
    assert not form["unit"].value()
    assert [item["id"] for item in form.fields["version_links"].widget.items if item["item_only"]] == [
        str(product.pk)
    ]
    assert "Create and bind project" in response.content.decode()
    membership.objects.filter(planningcycle=cycle, organizationunit=other_unit).delete()
    assert str(client.get(url).context["form"]["unit"].value()) == str(unit.pk)
    posted = client.post(url, {"title": "My choice", "unit": "", "products": []})
    assert not posted.context["form"]["unit"].value()
    assert not any(item["item_only"] for item in posted.context["form"].fields["version_links"].widget.items)


@pytest.mark.django_db
def test_portfolio_binds_tactical_not_strategic_and_validates_scope(client, planning_case, unit):
    from work.planning import link_plan_portfolio
    from work.ppm_services import save_group

    manager, approver, _, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, unit=unit, suffix="PORTFOLIO")
    tactical_plan = _tactical_plan(cycle)
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    values = dict(
        title=tactical_plan.title,
        description="Execution",
        objective="Execute",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    wrong_scope = save_group(actor=manager, kind="portfolio", values=values)
    portfolio = save_group(actor=manager, kind="portfolio", values={**values, "unit": unit})
    with pytest.raises(ValidationError, match="coverage must match"):
        link_plan_portfolio(actor=manager, plan=tactical_plan, portfolio=wrong_scope)
    with pytest.raises(Http404):
        link_plan_portfolio(actor=manager, plan=strategic_plan, portfolio=portfolio)
    link_plan_portfolio(actor=manager, plan=tactical_plan, portfolio=portfolio)
    portfolio.refresh_from_db()
    assert portfolio.planning_plan_id == tactical_plan.pk
    client.force_login(manager)
    assert (
        client.get(reverse("management:ppm-create", args=["portfolio"]) + "?plan=invalid").status_code == 404
    )


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["SEPARATE", "CONSOLIDATED"])
def test_portfolio_link_opens_its_tactical_plan(client, planning_case, mode):
    from tests.support.frontend import Elements
    from work.ppm_services import save_group

    manager, approver, cycle, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    if mode == "SEPARATE":
        cycle = _cycle(mode=mode, manager=manager, approver=approver, suffix="PORTFOLIO-LINK")
    plan = _tactical_plan(cycle) if mode == "SEPARATE" else cycle.plans.get(kind="CONSOLIDATED")
    portfolio = save_group(
        actor=manager,
        kind="portfolio",
        values=dict(
            title="Portfolio navigation",
            description="Execution",
            objective="Deliver",
            manager=manager,
            planned_start=revision.start_date,
            planned_end=revision.end_date,
            unit=plan.unit,
        ),
        planning_plan=plan,
    )
    client.force_login(manager)
    response = client.get(reverse("management:ppm-detail", args=["portfolio", portfolio.pk]))
    assert response.status_code == 200
    html = response.content.decode().split("Associated tactical IT plan</h2>", 1)[1]
    href = next(attrs["href"] for tag, attrs in Elements(html).elements if tag == "a")
    opened = client.get(href, follow=True)
    assert opened.status_code == 200
    assert opened.context["focused_plan"].pk == plan.pk
    assert opened.wsgi_request.planning_perspective == "tactical"


@pytest.mark.django_db
def test_inherited_portfolio_projects_require_planning_visibility(planning_case, user_factory):
    from work.permissions import project_queryset_for_user
    from work.ppm_queries import ManagementData
    from work.ppm_services import save_group

    manager, _, _, _, _, revision, action = planning_case
    _grant_planning_portfolio(manager)
    values = dict(
        title="Execution",
        description="Project",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    project = create_linked_project(actor=manager, action=action, code="PLAN-VISIBILITY", **values)
    portfolio = save_group(
        actor=manager,
        kind="portfolio",
        values={**values, "objective": "Execute"},
        planning_plan=revision.plan,
    )
    role = AccessRole.objects.create(code="PORTFOLIO_READER_ONLY", name="Operational reader")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                code
                for cap in [CapabilityCode.PROJECTS_MANAGE, CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE]
                for code in granular_codes_for_capability(cap)
                if code.endswith(".read")
            ]
        )
    )
    reader = user_factory(role=role)
    assert project_queryset_for_user(reader).filter(pk=project.pk).exists()
    assert ManagementData(reader).project_ids(portfolio) == set()
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}


@pytest.mark.django_db
def test_portfolio_creation_does_not_offer_an_unavailable_institutional_scope(client, planning_case, unit):
    manager, _, _, _, _, revision, _ = planning_case
    role = AccessRole.objects.create(code="PORTFOLIO_UNIT_ONLY", name="Unit portfolios")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE)
        )
    )
    RoleAssignment.objects.create(user=manager, role=role, unit=unit)
    client.force_login(manager)
    response = client.get(reverse("management:planning-portfolio", args=[revision.plan_id]))
    assert response.status_code == 200
    assert not response.context["can_create_portfolio"]
    assert "Create IT Tactical Plan Portfolio" not in response.content.decode()
    assert (
        client.get(
            reverse("management:ppm-create", args=["portfolio"]) + f"?plan={revision.plan_id}"
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_superseding_approved_plan_revision_enqueues_work_reconcile(unit, user_factory):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="X")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)

    revision1 = _revision(plan, foundation, manager)
    objective1, indicator1 = _strategic_content(revision1, manager)
    _tactical_content(revision1, objective1, need, manager)
    submit_plan_revision(revision1, manager, approver)
    _approve_plan(revision1, approver, **_decision("X4-V1"))
    revision1.refresh_from_db()
    assert revision1.state == ICTPlanRevisionState.APPROVED

    reconcile_key = f"work-reconcile:supersede:{revision1.pk}"
    assert not BackgroundJob.objects.filter(job_type="work.reconcile", unique_key=reconcile_key).exists()
    # Today's daily reconciliation has already run; the supersede job must not collide with it.
    BackgroundJob.objects.create(
        job_type="work.reconcile",
        unique_key=f"work-reconcile:{timezone.localdate().isoformat()}",
        status="SUCCEEDED",
    )

    revision2 = _revision(plan, foundation, manager, predecessor=revision1)
    objective2, indicator2 = _strategic_content(revision2, manager, changed=True)
    _tactical_content(revision2, objective2, need, manager)
    submit_plan_revision(revision2, manager, approver)
    _approve_plan(revision2, approver, **_decision("X4-V2"))

    revision1.refresh_from_db()
    assert revision1.state == ICTPlanRevisionState.SUPERSEDED
    # _supersede_approved_plan_revisions bulk-updates without signals; it must enqueue
    # the periodic reconciliation job so tasks derived from the superseded revision
    # (e.g. its monitoring periods) don't go stale until the next daily schedule.
    assert BackgroundJob.objects.filter(job_type="work.reconcile", unique_key=reconcile_key).exists()


@pytest.mark.django_db
def test_appraisal_assigns_the_recorder_and_notifies_the_final_recorder(planning_case, user_factory):
    manager, approver, _, _, _, revision, _ = planning_case
    final_chair = user_factory(superuser=True)
    RoleAssignment.objects.create(user=final_chair, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    final_body = GovernanceBody.objects.create(
        code="CGD-FINAL", name="Digital governance committee", mandate="Approve the plan.", chair=final_chair
    )
    type(revision.plan).objects.filter(pk=revision.plan_id).update(approval_body=final_body)
    submit_plan_revision(revision, manager, approver)

    task = Task.objects.get(source_type="governance", source_object_id=str(revision.pk))
    assert (task.assignee, task.kind, task.status) == (approver, "REVIEW", "TODO")

    decide_plan_revision(revision, approver, **_decision("COM-APPRAISAL"), expected_state="APPRAISAL")

    task.refresh_from_db()
    assert (task.assignee, task.kind, task.status) == (final_chair, "REVIEW", "TODO")
    assert Notification.objects.filter(
        recipient=final_chair,
        dedup_key__startswith=f"planning-plan-stage:{revision.pk}:REVIEW:{final_chair.pk}:",
    ).exists()


@pytest.mark.django_db
def test_open_monitoring_period_becomes_a_dated_task_only_near_its_end(planning_case):
    manager, _, _, _, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.refresh_from_db()
    today = timezone.localdate()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=30),
        due_date=today + timedelta(days=45),
    )

    def open_task():
        assert reconcile_responsibilities({manager.pk})["failures"] == 0
        tasks = Task.objects.filter(source_object_id=str(period.pk))
        return tasks.exclude(status__in=["DONE", "CANCELLED"]).first()

    assert open_task() is None
    type(period).objects.filter(pk=period.pk).update(
        period_end=today + timedelta(days=10), due_date=today + timedelta(days=25)
    )
    # The task carries the period's deadline, so work.deadline_alerts sends D-3/DUE/D+1.
    assert open_task().due_date == today + timedelta(days=25)
    type(period).objects.filter(pk=period.pk).update(
        period_end=today - timedelta(days=5), due_date=today + timedelta(days=10)
    )
    assert open_task().due_date == today + timedelta(days=10)


@pytest.mark.django_db
def test_open_monitoring_period_also_tasks_an_item_owner_off_the_cycle_team(planning_case, user_factory):
    from governance.models import PlanningAction

    manager, _, cycle, _, _, revision, action = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.refresh_from_db()
    owner = user_factory(superuser=True)
    # Same baseline planning capability the cycle owner gets in _cycle(), so the
    # owner can read their own item without joining the cycle team.
    RoleAssignment.objects.create(user=owner, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    PlanningAction.objects.filter(pk=action.pk).update(owner=owner)
    today = timezone.localdate()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=30),
        due_date=today + timedelta(days=45),
    )

    def owner_task():
        assert reconcile_responsibilities({owner.pk})["failures"] == 0
        tasks = Task.objects.filter(source_object_id=str(period.pk), assignee=owner)
        return tasks.exclude(status__in=["DONE", "CANCELLED"]).first()

    # Outside the lead window, the owner (not on the cycle team) gets no task yet.
    assert owner_task() is None
    type(period).objects.filter(pk=period.pk).update(
        period_end=today + timedelta(days=10), due_date=today + timedelta(days=25)
    )
    task = owner_task()
    assert task is not None
    assert task.due_date == today + timedelta(days=25)
    assert "mine=1" in task.source_url
    # The coordinator (cycle owner) still gets their own, separate task for the period,
    # not merged with the owner's task above.
    assert reconcile_responsibilities({manager.pk})["failures"] == 0
    period_tasks = Task.objects.filter(source_object_id=str(period.pk)).exclude(
        status__in=["DONE", "CANCELLED"]
    )
    coordinator_task = period_tasks.exclude(pk=task.pk).first()
    assert coordinator_task is not None
    assert manager.pk in coordinator_task.source_snapshot.get("participant_ids", [])


@pytest.mark.django_db
def test_overdue_action_and_milestone_alert_once_across_daily_runs(planning_case, monkeypatch):
    manager, _, _, _, _, revision, action = planning_case
    milestone = PlanningMilestone.objects.create(
        plan_revision=revision,
        action=action,
        title="Procurement completed",
        due_date=action.planned_start,
        acceptance_criteria="Contract signed.",
    )
    today = timezone.localdate()
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    type(action).objects.filter(pk=action.pk).update(planned_end=today - timedelta(days=1))
    PlanningMilestone.objects.filter(pk=milestone.pk).update(due_date=today - timedelta(days=2))

    schedule_planning_alerts()
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: today + timedelta(days=1))
    schedule_planning_alerts()

    for prefix in (f"planning-action-overdue:{action.pk}:", f"planning-milestone-overdue:{milestone.pk}:"):
        assert Notification.objects.filter(recipient=manager, dedup_key__startswith=prefix).count() == 1


@pytest.mark.django_db
def test_only_the_submitter_withdraws_a_revision_in_deliberation(client, planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    colleague = user_factory(superuser=True)
    RoleAssignment.objects.create(user=colleague, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    add_team_member(cycle, colleague)
    submit_plan_revision(revision, manager, approver)
    approvals = reverse("management:planning-cycle-detail", args=[cycle.pk])
    params = {"tab": "plan", "section": "approvals", "revision": revision.pk}
    withdraw_url = reverse("management:planning-plan-withdraw", args=[revision.pk])
    revision_tasks = Task.objects.exclude(status__in=["DONE", "CANCELLED"]).filter(
        source_object_id=str(revision.pk)
    )
    assert revision_tasks.filter(assignee=approver).exists()

    client.force_login(colleague)
    assert withdraw_url not in client.get(approvals, params).content.decode()
    with pytest.raises(ValidationError, match="submitter"):
        withdraw_plan_revision(revision, colleague, reason="Adjust goals")
    with pytest.raises(ValidationError, match="justification"):
        withdraw_plan_revision(revision, manager, reason="  ")

    client.force_login(manager)
    assert withdraw_url in client.get(approvals, params).content.decode()
    assert client.post(withdraw_url, {"reason": "Adjust goals"}).status_code == 302
    revision.refresh_from_db()
    assert (revision.state, revision.decision_recorder) == (ICTPlanRevisionState.DRAFT, None)
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PLANNING_PLAN_WITHDRAW", object_id=str(revision.pk)
    ).exists()
    assert Notification.objects.filter(
        recipient=approver, dedup_key__startswith=f"planning-plan-withdraw:{revision.pk}:"
    ).exists()
    # The recorder is released: the task moves back to the drafting pool without them.
    assert not revision_tasks.filter(assignee=approver).exists()
    assert all(approver.pk not in task.source_snapshot["participant_ids"] for task in revision_tasks)

    with pytest.raises(ValidationError, match="not in deliberation"):
        withdraw_plan_revision(revision, manager, reason="Adjust goals")


@pytest.mark.django_db
def test_plan_submission_controls_require_publish_rights(client, planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    editor = user_factory()
    role = AccessRole.objects.create(code="PLANNING_EDITOR_ONLY", name="Planning editor")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["governance.planning.read", "governance.planning.update"])
    )
    RoleAssignment.objects.create(user=editor, role=role, unit=None)
    add_team_member(cycle, editor)
    approvals = reverse("management:planning-cycle-detail", args=[cycle.pk])
    params = {"tab": "plan", "section": "approvals", "revision": revision.pk}
    submit_url = reverse("management:planning-plan-submit", args=[revision.pk])

    client.force_login(manager)
    assert submit_url in client.get(approvals, params).content.decode()
    client.force_login(editor)
    page = client.get(approvals, params)
    assert page.context["editable"]
    assert submit_url not in page.content.decode()

    submit_plan_revision(revision, manager, approver)
    # A submitter without publish rights (e.g. revoked after submitting) gets no withdraw form.
    type(revision).objects.filter(pk=revision.pk).update(submitted_by=editor)
    withdraw_url = reverse("management:planning-plan-withdraw", args=[revision.pk])
    assert withdraw_url not in client.get(approvals, params).content.decode()


@pytest.mark.django_db
def test_plan_revision_task_requires_cycle_visibility(planning_case, user_factory, unit, other_unit):
    from work.models import Task
    from work.permissions import can_view_task, task_queryset_for_user
    from work.reconciliation import reconcile_responsibilities

    manager, _, cycle, _, _, revision, _ = planning_case
    type(cycle).objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    through = type(cycle).covered_units.through
    through.objects.bulk_create([through(planningcycle_id=cycle.pk, organizationunit_id=unit.pk)])
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="TASK_OTHER_PLANNING_READER", name="Other unit planning reader")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={"management.tasks.read", "management.tasks.update", "governance.planning.read"}
        )
    )
    RoleAssignment.objects.create(user=reader, role=role, unit=other_unit)
    assert reconcile_responsibilities({manager.pk})["failures"] == 0
    tasks = Task.objects.filter(source_type="governance", source_object_id=str(revision.pk))
    assert tasks.exists()
    for task in tasks:
        assert not can_view_task(reader, task)
        assert not task_queryset_for_user(reader).filter(pk=task.pk).exists()
        assert can_view_task(manager, task)
