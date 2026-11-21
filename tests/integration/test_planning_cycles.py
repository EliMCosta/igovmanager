from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from governance.forms import PlanningCycleForm
from governance.models import (
    GovernanceBody,
    ICTPlanKind,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningMode,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedCategory,
    PlanningNeedScore,
    PlanningNeedState,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningScope,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    PlanningVisibility,
    Service,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_work_plan,
    ensure_cycle_update_scope,
    initialize_cycle,
    open_need_campaign,
    submit_need,
    submit_work_plan,
    triage_need,
)
from governance.services.planning_access import scoped_planning_cycles
from tests.support.client import refused_post, without_analysis_html
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _grant_legacy_capability as _grant_legacy_capability
from tests.support.planning import _institutional_context as _institutional_context
from tests.support.planning import _revision as _revision


@pytest.mark.django_db
def test_cycle_update_requires_authority_over_the_requested_scope(unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="SCOPE",
    )

    with pytest.raises(PermissionDenied, match="move planning to this scope"):
        ensure_cycle_update_scope(
            manager,
            cycle,
            requested_scope=PlanningScope.SELECTED_UNITS,
            requested_units=[other_unit],
            requested_owner=manager,
        )


@pytest.mark.django_db
def test_planning_form_cancellations_return_to_the_contextual_phase(client, unit, user_factory):
    manager = user_factory(superuser=True, username="planning.cancel.manager")
    approver = user_factory(superuser=True, username="planning.cancel.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="CANCEL",
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=timezone.localdate(),
        work_end=timezone.localdate() + timedelta(days=30),
        created_by=manager,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Contextual campaign",
        instructions="Instructions",
        starts_on=timezone.localdate(),
        ends_on=timezone.localdate() + timedelta(days=15),
        created_by=manager,
    )
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, manager)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)

    cases = (
        (
            reverse(
                "management:planning-foundation-edit",
                args=[cycle.pk, foundation.pk],
            ),
            "preparation",
        ),
        (
            reverse("management:planning-campaign-edit", args=[foundation.pk]),
            "needs",
        ),
        (
            reverse(
                "management:planning-content-create",
                args=["criterion", foundation.pk],
            ),
            "needs",
        ),
        (
            reverse(
                "management:planning-content-create",
                args=["objective", revision.pk],
            ),
            "strategy",
        ),
        (
            reverse(
                "management:planning-content-create",
                args=["action", revision.pk],
            ),
            "actions",
        ),
        (
            reverse("management:planning-need-create", args=[campaign.pk]),
            "needs",
        ),
        (
            reverse("management:planning-plan-revision-edit", args=[plan.pk, revision.pk]),
            "strategy",
        ),
        (
            reverse("management:planning-foundation-decide", args=[foundation.pk, "work"]),
            "preparation",
        ),
        (
            reverse(
                "management:planning-foundation-decide",
                args=[foundation.pk, "inventory"],
            ),
            "needs",
        ),
        (
            reverse("management:planning-plan-decide", args=[revision.pk]),
            "approvals",
        ),
        (
            reverse("management:planning-artifact-upload", args=[revision.pk]),
            "versions",
        ),
    )

    from governance.models import ICTPlanRevision

    for url, tab in cases:
        # The deliberation form opens only for a revision in deliberation (R15-PLAN-03).
        deliberating = url.endswith("/decide/") and "/revisions/" in url
        if deliberating:
            ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPRAISAL")
        response = client.get(url)
        if deliberating:
            ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
        assert response.status_code == 200, url
        from urllib.parse import parse_qs, urlparse

        destination = parse_qs(urlparse(response.context["cancel_url"]).query)
        if tab in {"strategy", "actions", "approvals"}:
            assert destination["tab"] == ["plan"]
            assert destination["section"] == [tab]
        else:
            assert destination["tab"] == [tab]


@pytest.mark.django_db
def test_roleless_user_cannot_view_institutional_planning(client, user_factory):
    manager = user_factory(superuser=True, username="scope.institutional.manager")
    approver = user_factory(superuser=True, username="scope.institutional.approver")
    roleless = user_factory(role=None, username="scope.institutional.roleless")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="INSTITUTIONAL-SCOPE",
    )

    assert not scoped_planning_cycles(roleless).filter(pk=cycle.pk).exists()
    client.force_login(roleless)
    api_response = client.get("/api/v1/management/planning/cycles/")
    assert api_response.status_code == 200
    assert str(cycle.pk) not in {item["id"] for item in api_response.json()["results"]}
    # Without governance read the list answers 403 instead of an empty page.
    assert client.get(reverse("management:planning-list")).status_code == 403


@pytest.mark.django_db
def test_cycle_owner_must_be_able_to_manage_the_scope(user_factory):
    manager_role = AccessRole.objects.create(
        code="PLANNING_OWNER_VALIDATION_TEST",
        name="Planning manager for owner validation",
    )
    _grant_legacy_capability(manager_role, CapabilityCode.PLANNING_MANAGE)
    creator = user_factory(role=None, username="owner.validation.creator")
    RoleAssignment.objects.create(user=creator, role=manager_role, unit=None)
    owner_without_capability = user_factory(
        role=None,
        username="owner.validation.invalid",
    )
    approver = user_factory(superuser=True, username="owner.validation.approver")
    RoleAssignment.objects.create(user=approver, role=Role.GOVERNANCE_MANAGER, unit=None)
    body = GovernanceBody.objects.create(
        code="BODY-OWNER-VALIDATION",
        name="Committee for owner validation",
        mandate="Deliberate.",
        chair=approver,
    )
    cycle = PlanningCycle.objects.create(
        code="OWNER-VALIDATION",
        title="Owner validation",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get_or_create(
            code="STANDARD", defaults={"name": "Standard IT planning", "is_default": True}
        )[0],
        owner=owner_without_capability,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=creator,
    )

    with pytest.raises(ValidationError, match="must have planning permission"):
        initialize_cycle(cycle, creator)
    assert not cycle.team_memberships.exists()


@pytest.mark.django_db
def test_cycle_form_template_choices_list_active_plus_current_and_preselect_default(user_factory):
    default_template = PlanningTemplate.objects.filter(is_default=True).first()
    if default_template is None:
        default_template = PlanningTemplate.objects.create(
            code="TPL-DEFAULT", name="Default template", is_default=True
        )
    PlanningTemplate.objects.create(code="TPL-ACTIVE", name="Active template")
    inactive_template = PlanningTemplate.objects.create(
        code="TPL-INACTIVE", name="Inactive template", active=False
    )

    create_form = PlanningCycleForm()
    choices = set(create_form.fields["template"].queryset.values_list("pk", flat=True))
    assert default_template.pk in choices
    assert inactive_template.pk not in choices
    assert create_form.initial["template"] == default_template.pk

    owner = user_factory(role=None, username="template.choices.owner")
    body = GovernanceBody.objects.create(
        code="BODY-TEMPLATE-CHOICES", name="Committee", mandate="Deliberate.", chair=None
    )
    cycle = PlanningCycle.objects.create(
        code="TEMPLATE-CHOICES",
        title="Cycle with an inactive template",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=inactive_template,
        owner=owner,
        created_by=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
    )
    edit_form = PlanningCycleForm(instance=cycle)
    edit_choices = set(edit_form.fields["template"].queryset.values_list("pk", flat=True))
    assert inactive_template.pk in edit_choices
    assert default_template.pk in edit_choices


@pytest.mark.django_db
def test_campaign_rejects_pending_close_and_post_close_drafts(client, unit, user_factory):
    manager = user_factory(superuser=True, username="campaign.state.manager")
    approver = user_factory(superuser=True, username="campaign.state.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="CAMPAIGN-STATE",
    )
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        state=PlanningFoundationState.DIAGNOSIS_DRAFT,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campaign with state validation",
        instructions="Contribute during collection.",
        starts_on=today,
        ends_on=today + timedelta(days=10),
        state=PlanningNeedCampaignState.OPEN,
        created_by=manager,
    )
    pending = PlanningNeed.objects.create(
        campaign=campaign,
        code="PENDING",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.INFORMATION,
        title="Pending need",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )

    close_need_campaign(campaign, manager)
    pending.refresh_from_db()
    assert pending.state == PlanningNeedState.DRAFT

    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-need-create", args=[campaign.pk]),
        {
            "code": "LATE",
            "unit": str(unit.pk),
            "category": PlanningNeedCategory.INFORMATION,
            "title": "Late need",
            "description": "Description",
            "justification": "Justification",
            "expected_outcome": "Result",
            "alignment_rationale": "",
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert response.status_code == 200
    assert "The campaign is not open." in without_analysis_html(response.content.decode())
    assert list(campaign.needs.values_list("code", flat=True)) == ["PENDING"]


@pytest.mark.django_db
def test_returned_inventory_campaign_reopens_within_window_and_refused_after_it(unit, user_factory):
    manager = user_factory(superuser=True, username="p5a.manager")
    approver = user_factory(superuser=True, username="p5a.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="P5A",
    )
    foundation, _need = _approved_foundation(
        cycle, manager, approver, unit, decision_outcome=PlanningDecisionOutcome.RETURNED
    )
    campaign = foundation.need_campaign
    assert campaign.state == PlanningNeedCampaignState.CLOSED
    consolidate_need_campaign(campaign, manager)
    campaign.refresh_from_db()
    assert campaign.state == PlanningNeedCampaignState.CONSOLIDATED

    reopened = open_need_campaign(campaign, manager)
    assert reopened.state == PlanningNeedCampaignState.OPEN

    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(
        state=PlanningNeedCampaignState.CONSOLIDATED,
        ends_on=timezone.localdate() - timedelta(days=1),
    )
    campaign.refresh_from_db()
    with pytest.raises(ValidationError, match="collection period"):
        open_need_campaign(campaign, manager)


@pytest.mark.django_db
def test_retriage_of_accepted_need_works_while_inventory_returned(unit, user_factory):
    manager = user_factory(superuser=True, username="p5b.manager")
    approver = user_factory(superuser=True, username="p5b.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="P5B",
    )
    foundation, need = _approved_foundation(
        cycle, manager, approver, unit, decision_outcome=PlanningDecisionOutcome.RETURNED
    )
    campaign = foundation.need_campaign
    # Re-consolidating before re-triaging puts the campaign in the state the manager
    # would actually see if they checked standings before deciding to redo triage.
    consolidate_need_campaign(campaign, manager)
    need.refresh_from_db()
    campaign.refresh_from_db()
    assert need.state == PlanningNeedState.ACCEPTED
    assert campaign.state == PlanningNeedCampaignState.CONSOLIDATED
    assert need.manual_rank == 1

    retriaged = triage_need(
        need, manager, outcome=PlanningNeedState.REJECTED, reason="Out of scope after the return"
    )
    assert retriaged.state == PlanningNeedState.REJECTED
    assert retriaged.manual_rank is None
    assert retriaged.rank_override_reason == ""
    assert retriaged.scores.exists()
    campaign.refresh_from_db()
    assert campaign.state == PlanningNeedCampaignState.CLOSED


@pytest.mark.django_db
def test_retriage_refuses_to_unaccept_a_merge_target(unit, user_factory):
    manager = user_factory(superuser=True, username="p5c.manager")
    approver = user_factory(superuser=True, username="p5c.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="P5C",
    )
    foundation, need = _approved_foundation(
        cycle, manager, approver, unit, decision_outcome=PlanningDecisionOutcome.RETURNED
    )
    campaign = foundation.need_campaign
    assert campaign.state == PlanningNeedCampaignState.CLOSED
    merged_source = PlanningNeed.objects.create(
        campaign=campaign,
        unit=unit,
        requester=manager,
        code="NEC-002",
        category=need.category,
        title="Duplicate need",
        description="Duplicate description.",
        justification="Duplicate justification.",
        expected_outcome="Duplicate result.",
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningNeed.objects.filter(pk=merged_source.pk).update(
        state=PlanningNeedState.SUBMITTED, submitted_at=timezone.now()
    )
    merged_source.refresh_from_db()
    triage_need(
        merged_source, manager, outcome=PlanningNeedState.MERGED, reason="Duplicate", merged_into=need
    )

    with pytest.raises(ValidationError, match="merged into it"):
        triage_need(need, manager, outcome=PlanningNeedState.REJECTED, reason="Trying to undo acceptance")
    need.refresh_from_db()
    assert need.state == PlanningNeedState.ACCEPTED


@pytest.mark.django_db
def test_selected_unit_contribution_requires_capability_team_and_unit(client, unit, other_unit, user_factory):
    manager = user_factory(superuser=True, username="scope.manager")
    approver = user_factory(superuser=True, username="scope.approver")
    contributor_role = AccessRole.objects.create(
        code="PLANNING_CONTRIBUTOR_TEST",
        name="Planning contributor",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    contributor_role.capabilities.add(Capability.objects.get(code="portfolio.services.read"))
    contributor = user_factory(role=None, username="scope.contributor")
    outsider = user_factory(role=None, username="scope.outsider")
    reader = user_factory(role=Role.VIEWER, unit=unit, username="scope.reader")
    RoleAssignment.objects.create(user=contributor, role=contributor_role, unit=unit)
    RoleAssignment.objects.create(user=outsider, role=contributor_role, unit=other_unit)
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="SCOPE",
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=contributor,
        role=PlanningTeamRole.COLLABORATOR,
        unit=unit,
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=timezone.localdate(),
        work_end=timezone.localdate() + timedelta(days=30),
        created_by=manager,
    )
    preparation_reference = PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="REF",
        title="Reference",
        visibility=PlanningVisibility.RESTRICTED,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="PRI",
        title="Principle",
        description="Description",
        source="Source",
    )
    _institutional_revision, institutional_objective_version = _institutional_context(
        foundation, manager, approver
    )
    submit_work_plan(foundation, manager, approver)
    decide_work_plan(foundation, approver, **_decision("ATA-SCOPE"))
    from core.models import Notification

    assert (
        Notification.objects.get(
            recipient=manager, dedup_key__startswith="planning-work-plan-decision:"
        ).title
        == f"Work plan approved: {cycle.code}"
    )
    with pytest.raises(ValidationError, match="preparation has already been approved"):
        preparation_reference.delete()
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campaign per unit",
        instructions="Authorized contribution.",
        starts_on=timezone.localdate(),
        ends_on=timezone.localdate() + timedelta(days=10),
        created_by=manager,
    )
    open_need_campaign(campaign, manager)
    request = Notification.objects.get(recipient=contributor, dedup_key__startswith="planning-campaign-open:")
    own_service = Service.objects.create(
        name="Service of the authorized unit",
        service_type="BUSINESS",
        description="Service visible to the contributor.",
        unit=unit,
    )
    outside_service = Service.objects.create(
        name="Service of another unit",
        service_type="BUSINESS",
        description="Service outside the contributor scope.",
        unit=other_unit,
    )

    client.force_login(outsider)
    denied_form = client.get(reverse("management:planning-need-create", args=[campaign.pk]))
    assert denied_form.status_code == 403

    client.force_login(contributor)
    allowed_form = client.get(reverse("management:planning-need-create", args=[campaign.pk]))
    assert allowed_form.status_code == 200
    service_ids = set(allowed_form.context["form"].fields["services"].queryset.values_list("pk", flat=True))
    assert own_service.pk in service_ids
    assert outside_service.pk not in service_ids
    cross_scope_need = client.post(
        "/api/v1/management/planning/needs/",
        {
            "campaign": str(campaign.pk),
            "code": "CROSS-SCOPE",
            "unit": str(unit.pk),
            "category": PlanningNeedCategory.INFORMATION,
            "title": "Out-of-scope link",
            "description": "Description",
            "justification": "Justification",
            "expected_outcome": "Result",
            "visibility": PlanningVisibility.INTERNAL,
            "services": [str(outside_service.pk)],
        },
        content_type="application/json",
    )
    assert cross_scope_need.status_code == 403
    assert not campaign.needs.filter(code="CROSS-SCOPE").exists()

    need = PlanningNeed.objects.create(
        campaign=campaign,
        code="UNIT-001",
        unit=unit,
        requester=contributor,
        category=PlanningNeedCategory.INFORMATION,
        title="Unit need",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=institutional_objective_version,
        rationale="The unit need contributes to the selected institutional objective.",
    )
    assert request.read_at is None
    submit_need(need, contributor)
    need.refresh_from_db()
    assert need.state == PlanningNeedState.SUBMITTED
    request.refresh_from_db()
    assert request.read_at is not None  # the need answers the collection request (R5-XCUT-03)
    with pytest.raises(PermissionDenied):
        submit_need(need, outsider)
    client.force_login(reader)
    listed_cycles = client.get("/api/v1/management/planning/cycles/")
    assert listed_cycles.status_code == 200
    assert str(cycle.pk) in {item["id"] for item in listed_cycles.json()["results"]}
    restricted_references = client.get("/api/v1/management/planning/references/")
    assert restricted_references.status_code == 200
    assert not restricted_references.json()["results"]
    delete_need = client.delete(f"/api/v1/management/planning/needs/{need.pk}/")
    assert delete_need.status_code == 403
    assert PlanningNeed.objects.filter(pk=need.pk).exists()
    with pytest.raises(ValidationError, match="history of decision"):
        need.delete()


@pytest.mark.django_db
def test_team_membership_cannot_be_moved_between_cycles(client, user_factory):
    owner = user_factory(superuser=True, username="immutable.owner")
    approver = user_factory(superuser=True, username="immutable.approver")
    manager_role = AccessRole.objects.create(
        code="PLANNING_MANAGER_IMMUTABLE_TEST",
        name="Test planning manager",
    )
    _grant_legacy_capability(manager_role, CapabilityCode.PLANNING_MANAGE)
    manager = user_factory(role=None, username="immutable.manager")
    RoleAssignment.objects.create(user=manager, role=manager_role, unit=None)
    source_cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=owner,
        approver=approver,
        suffix="IMMUTABLE-A",
    )
    target_cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=owner,
        approver=approver,
        suffix="IMMUTABLE-B",
    )
    membership = PlanningTeamMember.objects.create(
        cycle=source_cycle,
        user=manager,
        role=PlanningTeamRole.COLLABORATOR,
    )

    client.force_login(manager)
    result = client.patch(
        f"/api/v1/management/planning/team/{membership.pk}/",
        {"cycle": str(target_cycle.pk)},
        content_type="application/json",
    )

    assert result.status_code == 400, result.content
    membership.refresh_from_db()
    assert membership.cycle == source_cycle


@pytest.mark.django_db
def test_automatic_ranking_skips_positions_reserved_manually(unit, user_factory):
    manager = user_factory(superuser=True, username="ranking.manager")
    approver = user_factory(superuser=True, username="ranking.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="RANKING",
    )
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        state=PlanningFoundationState.DIAGNOSIS_DRAFT,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    criterion = PlanningPriorityCriterion.objects.create(
        foundation=foundation,
        code="VALOR",
        name="Value",
        description="Institutional value.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Closed campaign",
        instructions="Prioritize needs.",
        starts_on=today,
        ends_on=today + timedelta(days=10),
        state="CLOSED",
        created_by=manager,
    )

    automatic_need = PlanningNeed.objects.create(
        campaign=campaign,
        code="AUTO",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Highest score",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
        state=PlanningNeedState.ACCEPTED,
    )
    manual_need = PlanningNeed.objects.create(
        campaign=campaign,
        code="MANUAL",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Reserved position",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
        state=PlanningNeedState.ACCEPTED,
        manual_rank=1,
        rank_override_reason="Deliberate prioritization.",
    )
    PlanningNeedScore.objects.create(
        need=automatic_need,
        criterion=criterion,
        value=5,
        scored_by=manager,
    )
    PlanningNeedScore.objects.create(
        need=manual_need,
        criterion=criterion,
        value=1,
        scored_by=manager,
    )

    consolidate_need_campaign(campaign, manager)

    automatic_need.refresh_from_db()
    manual_need.refresh_from_db()
    assert manual_need.manual_rank == 1
    assert automatic_need.manual_rank == 2


@pytest.mark.django_db
def test_planning_contributor_is_not_offered_a_new_cycle(client, unit, user_factory):
    contributor_role = AccessRole.objects.create(
        code="PLANNING_CONTRIBUTOR_TEST", name="Planning contributor"
    )
    # As in the access catalog: contributors read and create planning records, never update them.
    contributor_role.capabilities.set(
        Capability.objects.filter(code__in=["governance.planning.read", "governance.planning.create"])
    )
    contributor = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=contributor, role=contributor_role, unit=unit)
    client.force_login(contributor)
    # Contribution grants planning create, but the creator then runs the cycle (update).
    listing = client.get(reverse("management:planning-list")).content.decode()
    assert reverse("management:planning-cycle-create") not in listing
    assert client.get(reverse("management:planning-cycle-create")).status_code == 403


@pytest.mark.django_db
def test_planning_team_member_delete_enforces_team_editable(planning_case, user_factory):
    from tests.support.planning_workspace import add_team_member

    _manager, _approver, cycle, *_rest = planning_case
    assert not cycle.team_editable()
    member = add_team_member(cycle, user_factory())
    with pytest.raises(ValidationError):
        member.delete()
    assert PlanningTeamMember.objects.filter(pk=member.pk).exists()


@pytest.mark.django_db
def test_planning_budget_execution_clean_handles_none_amounts(planning_case):
    from governance.models import ICTPlanRevision, PlanningBudgetExecution, PlanningMonitoringPeriod

    _manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=revision.start_date,
        period_end=revision.start_date + timedelta(days=30),
        due_date=revision.start_date + timedelta(days=45),
    )
    budget_item = revision.planningbudgetitems.get()
    PlanningBudgetExecution(
        period=period, budget_item=budget_item, committed_amount=None, executed_amount=Decimal("10")
    ).clean()
    PlanningBudgetExecution(
        period=period, budget_item=budget_item, committed_amount=Decimal("10"), executed_amount=None
    ).clean()


@pytest.mark.django_db
def test_planning_need_clean_rejects_whitespace_reasons(planning_case):
    _manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    rejected = PlanningNeed(
        campaign=need.campaign,
        unit=need.unit,
        requester=need.requester,
        code="NEED-WS-DEC",
        category=need.category,
        title="Rejected need",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        state=PlanningNeedState.REJECTED,
        decision_reason="   ",
    )
    with pytest.raises(ValidationError) as exc_info:
        rejected.clean()
    assert "decision_reason" in exc_info.value.message_dict

    ranked = PlanningNeed(
        campaign=need.campaign,
        unit=need.unit,
        requester=need.requester,
        code="NEED-WS-RANK",
        category=need.category,
        title="Ranked need",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        state=PlanningNeedState.ACCEPTED,
        manual_rank=1,
        rank_override_reason="   ",
    )
    with pytest.raises(ValidationError) as rank_exc:
        ranked.clean()
    assert "rank_override_reason" in rank_exc.value.message_dict


@pytest.mark.django_db
def test_planning_need_defer_below_requires_cycle_manager_permission(
    planning_case, other_unit, user_factory, client
):
    from core.access_control import granular_codes_for_capability
    from governance.services.planning import defer_needs_below_rank

    _manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    role = AccessRole.objects.create(code="OTHER_UNIT_PLAN_MGR", name="Other unit planning manager")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    RoleAssignment.objects.create(user=outsider, role=role, unit=other_unit)
    client.force_login(outsider)
    response = client.post(
        reverse("management:planning-need-defer-below", args=[revision.pk]),
        {"rank": "1", "reason": "Unauthorized cut"},
    )
    assert refused_post(response)
    with pytest.raises(PermissionDenied):
        defer_needs_below_rank(revision, outsider, rank=1, reason="Unauthorized cut", needs=[])


@pytest.mark.django_db
def test_defer_needs_below_rank_rejects_non_editable_revision_with_empty_targets(planning_case, client):
    from django.contrib.messages import get_messages

    from governance.models import ICTPlanRevision, ICTPlanRevisionState
    from governance.services.planning import defer_needs_below_rank

    manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    for state in (
        ICTPlanRevisionState.REVIEW,
        ICTPlanRevisionState.APPROVED,
        ICTPlanRevisionState.DISCARDED,
    ):
        ICTPlanRevision.objects.filter(pk=revision.pk).update(state=state)
        revision.refresh_from_db()
        with pytest.raises(ValidationError, match="cannot be changed in this state"):
            defer_needs_below_rank(revision, manager, rank=99, reason="Cut off", needs=[])

    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.REVIEW)
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-need-defer-below", args=[revision.pk]),
        {"rank": "99", "reason": "Cut off"},
        follow=True,
    )
    assert response.status_code == 200
    msgs = list(get_messages(response.wsgi_request))
    assert any(msg.level_tag == "error" for msg in msgs)
    assert not any("No undecided need is ranked below this position." in str(msg) for msg in msgs)


@pytest.mark.django_db(transaction=True)
def test_ict_strategic_objective_version_delete_preserves_practice_linked_objective_and_is_atomic(
    planning_case, client, unit
):
    from django.contrib.messages import get_messages

    from governance.models import (
        ICTObjectiveAlignment,
        ICTPlanRevision,
        ICTStrategicObjective,
        ICTStrategicObjectiveVersion,
        ITProcess,
        PlanningIndicatorCommitment,
        ProcessPractice,
        ReferenceValue,
    )

    manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
    revision.refresh_from_db()

    category = ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="PROC_PLAN_DEL", defaults={"label": "Management"}
    )[0]
    proc = ITProcess.objects.create(
        code="PROC-PLAN-DEL",
        name="Plan delete process",
        description="Process description",
        purpose="Process purpose",
        inputs="Input",
        outputs="Output",
        category=category,
        unit=unit,
        owner=manager,
        next_review=timezone.localdate() + timedelta(days=30),
    )

    # Case 1: unreferenced version whose objective is linked to ProcessPractice deletes cleanly and preserves objective.
    fresh_obj = ICTStrategicObjective.objects.create(
        code="OE-PRAC-PRESERVE",
        unit=unit,
    )
    fresh_ver = ICTStrategicObjectiveVersion.objects.create(
        plan_revision=revision,
        objective=fresh_obj,
        title="Practice linked objective",
        description="Desc",
        target_description="Target",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=manager,
    )
    ProcessPractice.objects.create(
        title="Practice linking objective",
        unit=unit,
        owner=manager,
        process=proc,
        framework="ITIL",
        framework_version="4",
        reference="CHG-PLAN",
        applicability="Applicable",
        authority=manager,
        entry_criteria="Entry",
        exit_criteria="Exit",
        objective=fresh_obj,
    )

    client.force_login(manager)
    ok_resp = client.post(
        reverse("management:planning-content-delete", args=["objective", fresh_ver.pk]),
        follow=True,
    )
    assert ok_resp.status_code == 200
    assert any(msg.level_tag == "success" for msg in get_messages(ok_resp.wsgi_request))
    assert not ICTStrategicObjectiveVersion.objects.filter(pk=fresh_ver.pk).exists()
    assert ICTStrategicObjective.objects.filter(pk=fresh_obj.pk).exists()

    # Case 2: version protected by PlanningIndicatorCommitment rolls back atomically (including CASCADE alignment).
    protected_ver = ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision).first()
    assert PlanningIndicatorCommitment.objects.filter(objective=protected_ver).exists()
    alignment_ids = list(
        ICTObjectiveAlignment.objects.filter(ict_objective_version=protected_ver).values_list("pk", flat=True)
    )
    assert alignment_ids
    err_resp = client.post(
        reverse("management:planning-content-delete", args=["objective", protected_ver.pk]),
        follow=True,
    )
    assert err_resp.status_code == 200
    assert any(msg.level_tag == "error" for msg in get_messages(err_resp.wsgi_request))
    assert ICTStrategicObjectiveVersion.objects.filter(pk=protected_ver.pk).exists()
    assert ICTStrategicObjective.objects.filter(pk=protected_ver.objective_id).exists()
    assert ICTObjectiveAlignment.objects.filter(pk__in=alignment_ids).count() == len(alignment_ids)
