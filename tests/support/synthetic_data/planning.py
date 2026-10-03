"""Synthetic ICT planning cycle and its monitoring."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from core.models import AccessRole, AssignmentSource, Capability, RoleAssignment
from governance.models import (
    ContinuityPlan,
    GovernanceBody,
    GovernanceDecision,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    ObjectiveStatus,
    PlanningAction,
    PlanningActionUpdate,
    PlanningBudgetExecution,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningImprovement,
    PlanningIndicatorCommitment,
    PlanningManagementReview,
    PlanningMode,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskResponse,
    PlanningRiskUpdate,
    PlanningScope,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    PlanningVisibility,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_inventory,
    decide_monitoring_period,
    decide_work_plan,
    open_need_campaign,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_work_plan,
    triage_need,
)
from tests.support.synthetic_data._shared import (
    CURRENT_PLANNING_CODE,
    SEED_OPERATOR_USERNAME,
    SyntheticContext,
    _checked,
)
from work.models import Task


def _seed_planning(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    katia = context.users["katia.tic"]
    approver = context.users[SEED_OPERATOR_USERNAME]
    decision_values = {
        "outcome": PlanningDecisionOutcome.APPROVED,
        "decided_on": context.planning_start - timedelta(days=1),
        "opinion": "Approved by the governing body.",
        "evidence_url": "https://sei.example.invalid/decisoes/planejamento-ace",
    }
    body = GovernanceBody.objects.get(code="CGTIC-ACE")
    template = PlanningTemplate.objects.get(code="STANDARD")
    contributor_role, _ = AccessRole.objects.update_or_create(
        code="PLANNING_CONTRIBUTOR",
        defaults={
            "name": "Planning contributor",
            "description": "Submit needs within the formal scope of a cycle.",
            "active": True,
        },
    )
    contributor_role.capabilities.set(
        [
            Capability.objects.get(pk="governance.planning.read"),
            Capability.objects.get(pk="governance.planning.create"),
        ]
    )
    RoleAssignment.objects.update_or_create(
        user=katia,
        role=contributor_role,
        unit=context.units["TIC"],
        defaults={"source": AssignmentSource.LOCAL},
    )
    cycle = _checked(
        PlanningCycle,
        code=CURRENT_PLANNING_CODE,
        title="ICT Planning 2026–2027",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=template,
        owner=bruno,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        appraisal_body=body,
        external_decisions=False,
        created_by=bruno,
        monitoring_cadence=IndicatorPeriodicity.MONTHLY,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=bruno,
        role=PlanningTeamRole.COORDINATOR,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=katia,
        role=PlanningTeamRole.COLLABORATOR,
        unit=context.units["TIC"],
    )
    plan = _checked(
        ICTPlan,
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=CURRENT_PLANNING_CODE,
        title="IT Plans 2026–2027",
        approval_body=body,
    )
    foundation = _checked(
        PlanningFoundationRevision,
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional goals through IT.",
        ict_vision="Be a reference in digital government.",
        methodology=(
            "Participatory process based on the IT planning guide, with workshops, a needs "
            "inventory, and collective prioritization."
        ),
        organizational_strategies=("Institutional plan, digital government strategy, and security policy."),
        work_plan="Prepare, diagnose, plan, deliberate, and publish the consolidated plan.",
        work_start=context.planning_start - timedelta(days=60),
        work_end=context.planning_start - timedelta(days=1),
        previous_plan_results="The previous plan improved priority service availability.",
        ict_organization="Central ICT unit with architecture and contract owners.",
        execution_capacity="Infrastructure team available to implement prioritized redundancy.",
        created_by=bruno,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="PLANNING-GUIDE",
        title="IT planning guide",
        description="Methodological reference for the planning process.",
        url="https://example.org/it-planning-guide",
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="FOCO-VALOR",
        title="Public value delivery",
        description="Prioritize measurable outcomes for citizens and user departments.",
        source="Institutional strategy",
    )
    PlanningGuidingDocument.objects.create(
        foundation=foundation,
        document_revision=context.institutional_plan_revision,
        visibility=PlanningVisibility.PUBLIC,
    )
    submit_work_plan(foundation, bruno, approver)
    foundation = decide_work_plan(
        foundation,
        approver,
        reference="CGTIC-ACE-TRABALHO",
        **{**decision_values, "decided_on": foundation.work_start + timedelta(days=5)},
    )
    criterion = _checked(
        PlanningPriorityCriterion,
        foundation=foundation,
        code="CONTINUIDADE",
        name="Service continuity",
        description="Contribution to priority service availability.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Needs collection for 2026–2027",
        instructions="Describe the problem, expected outcome, and strategic alignment.",
        starts_on=context.planning_start - timedelta(days=45),
        ends_on=context.planning_start - timedelta(days=15),
        created_by=bruno,
    )
    # Replay the historical collection window without bypassing workflow validation.
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        open_need_campaign(campaign, bruno)
    need = PlanningNeed.objects.create(
        campaign=campaign,
        code="NEC-TIC-001",
        unit=context.units["TIC"],
        requester=katia,
        category=PlanningNeedCategory.INFRASTRUCTURE,
        title="Improve service platform resilience",
        description="Reduce single points of failure in critical components.",
        justification="Continuity exercises identified fragile dependencies.",
        expected_outcome="Critical services with tested and measured recovery.",
        alignment_rationale="Digital service reliability.",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=context.institutional_objective_version,
        rationale="The need implements the continuity defined by OEI-01.",
        visibility=PlanningVisibility.PUBLIC,
    )
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        submit_need(need, katia)
    need = triage_need(need, bruno, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, bruno)
    score_need(need, bruno, {criterion.code: (5, "Critical citizen service.")})
    campaign = consolidate_need_campaign(campaign, bruno)
    submit_inventory(foundation, bruno, approver)
    foundation = decide_inventory(foundation, approver, reference="CGTIC-ACE-INVENTARIO", **decision_values)

    plan_revision = _checked(
        ICTPlanRevision,
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=context.planning_start,
        end_date=context.today + timedelta(days=185),
        next_review=context.today + timedelta(days=30),
        presentation="Consolidated planning focused on service reliability.",
        introduction="Revision approved to retain the current ICT objective in the acceptance catalog.",
        terms_and_abbreviations="ICT — Information and Communication Technology.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=bruno,
    )
    objective = _checked(
        ICTStrategicObjective,
        code="ACE-OBJ-01",
        unit=context.units["TIC"],
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
    )
    GovernanceDecision.objects.filter(reference="CGTIC-ACE-2026-01").update(
        objective=objective,
    )
    objective_version = _checked(
        ICTStrategicObjectiveVersion,
        objective=objective,
        plan_revision=plan_revision,
        title="Improve digital service reliability",
        description="Reduce interruptions and improve user experience.",
        target_description="Achieve consolidated availability of 99.9%.",
        start_date=plan_revision.start_date,
        target_date=plan_revision.end_date,
        owner=bruno,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    objective_version.services.add(context.services["cidadao"])
    objective_version.processes.add(context.processes["parent"])
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective_version,
        institutional_objective_version=context.institutional_objective_version,
        contribution="Increase availability of priority citizen services.",
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    commitment = _checked(
        PlanningIndicatorCommitment,
        plan_revision=plan_revision,
        objective=objective_version,
        indicator=context.indicator,
        baseline_value=Decimal("99.7000"),
        target_value=Decimal("99.9000"),
        target_date=plan_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    goal = _checked(
        PlanningGoal,
        plan_revision=plan_revision,
        code="ACE-META-01",
        title="Ensure priority service availability",
        description="Eliminate single points of failure in the service platform.",
        target_description="Achieve 99.9% availability.",
        target_date=plan_revision.end_date,
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(commitment)
    tactical_objective = _checked(
        PlanningTacticalObjective,
        plan_revision=plan_revision,
        code="ACE-OT-01",
        title="Resilient service platform",
        description="Remove structural causes of service interruptions.",
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    operational_objective = _checked(
        PlanningOperationalObjective,
        plan_revision=plan_revision,
        code="ACE-OO-01",
        title="Redundant critical components",
        description="Eliminate single points of failure in the service platform.",
        owner=bruno,
        tactical_objective=tactical_objective,
        visibility=PlanningVisibility.PUBLIC,
    )
    action = _checked(
        PlanningAction,
        plan_revision=plan_revision,
        operational_objective=operational_objective,
        code="ACE-ACAO-01",
        estimated_person_days=20,
        execution_unit=context.units["TIC"],
        monitoring_method="Monthly approved availability measurement, evaluated by the service owner.",
        handover_requirements="Service owner accepts support, knowledge, service levels and recovery exercise.",
        title="Deploy service platform redundancy",
        description="Distribute critical components and test portal recovery.",
        owner=bruno,
        planned_start=plan_revision.start_date,
        planned_end=plan_revision.end_date,
        estimated_cost=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    action.needs.add(need)
    action.services.add(context.services["cidadao"])
    action.processes.add(context.processes["parent"])
    _checked(
        PlanningPersonnelAction,
        plan_revision=plan_revision,
        code="ACE-PESSOAL-01",
        title="Train the team in service recovery",
        competency_gap="Redundant environment operations.",
        planned_response="Platform recovery training and exercise.",
        owner=bruno,
        due_date=context.today + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningBudgetItem,
        plan_revision=plan_revision,
        action=action,
        fiscal_year=(context.today.replace(day=1) - timedelta(days=1)).year,
        category="Infrastructure",
        funding_source="Institutional budget",
        expense_nature="3.3.90.40",
        planned_amount=action.estimated_cost,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningCriticalSuccessFactor,
        plan_revision=plan_revision,
        title="Team and resource availability",
        description="Reserve technical capacity and budget for redundancy deployment.",
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningRisk,
        plan_revision=plan_revision,
        action=action,
        code="ACE-RISCO-01",
        linked_risk=context.risk,
        title="Redundancy deployment delay",
        description="Component unavailability may compromise the schedule.",
        probability=3,
        impact=4,
        response=PlanningRiskResponse.MITIGATE,
        treatment="Advance procurement and test components before deployment.",
        owner=bruno,
        due_date=context.today + timedelta(days=90),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningNeedDisposition,
        plan_revision=plan_revision,
        need=need,
        state="INCLUDED",
        visibility=need.visibility,
    )
    from governance.models import PlanningAnnex, PlanningManagementCommitment

    annex = PlanningAnnex.objects.create(
        plan_revision=plan_revision,
        title="Control and continuity plan",
        purpose="Assess internal controls and service recovery.",
    )
    action.annex = annex
    action.visibility = "INTERNAL"
    action.save()
    action.governance_risks.add(context.risk)
    PlanningManagementCommitment.objects.create(
        plan_revision=plan_revision,
        action=action,
        continuity_plan=ContinuityPlan.objects.get(code="ACE-PCN-01"),
        scope="Service Portal",
        expected_result="Recovery within RTO/RPO",
        verification_method="Tabletop exercise and remediation verification",
        resources="Team and budget allocated in the action",
    )
    cycle.refresh_from_db()
    plan.refresh_from_db()
    context.campaign = campaign
    context.planning_cycle = cycle
    context.planning_plan = plan


def _seed_monitoring(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    revision = context.planning_plan.current_revision
    action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=revision)
    commitment = PlanningIndicatorCommitment.objects.get(plan_revision=revision)
    budget = PlanningBudgetItem.objects.get(plan_revision=revision)
    risk = PlanningRisk.objects.get(plan_revision=revision)
    # Use the last closed month and reuse the contractual measurement: one source of truth.
    measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    period = revision.monitoring_periods.get(
        period_start=measurement.period_start,
        period_end=measurement.period_end,
    )
    _checked(
        PlanningObjectiveUpdate,
        period=period,
        objective_version=objective,
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
        narrative="Availability of 99.7%, below the 99.9% target; redundancy still being deployed.",
        deviation_reason="Redundancy work delivered but not yet reflected in the approved measurement.",
        updated_by=bruno,
    )
    _checked(
        PlanningActionUpdate,
        period=period,
        action=action,
        status="AT_RISK",
        progress_percent=62,
        narrative="Partial deployment; second-node connectivity pending and recovery above RTO.",
        updated_by=bruno,
    )
    set_planning_indicator_measurement(
        period,
        bruno,
        commitment=commitment,
        existing_measurement=measurement,
        narrative="Approved cloud contract performance measurement, including a BRL 500.00 deduction.",
    )
    _checked(
        PlanningBudgetExecution,
        period=period,
        budget_item=budget,
        committed_amount=Decimal("70000.00"),
        executed_amount=Decimal("40000.00"),
        narrative="Financial commitment and execution for redundancy deployment in this period.",
        updated_by=bruno,
    )
    _checked(
        PlanningRiskUpdate,
        period=period,
        risk=risk,
        status="TREATING",
        probability=3,
        impact=4,
        narrative="Connectivity authorization pending; supplier contacted to protect the schedule.",
        updated_by=bruno,
    )
    review = _checked(
        PlanningManagementReview,
        period=period,
        action=action,
        has_deviation=True,
        analysis="Availability below target and partial recovery in the continuity exercise.",
        disposition="CORRECT",
        rationale="Correct supplier escalation and repeat the exercise.",
        updated_by=bruno,
    )
    task = Task.objects.get(project__code="ACE-PRJ-01", title="Repeat the portal recovery exercise")
    _checked(
        PlanningImprovement,
        review=review,
        task=task,
        owner=task.assignee,
        due_date=task.due_date,
        description=task.description,
    )
    period = submit_monitoring_period(period, bruno, admin)
    decide_monitoring_period(
        period,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        reference="CGTIC-ACE-MON-01",
        decided_on=context.today,
        opinion="Results acknowledged; implement the correction and verify RTO/RPO.",
        evidence_url="https://sei.example.invalid/decisoes/ace-monitoramento-01",
    )
