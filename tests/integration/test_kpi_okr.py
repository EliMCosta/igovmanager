"""KPI + OKR on one indicator catalog: plan key results, project key results and attested rollup."""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services import planning
from governance.services.planning import plan_content_issues
from tests.support.planning_helpers import planned_objective
from tests.support.project_workspace import okr_for
from tests.support.project_workspace import project_setup as _fixture_project_setup
from work.models import KeyResult, OKRCheckIn, PlanningActionProjectLink
from work.planning import supported_key_results
from work.ppm_queries import ManagementData
from work.project_queries import checkin_results, outcomes, project_outcomes
from work.project_services import transition_cycle

pytestmark = pytest.mark.django_db
project_setup = _fixture_project_setup


def _plan_key_result(project, *, direction="AT_LEAST", actual_value="70"):
    action = PlanningActionProjectLink.objects.get(project=project).action
    revision = action.plan_revision
    indicator = m.PerformanceIndicator.objects.create(
        code="KR-ADOPTION",
        name="Adoção do serviço digital",
        description="Percentual de atendimentos digitais",
        objective=action.goal.strategic_objective.objective,
        owner=action.owner,
        management_level="TACTICAL" if revision.plan.kind == "PDTI" else "STRATEGIC",
        nature="OUTCOME",
        unit_of_measure=m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        direction=direction,
        target_value=Decimal("90"),
        periodicity=revision.plan.cycle.monitoring_cadence,
        calculation_method="Atendimentos digitais / total",
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
    revision.refresh_from_db()
    commitment = m.PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=action.goal.strategic_objective,
        indicator=indicator,
        baseline_value=Decimal("50"),
        target_value=Decimal("90"),
        target_date=revision.end_date,
    )
    action.goal.indicator_commitments.add(commitment)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    today = timezone.localdate()
    m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today,
        period_end=today,
        actual_value=Decimal(actual_value),
        measured_by=action.owner,
        legacy_unplanned=True,
        state="APPROVED",
        approved_by=action.owner,
        approved_at=timezone.now(),
    )
    return action, commitment, indicator


def test_plan_and_project_key_results_read_official_measurements(project_setup, user_factory):
    actor, project = project_setup
    action, commitment, indicator = _plan_key_result(project)
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER)

    # The action pursues every key result of its goal until specific ones are chosen.
    assert list(action.served_key_results()) == [commitment]
    [row] = supported_key_results(project, viewer)
    assert row["commitment"] == commitment and row["actions"] == [action]
    assert row["summary"]["progress"] == Decimal("50.00")
    assert row["summary"]["result"] == "MISSED"
    # Only the plan's current revision commits the project; draft copies of the action do not.
    m.ICTPlan.objects.filter(pk=action.plan_revision.plan_id).update(current_revision=None)
    assert supported_key_results(project, viewer) == []
    m.ICTPlan.objects.filter(pk=action.plan_revision.plan_id).update(current_revision=action.plan_revision)

    _cycle, objective, _local = okr_for(actor, project)
    linked = KeyResult(
        objective=objective,
        title="Adoção digital",
        owner=actor,
        unit_of_measure=indicator.unit_of_measure,
        initial_value=Decimal("50"),
        target_value=Decimal("90"),
        direction="INCREASE",
        due_date=objective.cycle.end_date,
        indicator=indicator,
        ambition="ASPIRATIONAL",
    )
    linked.full_clean()
    linked.save()
    assert linked.progress == Decimal("50.00")
    assert linked.summary_for(viewer)["value"] == Decimal("70")
    assert linked not in checkin_results(project, actor)
    with pytest.raises(ValidationError, match="medições aprovadas"):
        OKRCheckIn(
            key_result=linked,
            value=Decimal("80"),
            comment="Manual",
            evidence_reference="Planilha",
            created_by=actor,
        ).full_clean()
    linked.direction = "DECREASE"
    linked.initial_value, linked.target_value = Decimal("90"), Decimal("50")
    with pytest.raises(ValidationError, match="direção do indicador"):
        linked.full_clean()


def test_attested_objective_progress_explains_deviation():
    update = m.PlanningObjectiveUpdate(status="ACTIVE", progress_percent=80, computed_progress_percent=50)
    with pytest.raises(ValidationError, match="calculados a partir dos resultados-chave"):
        update.clean()
    update.progress_percent = 54
    update.clean()
    update.progress_percent, update.deviation_reason = 80, "Entregas concluídas ainda sem medição no período."
    update.clean()


def test_action_pursues_only_key_results_of_its_goal(project_setup):
    _actor, project = project_setup
    action, commitment, indicator = _plan_key_result(project)
    indicator = m.PerformanceIndicator.objects.create(
        **{
            field.name: getattr(indicator, field.name)
            for field in m.PerformanceIndicator._meta.concrete_fields
            if not field.primary_key and field.name not in {"code", "created_at", "updated_at"}
        },
        code="KR-OTHER",
    )
    m.ICTPlanRevision.objects.filter(pk=commitment.plan_revision_id).update(state="DRAFT")
    outside = m.PlanningIndicatorCommitment.objects.create(
        plan_revision=commitment.plan_revision,
        objective=commitment.objective,
        indicator=indicator,
        baseline_value=Decimal("50"),
        target_value=Decimal("95"),
        target_date=commitment.target_date,
    )
    action.key_results.add(outside)
    assert list(action.served_key_results()) == [outside]
    issues = plan_content_issues(action.plan_revision)
    assert f"A ação {action.code} só pode perseguir resultados-chave da sua meta." in issues


def _strategy_page(client, user, revision):
    client.force_login(user)
    response = client.get(
        reverse("management:planning-strategy-detail", args=[revision.plan_id]),
        {"tab": "plan", "section": "strategy", "revision": str(revision.pk)},
    )
    assert response.status_code == 200
    return response


@pytest.mark.parametrize("source_visibility", ["INTERNAL", "RESTRICTED"])
def test_kr_summaries_cannot_reuse_private_measurements_from_another_cycle(
    project_setup, user_factory, client, source_visibility
):
    _actor, project = project_setup
    action, commitment, indicator = _plan_key_result(project)
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    source_objective = planned_objective(code="PRIVATE-SOURCE", owner=action.owner)
    source_version = source_objective.versions.get()
    source_revision = source_version.plan_revision
    m.ICTPlanRevision.objects.filter(pk=source_revision.pk).update(state="DRAFT")
    source_revision.refresh_from_db()
    source_commitment = m.PlanningIndicatorCommitment.objects.create(
        plan_revision=source_revision,
        objective=source_version,
        indicator=indicator,
        baseline_value=Decimal("50"),
        target_value=Decimal("90"),
        target_date=source_revision.end_date,
        visibility=source_visibility,
    )
    m.ICTPlanRevision.objects.filter(pk=source_revision.pk).update(state="APPROVED")
    source_revision.refresh_from_db()
    today = timezone.localdate()
    period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=source_revision, period_start=today, period_end=today, due_date=today
    )
    measurement = indicator.measurements.get()
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(
        source_monitoring_period=period, legacy_unplanned=False
    )
    measurement.refresh_from_db()
    m.PlanningIndicatorMeasurement.objects.create(
        period=period, commitment=source_commitment, measurement=measurement, updated_by=action.owner
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    reviewer = source_revision.plan.cycle.preparation_body.chair
    assert source_commitment.key_result(user=reviewer)["progress"] == Decimal("50")
    if source_visibility == "RESTRICTED":
        assert not planning.can_view_cycle(viewer, source_revision.plan.cycle, restricted=True)
        assert not planning.visible_indicator_measurements(
            m.IndicatorMeasurement.objects.filter(pk=measurement.pk), viewer
        ).exists()
        assert source_commitment.key_result(user=viewer)["value"] is None
    assert planning.visible_indicator_commitments(
        m.PlanningIndicatorCommitment.objects.filter(pk=commitment.pk), viewer
    ).exists()
    assert supported_key_results(project, viewer)[0]["summary"]["value"] is None
    response = _strategy_page(client, viewer, action.plan_revision)
    assert response.context["indicators"][0].ui_key_result["progress"] is None

    # The automatic objective rollup also obeys reuse restrictions without a UI user.
    action.plan_revision.refresh_from_db()
    target_period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=action.plan_revision, period_start=today, period_end=today, due_date=today
    )
    assert commitment.objective.key_result_progress(target_period) is None

    # Public source measurements remain available across cycles.
    m.PlanningIndicatorCommitment.objects.filter(pk=source_commitment.pk).update(visibility="PUBLIC")
    assert supported_key_results(project, viewer)[0]["summary"]["progress"] == Decimal("50")
    assert commitment.objective.key_result_progress(target_period) == 50


def test_kr_summary_requires_measurement_read_permission(project_setup):
    actor, project = project_setup
    _action, commitment, indicator = _plan_key_result(project)
    assert not planning.visible_indicator_measurements(indicator.measurements.all(), actor).exists()
    assert commitment.key_result(user=actor)["value"] is None


def test_project_okr_page_and_close_hide_unreadable_indicator_measurements(project_setup, client):
    actor, project = project_setup
    _action, _commitment, indicator = _plan_key_result(project)
    cycle, objective, _local = okr_for(actor, project)
    linked = KeyResult.objects.create(
        objective=objective,
        title="Official adoption",
        owner=actor,
        unit_of_measure=indicator.unit_of_measure,
        initial_value=Decimal("50"),
        target_value=Decimal("90"),
        direction="INCREASE",
        due_date=cycle.end_date,
        indicator=indicator,
    )
    assert not planning.visible_indicator_measurements(indicator.measurements.all(), actor).exists()
    assert linked.summary_for(actor)["value"] is None

    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "okrs"]))
    assert response.status_code == 200
    [visible_cycle] = response.context["cycles"]
    [visible_objective] = visible_cycle.objectives.all()
    visible_linked = next(kr for kr in visible_objective.key_results.all() if kr.pk == linked.pk)
    assert visible_linked.ui_summary["value"] is None
    assert visible_objective.ui_progress == 0
    assert visible_objective.ui_measurement_coverage == 0

    cycle = transition_cycle(actor=actor, cycle=cycle, action="close", justification="Cycle reviewed.")
    [assessment] = cycle.final_assessment["objectives"]
    linked_assessment = next(row for row in assessment["key_results"] if row["id"] == str(linked.pk))
    assert linked_assessment["progress"] is None
    assert assessment["coverage"] == 0


def test_monitoring_rollup_rechecks_after_indicator_link_is_added(project_setup):
    actor, project = project_setup
    action, commitment, indicator = _plan_key_result(project)
    indicator.measurements.update(state=m.MeasurementState.DRAFT)
    today = timezone.localdate()
    period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=m.ICTPlanRevision.objects.get(pk=action.plan_revision_id),
        period_start=today,
        period_end=today,
        due_date=today,
    )
    update = m.PlanningObjectiveUpdate.objects.create(
        period=period,
        objective_version=commitment.objective,
        status="ACTIVE",
        progress_percent=20,
        narrative="Reported before measurement was linked.",
        updated_by=actor,
    )
    assert update.computed_progress_percent is None
    measurement = indicator.measurements.get()
    indicator.measurements.update(state=m.MeasurementState.APPROVED)
    measurement.refresh_from_db()
    m.PlanningIndicatorMeasurement.objects.create(
        period=period, commitment=commitment, measurement=measurement, updated_by=actor
    )
    with pytest.raises(ValidationError, match="calculados a partir dos resultados-chave"):
        planning.refresh_objective_progress(period)

    m.PlanningObjectiveUpdate.objects.filter(pk=update.pk).update(
        deviation_reason="Delivery preceded the measurement."
    )
    planning.refresh_objective_progress(period)
    update.refresh_from_db()
    assert update.computed_progress_percent == 50


@pytest.mark.parametrize("can_read_measurement", [False, True])
def test_project_aggregates_filter_measurements_for_the_reader(
    project_setup, client, can_read_measurement
):
    actor, project = project_setup
    _action, _commitment, indicator = _plan_key_result(project)
    cycle, objective, local = okr_for(actor, project)
    local.refresh_from_db()
    KeyResult.objects.create(
        objective=objective,
        title="Official adoption",
        owner=actor,
        unit_of_measure=indicator.unit_of_measure,
        initial_value=Decimal("50"),
        target_value=Decimal("90"),
        direction="INCREASE",
        due_date=cycle.end_date,
        indicator=indicator,
    )
    OKRCheckIn.objects.create(
        key_result=local,
        value=Decimal("20"),
        comment="Local progress",
        evidence_reference="Reviewed delivery",
        created_by=actor,
    )
    viewer = actor
    if can_read_measurement:
        RoleAssignment.objects.create(user=actor, role=Role.GOVERNANCE_MANAGER)
        viewer = type(actor).objects.get(pk=actor.pk)
    assert (
        planning.visible_indicator_measurements(indicator.measurements.all(), viewer).exists()
        is can_read_measurement
    )
    expected_progress, expected_coverage = (35, 100) if can_read_measurement else (10, 50)

    client.force_login(viewer)
    response = client.get(f"/api/v1/portfolio/projects/{project.pk}/results/")
    assert response.status_code == 200
    workspace = client.get(reverse("management:project-workspace", args=[project.pk, "okrs"]))
    assert workspace.status_code == 200
    for summary in (
        response.json(),
        workspace.context["outcomes"],
        project_outcomes([project], viewer)[project.pk],
        outcomes(project, viewer, rows=[]),
    ):
        assert summary["okr_progress"] == expected_progress
        assert summary["measurement_coverage"] == expected_coverage
    [portfolio_summary] = ManagementData(viewer).detail_sections([project.pk])["okrs"]
    assert portfolio_summary["progress"] == expected_progress
    assert portfolio_summary["coverage"] == expected_coverage


def test_exact_indicator_direction_reaches_plan_and_project_rollups(project_setup):
    actor, project = project_setup
    action, commitment, indicator = _plan_key_result(project, direction="EXACT", actual_value="110")
    assert commitment.key_result()["progress"] == Decimal("50")
    today = timezone.localdate()
    period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=m.ICTPlanRevision.objects.get(pk=action.plan_revision_id),
        period_start=today,
        period_end=today,
        due_date=today,
    )
    assert commitment.objective.key_result_progress(period) == 50

    cycle, objective, _local = okr_for(actor, project)
    result = KeyResult.objects.create(
        objective=objective,
        title="Exact target",
        owner=actor,
        unit_of_measure=indicator.unit_of_measure,
        initial_value=Decimal("50"),
        target_value=Decimal("90"),
        direction="INCREASE",
        due_date=cycle.end_date,
        indicator=indicator,
    )
    result.full_clean()
    assert result.progress == Decimal("50")
    assert result.summary["result"] == "MISSED"
    assert result.summary["achieved"] is False


@pytest.mark.parametrize("explicit", [False, True])
def test_action_kr_links_respect_visibility(project_setup, user_factory, client, explicit):
    _actor, project = project_setup
    action, commitment, _indicator = _plan_key_result(project)
    if explicit:
        action.key_results.add(commitment)
    m.PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(visibility="RESTRICTED")
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    assert not planning.can_view_cycle(viewer, action.plan_revision.plan.cycle, restricted=True)
    response = _strategy_page(client, viewer, action.plan_revision)
    assert "KR-ADOPTION" not in response.content.decode()
    # A cycle reviewer retains the restricted link, for both explicit and inherited KRs.
    reviewer = action.plan_revision.plan.cycle.preparation_body.chair
    assert planning.can_view_cycle(reviewer, action.plan_revision.plan.cycle, restricted=True)
    response = _strategy_page(client, reviewer, action.plan_revision)
    assert "KR-ADOPTION" in response.content.decode()
