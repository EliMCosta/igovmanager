from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from django.contrib import admin as django_admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    CapabilityCode,
    Notification,
    Role,
    RoleAssignment,
)
from governance.admin import ICTStrategicObjectiveAdmin
from governance.forms import PlanningCycleForm
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractPerformanceReview,
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    ICTObjectiveAlignment,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    ITProcess,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningArtifactKind,
    PlanningArtifactState,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningMode,
    PlanningMonitoringState,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedCategory,
    PlanningNeedScore,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningScope,
    PlanningStrategicTheme,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    PlanningVisibility,
    PublicationResource,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    Supplier,
)
from governance.services.files import inspect_safe_pdf
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_document_revision,
)
from governance.services.guiding_documents import (
    clone_institutional_content,
    save_revision_source,
)
from governance.services.guiding_documents import (
    revoke_revision as revoke_guiding_document_revision,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_document_revision,
)
from governance.services.objectives import objective_catalog, resolve_objective_definition
from governance.services.oversight import (
    approve_contract_review,
    reassign_contract_review,
    submit_contract_review,
)
from governance.services.oversight import (
    submit_measurement as submit_individual_measurement,
)
from governance.services.planning import (
    _plan_content_hash,
    clone_annual_cycle,
    close_need_campaign,
    consolidate_need_campaign,
    decide_monitoring_period,
    decide_work_plan,
    ensure_cycle_update_scope,
    ensure_monitor_contributor,
    generate_plan_artifacts,
    initialize_cycle,
    monitoring_payload,
    open_need_campaign,
    register_legacy_plan,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    sync_indicator_commitment,
    triage_need,
    upload_signed_artifact,
)
from governance.services.planning_access import scoped_planning_cycles
from governance.services.publication import (
    approve,
    prepare_draft,
    resource_payload,
    submit_for_review,
)
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.client import institutional_url, without_analysis_html
from tests.support.contract_integrity import month_period
from tests.support.frontend import Elements as Elements
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _blank_pdf as _blank_pdf
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _future_year as _future_year
from tests.support.planning import _grant_legacy_capability as _grant_legacy_capability
from tests.support.planning import _institutional_context as _institutional_context
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning import _tactical_plan as _tactical_plan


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

    for url, tab in cases:
        response = client.get(url)
        assert response.status_code == 200, url
        from urllib.parse import parse_qs, urlparse

        destination = parse_qs(urlparse(response.context["cancel_url"]).query)
        if tab in {"strategy", "actions", "approvals"}:
            assert destination["tab"] == ["plan"]
            assert destination["section"] == [tab]
        else:
            assert destination["tab"] == [tab]


@pytest.mark.django_db
def test_consolidated_flow_freezes_redacts_publishes_monitors_and_clones(
    client, unit, user_factory, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    manager = user_factory(superuser=True, username="planning.manager")
    approver = user_factory(superuser=True, username="planning.approver")
    editor = user_factory(role=Role.EDITOR, username="planning.editor")
    publisher = user_factory(role=Role.PUBLISHER, username="planning.publisher")
    reader = user_factory(role=Role.VIEWER, username="planning.reader")
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    linked_service = Service.objects.create(
        name="Service linked to the objective",
        service_type="BUSINESS",
        description="Service used to validate the immutability of the link.",
        unit=unit,
    )
    objective.services.add(linked_service)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    goal = action.goal
    kpi = goal.indicator_commitments.get()
    hash_with_indicator_mapping = _plan_content_hash(revision)
    goal.indicator_commitments.clear()
    assert _plan_content_hash(revision) != hash_with_indicator_mapping
    goal.indicator_commitments.add(kpi)
    restricted_action = PlanningAction.objects.create(
        execution_unit=need.unit,
        plan_revision=revision,
        operational_objective=action.operational_objective,
        goal=goal,
        solution=action.solution,
        execution_scope=action.execution_scope,
        code="ACAO-RESTRITA",
        estimated_person_days=1,
        monitoring_method="Restricted monthly monitoring",
        handover_requirements="Documented operational acceptance",
        title="Restricted action",
        description="Restricted action details.",
        owner=manager,
        planned_start=revision.start_date,
        planned_end=revision.start_date + timedelta(days=90),
        visibility=PlanningVisibility.RESTRICTED,
    )
    restricted_action.needs.add(need)
    PlanningStrategicTheme.objects.create(
        plan_revision=revision,
        code="SECRET",
        title="Theme that must not reach the portal",
        description="RESTRICTED-CONTENT-DO-NOT-PUBLISH",
        visibility=PlanningVisibility.RESTRICTED,
    )

    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-MINUTA"))
    revision.refresh_from_db()
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert len(revision.snapshot_sha256) == 64
    assert "RESTRICTED-CONTENT-DO-NOT-PUBLISH" in str(revision.snapshot["restricted"])
    assert "RESTRICTED-CONTENT-DO-NOT-PUBLISH" not in str(revision.snapshot["public"])
    assert revision.snapshot["restricted"]["indicators"]
    assert revision.snapshot["public"]["indicators"] == []
    assert all(goal["indicators"] for goal in revision.snapshot["public"]["goals"])
    client.force_login(editor)
    # Editors publish through the publication workflow, not the planning area.
    assert client.get(f"/api/v1/management/planning/plan-revisions/{revision.pk}/").status_code == 404
    client.force_login(reader)
    api_revision = client.get(f"/api/v1/management/planning/plan-revisions/{revision.pk}/")
    assert api_revision.status_code == 200
    assert "RESTRICTED-CONTENT-DO-NOT-PUBLISH" not in str(api_revision.json()["snapshot"])
    for tab in (
        "overview",
        "preparation",
        "needs",
        "plan",
        "execution",
        "versions",
    ):
        management_page = client.get(
            reverse("management:planning-cycle-detail", args=[cycle.pk]),
            {"tab": tab},
        )
        assert management_page.status_code == 200, tab
        body = without_analysis_html(management_page.content.decode())
        phase_start = body.index("planning-phase-tabs")
        phase_end = body.index("</nav>", phase_start)
        assert body[phase_start:phase_end].count('aria-current="page"') == 1
        assert any(
            tag == "form"
            and "planning-phase-select" in attrs.get("class", "").split()
            and attrs.get("method") == "get"
            for tag, attrs in Elements(body).elements
        )
        assert f'<option value="{tab}" selected>' in body
        if tab == "plan":
            assert reverse("management:objective-detail", args=[objective.objective_id]) in body
    client.logout()
    with pytest.raises(ValidationError, match="immutable"):
        revision.presentation = "Tampering attempt"
        revision.save()
    with pytest.raises(ValidationError, match="immutable"):
        with transaction.atomic():
            objective.services.clear()
    with pytest.raises(ValidationError, match="immutable"):
        score_need(need, manager, {"VALOR": (0, "Late attempt")})

    first_generation = generate_plan_artifacts(revision)
    second_generation = generate_plan_artifacts(revision)
    assert first_generation == second_generation
    public_artifact = revision.artifacts.get(
        kind=PlanningArtifactKind.GENERATED_PUBLIC,
        state=PlanningArtifactState.READY,
    )
    assert public_artifact.sha256 == first_generation[PlanningArtifactKind.GENERATED_PUBLIC]
    assert public_artifact.file.read(4) == b"%PDF"

    publication = prepare_draft(plan, editor)
    assert publication.resource_type == PublicationResource.PLAN
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    detail = client.get(reverse("public:planning-detail", args=[plan.slug]))
    assert detail.status_code == 200
    assert "RESTRICTED-CONTENT-DO-NOT-PUBLISH" not in without_analysis_html(detail.content.decode())
    assert (
        client.get(
            reverse("public:planning-detail", args=[plan.slug]),
            HTTP_IF_NONE_MATCH=detail["ETag"],
        ).status_code
        == 304
    )
    download = client.get(reverse("public:planning-download", args=[plan.slug]))
    assert download.status_code == 200
    assert download["ETag"] == f'"{public_artifact.sha256}"'
    assert download["Cache-Control"] == "no-store"
    signed_artifact = upload_signed_artifact(
        revision,
        manager,
        kind=PlanningArtifactKind.SIGNED_PUBLIC,
        upload=_blank_pdf("signed-plan.pdf"),
    )
    assert signed_artifact.sha256 != public_artifact.sha256
    pinned_download = client.get(reverse("public:planning-download", args=[plan.slug]))
    assert pinned_download.status_code == 200
    assert pinned_download["ETag"] == f'"{public_artifact.sha256}"'

    period = revision.monitoring_periods.order_by("period_start").first()
    update = PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status=PlanningActionStatus.ACTIVE,
        progress_percent=25,
        narrative="Provisional execution in progress.",
        evidence_url="https://evidencias.example.invalid/execucao",
        updated_by=manager,
    )
    PlanningActionUpdate.objects.create(
        period=period,
        action=restricted_action,
        status=PlanningActionStatus.ACTIVE,
        progress_percent=10,
        narrative="RESTRICTED-MONITORING-DO-NOT-SHOW",
        updated_by=manager,
    )
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    objective_update_api = client.post(
        f"/api/v1/management/planning/periods/{period.pk}/update-objective/",
        {
            "objective_version": str(objective.pk),
            "status": "ACTIVE",
            "progress_percent": 25,
            "deviation_reason": "Delivery not yet reflected in the official measurement.",
            "narrative": "Objective monitored in the period.",
            "evidence_url": "https://evidencias.example.invalid/objetivo",
        },
    )
    assert objective_update_api.status_code == 200, objective_update_api.json()
    objective.objective.refresh_from_db()
    assert objective.objective.status == "PLANNED"
    assert objective.objective.progress_percent == 0
    indicator_measurement = set_planning_indicator_measurement(
        period,
        manager,
        commitment=indicator,
        actual_value=Decimal("99.7500"),
        narrative="Availability measured in the period.",
    )
    set_planning_indicator_measurement(
        period, manager, commitment=kpi, actual_value=Decimal("80"), narrative="Redundancy measured."
    )
    submit_monitoring_period(period, manager, approver)
    indicator_measurement.measurement.refresh_from_db()
    assert indicator_measurement.measurement.state == "REVIEW"
    assert not collect_open_responsibilities(
        approver,
        raw_domain="indicadores",
    )["tasks"]
    period.refresh_from_db()
    assert "RESTRICTED-MONITORING-DO-NOT-SHOW" in str(period.snapshot["restricted"])
    assert "RESTRICTED-MONITORING-DO-NOT-SHOW" not in str(period.snapshot["internal"])
    client.force_login(reader)
    monitoring_api = client.get(f"/api/v1/management/planning/periods/{period.pk}/")
    assert monitoring_api.status_code == 200
    assert "RESTRICTED-MONITORING-DO-NOT-SHOW" not in str(monitoring_api.json()["snapshot"])
    monitoring_page = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert monitoring_page.status_code == 200
    assert b"RESTRICTED-MONITORING-DO-NOT-SHOW" not in monitoring_page.content
    decide_monitoring_period(period, approver, **_decision("ATA-MONITORAMENTO"))
    indicator_measurement.measurement.refresh_from_db()
    assert indicator_measurement.measurement.state == "APPROVED"
    period.refresh_from_db()
    assert period.state == "APPROVED"
    objective.objective.refresh_from_db()
    assert objective.objective.status == "ACTIVE"
    assert objective.objective.progress_percent == 25
    assert objective.objective.last_monitoring_period == period
    with pytest.raises(ValidationError, match="does not accept updates"):
        update.narrative = "Later tampering"
        update.save()
    with pytest.raises(ValidationError, match="does not accept deletions"):
        update.delete()

    remaining_periods = list(revision.monitoring_periods.order_by("period_start")[1:4])

    def fill_monitoring(candidate, *, status, progress):
        for monitored_action in (action, restricted_action):
            PlanningActionUpdate.objects.create(
                period=candidate,
                action=monitored_action,
                status=PlanningActionStatus.ACTIVE,
                progress_percent=progress,
                narrative="Complete update for the period.",
                updated_by=manager,
            )
        PlanningObjectiveUpdate.objects.create(
            period=candidate,
            objective_version=objective,
            status=status,
            progress_percent=progress,
            narrative="Chronological update of the objective.",
            deviation_reason="Deliveries not yet reflected in the official measurement.",
            updated_by=manager,
        )
        for commitment in (indicator, kpi):
            set_planning_indicator_measurement(
                candidate,
                manager,
                commitment=commitment,
                actual_value=Decimal("99.8000"),
                narrative="Complete update of the indicator.",
            )

    later_period = remaining_periods[1]
    fill_monitoring(later_period, status="AT_RISK", progress=70)
    submit_monitoring_period(later_period, manager, approver)
    objective.objective.refresh_from_db()
    assert objective.objective.progress_percent == 25
    decide_monitoring_period(
        later_period,
        approver,
        **_decision("ATA-MONITORAMENTO-POSTERIOR"),
    )
    objective.objective.refresh_from_db()
    assert objective.objective.status == "AT_RISK"
    assert objective.objective.progress_percent == 70
    assert objective.objective.last_monitoring_period == later_period

    earlier_period = remaining_periods[0]
    fill_monitoring(earlier_period, status="ACTIVE", progress=50)
    submit_monitoring_period(earlier_period, manager, approver)
    decide_monitoring_period(
        earlier_period,
        approver,
        **_decision("ATA-MONITORAMENTO-ANTERIOR"),
    )
    objective.objective.refresh_from_db()
    assert objective.objective.status == "AT_RISK"
    assert objective.objective.progress_percent == 70
    assert objective.objective.last_monitoring_period == later_period

    returned_period = remaining_periods[2]
    fill_monitoring(returned_period, status="ACHIEVED", progress=100)
    submit_monitoring_period(returned_period, manager, approver)
    returned_decision = _decision("ATA-MONITORAMENTO-DEVOLVIDO")
    returned_decision["outcome"] = PlanningDecisionOutcome.RETURNED
    decide_monitoring_period(returned_period, approver, **returned_decision)
    objective.objective.refresh_from_db()
    assert objective.objective.status == "AT_RISK"
    assert objective.objective.progress_percent == 70
    assert objective.objective.last_monitoring_period == later_period

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    cloned_revision = cloned_revisions[0]
    cloned_action = PlanningAction.objects.get(plan_revision=cloned_revision, code=action.code)
    cloned_objective = ICTStrategicObjectiveVersion.objects.get(
        plan_revision=cloned_revision,
        objective=objective.objective,
    )
    assert cloned_foundation.predecessor == foundation
    assert cloned_revision.predecessor == revision
    assert cloned_action.predecessor_action == action
    assert cloned_objective.objective_id == objective.objective_id
    assert _plan_content_hash(cloned_revision) != revision.content_hash
    assert cloned_action.solution.predecessor_id == action.solution_id
    assert cloned_action.solution.state == "DRAFT"
    assert cloned_action.solution.selected_option_id is None

    submit_work_plan(cloned_foundation, manager, approver)
    cloned_campaign = cloned_foundation.need_campaign
    open_need_campaign(cloned_campaign, manager)
    close_need_campaign(cloned_campaign, manager)
    consolidate_need_campaign(cloned_campaign, manager)
    submit_inventory(cloned_foundation, manager, approver)
    cloned_foundation.refresh_from_db()
    assert cloned_foundation.state == PlanningFoundationState.READY

    incomplete_period_ids = list(
        revision.monitoring_periods.filter(
            state__in=[
                PlanningMonitoringState.OPEN,
                PlanningMonitoringState.REVIEW,
                PlanningMonitoringState.RETURNED,
            ]
        ).values_list("pk", flat=True)
    )
    assert incomplete_period_ids
    from governance.services import planning_assurance, planning_solutions

    for solution in cloned_revision.planningsolutions.all():
        assessment = solution.assessment
        planning_assurance.complete_assessment(manager, assessment)
        planning_solutions.select_option(
            manager, solution, assessment.option, "Reassessed for the new planning period"
        )
    submit_plan_revision(cloned_revision, manager, approver)
    cloned_revision.refresh_from_db()
    revision.refresh_from_db()
    assert cloned_revision.state == ICTPlanRevisionState.APPRAISAL
    assert cloned_revision.approval_carried_from is None
    _approve_plan(cloned_revision, approver, **_decision("REASSESSED"))
    cloned_revision.refresh_from_db()
    revision.refresh_from_db()
    assert cloned_revision.state == ICTPlanRevisionState.APPROVED
    assert revision.state == ICTPlanRevisionState.SUPERSEDED
    assert set(
        revision.monitoring_periods.filter(state=PlanningMonitoringState.CANCELLED).values_list(
            "pk", flat=True
        )
    ) == set(incomplete_period_ids)

    for notification in Notification.objects.filter(dedup_key__startswith="planning-").exclude(link=""):
        resolve(urlsplit(notification.link).path)


@pytest.mark.django_db
def test_separate_flow_requires_strategic_and_invalidates_dependent_tactical(client, unit, user_factory):
    manager = user_factory(superuser=True, username="separate.manager")
    approver = user_factory(superuser=True, username="separate.approver")
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        suffix="SEPARATE",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    tactical_plan = _tactical_plan(cycle)
    strategic_v1 = _revision(strategic_plan, foundation, manager)
    objective_v1, indicator_v1 = _strategic_content(strategic_v1, manager)

    with pytest.raises(ValidationError, match="shall be approved"):
        _revision(tactical_plan, foundation, manager, strategic=strategic_v1)

    submit_plan_revision(strategic_v1, manager, approver)
    _approve_plan(strategic_v1, approver, **_decision("ATA-STRAT-1"))
    strategic_v1.refresh_from_db()
    tactical_v1 = _revision(tactical_plan, foundation, manager, strategic=strategic_v1)
    _tactical_content(tactical_v1, objective_v1, need, manager)
    submit_plan_revision(tactical_v1, manager, approver)
    _approve_plan(tactical_v1, approver, **_decision("ATA-TACT-1"))
    tactical_plan.refresh_from_db()
    assert tactical_plan.current_revision == tactical_v1

    strategic_v2 = _revision(strategic_plan, foundation, manager, predecessor=strategic_v1)
    objective_v2, indicator_v2 = _strategic_content(strategic_v2, manager, changed=True)
    duplicate_code_objective = ICTStrategicObjective.objects.create(
        code=objective_v2.code,
        unit=unit,
    )
    duplicate_code_objective_version = ICTStrategicObjectiveVersion.objects.create(
        objective=duplicate_code_objective,
        plan_revision=strategic_v2,
        title="Same-code objective from another unit",
        description="Proves that realignment uses the objective identity.",
        target_description="Keep the link to the correct canonical objective.",
        start_date=strategic_v2.start_date,
        target_date=strategic_v2.end_date,
        owner=manager,
        visibility=PlanningVisibility.PUBLIC,
    )
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=duplicate_code_objective_version,
        institutional_objective_version=(
            objective_v2.institutional_alignments.get().institutional_objective_version
        ),
        contribution="The same-code objective keeps its own institutional alignment.",
        visibility=PlanningVisibility.PUBLIC,
    )
    duplicate_code_indicator = PerformanceIndicator.objects.create(
        code=indicator_v2.indicator.code,
        name="Same-code indicator from another unit",
        description="Proves that realignment uses the canonical identity.",
        unit=unit,
        owner=manager,
        objective=duplicate_code_objective,
        unit_of_measure=indicator_v2.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Calculation of the same-code indicator.",
    )
    duplicate_code_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=strategic_v2,
        objective=duplicate_code_objective_version,
        indicator=duplicate_code_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95"),
        target_date=strategic_v2.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    tactical_v2 = _revision(
        tactical_plan,
        foundation,
        manager,
        strategic=strategic_v1,
        predecessor=tactical_v1,
    )
    goal_v2 = objective_v1
    _tactical_content(tactical_v2, goal_v2, need, manager)
    tactical_indicator = PerformanceIndicator.objects.create(
        code="IND-TACT-LOCAL",
        name="Tactical indicator owned by the tactical plan",
        description="Indicator used to validate the annual revision of the tactical plan.",
        unit=unit,
        owner=manager,
        objective=objective_v1.objective,
        unit_of_measure=indicator_v1.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.TACTICAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Tactical execution percentage.",
    )
    tactical_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=tactical_v2,
        tactical_objective=PlanningTacticalObjective.objects.get(plan_revision=tactical_v2),
        indicator=tactical_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("85"),
        target_date=tactical_v2.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    tactical_v2.presentation = "Tactical planning revised for the new period."
    tactical_v2.save()
    submit_plan_revision(tactical_v2, manager, approver)
    tactical_v2.refresh_from_db()
    assert tactical_v2.state == ICTPlanRevisionState.APPRAISAL

    submit_plan_revision(strategic_v2, manager, approver)
    _approve_plan(strategic_v2, approver, **_decision("ATA-STRAT-2"))
    tactical_plan.refresh_from_db()
    tactical_v1.refresh_from_db()
    tactical_v2.refresh_from_db()
    retargeted = PlanningTacticalObjective.objects.get(plan_revision=tactical_v2, code="OT-001")
    assert tactical_plan.current_revision is None
    assert tactical_v1.state == ICTPlanRevisionState.SUPERSEDED
    assert tactical_v2.state == ICTPlanRevisionState.RETURNED
    assert tactical_v2.strategic_plan_revision == strategic_v2
    # Remapped by objective identity, not by the (duplicated) code.
    assert retargeted.strategic_objective == objective_v2
    assert retargeted.strategic_objective != duplicate_code_commitment.objective
    tactical_commitment.refresh_from_db()
    assert tactical_commitment.tactical_objective == retargeted
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {"tab": "plan", "section": "strategy", "revision": str(tactical_v2.pk)},
    )
    assert strategy_page.status_code == 200
    assert reverse(
        "management:planning-content-create",
        args=["indicator", tactical_v2.pk],
    ) in without_analysis_html(strategy_page.content.decode())

    submit_plan_revision(tactical_v2, manager, approver)
    _approve_plan(tactical_v2, approver, **_decision("ATA-TACT-2"))
    tactical_plan.refresh_from_db()
    strategic_v2.refresh_from_db()
    assert tactical_plan.current_revision == tactical_v2

    strategic_v3 = _revision(strategic_plan, foundation, manager, predecessor=strategic_v2)
    objective_v3, indicator_v3 = _strategic_content(
        strategic_v3,
        manager,
        changed=True,
        code="OBJ-NEW",
    )
    tactical_v3 = _revision(
        tactical_plan,
        foundation,
        manager,
        strategic=strategic_v2,
        predecessor=tactical_v2,
    )
    _tactical_content(tactical_v3, objective_v2, need, manager)

    submit_plan_revision(strategic_v3, manager, approver)
    _approve_plan(strategic_v3, approver, **_decision("ATA-STRAT-3"))
    strategic_v3.refresh_from_db()
    tactical_v3.refresh_from_db()
    stale = PlanningTacticalObjective.objects.get(plan_revision=tactical_v3, code="OT-001")
    assert tactical_v3.strategic_plan_revision == strategic_v2
    assert stale.strategic_objective == objective_v2

    tactical_v3.strategic_plan_revision = strategic_v3
    tactical_v3.save()
    with pytest.raises(ValidationError, match="invalid IT strategic objective"):
        submit_plan_revision(tactical_v3, manager, approver)


@pytest.mark.django_db
def test_annual_clone_preserves_tactical_commitment_under_strategic_objective(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="tactical_plan.clone.manager")
    approver = user_factory(superuser=True, username="tactical_plan.clone.approver")
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        suffix="TACT-CLONE",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic_revision = _revision(strategic_plan, foundation, manager)
    objective, strategic_commitment = _strategic_content(strategic_revision, manager)
    submit_plan_revision(strategic_revision, manager, approver)
    _approve_plan(strategic_revision, approver, **_decision("ATA-STRAT-CLONE"))
    strategic_revision.refresh_from_db()

    tactical_plan = _tactical_plan(cycle)
    tactical_revision = _revision(
        tactical_plan,
        foundation,
        manager,
        strategic=strategic_revision,
    )
    _tactical_content(
        tactical_revision,
        objective,
        need,
        manager,
    )
    tactical_indicator = PerformanceIndicator.objects.create(
        code="IND-TACT-CLONE",
        name="Cloned tactical indicator",
        description="Indicator used to validate the annual revision of the tactical plan.",
        unit=unit,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=strategic_commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.TACTICAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Tactical execution percentage.",
    )
    PlanningIndicatorCommitment.objects.create(
        plan_revision=tactical_revision,
        tactical_objective=PlanningTacticalObjective.objects.get(plan_revision=tactical_revision),
        indicator=tactical_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("85"),
        target_date=tactical_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    submit_plan_revision(tactical_revision, manager, approver)
    _approve_plan(tactical_revision, approver, **_decision("ATA-TACT-CLONE"))

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    cloned_tactical = next(item for item in cloned_revisions if item.plan.kind == ICTPlanKind.TACTICAL)
    cloned_tactical_commitment = PlanningIndicatorCommitment.objects.get(
        plan_revision=cloned_tactical,
        indicator=tactical_indicator,
    )
    assert cloned_foundation.predecessor == foundation
    assert cloned_tactical.predecessor == tactical_revision
    assert cloned_tactical.strategic_plan_revision == strategic_revision
    assert cloned_tactical_commitment.tactical_objective.plan_revision == cloned_tactical
    assert cloned_tactical_commitment.tactical_objective.strategic_objective == objective


@pytest.mark.django_db
def test_multiple_oei_alignments_reject_external_links_and_populate_snapshot(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="alignment.manager")
    approver = user_factory(superuser=True, username="alignment.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="MULTI-ALIGNMENT",
    )
    foundation, need = _approved_foundation(
        cycle,
        manager,
        approver,
        unit,
        institutional_objective_count=2,
    )
    source_objectives = list(
        InstitutionalObjectiveVersion.objects.filter(
            document_revision__planning_sources__foundation=foundation
        ).order_by("sort_order", "objective__code")
    )
    assert len(source_objectives) == 2
    assert need.institutional_alignments.count() == 2

    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective,
        institutional_objective_version=source_objectives[1],
        contribution="The IT strategic objective also turns institutional quality into a measurable result.",
        visibility=PlanningVisibility.PUBLIC,
        sort_order=20,
    )

    today = timezone.localdate()
    external_document = GuidingDocument.objects.create(
        code="PEI-EXTERNO-MULTI",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    external_revision = GuidingDocumentRevision.objects.create(
        document=external_document,
        revision=1,
        title="Institutional plan outside the cycle",
        summary="Institutional source not selected.",
        issuer="Senior management",
        reference="PEI-EXTERNO-MULTI-R1",
        jurisdiction="Institutional",
        approval_body=cycle.preparation_body,
        published_on=today,
        effective_from=today,
        effective_to=_future_year(today, 4),
        next_review=_future_year(today, 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-externo-multi",
        created_by=manager,
    )
    save_revision_source(external_revision, url=external_revision.url)
    external_identity = InstitutionalObjective.objects.create(
        document=external_document,
        code="OEI-EXTERNO-MULTI",
    )
    external_objective = InstitutionalObjectiveVersion.objects.create(
        objective=external_identity,
        document_revision=external_revision,
        title="External institutional result",
        description="Objective that does not ground this cycle.",
        expected_outcome="External result demonstrated.",
    )
    submit_guiding_document_revision(external_revision, manager, approver)
    approve_guiding_document_revision(external_revision, approver)

    with pytest.raises(ValidationError, match="document selected for the cycle|consolidated inventory"):
        ICTObjectiveAlignment.objects.create(
            ict_objective_version=objective,
            institutional_objective_version=external_objective,
            contribution="Improper external contribution.",
        )

    unsubmitted_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        code="NEC-EXTERNAL",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Need with an external link attempt",
        description="Need kept as a draft.",
        justification="Validate the strategic context boundary.",
        expected_outcome="External link rejected.",
    )
    with pytest.raises(ValidationError, match="document selected for the cycle|consolidated inventory"):
        PlanningNeedAlignment.objects.create(
            need=unsubmitted_need,
            institutional_objective_version=external_objective,
            rationale="Improper external justification.",
        )

    _tactical_content(revision, objective, need, manager)
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-MULTI-ALINHAMENTO"))
    revision.refresh_from_db()

    internal = revision.snapshot["internal"]
    public = revision.snapshot["public"]
    assert len(internal["alignment_matrix"]) == 2
    assert len(public["alignment_matrix"]) == 2
    assert {item["institutional_objective"] for item in internal["alignment_matrix"]} == {
        item.code for item in source_objectives
    }
    source_payload = internal["foundation"]["preparation"]["guiding_documents"]
    assert source_payload[0]["revision_id"] == str(source_objectives[0].document_revision_id)
    assert len(source_payload[0]["institutional_objectives"]) == 2


@pytest.mark.django_db
def test_new_institutional_revision_requires_realigning_future_plan_revisions(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="realignment.manager")
    approver = user_factory(superuser=True, username="realignment.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="REALIGNMENT",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get()
    approved_plan_revision = _revision(plan, foundation, manager)
    objective, indicator = _strategic_content(approved_plan_revision, manager)
    _tactical_content(
        approved_plan_revision,
        objective,
        need,
        manager,
    )
    submit_plan_revision(approved_plan_revision, manager, approver)
    _approve_plan(
        approved_plan_revision,
        approver,
        **_decision("ATA-PLANO-ANTES-PEI-2"),
    )

    source = PlanningGuidingDocument.objects.get(foundation=foundation)
    previous_institutional_revision = source.document_revision
    previous_objective = previous_institutional_revision.institutional_objective_versions.get()
    current_document = previous_institutional_revision.document
    current_revision = GuidingDocumentRevision.objects.create(
        document=current_document,
        revision=2,
        title=f"{previous_institutional_revision.title} — revision 2",
        summary="Revision of the institutional strategy.",
        issuer=previous_institutional_revision.issuer,
        reference=f"{previous_institutional_revision.reference}-R2",
        jurisdiction=previous_institutional_revision.jurisdiction,
        approval_body=previous_institutional_revision.approval_body,
        published_on=timezone.localdate(),
        effective_from=timezone.localdate(),
        effective_to=_future_year(timezone.localdate(), 4),
        next_review=_future_year(timezone.localdate(), 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-revisao-2",
        created_by=manager,
    )
    save_revision_source(current_revision, url=current_revision.url)
    clone_institutional_content(
        previous_institutional_revision,
        current_revision,
    )
    current_objective = current_revision.institutional_objective_versions.get()
    current_objective.title = "Expand institutional continuity and quality"
    current_objective.save()
    submit_guiding_document_revision(current_revision, manager, approver)
    approve_guiding_document_revision(current_revision, approver)

    previous_institutional_revision.refresh_from_db()
    current_document.refresh_from_db()
    approved_plan_revision.refresh_from_db()
    plan.refresh_from_db()
    assert previous_institutional_revision.state == "SUPERSEDED"
    assert current_document.current_revision == current_revision
    assert current_objective.objective_id == previous_objective.objective_id
    assert approved_plan_revision.state == ICTPlanRevisionState.APPROVED
    assert plan.current_revision == approved_plan_revision
    assert approved_plan_revision.requires_strategic_realignment
    realignment = Notification.objects.get(
        recipient=manager,
        dedup_key=f"planning-realignment:{cycle.pk}:{current_revision.pk}",
    )
    assert resolve(urlsplit(realignment.link).path).url_name == "planning-cycle-detail"

    stale_revision = _revision(
        plan,
        foundation,
        manager,
        predecessor=approved_plan_revision,
    )
    with pytest.raises(ValidationError, match="Strategic realignment pending"):
        submit_plan_revision(stale_revision, manager, approver)
    stale_revision.delete()

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    cloned_source = PlanningGuidingDocument.objects.get(foundation=cloned_foundation)
    cloned_objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=cloned_revisions[0])
    assert cloned_source.document_revision == current_revision
    assert cloned_objective.institutional_alignments.get().institutional_objective_version == (
        current_objective
    )

    revoke_guiding_document_revision(
        current_revision,
        manager,
        reason="Revocation to validate the realignment with the revocation notice.",
    )
    revoked_realignment = Notification.objects.get(
        recipient=manager,
        dedup_key=f"planning-realignment:{cycle.pk}:{current_revision.pk}:revoked",
    )
    assert resolve(urlsplit(revoked_realignment.link).path).url_name == "planning-cycle-detail"
    assert "revoked" in revoked_realignment.message.lower()
    realignment.refresh_from_db()
    assert "approved" in realignment.message.lower()


@pytest.mark.django_db
@pytest.mark.parametrize("scope", [PlanningScope.SELECTED_UNITS, PlanningScope.INSTITUTIONAL])
def test_contributor_updates_owned_monitoring_item_without_monitor_role(client, unit, user_factory, scope):
    manager = user_factory(superuser=True, username="monitoring.manager")
    approver = user_factory(superuser=True, username="monitoring.approver")
    contributor_role = AccessRole.objects.create(
        code="PLANNING_MONITOR_CONTRIB_TEST",
        name="Monitoring contributor",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    contributor = user_factory(role=None, username="monitoring.contributor")
    RoleAssignment.objects.create(
        user=contributor,
        role=contributor_role,
        unit=unit,
    )
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit if scope == PlanningScope.SELECTED_UNITS else None,
        suffix="MONITORING-CONTRIBUTOR",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, contributor)
    action, _budget, _risk = _tactical_content(
        revision,
        objective,
        need,
        contributor,
    )
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-CONTRIB-MONITOR"))
    period = revision.monitoring_periods.order_by("period_start").first()

    ensure_monitor_contributor(contributor, cycle, owner_id=contributor.pk)
    with pytest.raises(PermissionDenied):
        ensure_monitor_contributor(contributor, cycle, owner_id=manager.pk)

    client.force_login(contributor)
    detail = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert detail.status_code == 200
    update_url = reverse(
        "management:planning-monitoring-update-create",
        args=[period.pk, "action"],
    )
    assert update_url in without_analysis_html(detail.content.decode())
    assert "Close period and submit" not in without_analysis_html(detail.content.decode())

    response = client.post(
        update_url,
        {
            "action": str(action.pk),
            "status": PlanningActionStatus.ACTIVE,
            "progress_percent": 20,
            "narrative": "Update recorded by the owner.",
            "evidence_url": "",
        },
    )
    assert response.status_code == 302
    assert PlanningActionUpdate.objects.filter(
        period=period,
        action=action,
        updated_by=contributor,
    ).exists()


@pytest.mark.django_db
def test_objective_catalog_resolves_current_history_upcoming_and_hides_drafts(client, unit, user_factory):
    manager = user_factory(superuser=True, username="catalog.manager")
    approver = user_factory(superuser=True, username="catalog.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="CATALOG",
    )
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    start = timezone.localdate()
    identity = ICTStrategicObjective.objects.create(code="CAT-001")

    revisions = []
    versions = []
    for number, offset in enumerate((0, 31, 61), start=1):
        predecessor = revisions[-1] if revisions else None
        revision = _revision(
            plan,
            foundation,
            manager,
            predecessor=predecessor,
        )
        version = ICTStrategicObjectiveVersion.objects.create(
            objective=identity,
            plan_revision=revision,
            title=f"Definition {number}",
            description=f"Description {number}",
            target_description=f"Result {number}",
            start_date=start + timedelta(days=offset),
            target_date=start + timedelta(days=offset + 29),
            owner=manager,
            visibility=PlanningVisibility.PUBLIC,
        )
        ICTPlanRevision.objects.filter(pk=revision.pk).update(
            state=(ICTPlanRevisionState.APPROVED if number == 3 else ICTPlanRevisionState.SUPERSEDED),
            approved_at=timezone.now(),
        )
        revision.refresh_from_db()
        revisions.append(revision)
        versions.append(version)

    resolved = resolve_objective_definition(
        identity,
        today=start + timedelta(days=45),
    )
    assert resolved.resolved_definition == versions[1]
    assert resolved.next_definition == versions[2]
    assert resolved.definition_state == "CURRENT"
    assert resolved.definition_history == [versions[1], versions[0]]

    upcoming_identity = ICTStrategicObjective.objects.create(code="CAT-FUTURE")
    future = ICTStrategicObjectiveVersion.objects.create(
        objective=upcoming_identity,
        plan_revision=ICTPlanRevision.objects.create(
            plan=plan,
            foundation=foundation,
            revision=4,
            predecessor=revisions[-1],
            start_date=start,
            end_date=_future_year(start, 3),
            next_review=start + timedelta(days=300),
            presentation="Future definition.",
            introduction="Future definition.",
            created_by=manager,
        ),
        title="Future definition",
        description="Not yet in force.",
        target_description="Future result.",
        start_date=start + timedelta(days=100),
        target_date=start + timedelta(days=150),
        owner=manager,
    )
    process = ITProcess.objects.create(
        code="PRC-CATALOG-FUTURE",
        name="Process linked to a future objective",
        description="Process used in catalog resolution.",
        purpose="Validate objectives not yet in force.",
        category=ReferenceValue.objects.get(
            kind=ReferenceValueKind.PROCESS_CATEGORY,
            code="OPERATION",
        ),
        unit=unit,
        owner=manager,
        inputs="Inputs.",
        outputs="Outputs.",
        next_review=start + timedelta(days=180),
    )
    future.processes.add(process)
    ICTPlanRevision.objects.filter(pk=revisions[-1].pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=future.plan_revision_id).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_at=timezone.now(),
    )
    future.plan_revision.refresh_from_db()
    future_only = resolve_objective_definition(
        upcoming_identity,
        today=start + timedelta(days=45),
    )
    assert future_only.resolved_definition is None
    assert future_only.next_definition == future
    assert future_only.definition_state == "UPCOMING"
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    RoleAssignment.objects.create(user=manager, role=Role.SERVICE_ARCHITECT, unit=None)
    client.force_login(manager)
    process_response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert process_response.status_code == 200
    assert upcoming_identity.code in without_analysis_html(process_response.content.decode())

    draft_cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="CATALOG-DRAFT",
    )
    draft_foundation, _ = _approved_foundation(
        draft_cycle,
        manager,
        approver,
        unit,
    )
    draft_revision = _revision(
        draft_cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED),
        draft_foundation,
        manager,
    )
    draft_identity = ICTStrategicObjective.objects.create(code="CAT-DRAFT")
    ICTStrategicObjectiveVersion.objects.create(
        objective=draft_identity,
        plan_revision=draft_revision,
        title="Invisible draft",
        description="Draft.",
        target_description="Draft.",
        start_date=draft_revision.start_date,
        target_date=draft_revision.end_date,
        owner=manager,
    )
    visible_ids = {item.pk for item in objective_catalog(manager)}
    assert identity.pk in visible_ids
    assert upcoming_identity.pk in visible_ids
    assert draft_identity.pk not in visible_ids


@pytest.mark.django_db
def test_objective_version_api_creates_identity_atomically_and_removes_draft(client, unit, user_factory):
    manager = user_factory(superuser=True, username="objective.api.manager")
    approver = user_factory(superuser=True, username="objective.api.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="OBJECTIVE-API",
    )
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    versions_url = "/api/v1/management/strategy/ict-objective-versions/"
    # Existing identities must be in the catalog with a previously approved
    # definition before they can be reused in a new plan revision.
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    approved_revision = _revision(plan, foundation, manager)
    existing_identity = ICTStrategicObjective.objects.create(
        code="API-EXISTING",
        unit=unit,
    )
    ICTStrategicObjectiveVersion.objects.create(
        objective=existing_identity,
        plan_revision=approved_revision,
        title="Reusable objective",
        description="Definition approved in the previous revision.",
        target_description="Approved result.",
        start_date=approved_revision.start_date,
        target_date=approved_revision.end_date,
        owner=manager,
    )
    ICTPlanRevision.objects.filter(pk=approved_revision.pk).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    revision = _revision(plan, foundation, manager, predecessor=approved_revision)
    assert existing_identity.pk in {item.pk for item in objective_catalog(manager)}
    incorporated_response = client.post(
        versions_url,
        {
            "objective": str(existing_identity.pk),
            "plan_revision": str(revision.pk),
            "title": "Reused objective",
            "description": "Formal definition reused.",
            "target_description": "Formal result.",
            "start_date": revision.start_date.isoformat(),
            "target_date": revision.end_date.isoformat(),
            "owner": manager.pk,
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert incorporated_response.status_code == 201, incorporated_response.json()
    incorporated = ICTStrategicObjectiveVersion.objects.get(pk=incorporated_response.json()["id"])
    assert incorporated.objective == existing_identity

    response = client.post(
        versions_url,
        {
            "new_code": "API-OBJ-01",
            "new_unit": str(unit.pk),
            "plan_revision": str(revision.pk),
            "title": "Objective created through the API",
            "description": "Versioned definition.",
            "target_description": "Expected result.",
            "start_date": revision.start_date.isoformat(),
            "target_date": revision.end_date.isoformat(),
            "owner": manager.pk,
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert response.status_code == 201, response.json()
    version = ICTStrategicObjectiveVersion.objects.get(pk=response.json()["id"])
    assert version.objective.code == "API-OBJ-01"
    assert version.objective.unit == unit
    assert version.objective not in objective_catalog(manager)
    version.objective.code = "API-CHANGED"
    with pytest.raises(ValidationError, match="immutable"):
        version.objective.save()

    immutable = client.patch(
        f"{versions_url}{version.pk}/",
        {"new_code": "API-CHANGED"},
        content_type="application/json",
    )
    assert immutable.status_code == 400
    assert (
        client.post(
            "/api/v1/management/strategy/ict-objectives/",
            {},
        ).status_code
        == 405
    )
    assert client.get("/api/v1/governance/objectives/").status_code == 404
    assert client.get("/manage/governance/objectives/").status_code == 404

    deleted = client.delete(f"{versions_url}{version.pk}/")
    assert deleted.status_code == 204
    assert not ICTStrategicObjective.objects.filter(pk=version.objective_id).exists()
    assert client.delete(f"{versions_url}{incorporated.pk}/").status_code == 204
    assert ICTStrategicObjective.objects.filter(pk=existing_identity.pk).exists()


@pytest.mark.django_db
def test_overlapping_objective_versions_are_rechecked_at_submission_and_approval(unit, user_factory):
    manager = user_factory(superuser=True, username="overlap.manager")
    approver = user_factory(superuser=True, username="overlap.approver")

    def complete_revision(suffix):
        cycle = _cycle(
            mode=PlanningMode.CONSOLIDATED,
            manager=manager,
            approver=approver,
            suffix=suffix,
        )
        foundation, need = _approved_foundation(cycle, manager, approver, unit)
        revision = _revision(
            cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED),
            foundation,
            manager,
        )
        objective, indicator = _strategic_content(revision, manager)
        _tactical_content(revision, objective, need, manager)
        return revision

    first = complete_revision("OVERLAP-1")
    second = complete_revision("OVERLAP-2")
    submit_plan_revision(first, manager, approver)
    submit_plan_revision(second, manager, approver)
    _approve_plan(first, approver, **_decision("ATA-OVERLAP-1"))

    with pytest.raises(ValidationError, match="overlapping definition"):
        _approve_plan(second, approver, **_decision("ATA-OVERLAP-2"))
    second.refresh_from_db()
    assert second.state == ICTPlanRevisionState.APPRAISAL
    assert not second.decisions.exists()

    third = complete_revision("OVERLAP-3")
    with pytest.raises(ValidationError, match="overlapping definition"):
        submit_plan_revision(third, manager, approver)
    third.refresh_from_db()
    assert third.state == ICTPlanRevisionState.DRAFT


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
    api_response = client.get("/api/v1/management/planning/")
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
    submit_need(need, contributor)
    need.refresh_from_db()
    assert need.state == PlanningNeedState.SUBMITTED
    with pytest.raises(PermissionDenied):
        submit_need(need, outsider)
    client.force_login(reader)
    listed_cycles = client.get("/api/v1/management/planning/")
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
def test_legacy_plan_is_immutable_publishable_and_not_monitored(unit, user_factory, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    manager = user_factory(superuser=True, username="legacy.manager")
    approver = user_factory(superuser=True, username="legacy.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="LEGACY",
    )
    plan = cycle.plans.get()
    start = timezone.localdate()
    revision = register_legacy_plan(
        plan,
        manager,
        recorder=approver,
        start_date=start,
        end_date=_future_year(start, 3),
        next_review=start + timedelta(days=300),
        presentation="Plan approved before adopting GovTIC.",
        introduction="Historical record without retroactive structure.",
        reference="ATA-HISTORICAL",
        decided_on=start,
        opinion="Historical decision recorded.",
        decision_evidence_url="https://atas.example.invalid/historical",
        signed_upload=_blank_pdf("historical-plan.pdf"),
        public=True,
    )
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert not revision.monitoring_periods.exists()
    assert revision.artifacts.get().kind == PlanningArtifactKind.SIGNED_PUBLIC
    with pytest.raises(ValidationError, match="immutable"):
        revision.introduction = "Improper change"
        revision.save()


@pytest.mark.django_db
def test_indicator_commitment_rules_sync_reuse_contextual_target_and_cancel_provisional(
    client, unit, user_factory
):
    manager = user_factory(superuser=True, username="commitment.manager")
    approver = user_factory(superuser=True, username="commitment.approver")
    outsider = user_factory(
        role=Role.GOVERNANCE_MANAGER,
        username="commitment.outsider",
    )
    contract_reviewer = user_factory(
        role=Role.CONTRACT_MANAGER,
        unit=unit,
        username="commitment.contract.reviewer",
    )
    restricted_blind_admin = user_factory(
        role=Role.ADMIN,
        username="commitment.contract.admin",
    )
    backup_approver = user_factory(
        superuser=True,
        username="commitment.backup.approver",
    )
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="INDICATOR-RULES",
    )
    RoleAssignment.objects.create(user=manager, role=Role.CONTRACT_INSPECTOR, unit=unit)
    RoleAssignment.objects.create(user=approver, role=Role.CONTRACT_MANAGER, unit=unit)
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    revision = _revision(strategic_plan, foundation, manager)
    objective, commitment = _strategic_content(revision, manager)
    commitment.target_value = Decimal("99.0000")
    commitment.visibility = PlanningVisibility.RESTRICTED
    commitment.save()

    wrong_cadence = PerformanceIndicator.objects.create(
        code="IND-WRONG-CADENCE",
        name="Indicator with incompatible cadence",
        description="Cannot be linked to the cycle.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Monthly calculation.",
    )
    with pytest.raises(ValidationError, match="periodicity of the indicator"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_cadence,
            baseline_value=Decimal("80"),
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    wrong_level = PerformanceIndicator.objects.create(
        code="IND-WRONG-LEVEL",
        name="Operational indicator in the strategic plan",
        description="Incompatible level.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Calculation.",
    )
    with pytest.raises(ValidationError, match="indicator management level"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_level,
            baseline_value=Decimal("80"),
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    supplier = Supplier.objects.create(legal_name="Restricted indicator supplier")
    contract = Contract.objects.create(
        number="77",
        year=2026,
        object="Service measured in planning",
        supplier=supplier,
        unit=unit,
    )
    contract_indicator = PerformanceIndicator.objects.create(
        code="IND-CONTRACT-RESTRICTED",
        name="Restricted contract indicator",
        description="Indicator used to validate monitoring consumers.",
        unit=unit,
        owner=manager,
        contract=contract,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.INPUT,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Consolidated contract calculation.",
    )
    contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=objective,
        indicator=contract_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95"),
        target_date=revision.end_date,
        visibility=PlanningVisibility.RESTRICTED,
    )

    accepted_hash = commitment.definition_hash
    accepted_name = commitment.indicator.name
    manager.first_name = "Renamed"
    manager.last_name = "Manager"
    manager.save(update_fields=["first_name", "last_name"])
    commitment.indicator.name = "Name changed only in memory"
    commitment.indicator.active = False
    commitment.indicator.save(update_fields=["active"])
    commitment.indicator.refresh_from_db()
    commitment.refresh_from_db()
    assert commitment.indicator.name == accepted_name
    assert commitment.indicator.definition_hash == accepted_hash
    assert not commitment.definition_stale

    commitment.indicator.active = True
    commitment.indicator.description = "Canonical definition revised by the indicator manager."
    commitment.indicator.save()
    commitment.refresh_from_db()
    assert commitment.definition_stale
    assert commitment.definition_hash == accepted_hash
    with pytest.raises(ValidationError, match="Accept the current definition"):
        submit_plan_revision(revision, manager, approver)
    sync_indicator_commitment(commitment, manager)
    commitment.refresh_from_db()
    assert not commitment.definition_stale
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {**{"tab": "plan", "section": "strategy"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    strategy_body = without_analysis_html(strategy_page.content.decode())
    assert (
        reverse(
            "management:planning-content-edit",
            args=["indicator", revision.pk, commitment.pk],
        )
        in strategy_body
    )
    assert (
        reverse(
            "management:planning-content-delete",
            args=["indicator", commitment.pk],
        )
        in strategy_body
    )
    commitment.indicator.active = False
    commitment.indicator.save(update_fields=["active"])
    edit_page = client.get(
        institutional_url(
            reverse(
                "management:planning-content-edit",
                args=["indicator", revision.pk, commitment.pk],
            )
        )
    )
    assert edit_page.status_code == 200
    assert commitment.indicator_id in {
        item.pk for item in edit_page.context["form"].fields["indicator"].queryset
    }
    commitment.indicator.active = True
    commitment.indicator.save(update_fields=["active"])

    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-INDICATOR-RULES"))
    revision.refresh_from_db()
    frozen_snapshot = revision.snapshot

    commitment.indicator.direction = IndicatorDirection.AT_MOST
    commitment.indicator.save(update_fields=["direction"])

    tactical_plan = _tactical_plan(cycle)
    tactical_revision = _revision(
        tactical_plan,
        foundation,
        manager,
        strategic=revision,
    )
    with pytest.raises(ValidationError, match="IT strategic objectives of the same revision"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=tactical_revision,
            objective=objective,
            indicator=commitment.indicator,
            baseline_value=Decimal("80"),
            target_value=Decimal("99"),
            target_date=tactical_revision.end_date,
        )

    period = revision.monitoring_periods.order_by("period_start").first()
    approved_measurement = IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=period.period_start,
        period_end=period.period_end,
        actual_value=Decimal("99.5000"),
        measured_by=manager,
        state="APPROVED",
        approved_by=approver,
        approved_at=timezone.now(),
    )
    link = set_planning_indicator_measurement(
        period,
        manager,
        commitment=commitment,
        existing_measurement=approved_measurement,
        narrative="Central measurement reused.",
    )
    contract_link = set_planning_indicator_measurement(
        period,
        manager,
        commitment=contract_commitment,
        actual_value=Decimal("96"),
        narrative="Restricted contract measurement.",
    )
    IndicatorMeasurement.objects.filter(pk=contract_link.measurement_id).update(
        state="APPROVED",
        approved_by=approver,
        approved_at=timezone.now(),
    )
    assert approved_measurement.result == "MET"
    assert link.result == "MET"
    assert link.measurement_id == approved_measurement.pk
    IndicatorMeasurement.objects.filter(pk=approved_measurement.pk).update(source_monitoring_period=period)
    revision.monitoring_periods.filter(pk=period.pk).update(state=PlanningMonitoringState.APPROVED)
    approved_measurement.refresh_from_db()
    contract_review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(period.period_end.replace(day=1)),
        prepared_by=manager,
        summary="Oversight based on restricted monitoring.",
        gross_amount=Decimal("1000"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    contract_review.measurements.add(contract_link.measurement)
    with pytest.raises(ValidationError, match="outside the visible scope"):
        submit_contract_review(contract_review, manager, contract_reviewer)
    submit_contract_review(contract_review, manager, approver)
    with pytest.raises(ValidationError, match="outside the visible scope"):
        reassign_contract_review(
            contract_review,
            manager,
            contract_reviewer,
            reason="Reassignment without access to restricted content.",
        )
    with pytest.raises(ValidationError, match="permission to reassign"):
        reassign_contract_review(
            contract_review,
            restricted_blind_admin,
            backup_approver,
            reason="Administrator without access to restricted content.",
        )
    approve_contract_review(contract_review, approver)
    client.force_login(contract_reviewer)
    assert (
        client.get(f"/api/v1/portfolio/contract-performance-reviews/{contract_review.pk}/").status_code == 404
    )
    contract_page = client.get(institutional_url(reverse("management:contract-detail", args=[contract.pk])))
    assert contract_page.status_code == 200
    assert contract_review.pk not in {item.pk for item in contract_page.context["performance_reviews"]}
    with pytest.raises(ValidationError, match="no longer available"):
        resource_payload(commitment.indicator)
    accepted_monitoring = monitoring_payload(period)
    commitment.indicator.code = "IND-CANONICAL-RENAMED"
    commitment.indicator.save(update_fields=["code"])
    assert monitoring_payload(period) == accepted_monitoring
    assert accepted_monitoring["indicators"][0]["code"] == "IND-001"
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    monitoring_page = client.get(
        institutional_url(reverse("management:planning-monitoring-detail", args=[period.pk]))
    )
    assert monitoring_page.status_code == 200
    assert "IND-001" in without_analysis_html(monitoring_page.content.decode())
    assert "IND-CANONICAL-RENAMED" not in without_analysis_html(monitoring_page.content.decode())
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {
            **{"tab": "plan", "section": "strategy", "revision": revision.pk},
            "scope_content": "institutional",
            "scope_unit": "all",
        },
    )
    assert strategy_page.status_code == 200
    assert "IND-001" in without_analysis_html(strategy_page.content.decode())
    assert "IND-CANONICAL-RENAMED" not in without_analysis_html(strategy_page.content.decode())

    provisional_period = revision.monitoring_periods.order_by("period_start")[1]
    provisional_link = set_planning_indicator_measurement(
        provisional_period,
        manager,
        commitment=commitment,
        actual_value=Decimal("98.5000"),
        source_reference="RESTRICTED-PLANNING-SOURCE",
        narrative="Provisional measurement that will be cancelled.",
    )
    with pytest.raises(ValidationError, match="originated in the planning"):
        submit_individual_measurement(
            provisional_link.measurement,
            manager,
            approver,
        )
    edit_response = client.get(
        institutional_url(
            reverse(
                "management:planning-monitoring-update-edit",
                args=[provisional_period.pk, "indicator", provisional_link.pk],
            )
        )
    )
    assert edit_response.status_code == 200
    assert edit_response.context["form"].fields["commitment"].disabled
    indicator_page = client.get(
        institutional_url(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    )
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id in {item.pk for item in indicator_page.context["measurements"]}
    assert commitment.pk in {item.pk for item in indicator_page.context["commitments"]}

    client.force_login(outsider)
    assert (
        client.get(f"/api/v1/management/measurements/{provisional_link.measurement_id}/").status_code == 404
    )
    indicator_page = client.get(
        institutional_url(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    )
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id not in {item.pk for item in indicator_page.context["measurements"]}
    assert not list(indicator_page.context["commitments"])
    indicator_list = client.get(institutional_url(reverse("management:indicator-list")))
    listed_indicator = next(
        item for item in indicator_list.context["page"] if item.pk == commitment.indicator_id
    )
    assert listed_indicator.dashboard_actual is None
    assert listed_indicator.dashboard_result == "NO_DATA"

    second_revision = _revision(
        strategic_plan,
        foundation,
        manager,
        predecessor=revision,
    )
    second_objective, _second_commitment = _strategic_content(
        second_revision,
        manager,
    )
    reusable_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=second_revision,
        objective=second_objective,
        indicator=commitment.indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("99.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    broadened_contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=second_revision,
        objective=second_objective,
        indicator=contract_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    with pytest.raises(ValidationError, match="commitment.*unchangeable"):
        set_planning_indicator_measurement(
            provisional_period,
            manager,
            commitment=reusable_commitment,
            existing_link=provisional_link,
            actual_value=Decimal("97.0000"),
        )
    submit_plan_revision(second_revision, manager, approver)
    _approve_plan(second_revision, approver, **_decision("ATA-INDICATOR-RULES-2"))
    contributor_role = AccessRole.objects.create(
        code="PLAN_RESTRICTED_MEASURE_TEST",
        name="Contributor without restricted access",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    RoleAssignment.objects.create(
        user=outsider,
        role=contributor_role,
        unit=unit,
    )
    forbidden_edit = client.get(
        institutional_url(
            reverse(
                "management:planning-monitoring-update-edit",
                args=[provisional_period.pk, "indicator", provisional_link.pk],
            )
        )
    )
    assert forbidden_edit.status_code == 403
    commitment.indicator.owner = outsider
    commitment.indicator.save(update_fields=["owner"])
    matching_period = second_revision.monitoring_periods.get(
        period_start=period.period_start,
        period_end=period.period_end,
    )
    with pytest.raises(ValidationError, match="increase the visibility"):
        set_planning_indicator_measurement(
            matching_period,
            manager,
            commitment=broadened_contract_commitment,
            existing_measurement=contract_link.measurement,
        )
    with pytest.raises(PermissionDenied, match="out of its scope"):
        set_planning_indicator_measurement(
            matching_period,
            outsider,
            commitment=reusable_commitment,
            existing_measurement=approved_measurement,
        )
    provisional_period.refresh_from_db()
    provisional_link.measurement.refresh_from_db()
    revision.refresh_from_db()
    assert revision.state == ICTPlanRevisionState.SUPERSEDED
    assert provisional_period.state == PlanningMonitoringState.CANCELLED
    assert provisional_link.measurement.state == "CANCELLED"
    approved_measurement.refresh_from_db()
    assert approved_measurement.state == "APPROVED"
    assert revision.snapshot == frozen_snapshot


def test_safe_pdf_rejects_active_and_encrypted_content():
    with pytest.raises(ValidationError, match="active content"):
        inspect_safe_pdf(_blank_pdf(javascript=True), document_label="minutes")
    with pytest.raises(ValidationError, match="Encrypted PDFs"):
        inspect_safe_pdf(_blank_pdf(encrypted=True), document_label="minutes")


@pytest.mark.django_db
def test_objective_definition_requires_plan_revision(client, unit, user_factory):
    manager = user_factory(superuser=True, username="objective.no.plan.manager")
    approver = user_factory(superuser=True, username="objective.no.plan.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="NO-PLAN",
    )
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED), foundation, manager)
    identity = ICTStrategicObjective.objects.create(code="NO-PLAN", unit=unit)

    definition = ICTStrategicObjectiveVersion(
        objective=identity,
        title="Apocryphal objective",
        description="Definition without a plan revision.",
        target_description="Result without a plan.",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=manager,
    )
    with pytest.raises(ValidationError, match="plan review"):
        definition.save()
    with pytest.raises(IntegrityError):
        ICTStrategicObjectiveVersion.objects.bulk_create([definition])


@pytest.mark.django_db
def test_admin_cannot_create_bare_objective_identities(rf, user_factory):
    request = rf.get("/admin/governance/ictstrategicobjective/add/")
    request.user = user_factory(superuser=True, username="objective.admin.check")
    admin_instance = ICTStrategicObjectiveAdmin(ICTStrategicObjective, django_admin.site)
    assert admin_instance.has_add_permission(request) is False


@pytest.mark.django_db
@pytest.mark.parametrize("missing_macro", [False, True])
def test_tactical_realignment_preserves_links_and_skips_unproven_legacy_carry(
    unit, user_factory, missing_macro, monkeypatch
):
    from governance.services.planning import _retarget_dependent_tactical

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="RETARGET")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    tactical_plan = _tactical_plan(cycle)
    strategic_v1 = _revision(strategic_plan, foundation, manager)
    objective_v1, indicator_v1 = _strategic_content(strategic_v1, manager)
    submit_plan_revision(strategic_v1, manager, approver)
    _approve_plan(strategic_v1, approver, **_decision("STRAT-RETARGET"))
    strategic_v1.refresh_from_db()
    tactical_v1 = _revision(tactical_plan, foundation, manager, strategic=strategic_v1)
    _tactical_content(tactical_v1, objective_v1, need, manager)
    # An imported legacy approval has no committee/final decision pair.
    ICTPlanRevision.objects.filter(pk=tactical_v1.pk).update(state=ICTPlanRevisionState.APPROVED)
    tactical_v1.refresh_from_db()
    tactical_v2 = _revision(
        tactical_plan, foundation, manager, strategic=strategic_v1, predecessor=tactical_v1
    )
    action, _, _ = _tactical_content(tactical_v2, objective_v1, need, manager)
    old_macro_id = action.strategic_action_id
    assert old_macro_id is not None
    strategic_v2 = _revision(strategic_plan, foundation, manager, predecessor=strategic_v1)
    _strategic_content(strategic_v2, manager)
    macro = strategic_v2.planningactions.get()
    if missing_macro:
        PlanningAction.objects.filter(pk=macro.pk).update(predecessor_action=None)
    # Isolate approval evidence eligibility from the content equivalence calculation.
    ICTPlanRevision.objects.filter(pk=tactical_v1.pk).update(content_hash="a" * 64)
    hash_calls = []

    def unchanged_content(item):
        hash_calls.append(item.pk)
        return "a" * 64

    monkeypatch.setattr("governance.services.planning._plan_content_hash", unchanged_content)

    ICTPlanRevision.objects.filter(pk=strategic_v1.pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=strategic_v2.pk).update(state=ICTPlanRevisionState.APPROVED)
    strategic_v2.refresh_from_db()
    _retarget_dependent_tactical(strategic_v2, manager, carry_unchanged=not missing_macro)

    tactical_v2.refresh_from_db()
    action.refresh_from_db()
    assert tactical_v2.state == ICTPlanRevisionState.DRAFT
    assert not tactical_v2.decisions.exists()
    assert hash_calls == ([] if missing_macro else [tactical_v2.pk])
    assert action.strategic_action_id == (old_macro_id if missing_macro else macro.pk)
    assert tactical_v2.strategic_plan_revision_id == (strategic_v1.pk if missing_macro else strategic_v2.pk)
    assert action.strategic_objective.plan_revision_id == (
        strategic_v1.pk if missing_macro else strategic_v2.pk
    )
