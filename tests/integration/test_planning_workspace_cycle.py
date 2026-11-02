from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone, translation

from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    Notification,
    NotificationSeverity,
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
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning_workspace import add_team_member
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from work.models import Task
from work.reconciliation import reconcile_responsibilities

planning_case = _fixture_planning_case


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["strategy", "tactical"])
@pytest.mark.parametrize("state", ["DRAFT", "APPROVED"])
def test_open_revision_from_overview_displays_plan(client, planning_case, route, state):
    from tests.support.frontend import Elements
    from tests.support.planning import _revision

    manager, _, _, _, _, historical, _ = planning_case
    # The revision selector appears once the plan has more than one revision.
    type(historical).objects.filter(pk=historical.pk).update(state="SUPERSEDED")
    revision = _revision(historical.plan, historical.foundation, manager, predecessor=historical)
    type(revision).objects.filter(pk=revision.pk).update(state=state)
    client.force_login(manager)
    # A consolidated plan opens from either detail route and starts on its strategy section.
    url = reverse(f"management:planning-{route}-detail", args=[revision.plan_id])
    overview = client.get(url, {"tab": "overview", "revision": str(revision.pk), "q": "retained"})
    assert overview.status_code == 200
    # Submit the rendered revision selector, including its hidden navigation fields.
    html = overview.content.decode()
    heading = next(attrs for tag, attrs in Elements(html).elements if tag == "h1")
    assert f"revision={revision.pk}" in heading["data-palette-url"]
    assert f"Revision {revision.revision}" in heading["data-palette-context"]
    assert "Overview" in heading["data-palette-context"]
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
    assert opened.context["section"] == "strategy"
    assert ("q", "retained") in opened.context["list_filters"]
    assert "management/_planning_plan.html" in [template.name for template in opened.templates]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "params",
    [{}, {"tab": "overview"}, {"tab": "plan", "section": "resources"}, {"tab": "preparation"}],
)
def test_palette_recent_preserves_the_rendered_planning_phase(client, planning_case, params):
    from tests.support.frontend import Elements

    manager, _, _, _, _, revision, _ = planning_case
    client.force_login(manager)
    page = client.get(
        reverse("management:planning-strategy-detail", args=[revision.plan_id]),
        {"revision": str(revision.pk), **params},
    )
    assert page.status_code == 200
    heading = next(attrs for tag, attrs in Elements(page.content.decode()).elements if tag == "h1")
    recent = client.get(heading["data-palette-url"])
    assert recent.status_code == 200
    assert recent.context["revision"].pk == revision.pk
    assert recent.context["tab"] == page.context["tab"]
    if page.context["tab"] == "plan":
        assert recent.context["section"] == page.context["section"]


@pytest.mark.django_db
def test_overview_offers_drafting_the_plan_once_the_base_is_approved(client, unit, user_factory):
    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, suffix="DRAFT")
    _approved_foundation(cycle, manager, approver, unit)
    strategic = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    manager.set_unusable_password()  # an SSO-style account: no local MFA enrollment
    manager.save(update_fields=["password"])
    client.force_login(manager)
    page = client.get(reverse("management:planning-cycle-detail", args=[cycle.pk]), {"tab": "overview"})
    assert page.status_code == 200, page.get("Location")
    assert page.context["draft_plan"].pk == strategic.pk
    html = page.content.decode()
    assert reverse("management:planning-plan-revision-create", args=[strategic.pk]) in html
    assert "Draft the plan" in html
    roadmap = html.split('id="planning-progress"', 1)[1].split("</section>", 1)[0]
    assert "The planning base is approved" in roadmap
    assert "Complete preparation, then the needs inventory" not in roadmap
    assert reverse("management:planning-plan-revision-create", args=[strategic.pk]) in roadmap


@pytest.mark.django_db
def test_collection_closes_with_drafts_and_triage_continues(planning_case, client):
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
        title="Submitted with an institutional objective",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    # The alignment is asked when sending, not only when accepting.
    with pytest.raises(ValidationError):
        submit_need(sent, manager)
    source = need.institutional_alignments.first()
    PlanningNeedAlignment.objects.create(
        need=sent,
        institutional_objective_version=source.institutional_objective_version,
        rationale="Institutional contribution",
    )
    submit_need(sent, manager)
    sent.refresh_from_db()
    assert sent.state == "SUBMITTED"
    first_submission = sent.submitted_at
    close_need_campaign(campaign, manager)
    campaign.refresh_from_db()
    # The closed collection asks to resolve triage and returns only while some remain (R7-PLAN-05).
    client.force_login(manager)
    needs_tab = reverse("management:planning-cycle-detail", args=[campaign.foundation.cycle_id])

    def outstanding():
        return client.get(needs_tab, {"tab": "needs", "foundation": foundation.pk}).context[
            "campaign_outstanding"
        ]

    assert outstanding()
    with pytest.raises(ValidationError):
        ensure_need_campaign_collecting(campaign, need=draft)
    with pytest.raises(ValidationError, match="outstanding needs"):
        consolidate_need_campaign(campaign, manager)
    sent.refresh_from_db()
    ensure_need_alignment_editor(manager, sent)
    triage_need(sent, manager, outcome="RETURNED", reason="Complete the benefit")
    sent.refresh_from_db()
    ensure_need_campaign_collecting(campaign, need=sent)
    submit_need(sent, manager)
    triage_need(sent, manager, outcome="ACCEPTED")
    sent.refresh_from_db()
    assert sent.submitted_at == first_submission
    assert not outstanding()
    from core.models import Notification

    # The coordinator submitting the need is not told of it (R4-PLAN-06).
    assert not Notification.objects.filter(
        dedup_key__startswith=f"planning-need-submitted:{sent.pk}:"
    ).exists()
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
@pytest.mark.parametrize("tab", ["overview", "plan", "preparation", "needs", "monitoring"])
def test_plan_content_issues_link_to_the_tab_where_they_are_fixed(client, planning_case, tab):
    # PL6: a goal issue must route to "Goals and actions" (not "Strategy"), and a
    # need-disposition issue must route to "Goals and actions" too, not the "Approvals"
    # fallback — both are edited under the tactical "actions" section.
    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    action.goal.indicator_commitments.clear()
    set_need_disposition(revision, need, manager, state="DEFERRED", reason="No capacity this fiscal year")
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).update(reason="")

    issues = plan_content_issues(revision)
    # Asked once, by the solution and the plan alike, opening the goal's form (R13-PLAN-03).
    (goal_issue,) = [
        issue for issue in issues if action.goal.code in issue and "Justify the delay" not in issue
    ]
    assert goal_issue.url == reverse(
        "management:planning-content-edit", args=["goal", action.goal.plan_revision_id, action.goal.pk]
    )
    delay_issue = next(issue for issue in issues if "Justify the delay" in issue)
    assert goal_issue.section == "actions"
    assert delay_issue.section == "actions"

    client.force_login(manager)
    url = reverse("management:planning-tactical-detail", args=[revision.plan_id])
    response = client.get(url, {"tab": tab, "revision": str(revision.pk)})
    assert response.status_code == 200
    pending = {item["message"]: item["url"] for item in response.context["overview_pending"]}
    assert pending[goal_issue].startswith(goal_issue.url)
    assert "tab=plan" in pending[delay_issue] and "section=actions" in pending[delay_issue]

    html = response.content.decode()
    assert html.count('id="planning-progress"') == 1
    roadmap = html.split('id="planning-progress"', 1)[1].split("</section>", 1)[0]
    assert "Revision roadmap" in roadmap
    assert 'id="planning-next-task"' in roadmap
    assert "Open pending item" in roadmap
    assert goal_issue.url in roadmap
    assert "How planning, compliance and risks connect" in roadmap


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
    swot = client.get(reverse("management:planning-content-create", args=["swot", foundation.pk]))
    assert swot.context["form"]["kind"].label == "Quadrant"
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
def test_action_alignment_offers_levels_with_objectives_and_refuses_a_level_left_empty(client, planning_case):
    from governance.models import PlanningTacticalObjective

    manager, _, _, _, _, revision, action = planning_case
    client.force_login(manager)
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    form = client.get(edit).context["form"]
    payload = {name: form[name].value() for name in form.fields}
    payload = {
        name: "on" if value is True else value
        for name, value in payload.items()
        if value is not False and value not in (None, "")
    }
    # A level kept without its objective is refused, not saved with the previous one and no goal (R12-PLAN-01).
    response = client.post(edit, payload | {"alignment_objective": ""})
    assert response.status_code == 200
    assert response.context["form"].errors["alignment_objective"] == [
        "Select an objective at the chosen level."
    ]
    assert "data-cleared" in str(form["alignment_level"])
    # A level with no objective to choose is not offered.
    from governance.action_forms import PlanningActionForm

    form = PlanningActionForm(instance=action)
    form.fields["tactical_objective"].queryset = PlanningTacticalObjective.objects.none()
    form.configure_alignment()
    assert {value for value, _label in form.fields["alignment_level"].choices} == {"STRATEGIC", "OPERATIONAL"}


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
    # Its requester hears once per cycle that the demand is in an approved plan, not once per revision.
    assert (
        Notification.objects.filter(
            dedup_key__startswith=f"planning-demand-planned:{need.inventory_item_id}:"
        ).count()
        == 1
    )
    # _supersede_approved_plan_revisions bulk-updates without signals; it must enqueue
    # the periodic reconciliation job so tasks derived from the superseded revision
    # (e.g. its monitoring periods) don't go stale until the next daily schedule.
    assert BackgroundJob.objects.filter(job_type="work.reconcile", unique_key=reconcile_key).exists()


@pytest.mark.django_db
def test_appraisal_assigns_the_recorder_and_notifies_the_final_recorder(
    planning_case, user_factory, django_capture_on_commit_callbacks
):
    manager, approver, _, _, _, revision, _ = planning_case
    final_chair = user_factory(superuser=True)
    RoleAssignment.objects.create(user=final_chair, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    final_body = GovernanceBody.objects.create(
        code="CGD-FINAL", name="Digital governance committee", mandate="Approve the plan.", chair=final_chair
    )
    type(revision.plan).objects.filter(pk=revision.plan_id).update(
        approval_body=final_body, approval_body_customized=True
    )
    with django_capture_on_commit_callbacks(execute=True):
        submit_plan_revision(revision, manager, approver)

    task = Task.objects.get(source_type="governance", source_object_id=str(revision.pk))
    assert (task.assignee, task.kind, task.status) == (approver, "REVIEW", "TODO")
    about = f"governance.ictplanrevision:{revision.pk}"
    appraise = Notification.objects.get(recipient=approver, about=about)
    assert appraise.severity == NotificationSeverity.ACTION and appraise.read_at is None

    with django_capture_on_commit_callbacks(execute=True):
        decide_plan_revision(revision, approver, **_decision("COM-APPRAISAL"), expected_state="APPRAISAL")

    task.refresh_from_db()
    assert (task.assignee, task.kind, task.status) == (final_chair, "REVIEW", "TODO")
    # The appraisal answers its request; the final approval asks its own recorder.
    appraise.refresh_from_db()
    assert appraise.read_at is not None
    approve = Notification.objects.get(
        recipient=final_chair,
        dedup_key__startswith=f"planning-plan-stage:{revision.pk}:REVIEW:{final_chair.pk}:",
    )
    assert approve.severity == NotificationSeverity.ACTION and approve.read_at is None
    # The submitter hears the draft was appraised, not that it was approved.
    appraised = Notification.objects.get(recipient=manager, dedup_key__startswith="planning-plan-decision:")
    with translation.override("en"):
        assert appraised.display_title == f"Draft appraised — awaiting final approval: {revision.plan.code}"

    with django_capture_on_commit_callbacks(execute=True):
        decide_plan_revision(revision, final_chair, **_decision("FINAL"), expected_state="REVIEW")

    approve.refresh_from_db()
    assert approve.read_at is not None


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
def test_only_the_submitter_withdraws_a_revision_in_deliberation(
    client, planning_case, user_factory, django_capture_on_commit_callbacks
):
    manager, approver, cycle, _, _, revision, _ = planning_case
    colleague = user_factory(superuser=True)
    RoleAssignment.objects.create(user=colleague, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    add_team_member(cycle, colleague)
    with django_capture_on_commit_callbacks(execute=True):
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
    with django_capture_on_commit_callbacks(execute=True):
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


@pytest.mark.django_db
def test_revision_roadmap_and_dependencies_are_available_in_portuguese(client, planning_case):
    from core.models import UserIdentity

    manager, _, _, _, _, revision, _ = planning_case
    UserIdentity.objects.filter(user=manager).update(preferred_language="pt-br")
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-tactical-detail", args=[revision.plan_id]),
        {"tab": "plan", "revision": str(revision.pk)},
    )
    assert response.status_code == 200
    html = response.content.decode()
    assert "Roteiro da revisão" in html
    assert "Como planejamento, conformidade e riscos se conectam" in html
    assert "Ir para Ações e entregas" in html
    assert "o vínculo em uma minuta, por si só, não autoriza a execução" in html


@pytest.mark.parametrize("state", ["REVIEW", "APPRAISAL"])
def test_revision_roadmap_keeps_pending_items_beside_deliberation(state):
    from django.template.loader import render_to_string

    html = render_to_string(
        "management/_planning_progress.html",
        {
            "revision": {"state": state},
            "overview_pending": [
                {"message": "Unresolved dependency", "url": "/resolve-dependency/", "owner": "Coordinator"}
            ],
        },
    )
    assert "Awaiting decision of" in html
    assert "Unresolved dependency" in html
    assert "/resolve-dependency/" in html
    assert "Coordinator" in html
    assert "Resolve these items before submitting" not in html


@pytest.mark.parametrize("state", ["PREPARATION_REVIEW", "INVENTORY_REVIEW"])
def test_revision_roadmap_follows_foundation_deliberation(state):
    from django.template.loader import render_to_string

    html = render_to_string(
        "management/_planning_progress.html",
        {"foundation": {"state": state}, "preparation_url": "/preparation/", "needs_url": "/needs/"},
    )
    assert "Awaiting decision of" in html
    assert "Complete preparation, then the needs inventory" not in html
