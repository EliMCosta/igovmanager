import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from governance.models import (
    PlanningFoundationRevision,
    PlanningNeed,
    PlanningNeedCampaign,
    PlanningNeedScore,
    PlanningPriorityCriterion,
)
from governance.services.planning import (
    add_default_priority_criteria,
    consolidate_need_campaign,
    override_need_rank,
    score_need,
)
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _scoring_state(need, foundation):
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="CLOSED")
    PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    PlanningNeed.objects.filter(pk=need.pk).update(state="ACCEPTED")


def test_scores_are_entered_on_one_grid(client, planning_case):
    manager, _approver, _cycle, foundation, need, _revision, _action = planning_case
    _scoring_state(need, foundation)
    PlanningNeedScore.objects.filter(need=need).delete()
    criteria = list(foundation.priority_criteria.order_by("sort_order", "code"))
    client.force_login(manager)
    url = reverse("management:planning-need-scores", args=[need.campaign_id])
    page = client.get(url)
    assert page.status_code == 200 and page.context["unscored"] >= 1
    data = {f"score_{need.pk}_{criterion.code}": "4" for criterion in criteria}
    data[f"score_{need.pk}_{criteria[0].code}"] = "9"
    page = client.post(url, data)
    assert page.status_code == 200
    assert page.context["rows"][0]["cells"][0]["value"] == "9"
    assert f"Enter a score from 0 to 5 for {criteria[0].name}." in page.content.decode()
    data[f"score_{need.pk}_{criteria[0].code}"] = "5"
    assert client.post(url, data).status_code == 302
    assert PlanningNeedScore.objects.filter(need=need).count() == len(criteria)


def test_consolidation_lists_every_unscored_need(planning_case):
    manager, _approver, _cycle, foundation, need, _revision, _action = planning_case
    _scoring_state(need, foundation)
    PlanningNeedScore.objects.filter(need=need).delete()
    with pytest.raises(ValidationError) as error:
        consolidate_need_campaign(need.campaign, manager)
    assert need.code in " ".join(error.value.messages)


def test_changing_scores_criteria_or_ranks_requires_consolidating_again(planning_case):
    manager, _approver, _cycle, foundation, need, _revision, _action = planning_case
    _scoring_state(need, foundation)
    campaign = need.campaign

    def consolidated_again():
        consolidate_need_campaign(campaign, manager)
        campaign.refresh_from_db()
        assert campaign.state == "CONSOLIDATED"

    def invalidated():
        campaign.refresh_from_db()
        return campaign.state == "CLOSED"

    consolidated_again()
    criteria = list(PlanningPriorityCriterion.objects.filter(foundation_id=foundation.pk))
    score_need(need, manager, {criterion.code: (2, "Rescored") for criterion in criteria})
    assert invalidated()
    consolidated_again()
    criteria[0].description = "Clarified"
    criteria[0].save()
    assert invalidated()
    consolidated_again()
    override_need_rank(need, manager, rank=2, reason="Committee decision.")
    assert invalidated()


def test_default_gut_criteria(planning_case):
    manager, _approver, _cycle, foundation, need, _revision, _action = planning_case
    PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    PlanningNeedScore.objects.filter(criterion__foundation=foundation).delete()
    PlanningPriorityCriterion.objects.filter(foundation=foundation).delete()
    created = add_default_priority_criteria(foundation, manager)
    assert [item.code for item in created] == ["G", "U", "T"]
    assert sum(item.weight for item in created) == 100
    with pytest.raises(ValidationError):
        add_default_priority_criteria(foundation, manager)


def test_unchanged_rows_are_not_rescored(client, planning_case):
    from core.models import AuditEvent

    manager, _approver, _cycle, foundation, need, _revision, _action = planning_case
    _scoring_state(need, foundation)
    criteria = list(foundation.priority_criteria.order_by("sort_order", "code"))
    client.force_login(manager)
    url = reverse("management:planning-need-scores", args=[need.campaign_id])
    data = {f"score_{need.pk}_{criterion.code}": "3" for criterion in criteria}
    assert client.post(url, data).status_code == 302
    events = AuditEvent.objects.filter(action="WORKFLOW_PLANNING_NEED_SCORE").count()
    assert client.post(url, data).status_code == 302
    assert AuditEvent.objects.filter(action="WORKFLOW_PLANNING_NEED_SCORE").count() == events
