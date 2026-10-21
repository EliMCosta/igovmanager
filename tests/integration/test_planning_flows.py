from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import Notification, Role
from governance.models import (
    ICTObjectiveAlignment,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorNature,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningArtifactKind,
    PlanningArtifactState,
    PlanningDecisionOutcome,
    PlanningFoundationState,
    PlanningIndicatorCommitment,
    PlanningMode,
    PlanningMonitoringState,
    PlanningObjectiveUpdate,
    PlanningStrategicTheme,
    PlanningTacticalObjective,
    PlanningVisibility,
    PublicationResource,
    Service,
)
from governance.services.files import inspect_safe_pdf
from governance.services.planning import (
    _plan_content_hash,
    clone_annual_cycle,
    close_need_campaign,
    consolidate_need_campaign,
    decide_monitoring_period,
    generate_plan_artifacts,
    open_need_campaign,
    register_legacy_plan,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_plan_revision,
    submit_work_plan,
    upload_signed_artifact,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.client import without_analysis_html
from tests.support.frontend import Elements as Elements
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _blank_pdf as _blank_pdf
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _future_year as _future_year
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning import _tactical_plan as _tactical_plan
from tests.support.planning import submit_ended_period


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
    assert client.get(f"/api/v1/management/planning/revisions/{revision.pk}/").status_code == 404
    client.force_login(reader)
    api_revision = client.get(f"/api/v1/management/planning/revisions/{revision.pk}/")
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
        f"/api/v1/management/planning/monitoring/{period.pk}/update-objective/",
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
    submit_ended_period(period, manager, approver)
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
    monitoring_api = client.get(f"/api/v1/management/planning/monitoring/{period.pk}/")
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
    submit_ended_period(later_period, manager, approver)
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
    submit_ended_period(earlier_period, manager, approver)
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
    submit_ended_period(returned_period, manager, approver)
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
    assert _plan_content_hash(cloned_revision) == revision.content_hash
    assert cloned_action.solution.predecessor_id == action.solution_id
    # Reused unchanged, the solution keeps its consolidated assessment and choice (PLAN2-01).
    assert cloned_action.solution.state == "SELECTED"
    assert cloned_action.solution.selected_option.solution_id == cloned_action.solution_id
    assert cloned_action.solution.assessment.state == "COMPLETE"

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
    submit_plan_revision(cloned_revision, manager, approver)
    cloned_revision.refresh_from_db()
    revision.refresh_from_db()
    # Unchanged, the revision reuses both deliberations of the one it revises (S08-08).
    assert cloned_revision.state == ICTPlanRevisionState.APPROVED
    assert cloned_revision.approval_carried_from is not None
    assert revision.state == ICTPlanRevisionState.SUPERSEDED
    assert set(
        revision.monitoring_periods.filter(state=PlanningMonitoringState.CANCELLED).values_list(
            "pk", flat=True
        )
    ) == set(incomplete_period_ids)

    for notification in Notification.objects.filter(dedup_key__startswith="planning-").exclude(link=""):
        resolve(urlsplit(notification.link).path)
    # The next annual review reuses them again, through this one's reuse (R13-PLAN-04).
    from governance.services.planning import discard_plan_revision

    for item in cloned_revisions:
        item.refresh_from_db()
        if item.state in {"DRAFT", "RETURNED"}:
            discard_plan_revision(item, manager)
    cycle.refresh_from_db()
    second_foundation, _ = clone_annual_cycle(cycle, manager, coordinated=True)
    submit_work_plan(second_foundation, manager, approver)
    second_campaign = second_foundation.need_campaign
    open_need_campaign(second_campaign, manager)
    close_need_campaign(second_campaign, manager)
    consolidate_need_campaign(second_campaign, manager)
    submit_inventory(second_foundation, manager, approver)
    second_foundation.refresh_from_db()
    assert second_foundation.state == PlanningFoundationState.READY
    assert second_foundation.preparation_carried_from == cloned_foundation.preparation_carried_from
    assert second_foundation.inventory_carried_from == cloned_foundation.inventory_carried_from


@pytest.mark.django_db
def test_a_second_review_with_a_changed_work_plan_is_decided_again(planning_case):
    manager, approver, cycle, foundation, _, revision, _ = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-FIRST"))
    cloned, _ = clone_annual_cycle(cycle, manager, coordinated=True)
    assert cloned.predecessor_id == foundation.pk
    # A changed work plan does not reuse the previous decision (R13-PLAN-04 review).
    cloned.work_plan = "A changed work plan for the new period."
    cloned.save(update_fields=["work_plan"])
    submit_work_plan(cloned, manager, approver)
    cloned.refresh_from_db()
    assert cloned.state == PlanningFoundationState.PREPARATION_REVIEW
    assert cloned.preparation_carried_from is None
    assert not cloned.decisions.exists()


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
    # The new strategy holds all it names: it stays in force until its successor is approved.
    assert tactical_plan.current_revision == tactical_v1
    assert tactical_v1.state == ICTPlanRevisionState.APPROVED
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

    assert not Notification.objects.filter(
        dedup_key=f"planning-tactical-invalidated:{tactical_plan.pk}:{strategic_v2.pk}"
    ).exists()
    submit_plan_revision(tactical_v2, manager, approver)
    _approve_plan(tactical_v2, approver, **_decision("ATA-TACT-2"))
    tactical_plan.refresh_from_db()
    tactical_v1.refresh_from_db()
    assert tactical_v1.state == ICTPlanRevisionState.SUPERSEDED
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

    # The draft cannot follow the new strategy: the owner is asked to correct the alignment.
    correction = Notification.objects.get(
        dedup_key=f"planning-tactical-retarget-failed:{tactical_v3.pk}:{strategic_v3.pk}"
    )
    assert correction.recipient == manager and correction.read_at is None
    assert correction.about == f"governance.ictplanrevision:{tactical_v3.pk}"
    # Its objective gone from the new strategy, the plan in force leaves force: the owner is asked to review
    # it until a revision of it is resubmitted.
    tactical_plan.refresh_from_db()
    assert tactical_plan.current_revision is None
    review_request = Notification.objects.get(
        dedup_key=f"planning-tactical-invalidated:{tactical_plan.pk}:{strategic_v3.pk}"
    )
    assert review_request.recipient == manager and review_request.read_at is None
    assert review_request.about == f"governance.ictplan:{tactical_plan.pk}"

    tactical_v3.strategic_plan_revision = strategic_v3
    tactical_v3.save()
    with pytest.raises(ValidationError, match="invalid IT strategic objective"):
        submit_plan_revision(tactical_v3, manager, approver)
    correction.refresh_from_db()
    assert correction.read_at is None

    # Realigned with the new strategy, the draft goes through and the request is answered.
    PlanningTacticalObjective.objects.filter(plan_revision=tactical_v3).update(
        strategic_objective=objective_v3
    )
    PlanningAction.objects.filter(plan_revision=tactical_v3).update(
        strategic_action=strategic_v3.planningactions.get()
    )
    submit_plan_revision(tactical_v3, manager, approver)
    correction.refresh_from_db()
    assert correction.read_at is not None
    review_request.refresh_from_db()
    assert review_request.read_at is not None


@pytest.mark.django_db
def test_tactical_action_outside_its_strategic_window_blocks_submission(unit, user_factory, client):
    from governance.services.planning import plan_content_issues

    manager = user_factory(superuser=True, username="tactical.window.manager")
    approver = user_factory(superuser=True, username="tactical.window.approver")
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="TACT-WINDOW")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("ATA-STRAT-WINDOW"))
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    action, _, _ = _tactical_content(tactical, objective, need, manager)
    macro = action.strategic_action

    def window_issues():
        return [str(issue) for issue in plan_content_issues(tactical) if "the strategic action" in issue]

    assert macro is not None and window_issues() == []
    # The strategic action authorizes a shorter window: the detail cannot run outside it (R5-PLAN-03).
    start, end = action.planned_start + timedelta(days=5), action.planned_end - timedelta(days=5)
    PlanningAction.objects.filter(pk=macro.pk).update(planned_start=start, planned_end=end)
    from core.localization import format_date

    assert window_issues() == [
        f"{action.code} starts before the strategic action {macro.code} ({format_date(start)}): "
        "revise the strategic plan or adjust the dates.",
        f"{action.code} ends after the strategic action {macro.code} ({format_date(end)}): "
        "revise the strategic plan or adjust the dates.",
    ]
    # Besides each action, the strategic plan where the window moves (R6-PLAN-04).
    from governance.services.planning_workspace import cycle_url

    (lead,) = [issue for issue in plan_content_issues(tactical) if "window" in issue]
    assert (
        lead == f"To move a strategic action's window, revise the strategic plan {strategic.plan.code} first."
    )
    assert lead.url == cycle_url(cycle, "overview", plan=strategic.plan)
    # With a strategic revision already in preparation, approving it is what remains (R7-PLAN-05).
    from governance.services.planning import create_plan_revision

    draft = create_plan_revision(strategic.plan, manager)
    (lead,) = [issue for issue in plan_content_issues(tactical) if issue.startswith("Approve strategic")]
    assert lead == f"Approve strategic revision {draft.revision} in preparation first."
    assert lead.url == cycle_url(cycle, "overview", revision=draft)

    # The draft moves the window to fit: the tactical form accepts the dates, the plan keeps the order
    # (R11-PLAN-01).
    copy = PlanningAction.objects.get(plan_revision=draft, predecessor_action=macro)
    draft_start = action.planned_start + timedelta(days=2)
    PlanningAction.objects.filter(pk=copy.pk).update(
        planned_start=draft_start, planned_end=action.planned_end
    )
    manager.set_unusable_password()  # an SSO account: no local MFA enrollment
    manager.save(update_fields=["password"])
    client.force_login(manager)
    edit = reverse("management:planning-content-edit", args=["action", tactical.pk, action.pk])
    form = client.get(edit).context["form"]
    payload = {name: form[name].value() for name in form.fields}
    payload = {
        name: "on" if value is True else value
        for name, value in payload.items()
        if value is not False and value not in (None, "")
    }
    within_draft = action.planned_start + timedelta(days=3)
    assert client.post(edit, payload | {"planned_start": within_draft}).status_code == 302
    assert PlanningAction.objects.get(pk=action.pk).planned_start == within_draft
    assert f"Approve strategic revision {draft.revision} in preparation first." in plan_content_issues(
        tactical
    )
    # Only that: the dates the draft fits are not asked to be adjusted back (R12-PLAN-02).
    assert window_issues() == []
    # Outside both windows: refused on the field, naming the draft's window too.
    response = client.post(edit, payload | {"planned_start": action.planned_start + timedelta(days=1)})
    assert response.context["form"].errors["planned_start"] == [
        f"Strategic action {macro.code} runs from {format_date(start)} to {format_date(end)}. "
        f"Strategic revision {draft.revision} in preparation sets {format_date(draft_start)} to "
        f"{format_date(action.planned_end)}."
    ]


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
    legacy = {
        "recorder": approver,
        "start_date": start,
        "end_date": _future_year(start, 3),
        "next_review": start + timedelta(days=300),
        "presentation": "Plan approved before adopting iGovManager.",
        "introduction": "Historical record without retroactive structure.",
        "reference": "ATA-HISTORICAL",
        "decided_on": start,
        "opinion": "Historical decision recorded.",
        "decision_evidence_url": "https://atas.example.invalid/historical",
        "public": True,
    }
    revision = register_legacy_plan(plan, manager, signed_upload=_blank_pdf("historical-plan.pdf"), **legacy)
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert not revision.monitoring_periods.exists()
    assert revision.artifacts.get().kind == PlanningArtifactKind.SIGNED_PUBLIC
    with pytest.raises(ValidationError, match="immutable"):
        revision.introduction = "Improper change"
        revision.save()
    # A revision in committee appraisal is a review in progress too.
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPRAISAL)
    with pytest.raises(ValidationError, match="review in progress"):
        register_legacy_plan(plan, manager, signed_upload=_blank_pdf("again.pdf"), **legacy)


def test_safe_pdf_rejects_active_and_encrypted_content():
    with pytest.raises(ValidationError, match="active content"):
        inspect_safe_pdf(_blank_pdf(javascript=True), document_label="minutes")
    with pytest.raises(ValidationError, match="Encrypted PDFs"):
        inspect_safe_pdf(_blank_pdf(encrypted=True), document_label="minutes")


@pytest.mark.django_db
def test_open_tactical_draft_keeps_its_strategic_goals_when_the_strategy_is_revised(unit, user_factory):
    from governance.services.planning_solutions import plan_issues, save_solution

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="GOALMAP")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic_v1 = _revision(strategic_plan, foundation, manager)
    objective_v1, _ = _strategic_content(strategic_v1, manager)
    submit_plan_revision(strategic_v1, manager, approver)
    _approve_plan(strategic_v1, approver, **_decision("STRAT-GOALMAP-1"))
    strategic_v1.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic_v1)
    action, _, _ = _tactical_content(tactical, objective_v1, need, manager)
    strategic_goal = strategic_v1.planninggoals.get()
    action.solution.goals.add(strategic_goal)
    action.contributing_goals.add(strategic_goal)
    issues_before = plan_issues(tactical)

    strategic_v2 = _revision(strategic_plan, foundation, manager, predecessor=strategic_v1)
    _strategic_content(strategic_v2, manager, changed=True)
    submit_plan_revision(strategic_v2, manager, approver)
    _approve_plan(strategic_v2, approver, **_decision("STRAT-GOALMAP-2"))

    tactical.refresh_from_db()
    action.refresh_from_db()
    successor = strategic_v2.planninggoals.get(code=strategic_goal.code)
    assert tactical.state == ICTPlanRevisionState.DRAFT
    assert tactical.strategic_plan_revision == strategic_v2
    assert set(action.solution.goals.all()) == {action.goal, successor}
    assert set(action.contributing_goals.all()) == {successor}
    assert action.solution.state == "SELECTED"
    assert plan_issues(tactical) == issues_before
    # Choosing the successor of a goal by hand is the same decision too.
    links = action.solution.goals.through.objects.filter(
        planningsolution=action.solution, planninggoal=successor
    )
    links.update(planninggoal=strategic_goal)
    solution = save_solution(manager, action.solution, {"goals": [action.goal, successor]})
    assert solution.state == "SELECTED"


@pytest.mark.django_db
def test_a_macro_action_and_its_tactical_detail_count_once_in_the_resource_position(unit, user_factory):
    from governance.models import ICTPlan, PlanningResourceEnvelope
    from governance.services.planning_value import resource_position

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="ONCE")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    macro = strategic.planningactions.get()
    PlanningAction.objects.filter(pk=macro.pk).update(
        execution_unit=need.unit, estimated_person_days=Decimal("120")
    )
    PlanningResourceEnvelope.objects.create(
        plan_revision=strategic,
        unit=need.unit,
        fiscal_year=strategic.start_date.year,
        available_budget=Decimal("500000"),
        available_person_days=Decimal("300"),
        operating_person_days=Decimal("0"),
        assumptions="Team capacity confirmed",
    )
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("STRAT-ONCE"))
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    detail, _, _ = _tactical_content(tactical, objective, need, manager)
    PlanningAction.objects.filter(pk=detail.pk).update(estimated_person_days=Decimal("120"))
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state=ICTPlanRevisionState.APPROVED)
    ICTPlan.objects.filter(pk=tactical.plan_id).update(current_revision=tactical)

    (strategic_row,) = resource_position(strategic)
    (tactical_row,) = resource_position(tactical)
    assert (strategic_row["allocated_days"], strategic_row["other_approved_days"]) == (120, 0)
    assert (tactical_row["allocated_days"], tactical_row["other_approved_days"]) == (120, 0)


@pytest.mark.django_db
def test_a_macro_action_detailed_by_an_approved_tactical_action_reads_as_covered(unit, user_factory):
    from governance.models import ICTPlan
    from governance.services.pdca import action_coverage

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="COVERED")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    macro = strategic.planningactions.get()
    assert "Detail the strategic macro action" in action_coverage(macro)["reason"]
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("STRAT-COVERED"))
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    detail, _, _ = _tactical_content(tactical, objective, need, manager)
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state=ICTPlanRevisionState.APPROVED)
    ICTPlan.objects.filter(pk=tactical.plan_id).update(current_revision=tactical)

    # Executed through its approved detail, named (R6-PLAN-06).
    coverage = action_coverage(macro)
    assert coverage["authorized"] is True
    assert coverage["notice"] == f"Covered through tactical action {detail.code} ({tactical.plan.code})."


@pytest.mark.django_db
def test_a_renamed_macro_action_keeps_coverage_from_the_detail_of_its_earlier_version(unit, user_factory):
    from governance.models import ICTPlan
    from governance.services.pdca import action_coverage

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="LINEAGE")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic_v1 = _revision(strategic_plan, foundation, manager)
    objective, _ = _strategic_content(strategic_v1, manager)
    submit_plan_revision(strategic_v1, manager, approver)
    _approve_plan(strategic_v1, approver, **_decision("STRAT-LINEAGE"))
    strategic_v1.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic_v1)
    detail, _, _ = _tactical_content(tactical, objective, need, manager)
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state=ICTPlanRevisionState.APPROVED)
    ICTPlan.objects.filter(pk=tactical.plan_id).update(current_revision=tactical)

    # The next revision renames the macro-action; the in-force detail names its earlier version (R12 review).
    strategic_v2 = _revision(strategic_plan, foundation, manager, predecessor=strategic_v1)
    _strategic_content(strategic_v2, manager)
    macro_v2 = strategic_v2.planningactions.get()
    PlanningAction.objects.filter(pk=macro_v2.pk).update(code="MACRO-RENAMED")
    ICTPlanRevision.objects.filter(pk=strategic_v1.pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=strategic_v2.pk).update(state=ICTPlanRevisionState.APPROVED)
    ICTPlan.objects.filter(pk=strategic_plan.pk).update(current_revision=strategic_v2)
    macro_v2.refresh_from_db()

    coverage = action_coverage(macro_v2)
    assert coverage["authorized"] is True
    assert coverage["notice"] == f"Covered through tactical action {detail.code} ({tactical.plan.code})."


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


def _approved_and_revised(planning_case):
    from governance.services.planning import create_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-REUSE"))
    revision.refresh_from_db()
    return manager, approver, revision, create_plan_revision(revision.plan, manager), action


@pytest.mark.django_db
def test_an_unchanged_revision_reuses_the_approval_and_the_appropriation_is_plan_content(planning_case):
    from governance.models import BudgetAppropriation
    from governance.services.planning import plan_payload
    from governance.services.planning_workspace import revision_differences

    manager, approver, revision, revised, action = _approved_and_revised(planning_case)
    # The copy renews solution and option ids, which are not content (S08-08).
    assert _plan_content_hash(revised) == revision.content_hash
    item = revised.planningbudgetitems.get()
    assert "appropriation" not in plan_payload(revised)["budget"][0]  # older hashes stay valid
    item.appropriation = BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=action.execution_unit,
        code="AP-REVISED",
        name="Credit linked in the new revision",
        initial_amount=Decimal("500000"),
    )
    item.save()
    # The credit that funds a line is content: hashed, frozen and compared (S08-09).
    assert _plan_content_hash(revised) != revision.content_hash
    assert plan_payload(revised)["budget"][0]["appropriation"] == "AP-REVISED"
    [(change, kind, _name, details)] = revision_differences(revised, manager)
    assert (change, kind) == ("Changed", "Budget item")
    assert details == [f"Appropriation: — → {item.appropriation}"]
    submitted = submit_plan_revision(revised, manager, approver)
    assert submitted.state == ICTPlanRevisionState.APPRAISAL and submitted.approval_carried_from_id is None


@pytest.mark.django_db
def test_an_unchanged_revision_is_approved_by_the_earlier_deliberations(planning_case):
    manager, approver, revision, revised, _action = _approved_and_revised(planning_case)
    carried = submit_plan_revision(revised, manager, approver)
    revision.refresh_from_db()
    assert carried.state == ICTPlanRevisionState.APPROVED and carried.approval_carried_from_id is not None
    assert revision.state == ICTPlanRevisionState.SUPERSEDED


@pytest.mark.django_db
def test_a_period_edit_revalidates_the_budget_items_and_envelopes(planning_case):
    from governance.models import PlanningBudgetItem, PlanningResourceEnvelope
    from governance.services.planning import plan_content_issues

    manager, approver, revision, revised, action = _approved_and_revised(planning_case)
    new_action = revised.planningactions.get(code=action.code)
    late_year = revised.start_date.year + 2
    envelope = PlanningResourceEnvelope.objects.create(
        plan_revision=revised,
        unit=new_action.execution_unit,
        fiscal_year=late_year,
        available_budget=100000,
        available_person_days=100,
        operating_person_days=10,
        assumptions="late year",
    )
    late = PlanningBudgetItem.objects.create(
        plan_revision=revised,
        action=new_action,
        fiscal_year=late_year,
        category="Late year",
        expense_nature="3.3.90.40",
        planned_amount=Decimal("1000"),
    )
    revised.end_date = revised.start_date + timedelta(days=200)
    revised.next_review = min(revised.next_review, revised.end_date)
    revised.save()
    issues = [str(issue) for issue in plan_content_issues(revised)]
    # Only the actions were checked against the new period (S08-05).
    assert f"{late}: The financial year shall be in force of the plan." in issues
    assert f"{envelope}: The fiscal year must fall within the plan." in issues
    with pytest.raises(ValidationError, match="financial year shall be in force"):
        submit_plan_revision(revised, manager, approver)


@pytest.mark.django_db
@pytest.mark.parametrize("overdrawn", [False, True])
def test_a_realigned_unchanged_tactical_draft_reuses_the_approval_only_when_valid(
    unit, user_factory, overdrawn
):
    from governance.models import BudgetAppropriation, PlanningBudgetItem
    from governance.services.planning import create_plan_revision

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="CARRY")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic_v1 = _revision(strategic_plan, foundation, manager)
    objective, _ = _strategic_content(strategic_v1, manager)
    submit_plan_revision(strategic_v1, manager, approver)
    _approve_plan(strategic_v1, approver, **_decision("STRAT-CARRY"))
    strategic_v1.refresh_from_db()
    tactical_plan = _tactical_plan(cycle)
    tactical_v1 = _revision(tactical_plan, foundation, manager, strategic=strategic_v1)
    _tactical_content(tactical_v1, objective, need, manager)
    item = tactical_v1.planningbudgetitems.get()
    credit = BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=unit,
        code="AP-CARRY",
        name="Credit",
        initial_amount=Decimal("500000"),
    )
    PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=credit)
    submit_plan_revision(tactical_v1, manager, approver)
    _approve_plan(tactical_v1, approver, **_decision("TACT-CARRY"))
    tactical_v2 = create_plan_revision(tactical_plan, manager)
    if overdrawn:
        # Not content: the credit shrinks below what the plans in force spend on it.
        BudgetAppropriation.objects.filter(pk=credit.pk).update(initial_amount=Decimal("1"))
    strategic_v2 = create_plan_revision(strategic_plan, manager)
    assert submit_plan_revision(strategic_v2, manager, approver).state == ICTPlanRevisionState.APPROVED
    tactical_v2.refresh_from_db()
    assert tactical_v2.strategic_plan_revision_id == strategic_v2.pk
    if overdrawn:
        assert (
            tactical_v2.state == ICTPlanRevisionState.DRAFT and tactical_v2.approval_carried_from_id is None
        )
    else:
        assert tactical_v2.state == ICTPlanRevisionState.APPROVED and tactical_v2.approval_carried_from_id


@pytest.mark.django_db
def test_a_revision_that_swaps_a_contract_of_the_same_number_is_deliberated_again(planning_case):
    from governance.models import Contract, Supplier

    manager, approver, _, _, _, revision, action = planning_case
    supplier = Supplier.objects.create(legal_name="Same number supplier")
    old, new = (
        Contract.objects.create(
            number="10", year=year, object="Service", supplier=supplier, unit=action.execution_unit
        )
        for year in (2025, 2026)
    )
    action.contracts.add(old)
    manager, approver, revision, revised, action = _approved_and_revised(planning_case)
    new_action = revised.planningactions.get(code=action.code)
    new_action.contracts.remove(old)
    new_action.contracts.add(new)
    # Contract numbers repeat across years: the hash reads the contract, as the comparison does.
    assert _plan_content_hash(revised) != revision.content_hash
    assert submit_plan_revision(revised, manager, approver).state == ICTPlanRevisionState.APPRAISAL


@pytest.mark.django_db
def test_a_revision_that_raises_both_capacity_fields_is_deliberated_again(planning_case):
    from django.db.models import F

    from governance.models import PlanningResourceEnvelope

    manager, approver, revision, revised, _action = _approved_and_revised(planning_case)
    envelopes = PlanningResourceEnvelope.objects.filter(plan_revision=revised)
    assert envelopes.exists()
    # The same net capacity, from other figures.
    envelopes.update(
        available_person_days=F("available_person_days") + 10,
        operating_person_days=F("operating_person_days") + 10,
    )
    assert _plan_content_hash(revised) != revision.content_hash
    assert submit_plan_revision(revised, manager, approver).state == ICTPlanRevisionState.APPRAISAL


@pytest.mark.django_db
def test_a_draft_submitted_under_the_earlier_hash_can_still_be_decided(planning_case):
    from governance.models import BudgetAppropriation, PlanningBudgetItem

    manager, approver, _, _, _, revision, action = planning_case
    item = revision.planningbudgetitems.get()
    credit = BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=action.execution_unit,
        code="AP-LEGACY",
        name="Credit",
        initial_amount=Decimal("500000"),
    )
    PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=credit)
    submit_plan_revision(revision, manager, approver)
    legacy = _plan_content_hash(revision, legacy=True)
    assert legacy != _plan_content_hash(revision)
    # As stored by a submission before appropriations were hashed.
    ICTPlanRevision.objects.filter(pk=revision.pk).update(content_hash=legacy)
    _approve_plan(revision, approver, **_decision("ATA-LEGACY"))
    revision.refresh_from_db()
    assert revision.state == ICTPlanRevisionState.APPROVED


@pytest.mark.django_db
def test_a_revision_that_hands_an_action_to_a_namesake_is_deliberated_again(planning_case, user_factory):
    manager, approver, revision, revised, action = _approved_and_revised(planning_case)
    new_action = revised.planningactions.get(code=action.code)
    namesake = user_factory(superuser=True)
    namesake.first_name, namesake.last_name = action.owner.first_name, action.owner.last_name
    namesake.save()
    PlanningAction.objects.filter(pk=new_action.pk).update(owner=namesake)
    # Full names repeat: the hash reads the owner, as the comparison does.
    assert _plan_content_hash(revised) != revision.content_hash
    assert submit_plan_revision(revised, manager, approver).state == ICTPlanRevisionState.APPRAISAL


@pytest.mark.django_db
def test_monitoring_api_refuses_restricted_items_the_page_hides(planning_case, user_factory, client):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
    from governance.models import PlanningIndicatorMeasurement, PlanningRisk, PlanningRiskUpdate
    from governance.services.planning import due_indicator_commitments

    manager, approver, _, _, _, revision, _ = planning_case
    contributor = user_factory(role=None)
    role = AccessRole.objects.create(code="PLANNING_CONTRIBUTOR_TEST", name="Planning contributor")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE))
    )
    RoleAssignment.objects.create(user=contributor, role=role, unit=OrganizationUnit.objects.first())
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-RESTRICTED"))
    period = revision.monitoring_periods.order_by("period_start").first()
    # Restricted items the contributor owns without restricted access to the cycle (G17).
    objective = ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision).first()
    ICTStrategicObjectiveVersion.objects.filter(pk=objective.pk).update(
        visibility=PlanningVisibility.RESTRICTED, owner=contributor
    )
    risk = PlanningRisk.objects.get(plan_revision=revision)
    PlanningRisk.objects.filter(pk=risk.pk).update(
        visibility=PlanningVisibility.RESTRICTED, owner=contributor
    )
    commitment = due_indicator_commitments(period)[0]
    PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(
        visibility=PlanningVisibility.RESTRICTED
    )
    PerformanceIndicator.objects.filter(pk=commitment.indicator_id).update(owner=contributor)
    client.force_login(contributor)
    base = f"/api/v1/management/planning/monitoring/{period.pk}"
    for path, payload in (
        (
            "update-objective",
            {
                "objective_version": str(objective.pk),
                "status": "ACTIVE",
                "progress_percent": 10,
                "deviation_reason": "Owner estimate.",
                "narrative": "Owner report.",
            },
        ),
        (
            "update-risk",
            {"risk": str(risk.pk), "status": "OPEN", "probability": 2, "impact": 2, "narrative": "R."},
        ),
        ("update-indicator", {"commitment": str(commitment.pk), "actual_value": "50", "narrative": "M."}),
    ):
        assert client.post(f"{base}/{path}/", payload).status_code == 403, path
    assert not PlanningObjectiveUpdate.objects.filter(period=period).exists()
    assert not PlanningRiskUpdate.objects.filter(period=period).exists()
    assert not PlanningIndicatorMeasurement.objects.filter(period=period).exists()
