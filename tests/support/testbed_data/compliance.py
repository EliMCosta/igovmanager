"""Programas, avaliações, evidências e achados da demonstração fictícia."""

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
from tests.support.testbed_data._shared import (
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
            '<html lang="pt-BR"><meta charset="utf-8">'
            "<style>@page { size: A4; margin: 25mm; } "
            "body { font-family: sans-serif; line-height: 1.5; }</style>"
            f"<h1>{escape(title)}</h1><p>Organização Pública de Demonstração — Fictícia</p>"
            f"<p>{escape(content)}</p>"
            "<footer>Documento fictício de demonstração — sem validade oficial.</footer></html>"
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
            name="Verificar o desenho e a operação do controle",
            objective="Confirmar que o controle está definido e opera durante o período.",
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
        code="DEMO-INSTITUCIONAL",
        name="Programa Institucional de Segurança e Conformidade",
        description="Baseline corporativa mínima adotada pelas unidades.",
        unit=None,
    )
    institutional_baseline = _checked(
        BaselineRevision,
        program=institutional,
        release=context.release,
        revision=1,
        notes="Revisão institucional com catálogo fictício de controles; não constitui catálogo oficial do SCF.",
        created_by=bruno,
    )
    for code in INSTITUTIONAL_CONTROL_CODES:
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=institutional_baseline,
            control=control,
            rationale="Requisito institucional mínimo para serviços críticos.",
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
        code="DEMO-TIC",
        name="Programa de Conformidade da Unidade de TIC",
        description="Adoção local da baseline institucional com requisitos adicionais.",
        unit=context.units["TIC"],
        parent=institutional,
    )
    unit_baseline = _checked(
        BaselineRevision,
        program=unit_program,
        release=context.release,
        parent_revision=institutional_baseline,
        revision=1,
        notes="Adoção pela TIC com execução local e controle compensatório aprovado.",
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
            rationale="Requisito adicional para o serviço digital crítico.",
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
        justification="Uma conta técnica legada ainda compartilha credencial sob custódia restrita.",
        compensating_controls="Custódia restrita, registro de uso e rotação semanal até a individualização da conta.",
        valid_until=context.today + timedelta(days=90),
        requested_by=bruno,
    )
    decide_exception(exception, admin, approve=True, notes="Aprovada por prazo limitado, com monitoramento.")
    from governance.models import PlanningManagementCommitment

    revision = context.planning_plan.revisions.get(state="DRAFT")
    planned_action = PlanningAction.objects.get(plan_revision=revision, code="DEMO-ACAO-01")
    for planned_baseline in (institutional_baseline, unit_baseline):
        PlanningManagementCommitment.objects.create(
            plan_revision=revision,
            action=planned_action,
            baseline=planned_baseline,
            scope="Serviços críticos institucionais e da unidade de TIC",
            expected_result="Controles internos efetivos",
            verification_method="Campanhas internas e evidências verificadas",
            resources="Equipe e orçamento da ação planejada",
        )
    from governance import models as planning_models
    from governance.services import architecture, planning_assurance, planning_value

    architecture_role, _ = AccessRole.objects.get_or_create(
        code="DEMO-PLANNING-ARCHITECTURE",
        defaults={"name": "Equipe de arquitetura do planejamento demonstrativo"},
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
            "code": "DEMO-ARCH-CLUSTER",
            "title": "Plataforma atual de serviços",
            "resource": context.services["cluster"].topology_node,
            "description": "Capacidade atual do cluster fictício",
            "source_evidence": "Catálogo fictício da organização de demonstração",
            "next_review": context.today + timedelta(days=90),
        },
    )
    architecture.verify(bruno, element, "Validação demonstrativa da capacidade de TIC")
    baseline = architecture.capture(
        bruno, context.units["TIC"], "Arquitetura atual da organização de demonstração"
    )
    scenario = architecture.save_record(
        bruno,
        planning_models.ArchitectureScenario(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Plataforma de serviços redundante",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Cluster redundante que sustenta o compromisso de disponibilidade",
            "gaps": "Ponto único de falha",
            "transition_strategy": "Implantar, exercitar a recuperação, aceitar e operar",
        },
    )
    architecture.save_record(
        bruno,
        planning_models.ArchitectureTransition(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Redundância do cluster",
            "scenario": scenario,
            "element": element,
            "action": planned_action,
            "kind": "CHANGE",
            "target_definition": "Redundância validada e exercício de recuperação antes do aceite operacional",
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
                "assumptions": "A equipe reserva capacidade operacional antes das iniciativas de transformação",
            },
        )
    need = planned_action.needs.get()
    from governance.services import planning_solutions

    solution = planning_solutions.save_solution(
        bruno,
        planning_models.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "DEMO-SOLUTION-01",
            "title": "Plataforma de serviços resiliente",
            "description": "Redundância e recuperação operacional da plataforma institucional",
            "owner": bruno,
            "unit": need.unit,
            "needs": [need],
            "goals": list(revision.planninggoals.all()),
            "visibility": need.visibility,
            "analysis_level": "COMPLETE",
            "analysis_reason": "Investimento relevante em resiliência com risco de transição e recuperação",
            "single_option_reason": "A comparação descarta a substituição porque a capacidade atual do catálogo permanece adequada",
            "reconciliation": "Os orçamentos anuais incluem a transição e a operação recorrente",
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
            "title": "Adaptar a plataforma de serviços existente",
            "approach": "IMPROVE",
            "description": "Adicionar redundância ao cluster existente",
            "expected_benefit": "Meta de disponibilidade atendida",
            "risks": "Risco de migração e recuperação",
            "initial_cost": 100000,
            "annual_running_cost": 0,
            "person_days": 20,
            "assumptions": "Estimativa fictícia de capacidade e custo; contrato de suporte existente",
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
            "requirements": "Disponibilidade de 99,9% e recuperação verificada",
            "catalog_analysis": "O cluster existente pode ser adaptado; não é necessário substituir o serviço",
            "conclusion": "ADAPT",
            "complementary_scope": "Componentes de redundância para o cluster existente",
            "elements": [element],
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": str(label),
                    "evidence": "Evidência fictícia: capacidade existente, meta aprovada e exercício de recuperação planejado",
                }
                for key, label in planning_assurance.DIMENSIONS.items()
            },
        },
    )
    planning_assurance.complete_assessment(bruno, assessment)
    planning_solutions.select_option(
        bruno, solution, option, "A comparação favorece a melhoria da solução existente no catálogo"
    )
    from tests.support.testbed_data.operations import prepare_acquisition

    prepare_acquisition(context)
    submit_plan_revision(revision, bruno, admin)
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="O comitê apreciou a avaliação integrada da organização de demonstração",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-demo-comite",
        reference="CGTIC-DEMO-APRECIACAO",
        expected_state="APPRAISAL",
    )
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Compromissos, anexos e avaliações internas aprovados.",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace",
        reference="CGTIC-DEMO-PLANO",
    )
    context.planning_plan.refresh_from_db()
    context.planning_cycle.refresh_from_db()
    activate_baseline(institutional_baseline, bruno)
    activate_baseline(unit_baseline, bruno)
    risk_scenarios = ((context.risk, ("TPM-08", "TPM-05", "PES-07.3")),)
    access_risk = None
    for code, title, description, control_codes in (
        (
            "DEMO-RISK-02",
            "Acesso não autorizado a sistemas e dados",
            "Privilégios excessivos e credenciais compartilhadas permitem acesso administrativo sem responsabilização.",
            ("IAC-16", "IAC-19", "IAC-20", "IAC-21"),
        ),
        (
            "DEMO-RISK-03",
            "Exploração de vulnerabilidades nos ativos de TIC",
            "Correções atrasadas e falhas de hardware não detectadas permitem comprometer os serviços digitais.",
            ("VPM-01", "VPM-06"),
        ),
        (
            "DEMO-RISK-04",
            "Liberação de software inseguro",
            "Releases sem revisão de segurança e testes automatizados expõem sistemas e dados.",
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
        if code == "DEMO-RISK-02":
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
        name="Campanha trimestral de controles críticos",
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
    approved_assessment.justification = (
        "A amostra apresentou execução inconsistente e ausência de revisão formal."
    )
    approved_assessment.save()
    for run in approved_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Falha observada em uma amostra selecionada."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=approved_assessment,
        title="Registro da amostra do controle",
        description="Amostra fictícia da revisão trimestral de contas privilegiadas (IAC-16).",
        upload=_text_upload(
            "demo-control-evidence.txt",
            "IAC-16 — inventário fictício: 8 de 10 contas revisadas; 2 sem aprovação formal. Autenticação multifator ativa nas 10 contas. Indicador: 80% revisadas.\n",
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
    approve_assessment(approved_assessment, carla, notes="Resultado confirmado pela segunda linha.")

    returned_assessment = assessments[1]
    returned_assessment.result = ConformityResult.PARTIAL
    returned_assessment.actual_maturity = 2
    returned_assessment.justification = "Controle definido, mas a amostra não foi integralmente coberta."
    returned_assessment.save()
    for run in returned_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Necessária evidência adicional."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=returned_assessment,
        title="Checklist parcial do controle",
        upload=_text_upload(
            "demo-partial-checklist.txt",
            "IAC-21 — exportação fictícia: perfis registrados, mas justificativas de privilégio mínimo pendentes para 2 contas.\n",
        ),
    )
    returned_assessment.risks.add(access_risk)
    submit_assessment(returned_assessment, diego)
    return_assessment(returned_assessment, carla, "Ampliar a amostra e justificar as exceções encontradas.")

    engagement = create_external_audit_engagement(
        program=unit_program,
        actor=carla,
        reference="AUD-EXT-DEMO-01",
        title="Auditoria independente dos serviços digitais",
        audit_firm="Auditoria Externa Fictícia de Demonstração",
        scope="Governança, segurança, continuidade e gestão de fornecedores.",
        starts_on=context.today - timedelta(days=90),
        expected_report_on=context.today - timedelta(days=20),
        notes="Registro fictício para demonstrar o ciclo de auditoria externa.",
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-DEMO-001",
        title="Comprovação dos testes de continuidade",
        request_text="Apresentar evidências e resultados dos exercícios realizados.",
        received_on=context.today - timedelta(days=30),
        response_due_date=context.today - timedelta(days=10),
        owner=bruno,
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=carla,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Ofício fictício de diligência de auditoria",
        upload=_pdf_upload(
            "oficio-diligencia-ace.pdf",
            title="DIL-DEMO-001 — Testes de continuidade",
            content=diligence.request_text,
        ),
    )
    extension = request_diligence_extension(
        diligence,
        bruno,
        requested_due_date=context.today + timedelta(days=10),
        justification="Consolidar evidências de múltiplos fornecedores.",
    )
    decide_diligence_extension(extension, carla, approve=True, notes="Prorrogação excepcional aprovada.")
    response = submit_diligence_response(
        diligence,
        bruno,
        response_text="Exercícios realizados e ações corretivas em acompanhamento.",
    )
    review_diligence_response(response, carla, approve=True, notes="Resposta consistente com a evidência.")
    send_diligence_response(response, carla, delivery_reference="PROTOCOLO-DEMO-DIL-001")
    close_diligence(diligence, carla, notes="Diligência respondida e aceita pelo auditor.")
    create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-DEMO-002",
        title="Documentação da gestão de acessos",
        request_text="Apresentar a revisão periódica dos acessos privilegiados.",
        received_on=context.today - timedelta(days=20),
        response_due_date=context.today - timedelta(days=3),
        owner=bruno,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=carla,
        reference="REL-EXT-DEMO-01",
        title="Relatório independente de controles de TIC",
        issued_on=context.today - timedelta(days=25),
        received_on=context.today - timedelta(days=22),
        response_due_date=context.today + timedelta(days=15),
        upload=_pdf_upload(
            "demo-audit-report.pdf",
            title="REL-EXT-DEMO-01 — Auditoria de TIC",
            content="A amostra identificou revisões incompletas de privilégios e varreduras de vulnerabilidades. Recomenda-se revisar privilégios trimestralmente e executar varreduras mensais com acompanhamento das correções. Achados ACH-DEMO-001 e ACH-DEMO-002.",
        ),
        notes="Relatório PDF fictício armazenado na área privada.",
    )
    finding = create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-DEMO-001",
        title="Revisão incompleta dos acessos privilegiados",
        description="A amostra não demonstrou revisão tempestiva de todas as contas administrativas.",
        recommendation="Formalizar revisões trimestrais e documentar as aprovações.",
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
        title="Realizar revisão extraordinária de acessos",
        description="Revisar contas, responsáveis e justificativas dos privilégios.",
        owner=diego,
        due_date=context.today + timedelta(days=35),
    )
    deadline = request_deadline_extension(
        finding,
        bruno,
        kind=FindingDeadlineKind.RESPONSE,
        requested_due_date=context.today + timedelta(days=25),
        justification="Aguardar a validação jurídica da resposta formal.",
    )
    decide_deadline_extension(deadline, carla, approve=True, notes="Prorrogação única aprovada.")
    # The action is part of the treatment of DEMO-RISK-02, whose exposure needs an external decision.
    referral = send_treatment(
        access_risk,
        bruno,
        authority="Comitê de Governança Digital",
        reference="CGD-DEMO-RISCO-02",
        sent_on=context.today - timedelta(days=10),
        expected_on=context.today,
    )
    return_treatment(
        referral,
        admin,
        outcome="APPROVED",
        decided_on=context.today - timedelta(days=5),
        notes="Tratamento aprovado com a revisão extraordinária de acessos.",
        document=_pdf_upload(
            "demo-risk-02-decision.pdf",
            title="CGD-DEMO-RISCO-02 — Decisão do comitê",
            content="O Comitê de Governança Digital aprova o tratamento do risco DEMO-RISK-02, incluindo a revisão extraordinária de acessos privilegiados.",
        ),
    )
    transition_finding_action(action, diego, FindingActionStatus.IN_PROGRESS)
    create_action_evidence(
        actor=diego,
        action=action,
        title="Ata da revisão extraordinária de acessos",
        upload=_pdf_upload(
            "demo-access-review-minutes.pdf",
            title="ACH-DEMO-001 — Revisão extraordinária de acessos",
            content="Diego Arquiteto revisou as contas administrativas e suas justificativas com os responsáveis. Acessos injustificados foram removidos. Bruno Governança consolidou a resposta e Carla Conformidade validou a amostra. A revisão trimestral passa a integrar a rotina do controle.",
        ),
    )
    transition_finding_action(
        action,
        diego,
        FindingActionStatus.COMPLETED,
        completion_notes="Todas as contas foram revisadas e os acessos injustificados removidos.",
    )
    formal_response = submit_finding_response(
        finding,
        bruno,
        response_text="A organização concluiu a revisão extraordinária e instituiu o controle trimestral.",
    )
    review_finding_response(formal_response, carla, approve=True, notes="Resposta formal aprovada.")
    send_finding_response(formal_response, carla, delivery_reference="PROTOCOLO-DEMO-ACH-001")
    create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-DEMO-002",
        title="Varredura de vulnerabilidades incompleta",
        description="A varredura VPM-06 não cobre o firmware de todos os ativos críticos.",
        recommendation="Completar o inventário da varredura e acompanhar as correções mensalmente pelo VPM-01.",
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
