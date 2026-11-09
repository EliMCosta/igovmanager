"""Cross-role checks for the GRC guidance and its existing business gates."""

import re
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from compliance.models import AssessmentCampaign, CampaignStatus, ControlAssessment
from core.models import Role
from governance.services import pdca
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.institutional_grc import grc_case as _grc_case

catalog_factory = _catalog_factory
grc_case = _grc_case
pytestmark = pytest.mark.django_db


@pytest.fixture
def campaign_case(catalog_factory, user_factory, unit):
    return beginner_campaign(catalog_factory, user_factory, unit)


def test_risk_without_actions_can_be_sent_and_return_is_independent(grc_case, user_factory, client):
    owner, _, _, _, risk = grc_case
    type(risk).objects.filter(pk=risk.pk).update(external_decision_required=True)
    risk.refresh_from_db()
    url = reverse("management:risk-treatment", args=[risk.pk])
    client.force_login(owner)
    page = client.get(url)
    assert "No action is registered for this treatment" in page.text
    assert "#treatment-add-action" in page.text
    action_panel = page.text.split('id="treatment-add-action"', 1)[1].split("</details>", 1)[0]
    assert "Register mitigation action" in action_panel and 'name="action" value="task"' in action_panel
    assert "This treatment needs an approved external decision" in page.text
    today = timezone.localdate().isoformat()
    sent = client.post(
        url,
        {
            "action": "send",
            "authority": "Committee",
            "reference": "PRIVATE-UX-123",
            "sent_on": today,
            "expected_on": today,
        },
    )
    assert sent.status_code == 302
    referral = risk.referrals.get()
    assert referral.outcome == "PENDING" and not risk.treatment_actions.exists()
    page = client.get(url)
    assert "A referral is already awaiting external return" in page.text
    assert f'id="referral-return-{referral.pk}"' not in page.text
    reader = user_factory(role=Role.AUDITOR)
    client.force_login(reader)
    page = client.get(url)
    assert "PRIVATE-UX-123" not in page.text
    assert "#treatment-add-action" not in page.text
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(reviewer)
    assert f'id="referral-return-{referral.pk}"' in client.get(url).text
    returned = client.post(
        url,
        {
            "action": "return",
            "referral": str(referral.pk),
            "outcome": "RETURNED",
            "decided_on": today,
            "notes": "Clarify the response",
        },
    )
    assert returned.status_code == 302
    referral.refresh_from_db()
    assert referral.outcome == "RETURNED" and referral.returned_by == reviewer
    assert "did not approve this treatment" in client.get(url).text


def test_planning_gate_guidance_respects_configuration_and_acceptance(grc_case, client, monkeypatch):
    owner, _, _, _, risk = grc_case
    client.force_login(owner)
    url = reverse("management:risk-treatment", args=[risk.pk])
    monkeypatch.setattr("governance.services.pdca.planning_enforced", lambda: False)
    page = client.get(url)
    assert page.context["treatment_planning_status"] == "not_required"
    assert "Planning coverage is not required by the current configuration." in page.text
    monkeypatch.setattr("governance.services.pdca.planning_enforced", lambda: True)
    page = client.get(url)
    assert page.context["treatment_planning_status"] == "pending"
    assert "The treatment waits for an authorized planning action." in page.text
    # The gate applies when entering treatment; an already-running treatment must not be
    # falsely described as blocked just because coverage later becomes unavailable.
    type(risk).objects.filter(pk=risk.pk).update(status="TREATING")
    page = client.get(url)
    assert "Current planning coverage is not authorized" in page.text
    assert "The treatment waits for an authorized planning action." not in page.text
    type(risk).objects.filter(pk=risk.pk).update(response="ACCEPT")
    page = client.get(url)
    assert page.context["treatment_planning_status"] == "not_applicable"
    assert "An accepted risk is monitored without treatment" in page.text


def test_pending_coverage_status_does_not_query_each_linked_action(grc_case, planning_case):
    *_, risk = grc_case
    *_, action = planning_case
    model = type(action)
    copies = []
    for number in range(4):
        values = {
            field.attname: getattr(action, field.attname)
            for field in model._meta.concrete_fields
            if not field.primary_key
        }
        values["code"] = f"UX-COVERAGE-{number}"
        copies.append(model(**values))
    model.objects.bulk_create(copies)
    counts = []
    for linked in ([action], [action, *copies]):
        for item in linked:
            item.governance_risks.add(risk)
        with CaptureQueriesContext(connection) as queries, pytest.raises(ValidationError):
            pdca.require_risk(risk, explain=False)
        counts.append(len(queries))
    assert counts[1] <= counts[0] + 1


def test_compliance_shortcuts_keep_scope_and_reach_the_correct_queues(campaign_case, client):
    case = campaign_case
    dashboard = reverse("compliance:dashboard")
    client.force_login(case.manager)
    page = client.get(dashboard)
    assert "?focus=mine" in page.text and "Assessments awaiting my review" in page.text
    mine = client.get(reverse("compliance:assessment-list"), {"focus": "mine"})
    assert case.draft.pk in {a.pk for a in mine.context["page"]}
    client.force_login(case.reviewer)
    page = client.get(dashboard)
    review_url = page.context["compliance_dashboard"]["urls"]["review_queue"]
    assert parse_qs(urlsplit(review_url).query)["scope_unit"] == ["all"]
    queue = client.get(review_url)
    assert case.submitted.pk in {a.pk for a in queue.context["page"]}
    assert case.draft.pk not in {a.pk for a in queue.context["page"]}
    client.force_login(case.outsider)
    assert client.get(reverse("compliance:assessment-detail", args=[case.submitted.pk])).status_code in {
        403,
        404,
    }


def test_dashboard_maturity_links_list_only_controls_in_the_averages(campaign_case, client):
    case = campaign_case
    now = timezone.now()
    # Include a historical not-applicable result with a score and a stale measured result.
    ControlAssessment.objects.filter(pk=case.draft.pk).update(
        state="APPROVED", result="NOT_APPLICABLE", actual_maturity=5, approved_at=now
    )
    ControlAssessment.objects.filter(pk=case.removed.pk).update(
        state="APPROVED", result="CONFORMS", actual_maturity=1, approved_at=now
    )
    stale = case.removed.program_control
    stale.next_due = timezone.localdate() - timedelta(days=1)
    stale.save(update_fields=["next_due"])

    client.force_login(case.manager)
    dashboard = client.get(reverse("compliance:dashboard"))
    context = dashboard.context["compliance_dashboard"]
    assert context["maturity"] == {"current": 3.0, "target": 3.0}
    for key in ("maturity_current", "maturity_target"):
        drilldown = client.get(context["urls"][key])
        assert drilldown.status_code == 200
        assert drilldown.context["applied_filters"] == ["Included in maturity averages"]
        assert [row["assessment"].pk for row in drilldown.context["page"]] == [case.approved.pk]


def test_campaign_shortcuts_preserve_filters_and_history(campaign_case, client):
    case = campaign_case
    today = timezone.localdate()
    historical = AssessmentCampaign.objects.create(
        program=case.program,
        baseline=case.campaign.baseline,
        name="Revisão anterior",
        starts_on=today,
        due_date=today + timedelta(days=5),
        status=CampaignStatus.COMPLETED,
        created_by=case.manager,
    )
    client.force_login(case.manager)
    page = client.get(reverse("compliance:campaign-list"), {"q": "Revisão", "sort": "name", "page": 2})
    active_query = parse_qs(urlsplit(page.context["active_campaigns_url"]).query)
    all_query = parse_qs(urlsplit(page.context["all_campaigns_url"]).query)
    assert active_query["q"] == ["Revisão"] and active_query["sort"] == ["name"]
    assert active_query["status"] == ["ACTIVE"] and "page" not in active_query
    assert "status" not in all_query and "page" not in all_query
    active = client.get(page.context["active_campaigns_url"])
    history = client.get(page.context["all_campaigns_url"])
    assert {x.pk for x in active.context["campaigns"]} == {case.campaign.pk}
    assert {x.pk for x in history.context["campaigns"]} == {case.campaign.pk, historical.pk}


def test_governance_planning_shortcut_obeys_navigation_access(client, user_factory, unit):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    page = client.get(reverse("management:governance-overview"))
    assert page.context["planning_shortcut"]
    assert "Open IT planning and monitoring" in page.text
    assert reverse("management:planning-list") in page.text
    client.force_login(user_factory(role=Role.PROJECT_MANAGER, unit=unit))
    page = client.get(reverse("management:governance-overview"))
    assert not page.context["planning_shortcut"]
    assert "Open IT planning and monitoring" not in page.text
    assert client.get(reverse("management:planning-list")).status_code == 403


def test_program_coverage_explains_the_actual_numerator_and_denominator(campaign_case, client):
    case = campaign_case
    client.force_login(case.manager)
    page = client.get(reverse("compliance:program-detail", args=[case.program.pk]))
    coverage = next(item for item in page.context["summary"] if item.get("is_coverage"))
    assert coverage["evaluated"] == 1 and coverage["total"] == 4
    assert "1 of 4 effective controls" in page.text
    assert "This is not the percentage of compliant controls." in page.text


def test_approved_revision_monitoring_link_keeps_the_selected_revision(planning_case, client):
    manager, _, cycle, _, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state="APPROVED")
    type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {"revision": str(revision.pk), "tab": "plan", "section": "actions"},
    )
    assert "Monitoring records progress separately and does not change the approved plan." in page.text
    link = re.search(r'<a href="([^"]+)">Open monitoring</a>', page.text)
    assert link
    params = parse_qs(urlsplit(unescape(link.group(1))).query)
    assert params["revision"] == [str(revision.pk)] and params["tab"] == ["execution"]
