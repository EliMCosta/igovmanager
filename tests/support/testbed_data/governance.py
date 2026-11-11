"""Governança, acompanhamento e publicações da organização fictícia."""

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
    RiskPolicy,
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
from governance.services.risks import approve_risk_policy
from tests.support.planning_helpers import month_period
from tests.support.testbed_data._shared import (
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
    # The fictional organization has its own approved policy, independent of the
    # migration server's date/time zone. Never backdate an immutable bootstrap policy.
    policy = _checked(
        RiskPolicy,
        version=(RiskPolicy.objects.order_by("-version").values_list("version", flat=True).first() or 0) + 1,
        effective_from=context.today,
        next_review=context.today + timedelta(days=365),
        created_by=bruno,
        notes="Política de riscos da organização fictícia de demonstração.",
    )
    approve_risk_policy(policy, diego)
    GovernanceSettings.objects.update_or_create(
        singleton=1,
        defaults={
            "organization_name": "Organização Pública de Demonstração",
            "institutional_description": "Ambiente inteiramente fictício para demonstração do iGovManager.",
            "access_to_information_url": "https://lai.example.invalid/",
            "ombudsman_url": "https://ouvidoria.example.invalid/",
            "start_renewal_days": 180,
            "urgent_renewal_days": 120,
            "alert_days": [180, 120, 90, 60, 30],
        },
    )
    body = _checked(
        GovernanceBody,
        code="CGTIC-DEMO",
        name="Comitê de Governança de TIC — Demonstração",
        unit=None,
        mandate="Priorizar investimentos, acompanhar riscos e aprovar diretrizes de TIC.",
        chair=bruno,
        active=True,
    )
    body.members.add(bruno, diego, admin, elena)
    GovernanceDecision.objects.create(
        reference="CGTIC-DEMO-2026-01",
        title="Priorizar a recuperação do portal de atendimento",
        unit=tic,
        decision_body=body,
        decided_on=context.today - timedelta(days=60),
        decision="Executar o plano de resiliência e acompanhar as entregas mensalmente.",
        rationale="O serviço sustenta o acesso dos cidadãos aos serviços digitais.",
        owner=bruno,
        due_date=context.today - timedelta(days=10),
        status=DecisionStatus.IN_PROGRESS,
        evidence_url="https://sei.example.invalid/decisoes/demo-01",
    )
    risk_category = context.references[(ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE")]
    context.risk = _checked(
        GovernanceRisk,
        code="DEMO-RISK-01",
        title="Indisponibilidade prolongada do portal digital",
        description="Falhas de energia ou de fornecedores podem interromper o atendimento digital.",
        category=risk_category,
        unit=tic,
        owner=bruno,
        probability=4,
        impact=5,
        residual_probability=3,
        residual_impact=4,
        response=RiskResponse.MITIGATE,
        treatment_plan="Revisar SLAs e responsabilidades dos fornecedores (TPM-08/TPM-05), testar nobreaks e gerador e manter inspeções do datacenter (PES-07.3).",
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
        code="POL-SEG-DEMO-01",
        kind=GuidingDocumentKind.POLICY,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = _checked(
        GuidingDocumentRevision,
        document=instrument,
        revision=1,
        title="Política de Segurança Digital e Resiliência",
        summary="Definir responsabilidades e requisitos mínimos de proteção e continuidade.",
        issuer="Comitê de Governança de TIC",
        reference="RES-CGTIC-DEMO-01",
        jurisdiction="Institucional",
        approval_body=body,
        published_on=context.today - timedelta(days=45),
        effective_from=context.today - timedelta(days=30),
        next_review=context.today + timedelta(days=335),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pol-seg-demo-01",
        created_by=bruno,
    )
    save_revision_source(revision, url=revision.url)
    revision.controls.set(controls.values())
    submit_revision(revision, bruno, admin)
    approve_revision(revision, admin)
    context.guiding_document = instrument

    institutional_plan = _checked(
        GuidingDocument,
        code="PEI-DEMO-2026-2029",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    institutional_revision = _checked(
        GuidingDocumentRevision,
        document=institutional_plan,
        revision=1,
        title="Plano Estratégico Institucional 2026–2029",
        summary="Orientar os resultados institucionais apoiados pela TIC.",
        mission="Prestar serviços públicos com eficiência, transparência e acesso digital.",
        vision="Ser referência em gestão pública digital orientada a resultados.",
        values="Integridade\nInovação\nTransparência\nEficiência\n",
        issuer="Alta administração",
        reference="PEI-DEMO-2026-2029",
        jurisdiction="Institucional",
        approval_body=body,
        published_on=context.planning_start - timedelta(days=100),
        effective_from=context.planning_start - timedelta(days=90),
        effective_to=context.today + timedelta(days=4 * 365),
        next_review=context.today + timedelta(days=335),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pei-demo-2026-2029",
        created_by=bruno,
    )
    save_revision_source(institutional_revision, url=institutional_revision.url)
    society_theme = _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="SOCIEDADE",
        title="Sociedade e resultados institucionais",
        description="Resultados para a sociedade atendida pela organização.",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="PESSOAS-TI",
        title="Pessoas, inovação e tecnologia",
        description="Capacidades e tecnologia que sustentam a estratégia institucional.",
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
        title="Ampliar a continuidade e a confiança nos serviços institucionais",
        description="Assegurar serviços prioritários resilientes, seguros e orientados ao valor público.",
        expected_outcome="Serviços prioritários com disponibilidade e recuperação demonstradas.",
        theme=society_theme,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_indicator = _checked(
        PerformanceIndicator,
        code="DEMO-IND-ENTREGAS",
        name="Percentual de entregas estratégicas concluídas",
        description="Entregas concluídas em relação às pactuadas para o exercício.",
        owner=bruno,
        institutional_objective=institutional_objective,
        unit_of_measure=context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENT")],
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85.0000"),
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Entregas concluídas divididas pelas pactuadas, multiplicadas por cem.",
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
        code="PAD-ARQ-DEMO-02",
        kind=GuidingDocumentKind.STANDARD,
        unit=tic,
        owner=bruno,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    returned_revision = _checked(
        GuidingDocumentRevision,
        document=returned_instrument,
        revision=1,
        title="Padrão de Arquitetura de Integração",
        summary="Padronizar APIs e eventos dos serviços digitais.",
        issuer="ICT Unit",
        reference="PAD-ARQ-DEMO-02",
        jurisdiction="TIC",
        approval_body=body,
        effective_from=context.today + timedelta(days=30),
        next_review=context.today + timedelta(days=365),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pad-arq-demo-02",
        created_by=bruno,
    )
    save_revision_source(returned_revision, url=returned_revision.url)
    returned_revision.controls.set([controls[code] for code in ("TDA-06", "IAC-20", "VPM-01")])
    submit_revision(returned_revision, bruno, admin)
    return_revision(returned_revision, admin, reason="Detalhar os critérios de versionamento e reversão.")

    indicator_unit = context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENT")]
    indicator = _checked(
        PerformanceIndicator,
        code="DEMO-IND-DISP",
        name="Disponibilidade mensal do contrato de nuvem",
        description="Percentual de disponibilidade apurado no período de medição.",
        unit=tic,
        owner=diego,
        contract=context.contracts["normal"],
        unit_of_measure=indicator_unit,
        # Key result of the seeded IT strategic objective (DEMO-OBJ-01).
        management_level="STRATEGIC",
        nature="INPUT",
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Minutos disponíveis divididos pelos minutos previstos no mês.",
        deduction_rule="Glosa de R$ 500,00 para resultado na faixa de atenção.",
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
        source_reference="MON-DEMO-001",
        evidence_url="https://monitoramento.example.invalid/relatorios/demo-001",
        notes="Faixa de atenção causada por duas interrupções breves.",
        measured_by=diego,
    )
    older_start = (month_start - timedelta(days=1)).replace(day=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        actual_value=Decimal("99.1000"),
        source_reference="MON-DEMO-000",
        evidence_url="https://monitoramento.example.invalid/relatorios/demo-000",
        notes="Medição aguardando revisão da memória de cálculo.",
        measured_by=diego,
    )
    change_type = context.references[(ReferenceValueKind.CHANGE_TYPE, "NORMAL")]
    target = context.services["cluster"].topology_node
    approved_change = _checked(
        ChangeAssessment,
        external_reference="CHG-DEMO-001",
        glpi_url="https://glpi.example.invalid/front/change.form.php?id=demo-001",
        title="Atualizar o cluster de aplicações",
        description="Aplicar atualização de segurança de forma gradual.",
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
            "name": "Comitê Consultivo de Mudanças",
            "mandate": "Deliberar sobre as mudanças normais.",
            "change_authority": True,
            "active": True,
        },
    )[0].members.add(bruno)
    assess_change(approved_change, diego, bruno)
    decide_change(
        approved_change, bruno, approve=True, notes="Janela de execução e plano de reversão validados."
    )
    returned_change = _checked(
        ChangeAssessment,
        external_reference="CHG-DEMO-002",
        title="Alterar a rota do barramento",
        description="Redirecionar o tráfego durante a manutenção do provedor.",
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
    return_change(
        returned_change, bruno, reason="Detalhar a comunicação aos usuários e os testes após a mudança."
    )

    strategy = context.references[(ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP")]
    approved_plan = _checked(
        ContinuityPlan,
        code="DEMO-PCN-01",
        title="Recuperação do Portal de Atendimento",
        service=context.services["cidadao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Interrupção superior a quinze minutos ou perda da região principal.",
        recovery_procedure="Ativar a região secundária, validar integrações e comunicar os usuários.",
        dependencies="DNS, identidade, barramento de integração e banco de dados.",
        communication_plan="Comunicar o comitê de TIC, a central de serviços e a comunicação institucional.",
        document_url="https://continuidade.example.invalid/demo-pcn-01",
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
        code="DEMO-PCN-02",
        title="Recuperação do Barramento de Integração",
        service=context.services["integracao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Falha simultânea dos nós de integração.",
        recovery_procedure="Restaurar a configuração assinada e reprocessar as filas.",
        communication_plan="Comunicar os responsáveis pelos serviços integrados.",
        next_review=context.today + timedelta(days=120),
    )
    submit_continuity_plan(returned_plan, diego, bruno)
    return_continuity_plan(
        returned_plan, bruno, reason="Incluir dependências externas e a ordem de recuperação."
    )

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
        findings="Atraso pontual no relatório de capacidade.",
        action_plan="Automatizar a entrega e revisar os responsáveis.",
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
        findings="Tempos de resposta inconsistentes.",
        action_plan="Rever o dimensionamento da equipe de suporte.",
        action_due=context.today + timedelta(days=20),
    )
    submit_supplier_evaluation(returned_evaluation, elena, joao)
    return_supplier_evaluation(returned_evaluation, joao, reason="Quantificar a recorrência por prioridade.")


def _finish_governance_execution(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    approved_measurement = IndicatorMeasurement.objects.get(source_reference="MON-DEMO-001")
    returned_measurement = IndicatorMeasurement.objects.get(source_reference="MON-DEMO-000")
    month_start = approved_measurement.period_start
    older_start = returned_measurement.period_start
    submit_measurement(approved_measurement, diego, bruno)
    approve_measurement(approved_measurement, bruno)
    submit_measurement(returned_measurement, diego, bruno)
    return_measurement(returned_measurement, bruno, reason="Anexar os intervalos de manutenção autorizados.")
    review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period(month_start),
        prepared_by=elena,
        summary="Avaliação mensal de execução com disponibilidade na faixa de atenção.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        evidence_url="https://sei.example.invalid/fiscalizacao/demo-001",
    )
    review.measurements.add(approved_measurement)
    submit_contract_review(review, elena, joao)
    approve_contract_review(review, joao)
    returned_review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period((older_start - timedelta(days=1)).replace(day=1)),
        prepared_by=elena,
        summary="Avaliação de execução devolvida para complementação documental.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    submit_contract_review(returned_review, elena, joao)
    return_contract_review(returned_review, joao, reason="Incluir o aceite formal da área usuária.")

    exercise = ContinuityExercise.objects.get(plan__code="DEMO-PCN-01")
    complete_continuity_exercise(
        exercise,
        diego,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=context.today.replace(day=1) - timedelta(days=8),
        achieved_rto_hours=Decimal("5.50"),
        achieved_rpo_hours=Decimal("1.00"),
        findings="O fornecedor respondeu acima do tempo esperado.",
        corrective_actions="Atualizar os contatos de escalonamento e repetir o teste.",
        action_due=context.today + timedelta(days=30),
    )
    context.risk.status = RiskStatus.TREATING
    context.risk.save()


def _seed_publications(context: SyntheticContext) -> None:
    editor = context.users["gina.editorial"]
    publisher = context.users["joao.multifuncao"]
    page = InstitutionalPage.objects.create(
        title="Como funciona a governança de TIC",
        slug="demo-como-funciona",
        summary="Visão prática dos papéis, decisões e ciclos de acompanhamento.",
        body="Este conteúdo fictício apresenta a jornada de governança, conformidade e publicação da organização de demonstração.",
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
        title="Minuta da política de dados abertos",
        slug="demo-rascunho-dados-abertos",
        summary="Conteúdo em elaboração para discussão pela equipe editorial.",
        body="Esta minuta fictícia ainda está sendo preparada pela equipe editorial.",
        navigation_order=20,
        active=True,
    )
    prepare_draft(draft_page, editor)

    review_page = InstitutionalPage.objects.create(
        title="Agenda de governança do próximo trimestre",
        slug="demo-agenda-em-revisao",
        summary="Conteúdo aguardando revisão por publicador independente.",
        body="Agenda fictícia submetida à revisão e ainda não publicada.",
        navigation_order=21,
        active=True,
    )
    review_publication = prepare_draft(review_page, editor)
    submit_for_review(review_publication, editor, publisher)

    returned_page = InstitutionalPage.objects.create(
        title="Orientações aos fornecedores estratégicos",
        slug="demo-orientacoes-devolvidas",
        summary="Conteúdo devolvido para ajustes antes da publicação.",
        body="Orientações fictícias que precisam explicitar responsáveis e prazos.",
        navigation_order=22,
        active=True,
    )
    returned_publication = prepare_draft(returned_page, editor)
    submit_for_review(returned_publication, editor, publisher)
    return_publication(
        returned_publication,
        publisher,
        reason="Informar os responsáveis, prazos de resposta e canal de escalonamento.",
    )
