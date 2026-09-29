import pytest
from django.urls import reverse

from governance.models import PlanningNeed, PlanningNeedDisposition, PlanningPersonnelAction
from governance.services.planning import defer_needs_below_rank, need_disposition_rows, plan_content_issues
from governance.services.planning_value import lock_plan_demands
from tests.support.planning_value import demand
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _destination_issues(revision, need):
    return [
        issue for issue in plan_content_issues(revision) if need.code in issue and "destin" in issue.lower()
    ]


def test_covered_need_without_a_decision_is_not_flagged(planning_case):
    _manager, _approver, _cycle, _foundation, need, revision, action = planning_case
    assert action.needs.filter(pk=need.pk).exists()
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).delete()
    assert not _destination_issues(revision, need)
    [row] = [row for row in need_disposition_rows(revision, [need]) if row["need"] == need]
    assert row["covered"] and row["decision"] is None
    from governance.services.planning import _need_disposition_payload

    rows = _need_disposition_payload(revision, public=False, restricted=True)
    assert {"need": need.code, "state": "INCLUDED"}.items() <= next(
        r for r in rows if r["need"] == need.code
    ).items()


def test_needs_below_the_cut_off_rank_are_postponed(client, planning_case):
    manager, _approver, cycle, _foundation, need, revision, action = planning_case
    action.needs.remove(need)
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).delete()
    PlanningNeed.objects.filter(pk=need.pk).update(manual_rank=5)
    need.refresh_from_db()

    outcome = defer_needs_below_rank(revision, manager, rank=5, reason="Budget cut-off", needs=[need])
    assert not outcome.succeeded
    outcome = defer_needs_below_rank(revision, manager, rank=4, reason="Budget cut-off", needs=[need])
    assert [item.pk for item in outcome.succeeded] == [need.pk]
    disposition = PlanningNeedDisposition.objects.get(plan_revision=revision, need=need)
    assert (disposition.state, disposition.reason) == ("DEFERRED", "Budget cut-off")

    client.force_login(manager)
    url = reverse("management:planning-need-defer-below", args=[revision.pk])
    assert client.post(url, {"rank": "x", "reason": "Cut"}).status_code == 302


def test_personnel_action_covers_only_accepted_staff_needs(planning_case):
    manager, _approver, _cycle, _foundation, need, revision, action = planning_case
    action.needs.remove(need)
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).delete()
    PlanningNeed.objects.filter(pk=need.pk).update(category="PERSONNEL")
    staff = PlanningPersonnelAction.objects.get(plan_revision=revision, code="PES-001")
    staff.needs.add(need)
    assert not _destination_issues(revision, need)
    [row] = [row for row in need_disposition_rows(revision, [need]) if row["need"] == need]
    assert row["covered"]
    item = demand(manager, need.unit)
    PlanningNeed.objects.filter(pk=need.pk).update(inventory_item=item)
    assert lock_plan_demands(revision) == [item]

    PlanningNeed.objects.filter(pk=need.pk).update(category="SERVICE")
    assert any(staff.code in issue for issue in plan_content_issues(revision))
