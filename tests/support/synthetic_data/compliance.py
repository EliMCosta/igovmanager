"""Synthetic compliance programs, assessments, evidence and findings."""

from __future__ import annotations

from datetime import timedelta
from html import escape

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from weasyprint import HTML

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    ExecutionMode,
    FindingActionStatus,
    FindingDeadlineKind,
    FindingSeverity,
    ProgramControl,
    ReportFormat,
    ResponsibilityKind,
    TestResult,
)
from compliance.services.diligences import (
    close_diligence,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import create_action_evidence, create_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.programs import activate_baseline, rebuild_baseline_controls
from compliance.services.reports import generate_report
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.models import AccessRole, Capability, RoleAssignment
from governance.models import (
    Contract,
    GovernanceRisk,
    GovernanceRiskControl,
    ITProcess,
    PlanningAction,
    PlanningDecisionOutcome,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
    Service,
)
from governance.services.institutional_risks import return_treatment, send_treatment
from governance.services.planning import decide_plan_revision, submit_plan_revision
from tests.support.synthetic_data._shared import (
    INSTITUTIONAL_CONTROL_CODES,
    SEED_OPERATOR_USERNAME,
    SMOKE_CONTROLS,
    SyntheticContext,
    _checked,
    _smoke_controls,
    _text_upload,
)


def _pdf_upload(name: str, *, title: str, content: str) -> SimpleUploadedFile:
    document = HTML(
        string=(
            '<html lang="en"><meta charset="utf-8">'
            "<style>@page { size: A4; margin: 25mm; } "
            "body { font-family: sans-serif; line-height: 1.5; }</style>"
            f"<h1>{escape(title)}</h1><p>Demonstration Public Organization</p>"
            f"<p>{escape(content)}</p>"
            "<footer>Acceptance demonstration document — no official validity.</footer></html>"
        )
    ).write_pdf()
    return SimpleUploadedFile(name, document, content_type="application/pdf")


def _configure_program_controls(
    baseline: BaselineRevision,
    *,
    owner,
    service: Service,
    process: ITProcess,
    contract: Contract,
    central_first: bool,
) -> list[ProgramControl]:
    items = rebuild_baseline_controls(baseline)
    for index, item in enumerate(items):
        item.owner = owner
        item.target_maturity = 3 if index else 4
        title, cadence, procedure, evidence = SMOKE_CONTROLS[item.control.code]
        item.cadence = cadence
        if item.inherited:
            item.execution_mode = ExecutionMode.CENTRAL
        elif central_first and index == 0:
            item.execution_mode = ExecutionMode.CENTRAL
        else:
            item.execution_mode = ExecutionMode.LOCAL
        item.local_title = title
        item.implementation_guidance = procedure
        item.save()
        item.services.add(service)
        item.processes.add(process)
        item.contracts.add(contract)
        test = ControlTest.objects.create(
            program_control=item,
            name="Verify control design and operation",
            objective="Confirm the control is defined and operates during the period.",
            procedure=procedure,
            expected_result=evidence,
            default_executor=owner,
            sort_order=index,
        )
        from compliance.services.procedures import draft_revision, review_revision, submit_revision

        author = get_user_model().objects.get(username="bruno.governanca")
        reviewer = get_user_model().objects.get(username="carla.conformidade")
        revision = draft_revision(test, author)
        submit_revision(revision, author, reviewer)
        review_revision(revision, reviewer, approve=True)
    return items


def _seed_compliance(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    carla = context.users["carla.conformidade"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    controls = _smoke_controls(context.release)
    institutional = _checked(
        ComplianceProgram,
        code="ACE-INSTITUCIONAL",
        name="Institutional Security and Compliance Program",
        description="Minimum corporate baseline adopted by units.",
        unit=None,
    )
    institutional_baseline = _checked(
        BaselineRevision,
        program=institutional,
        release=context.release,
        revision=1,
        notes="Synthetic institutional revision based on SCF 2026.2.",
        created_by=bruno,
    )
    for code in INSTITUTIONAL_CONTROL_CODES:
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=institutional_baseline,
            control=control,
            rationale="Minimum institutional requirement for critical services.",
        )
    _configure_program_controls(
        institutional_baseline,
        owner=bruno,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=True,
    )

    unit_program = _checked(
        ComplianceProgram,
        code="ACE-TIC",
        name="ICT Unit Compliance Program",
        description="Local adoption of the institutional baseline with additional requirements.",
        unit=context.units["TIC"],
        parent=institutional,
    )
    unit_baseline = _checked(
        BaselineRevision,
        program=unit_program,
        release=context.release,
        parent_revision=institutional_baseline,
        revision=1,
        notes="ICT adoption with local execution and an approved compensating control.",
        created_by=bruno,
    )
    for code in SMOKE_CONTROLS:
        if code in INSTITUTIONAL_CONTROL_CODES:
            continue
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=unit_baseline,
            control=control,
            rationale="Additional requirement for the critical digital service.",
        )
    unit_items = _configure_program_controls(
        unit_baseline,
        owner=diego,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=False,
    )
    rasci_control = next(item for item in unit_items if not item.inherited)
    for user, responsibility in (
        (context.users["katia.tic"], ResponsibilityKind.SUPPORTIVE),
        (bruno, ResponsibilityKind.CONSULTED),
        (carla, ResponsibilityKind.INFORMED),
    ):
        _checked(
            ControlResponsibility,
            program_control=rasci_control,
            user=user,
            responsibility=responsibility,
        )
    inherited = next(item for item in unit_items if item.control.code == "IAC-19")
    exception = _checked(
        ControlException,
        program_control=inherited,
        justification="A legacy technical account still shares a credential held in Passbolt.",
        compensating_controls="Restricted Passbolt custody, usage logs, and weekly rotation until the account is individualized.",
        valid_until=context.today + timedelta(days=90),
        requested_by=bruno,
    )
    decide_exception(exception, admin, approve=True, notes="Approved for a limited period with monitoring.")
    from governance.models import PlanningManagementCommitment

    revision = context.planning_plan.revisions.get(state="DRAFT")
    planned_action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    for planned_baseline in (institutional_baseline, unit_baseline):
        PlanningManagementCommitment.objects.create(
            plan_revision=revision,
            action=planned_action,
            baseline=planned_baseline,
            scope="Critical institutional and ICT unit services",
            expected_result="Effective internal controls",
            verification_method="Internal campaigns and verified evidence",
            resources="Team and budget of the planned action",
        )
    from governance import models as planning_models
    from governance.services import architecture, planning_assurance, planning_value

    architecture_role, _ = AccessRole.objects.get_or_create(
        code="ACE-PLANNING-ARCHITECTURE", defaults={"name": "Synthetic planning architecture team"}
    )
    architecture_role.capabilities.set(
        Capability.objects.filter(code__startswith="governance.architecture.")
        | Capability.objects.filter(code="governance.topology.read")
    )
    RoleAssignment.objects.get_or_create(user=bruno, role=architecture_role, unit=context.units["TIC"])
    element = architecture.save_record(
        bruno,
        planning_models.ArchitectureElement(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "kind": "RESOURCE",
            "code": "ACE-ARCH-CLUSTER",
            "title": "Current service platform",
            "resource": context.services["cluster"].topology_node,
            "description": "Synthetic current cluster capacity",
            "source_evidence": "Synthetic acceptance catalog",
            "next_review": context.today + timedelta(days=90),
        },
    )
    architecture.verify(bruno, element, "Synthetic TI capacity validation")
    baseline = architecture.capture(bruno, context.units["TIC"], "Synthetic current architecture")
    scenario = architecture.save_record(
        bruno,
        planning_models.ArchitectureScenario(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Redundant service platform",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Redundant cluster supporting the availability commitment",
            "gaps": "Single point of failure",
            "transition_strategy": "Deploy, exercise recovery, accept and operate",
        },
    )
    architecture.save_record(
        bruno,
        planning_models.ArchitectureTransition(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Cluster redundancy",
            "scenario": scenario,
            "element": element,
            "action": planned_action,
            "kind": "CHANGE",
            "target_definition": "Validated redundancy and recovery exercise before operational acceptance",
        },
    )
    for budget_year in planned_action.budget_items.values_list("fiscal_year", flat=True).distinct():
        planning_models.PlanningResourceEnvelope.objects.get_or_create(
            plan_revision=revision,
            unit=context.units["TIC"],
            fiscal_year=budget_year,
            defaults={
                "available_budget": 100000,
                "available_person_days": 100,
                "operating_person_days": 60,
                "assumptions": "Synthetic team reserves operational capacity before transformation",
            },
        )
    need = planned_action.needs.get()
    from governance.services import planning_solutions

    solution = planning_solutions.save_solution(
        bruno,
        planning_models.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "ACE-SOLUTION-01",
            "title": "Resilient service platform",
            "description": "Redundancy and operational recovery for the institutional platform",
            "owner": bruno,
            "unit": need.unit,
            "needs": [need],
            "goals": list(revision.planninggoals.all()),
            "visibility": need.visibility,
            "analysis_level": "COMPLETE",
            "analysis_reason": "Material resilience investment with transition and recovery risk",
            "single_option_reason": "Synthetic comparison excludes replacement because the catalog capacity remains adequate",
            "reconciliation": "Annual action budgets include the transition and recurring operation",
        },
    )
    planned_action.solution, planned_action.execution_scope = solution, planned_action.description
    planned_action.save()
    planned_action.contributing_goals.set(solution.goals.all())
    planning_models.PlanningPersonnelAction.objects.filter(plan_revision=revision).update(
        action=planned_action
    )
    option = planning_value.save_record(
        bruno,
        planning_models.PlanningSolutionOption(),
        {
            "solution": solution,
            "title": "Adapt the existing service platform",
            "approach": "IMPROVE",
            "description": "Add redundancy to the existing cluster",
            "expected_benefit": "Availability target met",
            "risks": "Migration and recovery risk",
            "initial_cost": 100000,
            "annual_running_cost": 0,
            "person_days": 20,
            "assumptions": "Synthetic capacity and cost estimate; existing support contract",
        },
    )
    assessment = planning_assurance.save_assessment(
        bruno,
        planning_models.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "solution": solution,
            "option": option,
            "scenario": scenario,
            "requirements": "99.9% availability and verified recovery",
            "catalog_analysis": "Existing cluster can be adapted; no replacement service required",
            "conclusion": "ADAPT",
            "complementary_scope": "Redundancy components for the existing cluster",
            "elements": [element],
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": str(label),
                    "evidence": "Synthetic acceptance evidence: existing capacity, approved target and planned recovery exercise",
                }
                for key, label in planning_assurance.DIMENSIONS.items()
            },
        },
    )
    planning_assurance.complete_assessment(bruno, assessment)
    planning_solutions.select_option(
        bruno, solution, option, "Synthetic comparison favors improving the existing catalog solution"
    )
    submit_plan_revision(revision, bruno, admin)
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Committee appraised the synthetic integrated assessment",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace-comite",
        reference="CGTIC-ACE-APRECIACAO",
        expected_state="APPRAISAL",
    )
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Approved commitments, annexes, and internal assessments.",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace",
        reference="CGTIC-ACE-PLANO",
    )
    context.planning_plan.refresh_from_db()
    context.planning_cycle.refresh_from_db()
    activate_baseline(institutional_baseline, bruno)
    activate_baseline(unit_baseline, bruno)
    risk_scenarios = ((context.risk, ("TPM-08", "TPM-05", "PES-07.3")),)
    access_risk = None
    for code, title, description, control_codes in (
        (
            "ACE-RISK-02",
            "Unauthorized access to systems and data",
            "Excessive privileges and shared credentials allow administrative access without accountability.",
            ("IAC-16", "IAC-19", "IAC-20", "IAC-21"),
        ),
        (
            "ACE-RISK-03",
            "Exploitation of ICT asset vulnerabilities",
            "Overdue patches and undetected hardware/firmware flaws allow digital service compromise.",
            ("VPM-01", "VPM-06"),
        ),
        (
            "ACE-RISK-04",
            "Release of insecure software",
            "Releases without security review and automated tests expose systems and data to attack.",
            ("TDA-06",),
        ),
    ):
        risk = _checked(
            GovernanceRisk,
            code=code,
            title=title,
            description=description,
            category=context.references[(ReferenceValueKind.RISK_CATEGORY, "CIBER")],
            unit=context.units["TIC"],
            owner=bruno,
            probability=4,
            impact=5,
            residual_probability=3,
            residual_impact=4,
            response=RiskResponse.MITIGATE,
            treatment_plan="\n".join(SMOKE_CONTROLS[code][2] for code in control_codes),
            due_date=context.today + timedelta(days=60),
            next_review=context.today + timedelta(days=30),
            status=RiskStatus.OPEN,
        )
        risk.services.add(context.services["cidadao"])
        risk.processes.add(context.processes["parent"])
        risk.contracts.add(context.contracts["normal"])
        risk_scenarios += ((risk, control_codes),)
        if code == "ACE-RISK-02":
            access_risk = risk
    active_items = list(unit_baseline.controls.select_related("baseline__program", "control"))
    for risk, codes in risk_scenarios:
        for item in active_items:
            if item.control.code in codes:
                _checked(GovernanceRiskControl, risk=risk, program_control=item, linked_by=bruno)
    selected = list(
        unit_baseline.controls.filter(control__code__in=("IAC-16", "IAC-21", "VPM-06")).select_related(
            "control", "owner"
        )
    )
    campaign = start_campaign(
        program=unit_program,
        name="Quarterly critical control campaign",
        starts_on=context.today - timedelta(days=40),
        due_date=context.today - timedelta(days=7),
        actor=bruno,
        controls=selected,
        reviewer=carla,
    )
    context.campaign = campaign
    assessments = list(
        campaign.assessments.select_related("program_control__control").order_by(
            "program_control__control__code",
        )
    )
    approved_assessment = assessments[0]
    approved_assessment.result = ConformityResult.NONCONFORMING
    approved_assessment.actual_maturity = 1
    approved_assessment.justification = "The sample showed inconsistent execution and no formal review."
    approved_assessment.save()
    for run in approved_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Failure observed in one selected sample."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=approved_assessment,
        title="Control sample record",
        description="Synthetic quarterly privileged account review sample (IAC-16).",
        upload=_text_upload(
            "acceptance-control-evidence.txt",
            "IAC-16 — synthetic PAM inventory: 8 of 10 accounts reviewed; 2 without formal approval. MFA active on 10 accounts. KRI: 80% reviewed.\n",
        ),
        erl_code=(
            approved_assessment.program_control.control.evidence_requests.values_list(
                "code", flat=True
            ).first()
            or ""
        ),
    )
    approved_assessment.risks.add(access_risk)
    submit_assessment(approved_assessment, diego)
    approve_assessment(approved_assessment, carla, notes="Result confirmed by the second line.")

    returned_assessment = assessments[1]
    returned_assessment.result = ConformityResult.PARTIAL
    returned_assessment.actual_maturity = 2
    returned_assessment.justification = "Control defined, but the sample was not fully covered."
    returned_assessment.save()
    for run in returned_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Additional evidence required."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=returned_assessment,
        title="Partial control checklist",
        upload=_text_upload(
            "acceptance-partial-checklist.txt",
            "IAC-21 — synthetic GIA/AD export: profiles recorded, but least-privilege justifications pending for 2 accounts.\n",
        ),
    )
    returned_assessment.risks.add(access_risk)
    submit_assessment(returned_assessment, diego)
    return_assessment(returned_assessment, carla, "Expand the sample and justify the exceptions found.")

    engagement = create_external_audit_engagement(
        program=unit_program,
        actor=carla,
        reference="AUD-EXT-ACE-01",
        title="Independent digital services audit",
        audit_firm="Demonstration External Audit",
        scope="Governance, security, continuity, and supplier management.",
        starts_on=context.today - timedelta(days=90),
        expected_report_on=context.today - timedelta(days=20),
        notes="Synthetic record exercising the external audit lifecycle.",
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-001",
        title="Continuity test confirmation",
        request_text="Submit evidence and results of completed exercises.",
        received_on=context.today - timedelta(days=30),
        response_due_date=context.today - timedelta(days=10),
        owner=bruno,
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=carla,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Audit diligence letter",
        upload=_pdf_upload(
            "oficio-diligencia-ace.pdf",
            title="DIL-ACE-001 — Continuity tests",
            content=diligence.request_text,
        ),
    )
    extension = request_diligence_extension(
        diligence,
        bruno,
        requested_due_date=context.today + timedelta(days=10),
        justification="Consolidate evidence from multiple suppliers.",
    )
    decide_diligence_extension(extension, carla, approve=True, notes="Exceptional deadline approved.")
    response = submit_diligence_response(
        diligence,
        bruno,
        response_text="Exercises completed and corrective actions under monitoring.",
    )
    review_diligence_response(response, carla, approve=True, notes="Response consistent with the evidence.")
    send_diligence_response(response, carla, delivery_reference="PROTOCOLO-ACE-DIL-001")
    close_diligence(diligence, carla, notes="Diligence answered and accepted by the auditor.")
    create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-002",
        title="Access management documentation",
        request_text="Present the periodic privileged access review.",
        received_on=context.today - timedelta(days=20),
        response_due_date=context.today - timedelta(days=3),
        owner=bruno,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=carla,
        reference="REL-EXT-ACE-01",
        title="Independent ICT control report",
        issued_on=context.today - timedelta(days=25),
        received_on=context.today - timedelta(days=22),
        response_due_date=context.today + timedelta(days=15),
        upload=_pdf_upload(
            "acceptance-audit-report.pdf",
            title="REL-EXT-ACE-01 — ICT audit",
            content="The sample identified incomplete privileged access reviews and vulnerability scans. Quarterly privilege reviews and monthly scans with patch tracking are recommended. Findings ACH-ACE-001 and ACH-ACE-002.",
        ),
        notes="Synthetic PDF report stored in private media.",
    )
    finding = create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-001",
        title="Incomplete privileged access review",
        description="The sample did not demonstrate timely review of all administrative accounts.",
        recommendation="Formalize quarterly reviews and document approvals.",
        severity=FindingSeverity.HIGH,
        owner=bruno,
        response_due_date=context.today + timedelta(days=15),
        remediation_due_date=context.today + timedelta(days=60),
    )
    finding.risk_disposition = "LINKED"
    finding.save(update_fields=["risk_disposition", "updated_at"])
    finding.risks.add(access_risk)
    action = create_finding_action(
        finding=finding,
        actor=bruno,
        title="Perform an extraordinary access review",
        description="Review accounts, owners, and privilege justifications.",
        owner=diego,
        due_date=context.today + timedelta(days=35),
    )
    deadline = request_deadline_extension(
        finding,
        bruno,
        kind=FindingDeadlineKind.RESPONSE,
        requested_due_date=context.today + timedelta(days=25),
        justification="Await legal validation of the formal response.",
    )
    decide_deadline_extension(deadline, carla, approve=True, notes="One-time extension approved.")
    referral = send_treatment(
        access_risk,
        bruno,
        authority="Synthetic risk committee",
        reference="ACE-RISK-02-DEC",
        expected_on=context.today,
    )
    return_treatment(
        referral,
        admin,
        outcome="APPROVED",
        decided_on=context.today,
        notes="Fictitious decision approving the extraordinary access review.",
        document=_pdf_upload(
            "acceptance-risk-02-decision.pdf",
            title="ACE-RISK-02 synthetic decision",
            content="The synthetic risk committee approves the extraordinary access review for this test.",
        ),
    )
    transition_finding_action(action, diego, FindingActionStatus.IN_PROGRESS)
    create_action_evidence(
        actor=diego,
        action=action,
        title="Extraordinary access review minutes",
        upload=_pdf_upload(
            "acceptance-access-review-minutes.pdf",
            title="ACH-ACE-001 — Extraordinary access review",
            content="Diego Arquiteto reviewed administrative accounts and their justifications with the owners. Unjustified access was removed. Bruno Governança consolidated the response and Carla Conformidade validated the sample. Quarterly review becomes part of routine control.",
        ),
    )
    transition_finding_action(
        action,
        diego,
        FindingActionStatus.COMPLETED,
        completion_notes="All accounts reviewed and unjustified access removed.",
    )
    formal_response = submit_finding_response(
        finding,
        bruno,
        response_text="The organization completed the extraordinary review and established quarterly control.",
    )
    review_finding_response(formal_response, carla, approve=True, notes="Formal response approved.")
    send_finding_response(formal_response, carla, delivery_reference="PROTOCOLO-ACE-ACH-001")
    create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-002",
        title="Incomplete vulnerability scanning",
        description="VPM-06 scanning does not cover firmware on all critical assets.",
        recommendation="Complete the scanning inventory and monitor remediation monthly through VPM-01.",
        severity=FindingSeverity.MEDIUM,
        owner=bruno,
        response_due_date=context.today - timedelta(days=4),
        remediation_due_date=context.today + timedelta(days=45),
    )
    report_request = ComplianceReport.objects.create(
        program=unit_program,
        campaign=campaign,
        format=ReportFormat.CSV,
        requested_by=carla,
    )
    generate_report(report_request)
