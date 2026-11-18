import pytest
from django.urls import reverse

from compliance.forms import AssessmentForm, RiskLinkForm
from compliance.models import ComplianceProgram, ControlAssessment
from compliance.services.journey import assessment_guidance
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.planning_workspace import planning_case as _planning_case

catalog_factory = _catalog_factory
planning_case = _planning_case

pytestmark = pytest.mark.django_db


@pytest.fixture
def case(catalog_factory, user_factory, unit):
    return beginner_campaign(catalog_factory, user_factory, unit)


@pytest.mark.parametrize(
    "actor,expected",
    [("manager", "draft"), ("reviewer", "submitted"), ("auditor", None), ("other_reviewer", None)],
)
def test_campaign_pending_rows_show_roles_and_real_action_gates(client, case, actor, expected):
    client.force_login(getattr(case, actor))
    page = client.get(reverse("compliance:campaign-detail", args=[case.campaign.pk]), {"assessments": "mine"})
    assert page.status_code == 200
    assert [item.pk for item in page.context["visible_assessments"] if item.guidance["can_act"]] == (
        [getattr(case, expected).pk] if expected else []
    )
    assert len(page.context["visible_assessments"]) == 2
    assert page.context["assessment_selection"] == "pending"
    assert all(key != "mine" for key, _, _ in page.context["assessment_filters"])
    assert "Your role:" in page.text
    assert page.context["progress"]["total"] == 3
    assert page.context["progress"]["approved"] == 1
    assert page.context["next_action"]["can_act"] is bool(expected)
    first = page.context["visible_assessments"][0]
    panel = page.context["next_action"]
    assert panel["control_code"] == first.program_control.control.code
    assert panel["responsible"] == first.guidance["responsible"]
    assert panel["step"] == first.guidance["step"]
    assert panel["action"] == (first.guidance["action"] if expected else "Pending control assessments")
    if expected:
        assert first.pk == getattr(case, expected).pk
        assert first.guidance["action_url"] != panel["action_url"]
    assert page.context["next_action"]["action_url"] == "#campaign-assessments"
    assert 'href="#campaign-assessments"' in page.text
    assert 'id="campaign-assessments"' in page.text


def test_campaign_defaults_to_pending_and_keeps_history_and_scope(client, case):
    url = reverse("compliance:campaign-detail", args=[case.campaign.pk])
    client.force_login(case.manager)
    page = client.get(url)
    assert {item.pk for item in page.context["visible_assessments"]} == {case.draft.pk, case.submitted.pk}
    assert page.context["visible_assessments"][0].pk == case.draft.pk
    history = client.get(url, {"assessments": "all"})
    assert len(history.context["visible_assessments"]) == 4
    assert history.context["next_action"]["action_url"] == "?assessments=pending#campaign-assessments"
    assert client.get(url, {"assessments": "invalid"}).context["assessment_selection"] == "pending"
    client.force_login(case.outsider)
    assert client.get(url).status_code in {403, 404}
    from tests.support.frontend import Elements

    links = [
        attrs["href"]
        for tag, attrs in Elements(page.text).elements
        if tag == "a" and "assessments=" in attrs.get("href", "")
    ]
    assert len(links) == 2


def test_archived_campaign_defaults_to_history_and_exposes_no_execution(client, case):
    ComplianceProgram.objects.filter(pk=case.program.pk).update(status="ARCHIVED")
    client.force_login(case.manager)
    page = client.get(reverse("compliance:campaign-detail", args=[case.campaign.pk]))
    assert page.context["assessment_selection"] == "all"
    assert all(not item.guidance["can_act"] for item in page.context["visible_assessments"])
    assert not page.context["can_manage"]


def test_pending_actions_exclude_submitter_even_if_executor_changes(client, case):
    ControlAssessment.objects.filter(pk=case.submitted.pk).update(executor=case.reviewer, reviewer=None)
    client.force_login(case.manager)
    page = client.get(reverse("compliance:campaign-detail", args=[case.campaign.pk]), {"assessments": "mine"})
    assert [item.pk for item in page.context["visible_assessments"] if item.guidance["can_act"]] == [
        case.draft.pk
    ]


def test_risk_search_preserves_server_scope_and_existing_closed_links(case):
    form = RiskLinkForm(program=case.program, finding=case.finding, user=case.manager)
    assert set(form.fields["risks"].queryset) == {case.first, case.second}
    assert form.fields["risks"].widget.attrs["data-searchable"] == "true"
    for risk in (case.closed, case.foreign):
        assert not RiskLinkForm(
            {"risks": [risk.pk]}, program=case.program, finding=case.finding, user=case.manager
        ).is_valid()
    case.finding.risks.add(case.closed)
    offered = RiskLinkForm(program=case.program, finding=case.finding, user=case.manager)
    assert case.closed in offered.fields["risks"].queryset
    assessment_form = AssessmentForm(instance=case.draft, user=case.manager)
    assert assessment_form.fields["risks"].widget.attrs["data-searchable"] == "true"
    compact = assessment_guidance(case.draft, case.manager, include_pending=False)
    detailed = assessment_guidance(case.draft, case.manager)
    assert compact["action_url"] == detailed["action_url"]
    assert compact["pending"] == [] and detailed["pending"]


def test_planning_complementary_groups_are_disclosures_and_preserve_revision(client, planning_case):
    manager, _, _, _, _, revision, _ = planning_case
    client.force_login(manager)
    url = reverse("management:planning-tactical-detail", args=[revision.plan_id])
    page = client.get(url, {"revision": revision.pk, "tab": "plan", "section": "actions"})
    assert page.status_code == 200
    assert '<details class="panel mb-4" id="group-annex">' in page.text
    assert '<details class="panel mb-4" id="group-action" open>' in page.text
    assert 'id="planning-additional-options"' in page.text
    assert page.context["revision"].pk == revision.pk
    assert not page.context["needs_disposition_pending"]
    assert '<details class="panel mb-4" id="planning-need-destinations">' in page.text


def test_unresolved_need_decision_stays_open_and_other_pending_items_remain_available(client, planning_case):
    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    action.needs.clear()
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).delete()
    client.force_login(manager)
    page = client.get(
        reverse("management:planning-tactical-detail", args=[revision.plan_id]),
        {"revision": revision.pk, "tab": "plan", "section": "actions"},
    )
    assert page.context["needs_disposition_pending"]
    assert '<details class="panel mb-4" id="planning-need-destinations" open>' in page.text
    assert len(page.context["overview_pending"]) > 1
    assert 'id="planning-next-task"' in page.text
    assert 'id="planning-other-pending"' in page.text
    assert all(str(item["message"]) in page.text for item in page.context["overview_pending"])


@pytest.mark.parametrize(
    "state,covered,reason,unresolved",
    [
        (None, False, "", True),
        (None, True, "", False),
        ("PENDING", False, "", True),
        ("PENDING", True, "", False),
        ("INCLUDED", False, "", True),
        ("INCLUDED", True, "", False),
        ("DEFERRED", True, "Budget constraint", True),
        ("DEFERRED", False, "   ", True),
        ("DEFERRED", False, "Budget constraint", False),
    ],
)
def test_need_destinations_stay_open_for_every_domain_issue(
    client, planning_case, state, covered, reason, unresolved
):
    from governance.models import PlanningNeedDisposition
    from governance.services.planning import _need_disposition_issues

    manager, _, _, _, need, revision, action = planning_case
    if not covered:
        action.needs.remove(need)
    decisions = PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need)
    if state is None:
        decisions.delete()
    else:
        # A pre-existing decision can become inconsistent when action coverage changes.
        decisions.update(state=state, reason=reason)
    assert bool(_need_disposition_issues(revision, {need.pk} if covered else set())) is unresolved
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-tactical-detail", args=[revision.plan_id]),
        {"revision": revision.pk, "tab": "plan", "section": "actions"},
    )
    assert response.context["needs_disposition_pending"] is unresolved
