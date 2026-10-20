"""A planning cycle without dead ends at its deliberations (R3-PLAN-01, R3-PLAN-02, R3-PLAN-03)."""

from urllib.parse import urlencode

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from core.models import Role, RoleAssignment
from governance.models import GovernanceBody
from governance.services.planning import decide_plan_revision, submit_plan_revision, withdraw_plan_revision
from governance.services.planning_workspace import cycle_url
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_workspace import planning_case as _fixture_planning_case

planning_case = _fixture_planning_case

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _body(code, chair, *members):
    body = GovernanceBody.objects.create(code=code, name="Body", mandate="Decide.", chair=chair)
    body.members.add(*members)
    return body


def _approver(user_factory):
    user = user_factory(superuser=True)
    RoleAssignment.objects.create(user=user, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    return user


def _cycle_form(client, cycle, **changes):
    form = client.get(reverse("management:planning-cycle-edit", args=[cycle.pk])).context["form"]
    data = {name: form[name].value() for name in form.fields}
    data = {name: "" if value is None else value for name, value in data.items() if value is not False}
    return data | changes


def test_plans_follow_the_final_body_until_a_revision_is_in_deliberation(client, planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    staffed = _body("FINAL-A", _approver(user_factory))
    client.force_login(manager)
    back = cycle_url(cycle, "plan", revision=revision, section="approvals")
    url = reverse("management:planning-cycle-edit", args=[cycle.pk]) + "?" + urlencode({"next": back})

    saved = client.post(url, _cycle_form(client, cycle, final_body=staffed.pk))

    assert saved.status_code == 302 and saved.url.startswith(back)
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == staffed

    # The API edit moves it too.
    other = _patch_final_body(manager, cycle, _body("FINAL-B", _approver(user_factory)))
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == other

    # Once submitted, the body that will decide no longer changes under the draft.
    submit_plan_revision(revision, manager, approver)
    _patch_final_body(manager, cycle, _body("FINAL-C", _approver(user_factory)))
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == other


def _patch_final_body(user, cycle, body):
    api = APIClient()
    api.force_authenticate(user)
    result = api.patch(
        reverse("planningcycle-detail", args=[cycle.pk]), {"final_body": body.pk}, format="json"
    )
    assert result.status_code == 200, result.data
    return body


@pytest.mark.parametrize("outcome", ["RETURNED", "APPROVED", "WITHDRAWN"])
def test_a_plan_skipped_during_deliberation_follows_the_cycle_once_it_closes(
    planning_case, user_factory, outcome
):
    manager, approver, cycle, _, _, revision, _ = planning_case
    submitted_to = revision.plan.approval_body
    submit_plan_revision(revision, manager, approver)
    other = _patch_final_body(manager, cycle, _body("FINAL-B", _approver(user_factory)))
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == submitted_to

    if outcome == "WITHDRAWN":
        withdraw_plan_revision(revision, manager, reason="The scope changed.")
    elif outcome == "RETURNED":
        decision = _decision("ATA-RETURN") | {"outcome": "RETURNED"}
        decide_plan_revision(revision, approver, **decision, expected_state="APPRAISAL")
    else:
        _approve_plan(revision, approver, **_decision("ATA-APPROVE"))

    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == other


def test_a_stale_plan_catches_up_when_its_draft_is_submitted(planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    stale = _body("STALE", _approver(user_factory))
    type(revision.plan).objects.filter(pk=revision.plan_id).update(approval_body=stale)
    revision.refresh_from_db()

    submitted = submit_plan_revision(revision, manager, approver)

    revision.plan.refresh_from_db()
    assert submitted.state == "APPRAISAL"
    assert revision.plan.approval_body == cycle.final_body


def test_a_plan_whose_authority_page_chose_another_body_keeps_it(client, planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    plan = revision.plan
    chosen = _body("CHOSEN", _approver(user_factory))
    client.force_login(manager)
    authority = reverse("management:planning-authority", args=[plan.pk])
    assert client.post(authority, {"body": chosen.pk}).status_code == 302

    final = _patch_final_body(manager, cycle, _body("FINAL-B", _approver(user_factory)))
    submit_plan_revision(revision, manager, approver)
    decision = _decision("ATA-RETURN") | {"outcome": "RETURNED"}
    decide_plan_revision(revision, approver, **decision, expected_state="APPRAISAL")
    plan.refresh_from_db()
    assert (plan.approval_body, plan.approval_body_customized) == (chosen, True)

    # Choosing the cycle's body again makes the plan follow the cycle.
    client.post(authority, {"body": final.pk})
    third = _patch_final_body(manager, cycle, _body("FINAL-C", _approver(user_factory)))
    plan.refresh_from_db()
    assert (plan.approval_body, plan.approval_body_customized) == (third, False)


def test_a_final_body_without_recorder_is_refused_before_submission(client, planning_case, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    # Its chair is the submitter, who cannot decide on their own draft.
    unstaffed = _body("FINAL-X", manager)
    # The authority page chose it for this plan, so the plan keeps it.
    type(revision.plan).objects.filter(pk=revision.plan_id).update(
        approval_body=unstaffed, approval_body_customized=True
    )
    revision.refresh_from_db()

    with pytest.raises(ValidationError) as refused:
        submit_plan_revision(revision, manager, approver)
    assert "FINAL-X — Body" in refused.value.messages[0]

    client.force_login(manager)
    page = client.get(cycle_url(cycle, "plan", revision=revision, section="approvals"))
    html = page.content.decode()
    assert "No one in FINAL-X — Body can record the decision (Final draft)" in html
    assert reverse("management:planning-authority", args=[revision.plan_id]) in html
    assert reverse("management:governance-body-edit", args=[unstaffed.pk]) in html
    assert 'name="recorder"' not in html
    overview = client.get(cycle_url(cycle, "overview", revision=revision)).content.decode()
    assert "No one in FINAL-X — Body can record the plan&#x27;s final approval" in overview


def test_the_appraisal_hands_over_to_an_eligible_member_or_says_who_changes_the_body(
    client, planning_case, user_factory
):
    manager, approver, _, _, _, revision, _ = planning_case
    member = _approver(user_factory)
    final = _body("FINAL-M", manager, member)
    type(revision.plan).objects.filter(pk=revision.plan_id).update(
        approval_body=final, approval_body_customized=True
    )
    revision.refresh_from_db()
    submit_plan_revision(revision, manager, approver)
    final.members.remove(member)

    client.force_login(approver)
    page = client.get(reverse("management:planning-plan-decide", args=[revision.pk]))
    assert "No one in FINAL-M — Body can record the plan&#x27;s final approval" in page.content.decode()
    # The committee member cannot change the authority: the draft goes back to who can.
    assert "Return the draft so that the coordination" in page.content.decode()
    with pytest.raises(ValidationError, match="FINAL-M — Body"):
        decide_plan_revision(revision, approver, **_decision("APPRAISAL"), expected_state="APPRAISAL")

    # The chair cannot decide, but an eligible member can: the final stage goes to the member.
    final.members.add(member)
    decide_plan_revision(revision, approver, **_decision("APPRAISAL"), expected_state="APPRAISAL")
    revision.refresh_from_db()
    assert (revision.state, revision.decision_recorder) == ("REVIEW", member)


def test_the_cycle_form_refuses_a_body_in_which_no_one_can_record_its_stage(client, planning_case):
    manager, _, cycle, _, _, _, _ = planning_case
    only_the_coordinator = _body("ONLY-OWNER", manager, manager)
    client.force_login(manager)

    page = client.post(
        reverse("management:planning-cycle-edit", args=[cycle.pk]),
        _cycle_form(client, cycle, final_body=only_the_coordinator.pk),
    )

    assert page.status_code == 200
    errors = page.context["form"].errors
    assert errors["final_body"] == ["No one in ONLY-OWNER — Body can record this decision."]
    # The reason and the bodies that would do are said once, not under every refused field (R4-PLAN-01).
    (reason,) = errors["__all__"]
    assert f"Bodies with an eligible recorder: {cycle.final_body}" in reason
    assert "ONLY-OWNER" not in reason
    assert page.content.decode().count("approval permission in the cycle&#x27;s units") == 1
    cycle.refresh_from_db()
    assert cycle.final_body != only_the_coordinator


def test_the_cycle_form_marks_the_bodies_no_one_could_decide_in_before_saving(client, planning_case):
    manager, _, cycle, _, _, _, _ = planning_case
    only_the_coordinator = _body("ONLY-OWNER", manager, manager)
    client.force_login(manager)

    for url in (
        reverse("management:planning-cycle-edit", args=[cycle.pk]),
        reverse("management:planning-cycle-create"),
    ):
        choices = dict(client.get(url).context["form"].fields["final_body"].choices)
        labels = {str(value): label for value, label in choices.items()}
        assert labels[str(only_the_coordinator.pk)] == "ONLY-OWNER — Body (no eligible recorder)"
        assert labels[str(cycle.final_body_id)] == str(cycle.final_body)


def test_the_authority_page_refuses_a_body_without_recorder_and_can_follow_the_cycle_again(
    client, planning_case, user_factory
):
    manager, _, cycle, _, _, revision, _ = planning_case
    plan = revision.plan
    only_the_coordinator = _body("ONLY-OWNER", manager, manager)
    chosen = _body("CHOSEN", _approver(user_factory))
    client.force_login(manager)
    authority = reverse("management:planning-authority", args=[plan.pk])

    page = client.get(authority)
    labels = {str(value): label for value, label in page.context["form"].fields["body"].choices}
    assert labels[""] == f"Follow the cycle ({cycle.final_body})"
    assert labels[str(only_the_coordinator.pk)] == "ONLY-OWNER — Body (no eligible recorder)"
    refused = client.post(authority, {"body": only_the_coordinator.pk})
    assert "No one in ONLY-OWNER — Body can record the plan&#x27;s final approval" in refused.content.decode()
    plan.refresh_from_db()
    assert plan.approval_body == cycle.final_body

    assert client.post(authority, {"body": chosen.pk}).status_code == 302
    plan.refresh_from_db()
    assert (plan.approval_body, plan.approval_body_customized) == (chosen, True)
    assert client.post(authority, {"body": ""}).status_code == 302
    plan.refresh_from_db()
    assert (plan.approval_body, plan.approval_body_customized) == (cycle.final_body, False)


def test_the_overview_names_the_committee_recorder_during_appraisal(client, planning_case):
    manager, approver, cycle, _, _, revision, _ = planning_case
    submit_plan_revision(revision, manager, approver)
    client.force_login(approver)

    html = client.get(cycle_url(cycle, "overview", revision=revision)).content.decode()

    assert "Awaiting decision of" in html
    assert "Open submitted draft" in html


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_cycle_edits_and_the_plan_authority_lock_the_graph_before_the_plan(
    client, planning_case, user_factory
):
    from governance.services.planning_assurance import configure_authority
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, architecture_before_graph

    manager, _, cycle, _, _, revision, _ = planning_case
    screen, api, chosen = (_body(code, _approver(user_factory)) for code in ("FINAL-A", "FINAL-B", "CHOSEN"))
    client.force_login(manager)
    form = _cycle_form(client, cycle, final_body=screen.pk)
    # A cycle edit moves its plans' body while "Final approving authority" locks the plan row: both
    # take architecture -> graph before the plan row, or each holds what the other waits for (I1).
    with architecture_before_graph(), advisory_lock_before_rows("governance_ictplan", GRAPH_LOCK):
        assert (
            client.post(reverse("management:planning-cycle-edit", args=[cycle.pk]), form).status_code == 302
        )
        _patch_final_body(manager, cycle, api)
        configure_authority(manager, revision.plan, chosen)
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body == chosen


def test_a_single_eligible_recorder_comes_selected():
    from types import SimpleNamespace

    from django.template.loader import render_to_string

    def recorder(pk):
        return SimpleNamespace(pk=pk, username=f"user{pk}", get_full_name=lambda: "")

    def render(*recorders):
        return render_to_string(
            "management/_planning_recorder.html", {"recorders": recorders, "gate": "work"}
        )

    # As in the change submission (R7-XCUT-03); with more than one, someone is chosen on purpose.
    assert '<option value="1" selected>' in render(recorder(1))
    assert " selected" not in render(recorder(1), recorder(2))


def test_the_cycle_api_refuses_a_body_in_which_no_one_can_record_its_stage(planning_case):
    from governance.models import PlanningCycle, PlanningTemplate

    manager, _, cycle, _, _, _, _ = planning_case
    only_the_coordinator = _body("ONLY-OWNER", manager, manager)
    api = APIClient()
    api.force_authenticate(manager)
    bodies = dict.fromkeys(
        ("preparation_body", "inventory_body", "appraisal_body", "final_body"), str(only_the_coordinator.pk)
    )
    # As the page, creating or editing the cycle through the API refuses the dead end (G18).
    created = api.post(
        reverse("planningcycle-list"),
        {
            "code": "PLAN-API",
            "title": "Planning over the API",
            "scope": "INSTITUTIONAL",
            "template": str(PlanningTemplate.objects.get(code="STANDARD").pk),
            "owner": manager.pk,
            "external_decisions": False,
            **bodies,
        },
        format="json",
    )
    assert created.status_code == 400
    assert (
        created.data["error"]["detail"]["final_body"]
        == "No one in ONLY-OWNER — Body can record this decision."
    )
    assert not PlanningCycle.objects.filter(code="PLAN-API").exists()
    edited = api.patch(
        reverse("planningcycle-detail", args=[cycle.pk]),
        {"final_body": only_the_coordinator.pk},
        format="json",
    )
    assert edited.status_code == 400
    cycle.refresh_from_db()
    assert cycle.final_body != only_the_coordinator
