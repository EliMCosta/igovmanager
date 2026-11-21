from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from governance import models as m
from governance.services import planning_value as value
from governance.services.planning import plan_content_issues, plan_payload
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _indicator
from tests.support.planning_value import demand as demand
from tests.support.planning_value import english_messages as english_messages
from tests.support.planning_value import option as option
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case

pytestmark = pytest.mark.django_db


def test_needs_trace_filters_an_institutional_cycle_in_local_scope(planning_case, client):
    manager, _, cycle, *_ = planning_case
    assert cycle.scope == "INSTITUTIONAL"
    client.force_login(manager)
    scope = {"scope_unit": "all", "scope_mode": "subtree", "scope_content": "local"}
    response = client.get(
        reverse("management:planning-value-list", args=["needs"]), {"cycle": cycle.pk, **scope}
    )
    assert response.status_code == 200


def test_goal_and_executing_unit_are_approval_requirements(planning_case):
    *_, revision, action = planning_case
    action.goal.indicator_commitments.clear()
    m.PlanningAction.objects.filter(pk=action.pk).update(execution_unit=None)
    issues = plan_content_issues(revision)
    assert any(action.goal.code in issue and "indicator" in issue for issue in issues)
    assert any(action.code in issue and "unit" in issue for issue in issues)


def test_missing_success_factors_and_risks_are_named_in_full(planning_case):
    *_, revision, _ = planning_case
    m.PlanningCriticalSuccessFactor.objects.filter(plan_revision=revision).delete()
    m.PlanningRisk.objects.filter(plan_revision=revision).delete()
    issues = [str(issue) for issue in plan_content_issues(revision)]
    assert "Add at least one critical success factor." in issues
    assert "Add at least one risk to the risk plan." in issues


def test_executing_unit_must_be_in_cycle_scope(planning_case, other_unit):
    _, _, cycle, _, need, _, action = planning_case
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    cycle.covered_units.through.objects.create(planningcycle=cycle, organizationunit=need.unit)
    action.refresh_from_db()
    action.execution_unit = other_unit
    with pytest.raises(ValidationError):
        action.save()


def test_need_identity_and_solution_survive_plan_adoption(planning_case):
    actor, _, _, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    campaign = m.PlanningNeedCampaign.objects.get(foundation=foundation)
    adopted = value.adopt_demand(actor, item, campaign, "NEW-NEED")
    assert adopted.inventory_item_id == item.pk
    assert adopted.solution_snapshot == {}  # Adoption never fabricates a planning decision.
    assert not adopted.solutions.exists()
    assert value.adopt_demand(actor, item, campaign, "IGNORED").pk == adopted.pk


def test_demand_can_wait_for_the_next_collection_instead_of_a_dead_end(client, planning_case):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    client.force_login(actor)
    queue = reverse("management:planning-value-command", args=[item.pk, "queue"])
    assert "Wait for the next needs collection" in client.get(queue).content.decode()
    response = client.post(queue, {"reason": "No collection is open yet."})
    assert response.status_code == 302
    item.refresh_from_db()
    assert (item.state, item.triage) == ("OPEN", "DEFERRED")
    detail = client.get(reverse("management:planning-value-detail", args=["needs", item.pk])).content.decode()
    assert "returns to triage when a needs collection" in detail


def test_demand_and_adopted_need_link_to_each_other(client, planning_case):
    actor, _, cycle, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    client.force_login(actor)
    demand_url = reverse("management:planning-value-detail", args=["needs", item.pk])
    assert "ADOPTED-NEED" in client.get(demand_url).content.decode()
    needs_tab = client.get(reverse("management:planning-cycle-detail", args=[cycle.pk]), {"tab": "needs"})
    assert demand_url in needs_tab.content.decode()
    assert f"#need-{adopted.pk}" in client.get(demand_url).content.decode()


def test_an_already_proposed_demand_is_not_offered_the_proposal_again(client, planning_case):
    actor, _, cycle, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    detail = reverse("management:planning-value-detail", args=["needs", item.pk])
    adopt = reverse("management:planning-value-command", args=[item.pk, "adopt"])
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    client.force_login(actor)
    assert adopt in client.get(detail).content.decode()

    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    # Proposed or already covered by a plan: proposing it again is not offered (R17-PLAN-01).
    for state in ("OPEN", "PLANNED"):
        m.PlanningDemand.objects.filter(pk=item.pk).update(state=state)
        assert adopt not in client.get(detail).content.decode()
        response = client.get(adopt, follow=True)
        assert response.redirect_chain[0][0].split("?")[0] == detail
        assert [f"This demand is already proposed as need {adopted.code} of cycle {cycle.code}."] == [
            str(message) for message in response.context["messages"]
        ]


def test_a_rejected_need_lets_the_demand_be_proposed_again(client, planning_case):
    actor, _, _, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    m.PlanningNeed.objects.filter(pk=adopted.pk).update(state="REJECTED")
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["needs", item.pk])
    adopt = reverse("management:planning-value-command", args=[item.pk, "adopt"])
    assert adopt in client.get(detail).content.decode()
    assert client.get(adopt).status_code == 200


def test_a_reopened_demand_covered_by_an_approved_plan_may_be_proposed_again(client, planning_case):
    actor, _, _, foundation, original, revision, action = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    # Reopened after its need landed in an approved plan: a new collection may take it (R17-PLAN-01).
    m.PlanningNeed.objects.filter(pk=adopted.pk).update(state="ACCEPTED")
    m.PlanningAction.needs.through.objects.create(planningaction=action, planningneed=adopted)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    assert value.proposed_need(m.PlanningDemand.objects.get(pk=item.pk)) is None
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["needs", item.pk])
    adopt = reverse("management:planning-value-command", args=[item.pk, "adopt"])
    assert adopt in client.get(detail).content.decode()


def test_a_live_need_blocks_proposing_the_demand_to_another_campaign(planning_case):
    actor, _, cycle, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    today = timezone.localdate()
    second = m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=2,
        state="DIAGNOSIS_DRAFT",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=120),
        created_by=actor,
    )
    campaign = m.PlanningNeedCampaign.objects.create(
        foundation=second,
        title="Second collection",
        instructions="Describe the problem and the expected result.",
        starts_on=today,
        ends_on=today + timedelta(days=30),
        state="OPEN",
        created_by=actor,
    )
    with pytest.raises(ValidationError) as error:
        value.adopt_demand(actor, item, campaign, "SECOND-NEED")
    assert error.value.messages == [
        f"This demand is already proposed as need {adopted.code} of cycle {cycle.code}."
    ]
    # A re-post to the same campaign stays idempotent.
    assert value.adopt_demand(actor, item, foundation.need_campaign, "IGNORED").pk == adopted.pk


def test_an_unsent_draft_left_by_a_closed_collection_unblocks_the_demand(client, planning_case):
    actor, _, cycle, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, item, foundation.need_campaign, "ADOPTED-NEED")
    # The collection closed with the draft unsent: it stays outside the inventory (R17-PLAN-01).
    assert adopted.state == "DRAFT"
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="CLOSED")
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["needs", item.pk])
    adopt = reverse("management:planning-value-command", args=[item.pk, "adopt"])
    assert adopt in client.get(detail).content.decode()
    today = timezone.localdate()
    second = m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=2,
        state="DIAGNOSIS_DRAFT",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=120),
        created_by=actor,
    )
    campaign = m.PlanningNeedCampaign.objects.create(
        foundation=second,
        title="Second collection",
        instructions="Describe the problem and the expected result.",
        starts_on=today,
        ends_on=today + timedelta(days=30),
        state="OPEN",
        created_by=actor,
    )
    need = value.adopt_demand(actor, item, campaign, "SECOND-NEED")
    assert need.code == "SECOND-NEED" and need.campaign_id == campaign.pk


def test_the_refusal_names_only_needs_the_actor_may_see(planning_case, user_factory):
    from core.models import Role

    manager, _, cycle, foundation, original, _, _ = planning_case
    item = demand(manager, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(manager, item, foundation.need_campaign, "ADOPTED-NEED")
    m.PlanningNeed.objects.filter(pk=adopted.pk).update(visibility="RESTRICTED")
    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=original.unit)
    assert value.proposed_need_message(reader, adopted) == (
        "This demand is already proposed to a needs collection."
    )
    assert value.proposed_need_message(manager, adopted) == (
        f"This demand is already proposed as need {adopted.code} of cycle {cycle.code}."
    )


def test_solution_and_intake_reject_cross_scope(planning_case, other_unit, user_factory):
    actor, _, cycle, foundation, original, _, _ = planning_case
    first = demand(actor, original.unit)
    second = original.inventory_item
    choice = option(actor, second)
    with pytest.raises(ValidationError):
        value.select_option(actor, first, choice, "Wrong need")
    outsider = user_factory(role=None)
    with pytest.raises(PermissionDenied):
        value.select_option(outsider, second, choice, "No authority")
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    cycle.covered_units.through.objects.create(planningcycle=cycle, organizationunit=original.unit)
    outside = demand(actor, other_unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    with pytest.raises(ValidationError):
        value.adopt_demand(
            actor, outside, m.PlanningNeedCampaign.objects.get(foundation=foundation), "OUTSIDE"
        )


def test_resource_limits_detect_overcommitment_and_reserve_operations(planning_case):
    actor, _, cycle, _, original, revision, action = planning_case
    m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).delete()
    m.PlanningResourceEnvelope.objects.create(
        plan_revision=revision,
        unit=original.unit,
        fiscal_year=action.planned_start.year,
        available_budget=Decimal("1000.00"),
        available_person_days=Decimal("10"),
        operating_person_days=Decimal("8"),
        assumptions="Reserve ongoing services",
    )
    action.estimated_person_days = Decimal("3")
    action.save()
    row = value.resource_position(revision)[0]
    assert row["capacity"] == 2 and row["days_remaining"] == -1
    assert row["overcommitted"]
    cycle.template.require_resource_envelopes = True
    cycle.template.save()
    assert any("overcommitments" in issue for issue in plan_content_issues(revision))


def test_result_requires_approved_relevant_measurement_and_accountable_owner(planning_case, user_factory):
    actor, _, _, _, need, revision, action = planning_case
    item = demand(actor, need.unit)
    m.PlanningNeed.objects.filter(pk=need.pk).update(inventory_item=item)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.PlanningDemand.objects.filter(pk=item.pk).update(state="VERIFY")
    commitment = action.goal.indicator_commitments.get()
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=revision.start_date,
        period_end=revision.start_date + timedelta(days=10),
        actual_value=commitment.target_value,
        measured_by=actor,
        notes="Source evidence",
        evidence_url="https://example.test/evidence",
    )
    with pytest.raises(m.IndicatorMeasurement.DoesNotExist):
        value.review_result(actor, item, measurement, "MET", "Verified adoption")
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(state="APPROVED")
    unauthorized_owner = user_factory(superuser=True)
    with pytest.raises(PermissionDenied):
        value.review_result(unauthorized_owner, item, measurement, "MET", "Other owner")
    review = value.review_result(actor, item, measurement, "MET", "Verified adoption")
    item.refresh_from_db()
    assert item.state == "SATISFIED"
    assert review.snapshot["target"] == str(commitment.target_value)
    with pytest.raises(ValidationError):
        review.save()
    with pytest.raises(ValidationError):
        review.delete()


def test_untriaged_demand_is_a_manager_task_and_triage_notifies_the_requester(planning_case, user_factory):
    from core.models import Notification
    from governance.services import planning_assurance
    from governance.services.responsibilities import collect_open_responsibilities

    manager, *_, need, _, _ = planning_case
    requester = user_factory(role=None)
    item = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=manager,
        requester=requester,
        title="Untriaged demand",
        category=need.category,
        description="Slow service",
        justification="Citizen access",
        expected_outcome="Faster service",
    )
    key = f"planning-demand-triage:{item.pk}"

    def triage_tasks():
        tasks = collect_open_responsibilities(manager, include_internal=True)["tasks"]
        return [task for task in tasks if task["_key"].endswith(key)]

    assert triage_tasks()
    planning_assurance.triage(manager, item, "DEFERRED", "Next budget year")
    assert not triage_tasks()
    assert Notification.objects.filter(recipient=requester, dedup_key__startswith=key).exists()


def test_deferred_demand_returns_to_triage_when_a_collection_opens(planning_case, user_factory):
    from core.models import Notification
    from governance.services import planning_assurance

    manager, *_, need, _, _ = planning_case
    item = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=manager,
        requester=user_factory(role=None),
        title="Deferred demand",
        category=need.category,
        description="Slow service",
        justification="Citizen access",
        expected_outcome="Faster service",
    )
    item = planning_assurance.triage(manager, item, "DEFERRED", "Next budget year")
    assert "needs collection" in str(value.demand_next_action(item, [], actor=manager)["action"])
    # Opened by another coordinator: the triaging manager is told the demand is back.
    value.return_deferred_demands(need.campaign, user_factory(superuser=True))
    item.refresh_from_db()
    assert item.triage == "PENDING"
    assert Notification.objects.filter(
        recipient=manager, dedup_key=f"planning-demand-deferred:{item.pk}:{need.campaign.pk}:{manager.pk}"
    ).exists()


def test_demand_for_an_existing_initiative_follows_its_project(planning_case, user_factory):
    from core.models import Notification
    from governance.services import planning_assurance
    from tests.support.planning_helpers import plan_execution
    from tests.support.work_regressions import make_project
    from work.models import ProjectStatus
    from work.services import transition_project

    manager, *_, need, _, _ = planning_case
    project = make_project(manager, unit=need.unit)
    owner = user_factory(superuser=True)
    item = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=owner,
        requester=user_factory(role=None),
        title="Covered demand",
        category=need.category,
        description="Slow service",
        justification="Citizen access",
        expected_outcome="Faster service",
    )
    item = planning_assurance.triage(
        manager, item, "EXISTING", "Already in the portal project", project=project
    )
    assert project.code in str(value.demand_next_action(item, [], actor=manager)["action"])
    with pytest.raises(ValidationError, match="approved planning commitment"):
        value.transition_demand(manager, item, "VERIFY", "Delivered")
    plan_execution(project=project)
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    transition_project(actor=manager, project=project, target_status=ProjectStatus.COMPLETED)
    assert Notification.objects.filter(
        recipient=owner, dedup_key=f"planning-demand-initiative:{item.pk}:{project.pk}:COMPLETED"
    ).exists()
    item.refresh_from_db()
    assert "outcome verification" in str(value.demand_next_action(item, [], actor=manager)["action"])
    assert value.transition_demand(manager, item, "VERIFY", "Delivered by the project").state == "VERIFY"


def test_new_demand_form_prefills_owner_and_asks_the_title_first(client, planning_case):
    manager = planning_case[0]
    client.force_login(manager)
    form = client.get(reverse("management:planning-value-create", args=["needs"])).context["form"]
    assert form.initial["owner"] == manager.pk
    assert list(form.fields)[0] == "title"
    assert form["description"].label == "Problem or opportunity"
    assert form["justification"].label == "Why action is needed"
    assert (
        "<h1>New demand</h1>"
        in client.get(reverse("management:planning-value-create", args=["needs"])).content.decode()
    )


def test_proposing_a_demand_suggests_the_next_free_campaign_code(client, planning_case):
    actor, _, _, foundation, original, _, _ = planning_case
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    campaign = m.PlanningNeedCampaign.objects.get(foundation=foundation)
    m.PlanningNeed.objects.filter(pk=original.pk).update(campaign=campaign, code=f"{original.unit.code}-002")
    item = demand(actor, original.unit)
    client.force_login(actor)
    form = client.get(reverse("management:planning-value-command", args=[item.pk, "adopt"])).context["form"]
    assert form["code"].initial == f"{original.unit.code}-003"
    assert form["campaign"].initial == campaign


def test_verify_demand_gives_owner_a_task_due_at_latest_review(
    planning_case, django_capture_on_commit_callbacks
):
    from work.models import Task

    actor, _, _, _, need, revision, action = planning_case
    item = demand(actor, need.unit)
    m.PlanningNeed.objects.filter(pk=need.pk).update(inventory_item=item)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    item.state = "VERIFY"
    with django_capture_on_commit_callbacks(execute=True):
        item.save()
    # The demand also had a triage task while open; the verification task is the owner's.
    task = Task.objects.get(source_type="governance", source_object_id=str(item.pk), assignee__isnull=False)
    assert task.assignee_id == actor.pk
    assert task.due_date is None

    commitment = action.goal.indicator_commitments.get()
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=revision.start_date,
        period_end=revision.start_date + timedelta(days=10),
        actual_value=commitment.target_value,
        measured_by=actor,
        notes="Partial evidence",
        evidence_url="https://example.test/evidence",
    )
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(state="APPROVED")
    next_review = timezone.localdate() + timedelta(days=30)
    with django_capture_on_commit_callbacks(execute=True):
        value.review_result(actor, item, measurement, "PARTIAL", "Progress but incomplete", next_review)
    item.refresh_from_db()
    assert item.state == "VERIFY"
    task.refresh_from_db()
    assert task.due_date == next_review


def test_procurement_does_not_claim_readiness_without_artifacts(planning_case, client):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    client.force_login(actor)
    create = reverse("management:planning-value-create", args=["procurements"]) + f"?need={item.pk}"
    form = client.get(create).context["form"]
    # Required documents are marked up front; ETP and TR become due at supplier selection.
    assert form.fields["dfd_url"].required and not form.fields["etp_url"].required
    with pytest.raises(ValidationError) as error:
        value.save_record(
            actor,
            m.PlanningProcurement(),
            {
                "demand": item,
                "title": "Service procurement",
                "fiscal_year": timezone.localdate().year,
                "pca_reference": "PCA-01",
                "dfd_url": "https://example.test/dfd",
                "external_url": "https://example.test/procurement",
                "state": "SELECTION",
            },
        )
    assert set(error.value.message_dict) == {"etp_url", "tr_url"}
    posted = client.post(
        create, {"title": "Service procurement", "dfd_url": "https://example.test/dfd", "state": "SELECTION"}
    ).context["form"]
    # The required mark and Procurement.clean() name the same gap: the field shows it once.
    assert len(posted.errors["etp_url"]) == len(posted.errors["tr_url"]) == 1


def test_saving_a_new_procurement_returns_to_the_procurement(planning_case, client):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    client.force_login(actor)
    create = reverse("management:planning-value-create", args=["procurements"]) + f"?need={item.pk}"
    assert client.get(create).context["title"] == "New procurement"
    response = client.post(
        create,
        {
            "title": "Saved procurement",
            "fiscal_year": timezone.localdate().year,
            "pca_reference": "PCA-SAVE",
            "dfd_url": "https://example.test/dfd",
            "external_url": "https://example.test/procurement",
            "state": "PLANNED",
        },
    )
    record = m.PlanningProcurement.objects.get(title="Saved procurement")
    assert response.status_code == 302
    assert response.url.startswith(
        reverse("management:planning-value-detail", args=["procurements", record.pk])
    )


def test_procurement_documents_are_optional_when_the_organization_does_not_require_them(planning_case):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    fields = {
        "demand": item,
        "title": "Service procurement",
        "fiscal_year": timezone.localdate().year,
        "pca_reference": "PLAN-01",
        "external_url": "https://example.test/procurement",
    }
    with pytest.raises(ValidationError):
        value.save_record(actor, m.PlanningProcurement(), fields)
    m.GovernanceSettings.objects.update_or_create(
        singleton=1, defaults={"require_procurement_documents": False}
    )
    assert value.save_record(actor, m.PlanningProcurement(), fields).dfd_url == ""


def test_new_workspace_and_commands_render(client, planning_case):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    choice = option(actor, original.inventory_item)
    client.force_login(actor)
    for kind in ("needs", "streams", "procurements"):
        assert client.get(reverse("management:planning-value-list", args=[kind])).status_code == 200
    procurement = value.save_record(
        actor,
        m.PlanningProcurement(),
        {
            "demand": item,
            "title": "Service procurement",
            "fiscal_year": timezone.localdate().year,
            "pca_reference": "PCA-02",
            "dfd_url": "https://example.test/dfd",
            "external_url": "https://example.test/procurement",
        },
    )
    lot = value.save_record(
        actor, m.ProcurementLot(), {"procurement": procurement, "number": 1, "title": "Lot"}
    )
    for kind, pk in (
        ("needs", item.pk),
        ("options", choice.pk),
        ("procurements", procurement.pk),
        ("lots", lot.pk),
    ):
        assert client.get(reverse("management:planning-value-detail", args=[kind, pk])).status_code in {
            200,
            302,
        }
    create_lot = reverse("management:planning-value-create", args=["lots"]) + f"?procurement={procurement.pk}"
    assert client.get(create_lot).status_code == 200
    for operation in ("adopt", "transition", "review"):
        assert (
            client.get(reverse("management:planning-value-command", args=[item.pk, operation])).status_code
            == 200
        )
    assert client.get(reverse("management:planning-value-create", args=["needs"])).status_code == 200
    assert (
        client.get(
            reverse("management:planning-value-create", args=["options"]), {"solution": choice.solution_id}
        ).status_code
        == 200
    )


def test_api_blocks_forged_state_and_scope(planning_case, user_factory):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    api = APIClient()
    api.force_authenticate(actor)
    endpoint = reverse("planning-value-needs-detail", args=[item.pk])
    result = api.patch(endpoint, {"state": "SATISFIED", "selected_option": None}, format="json")
    assert result.status_code == 200, result.data
    item.refresh_from_db()
    assert item.state == "OPEN"
    api.force_authenticate(user_factory(role=None))
    assert api.get(endpoint).status_code == 404


def test_plan_export_includes_measurements_and_units(planning_case):
    *_, revision, action = planning_case
    payload = plan_payload(revision, public=True)
    goal = next(row for row in payload["goals"] if row["code"] == action.goal.code)
    assert goal["indicators"][0]["target"] is not None
    row = next(row for row in payload["actions"] if row["code"] == action.code)
    assert row["execution_unit"] == action.execution_unit.code
    assert row["requesting_units"]


def test_inventory_html_writes_and_invalid_input(client, planning_case):
    actor, _, _, foundation, original, revision, _ = planning_case
    client.force_login(actor)
    endpoint = reverse("management:planning-value-create", args=["needs"])
    assert client.post(endpoint, {"title": "Incomplete"}).status_code == 200
    response = client.post(
        endpoint,
        {
            "unit": original.unit_id,
            "owner": actor.pk,
            "title": "Improve citizen access",
            "category": "SERVICE",
            "description": "Long queues",
            "justification": "Access",
            "expected_outcome": "Shorter waiting time",
            "visibility": "INTERNAL",
        },
    )
    assert response.status_code == 302
    item = m.PlanningDemand.objects.get(title="Improve citizen access")
    assert item.requester_id == actor.pk
    for kind in ("resource-envelope", "strategic-reference"):
        endpoint = reverse("management:planning-content-create", args=[kind, revision.pk])
        assert client.get(endpoint).status_code == 200
        assert client.post(endpoint, {}).status_code == 200


def test_improvement_referral_is_scoped_idempotent_and_preserves_source(planning_case, user_factory):
    actor, _, _, _, original, _, _ = planning_case
    improvement = m.ServiceImprovement.objects.create(
        title="Reduce delays",
        owner=actor,
        unit=original.unit,
        source_key="value-referral",
        expected_result="Timely access",
        due_date=timezone.localdate(),
    )
    item = value.refer_source(actor, "improvement", improvement.pk)
    assert item.source_improvement_id == improvement.pk
    # Internal, so the unit's planning managers can triage it (PLAN-05).
    assert item.visibility == "INTERNAL"
    assert value.refer_source(actor, "improvement", improvement.pk).pk == item.pk
    outsider = user_factory(role=None)
    assert not value.visible_demands(outsider).filter(pk=item.pk).exists()


def test_internal_instrument_cannot_leak_through_public_plan(planning_case):
    _, _, _, foundation, _, revision, action = planning_case
    source = m.PlanningGuidingDocument.objects.get(foundation=foundation).document_revision
    m.GuidingDocument.objects.filter(pk=source.document_id).update(visibility="INTERNAL")
    source.refresh_from_db()
    reference = m.PlanningStrategicReference(
        plan_revision=revision,
        document_revision=source,
        instrument="PPA",
        reference="SECRET-REF",
        contribution="Internal contribution",
        visibility="PUBLIC",
        goal=action.goal,
    )
    with pytest.raises(ValidationError):
        reference.save()
    reference.visibility = "INTERNAL"
    reference.save()
    assert "SECRET-REF" not in str(plan_payload(revision, public=True))
    assert "SECRET-REF" in str(plan_payload(revision))


def test_resource_profile_rejects_unknown_effort_and_unallocated_cost(planning_case):
    _, _, cycle, _, _, revision, action = planning_case
    action.estimated_person_days = None
    action.save()
    cycle.template.require_resource_envelopes = True
    cycle.template.save()
    m.PlanningBudgetItem.objects.filter(plan_revision=revision).update(action=None)
    issues = plan_content_issues(revision)
    assert any("person-days" in issue for issue in issues)
    assert any("every budget item" in issue for issue in issues)


def test_closed_need_requires_explicit_reopening(planning_case):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    value.transition_demand(actor, item, "WITHDRAWN", "No longer applicable")
    with pytest.raises(ValidationError):
        value.save_record(actor, item, {"expected_outcome": "Changed outcome"})
    value.transition_demand(actor, item, "OPEN", "New circumstances")
    assert value.save_record(actor, item, {"expected_outcome": "Changed outcome"}).state == "OPEN"


def test_all_committed_outcomes_are_required_to_satisfy_a_need(planning_case):
    actor, _, _, _, need, revision, action = planning_case
    first = action.goal.indicator_commitments.get()
    indicator = _indicator(first.indicator, "SECOND-OUTCOME", "OPERATIONAL")
    second = m.PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        operational_objective=action.operational_objective,
        indicator=indicator,
        baseline_value=first.baseline_value,
        target_value=first.target_value,
        target_date=first.target_date,
    )
    # A second action contributes an independently measurable outcome to the same need.
    second_goal = m.PlanningGoal.objects.create(
        plan_revision=revision,
        operational_objective=action.operational_objective,
        code="SECOND-GOAL",
        title="Second outcome",
        description="Second outcome",
        target_description="Second target",
        target_date=revision.end_date,
        owner=actor,
    )
    second_goal.indicator_commitments.add(second)
    second_action = m.PlanningAction.objects.create(
        plan_revision=revision,
        operational_objective=action.operational_objective,
        goal=second_goal,
        code="SECOND-ACTION",
        title="Second action",
        description="Independent contribution",
        owner=actor,
        execution_unit=need.unit,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    second_action.needs.add(need)
    item = need.inventory_item
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    value.transition_demand(actor, item, "VERIFY", "Assess both outcomes")
    for index, commitment in enumerate((first, second)):
        measurement = m.IndicatorMeasurement.objects.create(
            indicator=commitment.indicator,
            period_start=revision.start_date,
            period_end=revision.start_date + timedelta(days=10),
            actual_value=Decimal("100"),
            measured_by=actor,
            notes="Evidence",
            evidence_url="https://example.test/value",
        )
        m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(state="APPROVED")
        value.review_result(actor, item, measurement, "MET", "Verified")
        item.refresh_from_db()
        assert item.state == ("VERIFY" if index == 0 else "SATISFIED")


def test_new_plan_evidence_clones_without_changing_history(planning_case):
    from governance.services.planning import clone_annual_cycle, submit_plan_revision
    from tests.support.planning import _decision

    actor, approver, cycle, foundation, need, revision, action = planning_case
    m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).delete()
    m.PlanningResourceEnvelope.objects.create(
        plan_revision=revision,
        unit=need.unit,
        fiscal_year=revision.start_date.year,
        available_budget=Decimal("200000"),
        available_person_days=Decimal("100"),
        assumptions="Funding",
    )
    reference = m.PlanningStrategicReference.objects.create(
        plan_revision=revision,
        document_revision=m.PlanningGuidingDocument.objects.get(foundation=foundation).document_revision,
        instrument="PPA",
        reference="PROGRAM-01",
        contribution="Aligned",
        goal=action.goal,
    )
    submit_plan_revision(revision, actor, approver)
    _approve_plan(revision, approver, **_decision("VALUE-CLONE"))
    revision.refresh_from_db()
    frozen_hash = revision.snapshot_sha256
    new_foundation, revisions = clone_annual_cycle(cycle, actor)
    copied = revisions[0]
    assert m.PlanningResourceEnvelope.objects.filter(plan_revision=copied).count() == 1
    copied_reference = m.PlanningStrategicReference.objects.get(plan_revision=copied)
    assert copied_reference.document_revision_id == reference.document_revision_id
    assert copied_reference.goal_id != reference.goal_id
    assert new_foundation.need_campaign.needs.get(code=need.code).inventory_item_id == need.inventory_item_id
    revision.refresh_from_db()
    assert revision.snapshot_sha256 == frozen_hash


def test_contributors_are_scoped_and_cannot_authorize_solutions(
    planning_case, other_unit, user_factory, client
):
    from core.models import AccessRole, CapabilityCode, Role, RoleAssignment
    from tests.support.planning import _grant_legacy_capability

    manager, _, _, _, original, _, _ = planning_case
    contributor = user_factory(role=None)
    role = AccessRole.objects.create(code="VALUE-CONTRIBUTOR", name="Contributor")
    _grant_legacy_capability(role, CapabilityCode.PLANNING_CONTRIBUTE)
    RoleAssignment.objects.create(user=contributor, role=role, unit=original.unit)
    item = demand(contributor, original.unit)
    assert value.visible_demands(contributor).filter(pk=item.pk).exists()
    # The requester edits the demand but its triage is the planning managers' decision.
    from governance.services import planning_assurance

    with pytest.raises(PermissionDenied):
        planning_assurance.triage(contributor, item, "DEFERRED", "Next budget year")
    client.force_login(contributor)
    page = client.get(reverse("management:planning-value-detail", args=["needs", item.pk]))
    assert page.status_code == 200 and not page.context["can_triage"]
    with pytest.raises(PermissionDenied):
        demand(contributor, other_unit)
    RoleAssignment.objects.get_or_create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=None)
    service = m.Service.objects.create(
        unit=other_unit,
        owner=manager,
        name="Shared service",
        service_type="BUSINESS",
        description="Shared delivery",
    )
    linked = demand(manager, original.unit, service=service)
    assert linked.service_id == service.pk
    with pytest.raises(PermissionDenied):
        value.save_record(contributor, linked, {"service": None})
    with pytest.raises(PermissionDenied):
        value.save_record(contributor, item, {"service": service})
    choice = option(manager, original.inventory_item)
    with pytest.raises(PermissionDenied):
        option(contributor, original.inventory_item)
    with pytest.raises(PermissionDenied):
        value.select_option(contributor, original.inventory_item, choice, "Unauthorized investment decision")
    managed = demand(manager, original.unit)
    with pytest.raises(PermissionDenied):
        value.save_record(contributor, managed, {"owner": contributor})
    other = demand(manager, other_unit)
    assert not value.visible_demands(contributor).filter(pk=other.pk).exists()
    with pytest.raises(ValidationError):
        value.save_record(manager, choice, {"demand": other})


def test_a_create_only_planning_grant_cannot_open_procurements_it_could_not_edit(
    planning_case, client, user_factory
):
    from core.models import AccessRole, Capability, RoleAssignment

    _, _, _, _, original, _, _ = planning_case
    need = original.inventory_item
    author = user_factory(role=None)
    role = AccessRole.objects.create(code="PLANNING-CREATE-ONLY", name="Create only")
    role.capabilities.set(
        Capability.objects.filter(code__in=["governance.planning.read", "governance.planning.create"])
    )
    RoleAssignment.objects.create(user=author, role=role, unit=need.unit)
    with pytest.raises(PermissionDenied):
        value.save_record(
            author,
            m.PlanningProcurement(),
            {"demand": need, "title": "Unmanageable", "fiscal_year": 2026, "pca_reference": "PCA-X"},
        )
    client.force_login(author)
    create_url = reverse("management:planning-value-create", args=["procurements"]) + f"?need={need.pk}"
    page = client.get(reverse("management:planning-value-detail", args=["needs", need.pk]))
    assert page.status_code == 200 and create_url not in page.content.decode()
    assert client.get(create_url).status_code == 403


def test_solution_can_be_chosen_after_inventory_approval_and_freezes_with_plan(planning_case):
    from governance.services import planning_assurance as assurance
    from governance.services import planning_solutions as solutions
    from governance.services.planning import submit_plan_revision
    from tests.support.planning import _decision

    actor, approver, cycle, _, need, revision, action = planning_case
    solution = action.solution
    m.PlanningSolution.objects.filter(pk=solution.pk).update(state="DRAFT", selected_option=None)
    assert any("Select solution" in issue for issue in plan_content_issues(revision))
    assert need.state == "ACCEPTED" and need.solution_snapshot == {}
    selected = option(actor, need.inventory_item, approach="NO_CHANGE")
    assessment = assurance.save_assessment(actor, solution.assessment, {"option": selected})
    assurance.complete_assessment(actor, assessment)
    solutions.select_option(actor, solution, selected, "Appraisal after business inventory approval")
    assert plan_content_issues(revision) == []
    submit_plan_revision(revision, actor, approver)
    with pytest.raises(ValidationError):
        option(actor, need.inventory_item, title="Alternative for next revision")
    _approve_plan(revision, approver, **_decision("LATE-APPRAISAL"))
    revision.refresh_from_db()
    need.refresh_from_db()
    assert need.solution_snapshot == {}
    assert revision.snapshot["restricted"]["solution_choices"][0]["choice"]["title"] == selected.title


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_intake_creates_one_plan_entry(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL is required to exercise row locking.")
    actor, _, _, foundation, original, _, _ = planning_case
    item = demand(actor, original.unit)
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    campaign = m.PlanningNeedCampaign.objects.get(foundation=foundation)
    barrier = Barrier(2)

    def adopt(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return value.adopt_demand(actor, item, campaign, f"CONCURRENT-{index}").pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(adopt, range(2)))
    assert results[0] == results[1]
    assert m.PlanningNeed.objects.filter(campaign=campaign, inventory_item=item).count() == 1


@pytest.mark.parametrize("kind", ["STRATEGIC", "TACTICAL", "CONSOLIDATED"])
@pytest.mark.parametrize("required", [False, True])
def test_resource_envelope_gate_obeys_template_for_every_plan_kind(planning_case, kind, required):
    _, _, cycle, _, _, revision, action = planning_case
    revision.plan.kind = kind
    revision.plan.cycle.template.require_resource_envelopes = required
    m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).delete()
    m.PlanningAction.objects.filter(pk=action.pk).update(estimated_person_days=None)
    issues = plan_content_issues(revision)
    assert any("Estimate the person-days" in issue for issue in issues) is required
    assert any("Define budget and capacity limits" in issue for issue in issues) is required


def test_resource_pendencies_name_the_amounts_unit_and_year_and_lead_to_the_field(planning_case, client):
    from core.localization import format_money

    actor, _, _, _, _, revision, action = planning_case
    year = revision.start_date.year + 1
    m.PlanningBudgetItem.objects.filter(action=action).update(
        fiscal_year=year, planned_amount=Decimal("50000")
    )
    m.PlanningSolution.objects.filter(pk=action.solution_id).update(reconciliation="")
    issues = plan_content_issues(revision)
    # The limits name the unit and year still missing, and open their form filled in (R5-PLAN-02).
    (limits,) = [issue for issue in issues if issue.startswith("Define budget and capacity limits")]
    assert limits == (
        f"Define budget and capacity limits for {action.execution_unit} · {year} (action {action.code})."
    )
    client.force_login(actor)
    form = client.get(limits.url).context["form"]
    assert (form.initial["unit"], form.initial["fiscal_year"]) == (str(action.execution_unit_id), str(year))
    # The reconciliation says both amounts and opens the field that explains them.
    (gap,) = [issue for issue in issues if issue.startswith("The alternative's estimate")]
    assert f"differs from its actions' budgets ({format_money(Decimal('50000'))})" in gap
    assert gap.url == (
        reverse("management:planning-value-edit", args=["solutions", action.solution_id])
        + "#id_reconciliation"
    )


def test_strategic_workspace_exposes_resource_envelope_form(client, planning_case):
    actor, _, cycle, _, _, revision, _ = planning_case
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    cycle.template.require_resource_envelopes = True
    cycle.template.save()
    client.force_login(actor)
    result = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {
            "tab": "plan",
            "section": "resources",
            "revision": str(revision.pk),
        },
    )
    assert result.status_code == 200
    assert (
        reverse("management:planning-content-create", args=["resource-envelope", revision.pk])
        in result.content.decode()
    )


def test_legacy_decide_api_accepts_existing_payload_and_rejects_stale_stage(planning_case):
    from governance.services.planning import submit_plan_revision
    from tests.support.planning import _decision

    actor, approver, _, _, _, revision, _ = planning_case
    submit_plan_revision(revision, actor, approver)
    api = APIClient()
    api.force_authenticate(approver)
    url = reverse("ictplanrevision-decide-revision-action", args=[revision.pk])
    payload = _decision("LEGACY-CLIENT")
    result = api.post(url, payload, format="json")
    assert result.status_code == 200, result.data
    revision.refresh_from_db()
    assert revision.state == "REVIEW"
    result = api.post(url, payload | {"expected_state": "APPRAISAL"}, format="json")
    assert result.status_code == 400
    revision.refresh_from_db()
    assert revision.state == "REVIEW"


def test_value_stream_links_only_business_capabilities(client, planning_case):
    actor, _, _, _, original, _, _ = planning_case
    capability = m.ReferenceValue.objects.create(kind="BUSINESS_CAPABILITY", code="VS-C", label="Delivery")
    category = m.ReferenceValue.objects.create(kind="SERVICE_CATEGORY", code="VS-S", label="Hosting")
    values = {
        "unit": original.unit,
        "owner": actor,
        "title": "Certificate",
        "beneficiaries": "Citizens",
        "expected_outcome": "Issued",
        "description": "Request to delivery",
    }
    with pytest.raises(ValidationError):
        value.save_record(actor, m.ValueStream(), {**values, "capabilities": [category]})
    stream = value.save_record(actor, m.ValueStream(), {**values, "capabilities": [capability]})
    assert list(stream.capabilities.all()) == [capability]
    client.force_login(actor)
    form = client.get(reverse("management:planning-value-edit", args=["streams", stream.pk])).context["form"]
    assert list(form.fields["capabilities"].queryset.filter(pk__in=[capability.pk, category.pk])) == [
        capability
    ]
    page = client.get(reverse("management:planning-value-detail", args=["streams", stream.pk]))
    assert "Delivery" in page.text


def test_need_offers_goal_link_only_while_a_goal_is_left(client, planning_case):
    actor, _, cycle, foundation, original, _, _ = planning_case
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    adopted = value.adopt_demand(actor, demand(actor, original.unit), foundation.need_campaign, "GOAL-NEED")
    client.force_login(actor)
    link = reverse("management:planning-need-alignment-create", args=[adopted.pk])

    def needs_tab():
        return client.get(reverse("management:planning-cycle-detail", args=[cycle.pk]), {"tab": "needs"})

    assert link in needs_tab().content.decode()
    linked = set(
        adopted.institutional_alignments.values_list("institutional_objective_version_id", flat=True)
    )
    remaining = list(
        m.InstitutionalObjectiveVersion.objects.filter(
            document_revision__planning_sources__foundation=foundation
        ).exclude(pk__in=linked)
    )
    m.PlanningNeedAlignment.objects.bulk_create(  # The fixture's inventory is already consolidated.
        m.PlanningNeedAlignment(need=adopted, institutional_objective_version=version, rationale="Linked")
        for version in remaining[1:]
    )
    # The only objective left comes chosen (R10-PLAN-03).
    assert client.get(link).context["form"].initial["institutional_objective_version"] == remaining[0].pk
    m.PlanningNeedAlignment.objects.bulk_create(
        [
            m.PlanningNeedAlignment(
                need=adopted, institutional_objective_version=remaining[0], rationale="Linked"
            )
        ]
    )
    page = needs_tab().content.decode()
    assert link not in page
    # Existing links stay editable once nothing is left to link.
    alignment = adopted.institutional_alignments.first()
    assert reverse("management:planning-need-alignment-edit", args=[adopted.pk, alignment.pk]) in page


def test_planning_owner_pickers_offer_people_who_take_part_in_planning(client, planning_case, user_factory):
    from core.models import Role

    manager, _, cycle, _, _, revision, action = planning_case
    reader, technical = user_factory(role=Role.VIEWER), user_factory(superuser=True)
    client.force_login(manager)
    for url in (
        reverse("management:planning-value-create", args=["needs"]),
        reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        reverse("management:planning-cycle-edit", args=[cycle.pk]),
    ):
        people = set(client.get(url).context["form"].fields["owner"].queryset)
        assert manager in people and not {reader, technical} & people, url


def test_untriaged_demand_waits_in_the_planning_managers_task_pool(
    client, planning_case, user_factory, other_unit
):
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    manager, *_, need, _, _ = planning_case
    item = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=manager,
        requester=user_factory(role=None),
        title="Pooled demand",
        category=need.category,
        description="Slow service",
        justification="Citizen access",
        expected_outcome="Faster service",
    )
    reconcile_responsibilities({manager.pk})
    task = Task.objects.get(source_key__endswith=f"planning-demand-triage:{item.pk}")
    # Triage takes planning update; managers see it in their pools once a policy opens self-claim.
    assert task.assignee_id is None and task.required_capability_id == "governance.planning.update"
    client.force_login(manager)
    pools = reverse("management:task-list")
    assert task not in client.get(pools, {"tab": "pools"}).context["page"]
    # Pool administrators of the unit are told which pool lacks a policy and can create it prefilled.
    from tests.support.work import grant_work_management

    administrator, outsider = user_factory(role=None), user_factory(role=None)
    grant_work_management(administrator)
    grant_work_management(outsider, unit=other_unit)
    client.force_login(outsider)
    assert not client.get(reverse("management:pool-policy-list")).context["unconfigured_pools"]
    client.force_login(administrator)
    triage = f"unit={task.unit_id}&required_capability=governance.planning.update"
    [pool] = [
        pool
        for pool in client.get(reverse("management:pool-policy-list")).context["unconfigured_pools"]
        if pool["create_url"].endswith(triage)
    ]
    # The case's own demand and this one both wait for triage.
    # The pool is named by its translated label, never by the capability code.
    assert pool["total"] == 2 and "governance.planning.update" not in pool["requirement"]
    initial = client.get(pool["create_url"]).context["form"].initial
    assert (str(initial["unit"]), initial["required_capability"]) == (
        str(task.unit_id),
        "governance.planning.update",
    )
    client.post(pool["create_url"], {**initial, "self_claim_enabled": "on"})
    pools_left = client.get(reverse("management:pool-policy-list")).context["unconfigured_pools"]
    assert not [pool for pool in pools_left if pool["create_url"].endswith(triage)]
    client.force_login(manager)
    assert task in client.get(pools, {"tab": "pools"}).context["page"]


@pytest.mark.locale("en")
def test_the_demand_lists_each_solution_once_with_its_draft_and_earlier_revisions(planning_case, client):
    from governance.services.planning import create_plan_revision, submit_plan_revision
    from tests.support.planning import _decision

    manager, approver, _, _, need, revision, _ = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-FIRST"))
    draft = create_plan_revision(revision.plan, manager)
    client.force_login(manager)
    url = reverse("management:planning-value-detail", args=["needs", need.inventory_item_id])

    # Each revision copies the solution: the demand shows it once, as it shows the actions (R4-PLAN-05).
    (row,) = client.get(url).context["solutions"]
    assert (row["solution"].plan_revision_id, row["draft"].plan_revision_id, row["history"]) == (
        revision.pk,
        draft.pk,
        [],
    )
    # Unchanged, it reuses the approval of the revision it revises.
    assert submit_plan_revision(draft, manager, approver).state == "APPROVED"
    page = client.get(url)
    (row,) = page.context["solutions"]
    assert (row["solution"].plan_revision_id, row["draft"]) == (draft.pk, None)
    assert [item.plan_revision_id for item in row["history"]] == [revision.pk]
    assert "1 earlier revision" in page.content.decode()


def test_procurement_and_lot_lists_cost_the_same_queries_for_more_rows(planning_case, client):
    """S06-14: rows read their demand, unit and owner in the list query; lots name their demand's."""
    import re

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    manager, *_, need, _, _action = planning_case
    demand = need.inventory_item
    client.force_login(manager)
    urls = [reverse("management:planning-value-list", args=[kind]) for kind in ("procurements", "lots")]

    def add(start, count):
        made = m.PlanningProcurement.objects.bulk_create(
            [
                m.PlanningProcurement(
                    demand=demand,
                    title=f"Listed procurement {index}",
                    fiscal_year=2026,
                    pca_reference=f"LIST-{index}",
                    external_url="https://example.org/p",
                )
                for index in range(start, start + count)
            ]
        )
        m.ProcurementLot.objects.bulk_create(
            [
                m.ProcurementLot(procurement=record, number=1, title=f"Lot of {record.title}")
                for record in made
            ]
        )

    def counts():
        result = []
        for url in urls:
            with CaptureQueriesContext(connection) as queries:
                assert client.get(url).status_code == 200
            result.append(len(queries))
        return result

    add(0, 2)
    few = counts()
    add(2, 4)
    assert counts() == few
    html = client.get(urls[1]).content.decode()
    cells = re.findall(r'data-label="Responsibility">\s*(.*?)\s*</td>', html, re.S)
    assert cells and all(cell.startswith(f"{demand.unit} · ") for cell in cells)


def test_existing_triage_demand_can_review_measurements_and_preselects_single_candidate(
    planning_case, client
):
    from core.models import AccessRole, Capability
    from work.models import ProjectStatus
    from work.planning import create_linked_project

    actor, approver, _, _, need, revision, action = planning_case
    AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST").capabilities.add(
        Capability.objects.get(code="portfolio.products.read")
    )
    today = timezone.localdate()
    product = m.Product.objects.create(
        name="Existing platform",
        unit=action.execution_unit,
        owner=actor,
        description="Platform",
        purpose="Purpose",
        expected_results="Results",
    )
    action.products.add(product)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    project = create_linked_project(
        actor=actor,
        action=action,
        code="EXIST-01",
        title="Existing platform upgrade",
        description="Upgrade existing initiative",
        manager=actor,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        products=[product],
    )
    type(project).objects.filter(pk=project.pk).update(status=ProjectStatus.COMPLETED)

    item = demand(actor, need.unit)
    m.PlanningDemand.objects.filter(pk=item.pk).update(
        triage="EXISTING",
        triage_project=project,
        state="VERIFY",
    )
    item.refresh_from_db()
    commitment = action.goal.indicator_commitments.get()
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=revision.start_date,
        period_end=revision.start_date + timedelta(days=10),
        actual_value=commitment.target_value,
        measured_by=actor,
        notes="Post-implementation measurement",
        evidence_url="https://example.test/existing-evidence",
    )
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(state="APPROVED")

    assert list(value.eligible_review_measurements(actor, item)) == [measurement]
    client.force_login(actor)
    form = client.get(reverse("management:planning-value-command", args=[item.pk, "review"])).context["form"]
    assert form.initial["measurement"] == measurement.pk


def test_refer_handles_unknown_kind_and_effective_improvement_cleanly(planning_case, unit, client):
    actor, *_ = planning_case
    service = m.Service.objects.create(
        name="Measured Service",
        service_type=m.ServiceType.BUSINESS,
        description="Service",
        unit=unit,
        owner=actor,
    )
    improvement = m.ServiceImprovement.objects.create(
        service=service,
        title="Already effective improvement",
        owner=actor,
        unit=unit,
        source_key="value-referral-effective",
        expected_result="Timely access",
        due_date=timezone.localdate(),
        effective=True,
    )
    client.force_login(actor)
    assert (
        client.post(reverse("management:planning-value-refer", args=["unknown", improvement.pk])).status_code
        == 404
    )
    resp = client.post(
        reverse("management:planning-value-refer", args=["improvement", improvement.pk]),
        follow=True,
    )
    assert resp.status_code == 200
    assert ["A verified improvement needs no demand."] == [str(msg) for msg in resp.context["messages"]]
