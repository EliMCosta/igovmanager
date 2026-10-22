from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from pypdf import PdfWriter

from core.access_control import granular_codes_for_capability
from core.models import (
    Capability,
    Role,
    RoleAssignment,
)
from governance.models import (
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
    IndicatorNature,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    PerformanceIndicator,
    PlanningAction,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskResponse,
    PlanningScope,
    PlanningTacticalObjective,
    PlanningTemplate,
    PlanningVisibility,
    ReferenceValue,
    ReferenceValueKind,
)
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_document_revision,
)
from governance.services.guiding_documents import (
    save_revision_source,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_document_revision,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_inventory,
    decide_plan_revision,
    decide_work_plan,
    initialize_cycle,
    open_need_campaign,
    score_need,
    submit_inventory,
    submit_need,
    submit_work_plan,
    triage_need,
)
from tests.support.frontend import Elements as Elements


def _future_year(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


def _blank_pdf(name: str = "document.pdf", *, javascript: bool = False, encrypted: bool = False):
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    if javascript:
        writer.add_js("app.alert('active content')")
    if encrypted:
        writer.encrypt("password")
    writer.write(output)
    return SimpleUploadedFile(name, output.getvalue(), content_type="application/pdf")


def _decision(reference: str) -> dict:
    return {
        "outcome": PlanningDecisionOutcome.APPROVED,
        "reference": reference,
        "decided_on": timezone.localdate(),
        "opinion": "Approved after collegiate review.",
        "evidence_url": f"https://atas.example.invalid/{reference.lower()}",
    }


def submit_ended_period(period, actor, recorder, **kwargs):
    """Submit a monitoring period on its last day: a period closes only once it has ended."""
    from unittest.mock import patch

    from governance.services.planning import submit_monitoring_period

    with patch("django.utils.timezone.localdate", return_value=period.period_end):
        return submit_monitoring_period(period, actor, recorder, **kwargs)


def _approve_plan(revision, actor, **decision):
    """Complete both deliberations when a regression needs an approved plan."""
    current = ICTPlanRevision.objects.get(pk=revision.pk)
    if current.state == ICTPlanRevisionState.APPRAISAL:
        decide_plan_revision(
            current,
            actor,
            **{**decision, "reference": "COM-" + decision["reference"]},
            expected_state="APPRAISAL",
        )
    return decide_plan_revision(revision, actor, **decision, expected_state="REVIEW")


def _grant_legacy_capability(role, capability) -> None:
    role.capabilities.add(*Capability.objects.filter(code__in=granular_codes_for_capability(capability)))


def _cycle(*, mode: str, manager, approver, unit=None, units=(), suffix: str = "A") -> PlanningCycle:
    from governance.models import RiskPolicy

    RiskPolicy.objects.get_or_create(
        version=1, defaults={"state": "APPROVED", "approved_by": approver, "approved_at": timezone.now()}
    )
    if manager.is_superuser:
        RoleAssignment.objects.get_or_create(user=manager, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    if approver.is_superuser:
        RoleAssignment.objects.get_or_create(user=approver, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    body = GovernanceBody.objects.create(
        code=f"CGTIC-PLAN-{suffix}",
        name=f"Planning committee {suffix}",
        mandate="Deliberate on IT planning.",
        chair=approver,
    )
    body.members.add(approver)
    cycle = PlanningCycle.objects.create(
        code=f"PLAN-{suffix}",
        title=f"IT planning {suffix}",
        mode=mode,
        scope=PlanningScope.SELECTED_UNITS if unit or units else PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get_or_create(
            code="STANDARD", defaults={"name": "Standard IT planning", "is_default": True}
        )[0],
        owner=manager,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        appraisal_body=body,
        external_decisions=False,
        created_by=manager,
    )
    if unit:
        cycle.covered_units.add(unit)
    if units:
        cycle.covered_units.add(*units)
    initialize_cycle(cycle, manager)
    cycle.plans.update(approval_body=body)
    return cycle


def _tactical_plan(cycle: PlanningCycle, unit=None):
    """The cycle's IT tactical plan for ``unit``, created through the service when absent."""
    from core.models import OrganizationUnit
    from governance.services.planning_assurance import create_tactical_plan

    plans = cycle.plans.filter(kind=ICTPlanKind.TACTICAL).order_by("code")
    plan = plans.filter(unit=unit).first() if unit else plans.first()
    if plan:
        return plan
    unit = unit or (
        cycle.covered_units.order_by("code").first()
        or OrganizationUnit.objects.get_or_create(
            code=f"UT-{cycle.code}"[:32], defaults={"name": f"Tactical unit {cycle.code}"}
        )[0]
    )
    return create_tactical_plan(
        cycle.owner,
        cycle,
        f"{cycle.code}-TACT-{unit.code}",
        f"{cycle.title} — {unit.name}",
        cycle.final_body,
        unit,
    )


def _institutional_context(
    foundation,
    manager,
    approver,
    *,
    objective_count: int = 1,
):
    cycle = foundation.cycle
    today = timezone.localdate()
    institutional_plan = GuidingDocument.objects.create(
        code=f"PEI-{cycle.code}",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    institutional_revision = GuidingDocumentRevision.objects.create(
        document=institutional_plan,
        revision=1,
        title=f"Institutional Strategic Plan for {cycle.code}",
        summary="Institutional plan used as the source of the strategic cascade.",
        issuer="Senior management",
        reference=f"PEI-{cycle.code}-R1",
        jurisdiction="Institutional",
        approval_body=cycle.preparation_body,
        published_on=today,
        effective_from=today,
        effective_to=_future_year(today, 4),
        next_review=_future_year(today, 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url=f"https://planejamento.example.invalid/{cycle.code.lower()}/pei",
        created_by=manager,
    )
    save_revision_source(institutional_revision, url=institutional_revision.url)
    institutional_objective_versions = []
    for number in range(1, objective_count + 1):
        suffix = "" if number == 1 else f"-{number}"
        institutional_objective = InstitutionalObjective.objects.create(
            document=institutional_plan,
            code=f"OEI-{cycle.code}{suffix}",
        )
        institutional_objective_versions.append(
            InstitutionalObjectiveVersion.objects.create(
                objective=institutional_objective,
                document_revision=institutional_revision,
                title=(
                    "Expand the continuity of institutional services"
                    if number == 1
                    else "Raise the quality of institutional services"
                ),
                description=(
                    "Guide resilient and measurable institutional capabilities."
                    if number == 1
                    else "Guide reliable and verifiable institutional results."
                ),
                expected_outcome=(
                    "Priority services with demonstrated continuity."
                    if number == 1
                    else "Priority services with demonstrated quality."
                ),
                sort_order=number * 10,
                visibility=PlanningVisibility.PUBLIC,
            )
        )
    institutional_revision = submit_guiding_document_revision(institutional_revision, manager, approver)
    institutional_revision = approve_guiding_document_revision(institutional_revision, approver)
    PlanningGuidingDocument.objects.create(
        foundation=foundation,
        document_revision=institutional_revision,
        visibility=PlanningVisibility.PUBLIC,
    )
    return institutional_revision, institutional_objective_versions[0]


def _approved_foundation(
    cycle: PlanningCycle,
    manager,
    approver,
    unit,
    *,
    institutional_objective_count: int = 1,
    decision_outcome: str = PlanningDecisionOutcome.APPROVED,
):
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Participatory workshops and document analysis.",
        organizational_strategies="Institutional strategy and digital government.",
        work_plan="Prepare, diagnose, plan, deliberate and publish.",
        preparation_visibility=PlanningVisibility.PUBLIC,
        work_start=today,
        work_end=today + timedelta(days=120),
        previous_plan_results="The previous plan achieved partial results.",
        ict_organization="Central IT unit.",
        execution_capacity="Capacity sized for the prioritized actions.",
        diagnosis_visibility=PlanningVisibility.PUBLIC,
        created_by=manager,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="GUIA",
        title="IT planning guide",
        description="Methodological reference.",
        url="https://www.gov.br/governodigital/",
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="VALOR",
        title="Public value",
        description="Prioritize measurable results.",
        source="Institutional strategy",
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_revision, _institutional_objective_version = _institutional_context(
        foundation,
        manager,
        approver,
        objective_count=institutional_objective_count,
    )
    submit_work_plan(foundation, manager, approver)
    decide_work_plan(foundation, approver, **_decision("ATA-TRABALHO"))
    foundation.refresh_from_db()
    assert foundation.state == PlanningFoundationState.DIAGNOSIS_DRAFT

    criterion = PlanningPriorityCriterion.objects.create(
        foundation=foundation,
        code="VALOR",
        name="Public value",
        description="Contribution to institutional results.",
        weight=Decimal("100.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Needs collection",
        instructions="Describe the problem and the expected result.",
        starts_on=today,
        ends_on=today + timedelta(days=30),
        created_by=manager,
    )
    open_need_campaign(campaign, manager)
    need = PlanningNeed.objects.create(
        campaign=campaign,
        code="NEC-001",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Increase service resilience",
        description="Eliminate single points of failure.",
        justification="Critical services depend on components without redundancy.",
        expected_outcome="Tested and measured recovery.",
        alignment_rationale="Digital service reliability.",
        visibility=PlanningVisibility.PUBLIC,
    )
    for institutional_objective_version in institutional_revision.institutional_objective_versions.all():
        PlanningNeedAlignment.objects.create(
            need=need,
            institutional_objective_version=institutional_objective_version,
            rationale=(
                "The need contributes directly to the institutional result "
                f"{institutional_objective_version.code}."
            ),
            visibility=PlanningVisibility.PUBLIC,
        )
    submit_need(need, manager)
    triage_need(need, manager, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, manager)
    score_need(need, manager, {criterion.code: (5, "High institutional impact.")})
    consolidate_need_campaign(campaign, manager)
    submit_inventory(foundation, manager, approver)
    decide_inventory(foundation, approver, **{**_decision("ATA-INVENTARIO"), "outcome": decision_outcome})
    foundation.refresh_from_db()
    need.refresh_from_db()
    if decision_outcome == PlanningDecisionOutcome.APPROVED:
        assert foundation.state == PlanningFoundationState.READY
    else:
        assert foundation.state == PlanningFoundationState.INVENTORY_RETURNED
    return foundation, need


def _revision(plan, foundation, manager, *, strategic=None, predecessor=None):
    start = timezone.localdate()
    return ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=(predecessor.revision + 1) if predecessor else 1,
        predecessor=predecessor,
        strategic_plan_revision=strategic,
        start_date=start,
        end_date=_future_year(start, 3),
        next_review=start + timedelta(days=300),
        presentation="Planning oriented to public value.",
        introduction="The plan integrates strategy, actions, resources and risks.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=manager,
    )


def _indicator(template, code, level):
    """Copy an indicator under a new code and management level."""
    return PerformanceIndicator.objects.create(
        **{
            field.name: getattr(template, field.name)
            for field in PerformanceIndicator._meta.concrete_fields
            if not field.primary_key
            and field.name not in {"code", "management_level", "created_at", "updated_at"}
        },
        code=code,
        management_level=level,
    )


def _strategic_content(
    revision,
    manager,
    *,
    changed: bool = False,
    code: str = "OBJ-001",
):
    identity, _ = ICTStrategicObjective.objects.get_or_create(
        code=code,
        unit=None,
    )
    objective = ICTStrategicObjectiveVersion.objects.create(
        objective=identity,
        plan_revision=revision,
        title="Increase digital reliability",
        description=("Revised strategic description." if changed else "Reduce relevant outages."),
        target_description="Achieve consolidated availability of 99.9%.",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=manager,
        visibility=PlanningVisibility.PUBLIC,
    )
    source_objective = (
        InstitutionalObjectiveVersion.objects.filter(
            document_revision__planning_sources__foundation=revision.foundation
        )
        .order_by("sort_order", "objective__code")
        .first()
    )
    assert source_objective is not None
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective,
        institutional_objective_version=source_objective,
        contribution="The IT strategic objective turns the institutional result into measurable availability.",
        visibility=PlanningVisibility.PUBLIC,
    )
    unit_of_measure, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.INDICATOR_UNIT,
        code="PERCENT",
        defaults={"label": "%"},
    )
    indicator_code = "IND-001" if code == "OBJ-001" else f"IND-{code}"
    canonical, _ = PerformanceIndicator.objects.get_or_create(
        unit=None,
        code=indicator_code,
        defaults={
            "name": "Availability",
            "description": "Consolidated availability of critical services.",
            "owner": manager,
            "objective": identity,
            "unit_of_measure": unit_of_measure,
            "management_level": IndicatorManagementLevel.STRATEGIC,
            "nature": IndicatorNature.OUTCOME,
            "direction": IndicatorDirection.AT_LEAST,
            "target_value": Decimal("99.9000"),
            "periodicity": revision.plan.cycle.monitoring_cadence,
            "calculation_method": "Available minutes divided by planned minutes.",
        },
    )
    indicator = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=objective,
        indicator=canonical,
        baseline_value=Decimal("99.0000"),
        target_value=Decimal("99.9000"),
        target_date=revision.start_date + timedelta(days=90),
        visibility=PlanningVisibility.PUBLIC,
    )
    if revision.plan.kind == ICTPlanKind.STRATEGIC:
        macro_goal = PlanningGoal.objects.create(
            plan_revision=revision,
            code=f"MACRO-{code}",
            title="Strategic result",
            description="Intended institutional capability",
            target_description="Institutional availability",
            target_date=revision.end_date,
            owner=manager,
            strategic_objective=objective,
        )
        macro_goal.indicator_commitments.add(indicator)
        macro = PlanningAction.objects.create(
            plan_revision=revision,
            goal=macro_goal,
            code=f"MACRO-{code}",
            title="Increase institutional capability",
            description="Approved macro scope",
            owner=manager,
            planned_start=revision.start_date,
            planned_end=revision.end_date,
            estimated_cost=Decimal("100000.00"),
            preliminary_analysis="Catalog and alternatives preliminarily assessed",
            monitoring_method="Annual assessment through the institutional indicator",
        )
        if revision.predecessor_id:
            macro.predecessor_action = revision.predecessor.planningactions.filter(code=macro.code).first()
            macro.save()
        PlanningBudgetItem.objects.create(
            plan_revision=revision,
            action=macro,
            fiscal_year=revision.start_date.year,
            category="Strategic ceiling",
            funding_source="Institutional budget",
            planned_amount=Decimal("100000.00"),
        )
        need = PlanningNeed.objects.filter(campaign__foundation=revision.foundation, state="ACCEPTED").first()
        if need:
            _solution_for_action(macro, need)
    return objective, indicator


def _tactical_content(revision, objective, need, manager):
    """Tactical hierarchy under ``objective``: OT-001 → OO-001 (with an operational KPI) → META-001 → ACAO-001."""
    tactical = PlanningTacticalObjective.objects.create(
        plan_revision=revision,
        code="OT-001",
        title="Ensure resilient services",
        description="Tactical objective derived from the IT strategic objective.",
        owner=manager,
        strategic_objective=objective,
        visibility=PlanningVisibility.PUBLIC,
    )
    operational = PlanningOperationalObjective.objects.create(
        plan_revision=revision,
        code="OO-001",
        title="Eliminate single points of failure",
        description="Operational objective for the period.",
        owner=manager,
        tactical_objective=tactical,
        visibility=PlanningVisibility.PUBLIC,
    )
    unit_of_measure, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.INDICATOR_UNIT, code="PERCENT", defaults={"label": "%"}
    )
    kpi, _ = PerformanceIndicator.objects.get_or_create(
        unit=None,
        code="IND-OP-001",
        defaults={
            "name": "Redundant components",
            "description": "Percentage of critical components with redundancy.",
            "owner": manager,
            "objective": objective.objective,
            "unit_of_measure": unit_of_measure,
            "management_level": IndicatorManagementLevel.OPERATIONAL,
            "nature": IndicatorNature.OUTPUT,
            "direction": IndicatorDirection.AT_LEAST,
            "target_value": Decimal("100.0000"),
            "periodicity": revision.plan.cycle.monitoring_cadence,
            "calculation_method": "Redundant components divided by critical components.",
        },
    )
    commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        operational_objective=operational,
        indicator=kpi,
        baseline_value=Decimal("50.0000"),
        target_value=Decimal("100.0000"),
        target_date=revision.start_date + timedelta(days=90),
        visibility=PlanningVisibility.PUBLIC,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=revision,
        code="META-001",
        title="Increase availability",
        description="Operational goal for the period.",
        target_description="Reach 100% redundancy.",
        target_date=revision.start_date + timedelta(days=120),
        owner=manager,
        operational_objective=operational,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(commitment)
    action = PlanningAction.objects.create(
        execution_unit=need.unit,
        plan_revision=revision,
        operational_objective=operational,
        goal=goal,
        code="ACAO-001",
        title="Deploy redundancy",
        description="Eliminate single points of failure.",
        owner=manager,
        planned_start=revision.start_date,
        planned_end=revision.start_date + timedelta(days=100),
        estimated_cost=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
        estimated_person_days=Decimal("2"),
        monitoring_method="Monthly follow-up by the coordination and result assessment within 90 days.",
        handover_requirements="Operations owner confirms support, knowledge, monitoring and recovery.",
        strategic_action=revision.strategic_plan_revision.planningactions.filter(
            goal__strategic_objective=objective
        ).first()
        if revision.strategic_plan_revision_id
        else None,
    )
    action.needs.add(need)
    PlanningNeedDisposition.objects.create(
        plan_revision=revision, need=need, state="INCLUDED", visibility=need.visibility
    )
    PlanningPersonnelAction.objects.create(
        plan_revision=revision,
        code="PES-001",
        title="Train the team",
        competency_gap="Resilient operation.",
        planned_response="Training and hands-on exercise.",
        owner=manager,
        due_date=revision.start_date + timedelta(days=80),
        visibility=PlanningVisibility.PUBLIC,
    )
    budget = PlanningBudgetItem.objects.create(
        plan_revision=revision,
        action=action,
        fiscal_year=revision.start_date.year,
        category="Infrastructure",
        funding_source="Institutional budget",
        expense_nature="3.3.90.40",
        planned_amount=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningCriticalSuccessFactor.objects.create(
        plan_revision=revision,
        title="Executive sponsorship",
        description="Timely decisions on resources.",
        visibility=PlanningVisibility.PUBLIC,
    )
    risk = PlanningRisk.objects.create(
        plan_revision=revision,
        action=action,
        code="RISCO-001",
        title="Procurement delay",
        description="The process may exceed the planned deadline.",
        probability=3,
        impact=3,
        risk_register_justification="Deviation limited to the action schedule, below escalation thresholds; tracked in the plan.",
        response=PlanningRiskResponse.MITIGATE,
        treatment="Bring technical studies forward.",
        owner=manager,
        due_date=revision.start_date + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    from governance import models as assurance_models

    assurance_models.PlanningResourceEnvelope.objects.get_or_create(
        plan_revision=revision,
        unit=need.unit,
        fiscal_year=revision.start_date.year,
        defaults={
            "available_budget": 100000,
            "available_person_days": 100,
            "operating_person_days": 20,
            "assumptions": "Capacity and budget confirmed for the team",
        },
    )
    _solution_for_action(action, need)

    return action, budget, risk


def _solution_for_action(action, need):
    from governance import models as assurance_models
    from governance.services import planning_assurance, planning_value

    revision = action.plan_revision
    need.refresh_from_db()
    from governance.services import planning_solutions

    existing = assurance_models.PlanningSolution.objects.filter(plan_revision=revision, needs=need).first()
    if existing:
        if action.goal_id:
            existing.goals.add(action.goal)
        action.solution, action.execution_scope = existing, action.description
        action.save()
        action.needs.add(need)
        return existing
    solution = planning_solutions.save_solution(
        revision.plan.cycle.owner,
        assurance_models.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": action.code,
            "title": action.title,
            "description": action.description,
            "owner": action.owner,
            "unit": need.unit,
            "needs": [need],
            "goals": [action.goal] if action.goal_id else [],
            "analysis_reason": "Existing capacity remains adequate",
            "visibility": action.visibility,
            "reconciliation": "Action budgets include transition and recurring operation beyond the option estimate",
        },
    )
    assurance_models.PlanningPersonnelAction.objects.filter(
        plan_revision=revision, action__isnull=True
    ).update(action=action)
    action.solution = solution
    action.execution_scope = action.description
    action.save()
    action.needs.add(need)
    choice = assurance_models.PlanningSolutionOption.objects.create(
        solution=solution,
        title="Sustain current capability",
        approach="NO_CHANGE",
        description="Existing capability covers the horizon",
        expected_benefit="Availability",
        risks="Monitored adoption",
        person_days=2,
        assumptions="Documented comparison of alternatives",
    )
    assessment = planning_assurance.save_assessment(
        revision.plan.cycle.owner,
        assurance_models.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "solution": solution,
            "option": choice,
            "requirements": "Institutional availability",
            "catalog_analysis": "Catalog, existing initiatives and alternatives assessed",
            "conclusion": "GAP",
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": "Analysis completed",
                    "evidence": "Evidence from the team and responsible area",
                }
                for key in planning_assurance.DIMENSIONS
            },
        },
    )
    planning_assurance.complete_assessment(revision.plan.cycle.owner, assessment)
    action.solution = planning_value.select_option(
        revision.plan.cycle.owner,
        need.inventory_item,
        choice,
        "Alternatives assessed and current situation selected",
    )

    return solution
