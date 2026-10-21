"""Synthetic governance records, their execution and institutional publications."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from governance.models import (
    AcceptanceRecommendation,
    ChangeAssessment,
    ContinuityExercise,
    ContinuityPlan,
    ContractPerformanceReview,
    DecisionStatus,
    ExerciseOutcome,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalPage,
    InstitutionalTheme,
    PerformanceIndicator,
    PlanningVisibility,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
    SupplierEvaluation,
)
from governance.services.guiding_documents import (
    approve_revision,
    return_revision,
    save_revision_source,
    submit_revision,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    complete_continuity_exercise,
    decide_change,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from governance.services.publication import return_for_revision as return_publication
from tests.support.planning_helpers import month_period
from tests.support.synthetic_data._shared import (
    SEED_OPERATOR_USERNAME,
    SyntheticContext,
    _checked,
    _smoke_controls,
)


def _seed_governance(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    GovernanceSettings.objects.update_or_create(
        singleton=1,
        defaults={
            "organization_name": "Demonstration Public Organization",
            "institutional_description": "Complete synthetic environment for iGovManager acceptance tests.",
            "start_renewal_days": 180,
            "urgent_renewal_days": 120,
            "alert_days": [180, 120, 90, 60, 30],
        },
    )
    body = _checked(
        GovernanceBody,
        code="CGTIC-ACE",
        name="ICT Governance Committee — Acceptance",
        unit=None,
        mandate="Prioritize investments, oversee risks, and approve ICT guidelines.",
        chair=bruno,
        active=True,
    )
    body.members.add(bruno, diego, admin, elena)
    GovernanceDecision.objects.create(
        reference="CGTIC-ACE-2026-01",
        title="Prioritize service portal recovery",
        unit=tic,
        decision_body=body,
        decided_on=context.today - timedelta(days=60),
        decision="Execute the resilience plan and monitor deliveries monthly.",
        rationale="The service supports critical citizen journeys.",
        owner=bruno,
        due_date=context.today - timedelta(days=10),
        status=DecisionStatus.IN_PROGRESS,
        evidence_url="https://sei.example.invalid/decisoes/ace-01",
    )
    risk_category = context.references[(ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE")]
    context.risk = _checked(
        GovernanceRisk,
        code="ACE-RISK-01",
        title="Prolonged digital portal outage",
        description="Datacenter power failures or third-party service failures may interrupt the digital portal.",
        category=risk_category,
        unit=tic,
        owner=bruno,
        probability=4,
        impact=5,
        residual_probability=3,
        residual_impact=4,
        response=RiskResponse.MITIGATE,
        treatment_plan="Review third-party SLAs and responsibilities (TPM-08/TPM-05), test UPS/generator, and maintain datacenter inspections (PES-07.3).",
        due_date=context.today - timedelta(days=15),
        next_review=context.today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )
    context.risk.services.add(context.services["cidadao"])
    context.risk.processes.add(context.processes["parent"])
    context.risk.contracts.add(context.contracts["normal"])

    controls = _smoke_controls(context.release)
    instrument = _checked(
        GuidingDocument,
        code="POL-SEG-ACE-01",
        kind=GuidingDocumentKind.POLICY,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = _checked(
        GuidingDocumentRevision,
        document=instrument,
        revision=1,
        title="Digital Security and Resilience Policy",
        summary="Define responsibilities and minimum protection and continuity requirements.",
        issuer="ICT Governance Committee",
        reference="RES-CGTIC-ACE-01",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=context.today - timedelta(days=45),
        effective_from=context.today - timedelta(days=30),
        next_review=context.today + timedelta(days=335),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pol-seg-ace-01",
        created_by=bruno,
    )
    save_revision_source(revision, url=revision.url)
    revision.controls.set(controls.values())
    submit_revision(revision, bruno, admin)
    approve_revision(revision, admin)
    context.guiding_document = instrument

    institutional_plan = _checked(
        GuidingDocument,
        code="PEI-ACE-2026-2029",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    institutional_revision = _checked(
        GuidingDocumentRevision,
        document=institutional_plan,
        revision=1,
        title="Institutional Strategic Plan 2026–2029",
        summary="Guide institutional outcomes supported by ICT.",
        mission="Provide solutions that develop the organization efficiently and transparently.",
        vision="Lead results-oriented digital public management.",
        values="Integrity\nInnovation\nTransparency\nEfficiency\n",
        issuer="Senior management",
        reference="PEI-ACE-2026-2029",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=context.planning_start - timedelta(days=100),
        effective_from=context.planning_start - timedelta(days=90),
        effective_to=context.today + timedelta(days=4 * 365),
        next_review=context.today + timedelta(days=335),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pei-ace-2026-2029",
        created_by=bruno,
    )
    save_revision_source(institutional_revision, url=institutional_revision.url)
    society_theme = _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="SOCIEDADE",
        title="Society and institutional outcomes",
        description="Outcomes for the society served.",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="PESSOAS-TI",
        title="People, innovation, and technology",
        description="Capabilities and technology supporting the strategy.",
        sort_order=20,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_objective = _checked(
        InstitutionalObjective,
        document=institutional_plan,
        code="OEI-01",
    )
    institutional_objective_version = _checked(
        InstitutionalObjectiveVersion,
        objective=institutional_objective,
        document_revision=institutional_revision,
        title="Improve continuity and trust in institutional services",
        description="Ensure resilient, secure, value-oriented priority services.",
        expected_outcome="Priority services with demonstrated availability and recovery.",
        theme=society_theme,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-ENTREGAS",
        name="Percentage of agreed strategic deliveries completed",
        description="Strategic deliveries completed against those agreed for the year.",
        owner=bruno,
        institutional_objective=institutional_objective,
        unit_of_measure=context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENT")],
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85.0000"),
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Completed deliveries divided by agreed deliveries, as a percentage.",
    )
    for offset, target in ((0, "85.0000"), (1, "90.0000"), (2, "95.0000")):
        _checked(
            InstitutionalIndicatorTarget,
            institutional_objective_version=institutional_objective_version,
            indicator=institutional_indicator,
            fiscal_year=context.today.year + offset,
            target_value=Decimal(target),
        )
    institutional_revision = submit_revision(institutional_revision, bruno, admin)
    institutional_revision = approve_revision(institutional_revision, admin)
    context.institutional_plan_revision = institutional_revision
    context.institutional_objective_version = institutional_objective_version

    returned_instrument = _checked(
        GuidingDocument,
        code="PAD-ARQ-ACE-02",
        kind=GuidingDocumentKind.STANDARD,
        unit=tic,
        owner=bruno,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    returned_revision = _checked(
        GuidingDocumentRevision,
        document=returned_instrument,
        revision=1,
        title="Integration Architecture Standard",
        summary="Standardize APIs and events used by digital services.",
        issuer="ICT Unit",
        reference="PAD-ARQ-ACE-02",
        jurisdiction="TIC",
        approval_body=body,
        effective_from=context.today + timedelta(days=30),
        next_review=context.today + timedelta(days=365),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pad-arq-ace-02",
        created_by=bruno,
    )
    save_revision_source(returned_revision, url=returned_revision.url)
    returned_revision.controls.set([controls[code] for code in ("TDA-06", "IAC-20", "VPM-01")])
    submit_revision(returned_revision, bruno, admin)
    return_revision(returned_revision, admin, reason="Detail versioning and rollback criteria.")

    indicator_unit = context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENT")]
    indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-DISP",
        name="Monthly cloud contract availability",
        description="Availability percentage measured during the reporting period.",
        unit=tic,
        owner=diego,
        contract=context.contracts["normal"],
        unit_of_measure=indicator_unit,
        # Key result of the seeded IT strategic objective (ACE-OBJ-01).
        management_level="STRATEGIC",
        nature="INPUT",
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available minutes divided by planned minutes in the month.",
        deduction_rule="BRL 500.00 deduction for a result in the warning range.",
        weight=Decimal("100.00"),
    )
    context.indicator = indicator
    month_start = context.today.replace(day=1) - timedelta(days=1)
    month_start = month_start.replace(day=1)
    month_end = context.today.replace(day=1) - timedelta(days=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=month_start,
        period_end=month_end,
        actual_value=Decimal("99.7000"),
        deduction_amount=Decimal("500.00"),
        source_reference="MON-ACE-001",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-001",
        notes="Warning range caused by two brief outages.",
        measured_by=diego,
    )
    older_start = (month_start - timedelta(days=1)).replace(day=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        actual_value=Decimal("99.1000"),
        source_reference="MON-ACE-000",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-000",
        notes="Measurement awaiting calculation review.",
        measured_by=diego,
    )
    change_type = context.references[(ReferenceValueKind.CHANGE_TYPE, "NORMAL")]
    target = context.services["cluster"].topology_node
    approved_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-001",
        glpi_url="https://glpi.example.invalid/front/change.form.php?id=ace-001",
        title="Update application cluster",
        description="Apply a security update using a rolling update.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7),
        planned_end=context.now + timedelta(days=7, hours=3),
        likelihood=2,
    )
    approved_change.target_nodes.add(target)
    # The change advisory board deliberates on normal changes; bruno records its deliberations.
    GovernanceBody.objects.update_or_create(
        code="CAB",
        unit=None,
        defaults={
            "name": "Change Advisory Board",
            "mandate": "Deliberate on normal changes.",
            "change_authority": True,
            "active": True,
        },
    )[0].members.add(bruno)
    assess_change(approved_change, diego, bruno)
    decide_change(approved_change, bruno, approve=True, notes="Window and rollback validated.")
    returned_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-002",
        title="Change the bus route",
        description="Redirect traffic during provider maintenance.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7, hours=1),
        planned_end=context.now + timedelta(days=7, hours=4),
        likelihood=3,
    )
    returned_change.target_nodes.add(target)
    assess_change(returned_change, diego, bruno)
    return_change(returned_change, bruno, reason="Detail user communications and post-change testing.")

    strategy = context.references[(ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP")]
    approved_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-01",
        title="Service Portal Recovery",
        service=context.services["cidadao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Outage exceeding fifteen minutes or loss of the primary region.",
        recovery_procedure="Activate the secondary region, validate integrations, and notify users.",
        dependencies="DNS, identity, integration bus, and database.",
        communication_plan="Notify the ICT committee, service desk, and institutional communications.",
        document_url="https://continuidade.example.invalid/ace-pcn-01",
        next_review=context.today + timedelta(days=180),
    )
    submit_continuity_plan(approved_plan, diego, bruno)
    approve_continuity_plan(approved_plan, bruno)
    _checked(
        ContinuityExercise,
        plan=approved_plan,
        exercise_type=context.references[(ReferenceValueKind.EXERCISE_TYPE, "TABLETOP")],
        scheduled_for=context.today.replace(day=1) - timedelta(days=8),
        led_by=diego,
    )
    returned_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-02",
        title="Integration Bus Recovery",
        service=context.services["integracao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Simultaneous integration node failure.",
        recovery_procedure="Restore signed configuration and reprocess queues.",
        communication_plan="Notify integrated service owners.",
        next_review=context.today + timedelta(days=120),
    )
    submit_continuity_plan(returned_plan, diego, bruno)
    return_continuity_plan(returned_plan, bruno, reason="Include external dependencies and recovery order.")

    evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["cloud"],
        unit=tic,
        period_start=month_start,
        period_end=month_end,
        evaluator=elena,
        quality_score=4,
        timeliness_score=3,
        support_score=4,
        compliance_score=3,
        findings="Occasional delay in the capacity report.",
        action_plan="Automate delivery and review ownership.",
        action_due=context.today + timedelta(days=45),
    )
    submit_supplier_evaluation(evaluation, elena, joao)
    approve_supplier_evaluation(evaluation, joao)
    returned_evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["support"],
        unit=tic,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        evaluator=elena,
        quality_score=3,
        timeliness_score=2,
        support_score=3,
        compliance_score=3,
        findings="Inconsistent response times.",
        action_plan="Review support staffing.",
        action_due=context.today + timedelta(days=20),
    )
    submit_supplier_evaluation(returned_evaluation, elena, joao)
    return_supplier_evaluation(returned_evaluation, joao, reason="Quantify recurrence by priority.")


def _finish_governance_execution(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    approved_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    returned_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-000")
    month_start = approved_measurement.period_start
    older_start = returned_measurement.period_start
    submit_measurement(approved_measurement, diego, bruno)
    approve_measurement(approved_measurement, bruno)
    submit_measurement(returned_measurement, diego, bruno)
    return_measurement(returned_measurement, bruno, reason="Attach authorized maintenance intervals.")
    review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period(month_start),
        prepared_by=elena,
        summary="Monthly performance review with availability in the warning range.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        evidence_url="https://sei.example.invalid/fiscalizacao/ace-001",
    )
    review.measurements.add(approved_measurement)
    submit_contract_review(review, elena, joao)
    approve_contract_review(review, joao)
    returned_review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period((older_start - timedelta(days=1)).replace(day=1)),
        prepared_by=elena,
        summary="Performance review returned for additional documentation.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    submit_contract_review(returned_review, elena, joao)
    return_contract_review(returned_review, joao, reason="Include formal user department acceptance.")

    exercise = ContinuityExercise.objects.get(plan__code="ACE-PCN-01")
    complete_continuity_exercise(
        exercise,
        diego,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=context.today.replace(day=1) - timedelta(days=8),
        achieved_rto_hours=Decimal("5.50"),
        achieved_rpo_hours=Decimal("1.00"),
        findings="Supplier response exceeded the expected time.",
        corrective_actions="Update the contact tree and repeat the test.",
        action_due=context.today + timedelta(days=30),
    )
    context.risk.status = RiskStatus.TREATING
    context.risk.save()


def _seed_publications(context: SyntheticContext) -> None:
    editor = context.users["gina.editorial"]
    publisher = context.users["joao.multifuncao"]
    page = InstitutionalPage.objects.create(
        title="How ICT governance works",
        slug="ace-como-funciona",
        summary="Practical overview of roles, decisions, and monitoring cycles.",
        body="This synthetic content presents the complete governance, compliance, and publication journey.",
        navigation_order=10,
        active=True,
    )
    resources = (
        context.services["cidadao"],
        context.processes["parent"],
        context.suppliers["cloud"],
        context.contracts["normal"],
        page,
        context.guiding_document,
        context.institutional_plan_revision.document,
    )
    for resource in resources:
        publication = prepare_draft(resource, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)

    draft_page = InstitutionalPage.objects.create(
        title="Open data policy draft",
        slug="ace-rascunho-dados-abertos",
        summary="Content under preparation to demonstrate the draft state.",
        body="This synthetic content is still being prepared by the editorial team.",
        navigation_order=20,
        active=True,
    )
    prepare_draft(draft_page, editor)

    review_page = InstitutionalPage.objects.create(
        title="Governance agenda for the next quarter",
        slug="ace-agenda-em-revisao",
        summary="Content awaiting review by an independent publisher.",
        body="Synthetic agenda submitted for review and not yet published.",
        navigation_order=21,
        active=True,
    )
    review_publication = prepare_draft(review_page, editor)
    submit_for_review(review_publication, editor, publisher)

    returned_page = InstitutionalPage.objects.create(
        title="Guidance for strategic suppliers",
        slug="ace-orientacoes-devolvidas",
        summary="Content returned for changes before publication.",
        body="Synthetic guidance requiring explicit owners and deadlines.",
        navigation_order=22,
        active=True,
    )
    returned_publication = prepare_draft(returned_page, editor)
    submit_for_review(returned_publication, editor, publisher)
    return_publication(
        returned_publication,
        publisher,
        reason="Specify owners, response deadlines, and the escalation channel.",
    )
