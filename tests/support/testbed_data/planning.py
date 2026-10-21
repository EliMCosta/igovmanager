"""Planejamento de TIC e monitoramento da organização fictícia."""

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
from tests.support.testbed_data._shared import (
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
        "opinion": "Aprovado pelo colegiado competente.",
        "evidence_url": "https://sei.example.invalid/decisoes/planejamento-ace",
    }
    body = GovernanceBody.objects.get(code="CGTIC-DEMO")
    template = PlanningTemplate.objects.get(code="STANDARD")
    contributor_role, _ = AccessRole.objects.update_or_create(
        code="PLANNING_CONTRIBUTOR",
        defaults={
            "name": "Colaborador do planejamento",
            "description": "Submeter necessidades dentro do escopo formal do ciclo.",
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
        title="Planejamento de TIC 2026–2027",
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
    PlanningTeamMember.objects.create(
        cycle=cycle, user=context.users["marta.projetos"], role=PlanningTeamRole.COLLABORATOR
    )
    PlanningTeamMember.objects.create(
        cycle=cycle, user=context.users["lucas.orcamento"], role=PlanningTeamRole.COLLABORATOR
    )
    plan = _checked(
        ICTPlan,
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=CURRENT_PLANNING_CODE,
        title="Plano de TIC 2026–2027",
        approval_body=body,
    )
    foundation = _checked(
        PlanningFoundationRevision,
        cycle=cycle,
        revision=1,
        ict_mission="Viabilizar os objetivos institucionais por meio da tecnologia.",
        ict_vision="Ser referência em serviços públicos digitais confiáveis.",
        methodology=(
            "Participatory process based on the Guia de planejamento de TIC, with workshops, a needs "
            "inventory, and collective prioritization."
        ),
        organizational_strategies=(
            "Plano institucional, estratégia de governo digital e política de segurança."
        ),
        work_plan="Preparar, diagnosticar, planejar, deliberar e publicar o plano consolidado.",
        work_start=context.planning_start - timedelta(days=60),
        work_end=context.planning_start - timedelta(days=1),
        previous_plan_results="O plano anterior ampliou a disponibilidade dos serviços prioritários.",
        ict_organization="Unidade central de TIC com responsáveis pela arquitetura e pelos contratos.",
        execution_capacity="Equipe de infraestrutura disponível para implantar a redundância priorizada.",
        created_by=bruno,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="PLANNING-GUIDE",
        title="Guia de planejamento de TIC",
        description="Referência metodológica fictícia para as etapas de planejamento.",
        url="https://documentos.example.invalid/guia-ficticio-planejamento",
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="FOCO-VALOR",
        title="Entrega de valor público",
        description="Priorizar resultados mensuráveis para os cidadãos e as áreas usuárias.",
        source="Estratégia institucional",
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
        reference="CGTIC-DEMO-TRABALHO",
        **{**decision_values, "decided_on": foundation.work_start + timedelta(days=5)},
    )
    criterion = _checked(
        PlanningPriorityCriterion,
        foundation=foundation,
        code="CONTINUIDADE",
        name="Continuidade dos serviços",
        description="Contribuição para a disponibilidade dos serviços prioritários.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Coleta de necessidades 2026–2027",
        instructions="Descrever o problema, o resultado esperado e o alinhamento estratégico.",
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
        title="Ampliar a resiliência da plataforma de serviços",
        description="Reduzir pontos únicos de falha nos componentes críticos.",
        justification="Os exercícios de continuidade identificaram dependências frágeis.",
        expected_outcome="Serviços críticos com recuperação testada e medida.",
        alignment_rationale="Confiabilidade dos serviços digitais.",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=context.institutional_objective_version,
        rationale="A necessidade executa a continuidade prevista no objetivo OEI-01.",
        visibility=PlanningVisibility.PUBLIC,
    )
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        submit_need(need, katia)
    need = triage_need(need, bruno, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, bruno)
    score_need(need, bruno, {criterion.code: (5, "Serviço crítico de atendimento ao cidadão.")})
    campaign = consolidate_need_campaign(campaign, bruno)
    submit_inventory(foundation, bruno, approver)
    foundation = decide_inventory(foundation, approver, reference="CGTIC-DEMO-INVENTARIO", **decision_values)

    plan_revision = _checked(
        ICTPlanRevision,
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=context.planning_start,
        end_date=context.today + timedelta(days=185),
        next_review=context.today + timedelta(days=30),
        presentation="Planejamento consolidado voltado à confiabilidade dos serviços.",
        introduction="Revisão aprovada para executar a modernização do atendimento digital e desenvolver o iGovManager.",
        terms_and_abbreviations="TIC — Tecnologia da Informação e Comunicação.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=bruno,
    )
    objective = _checked(
        ICTStrategicObjective,
        code="DEMO-OBJ-01",
        unit=context.units["TIC"],
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
    )
    GovernanceDecision.objects.filter(reference="CGTIC-DEMO-2026-01").update(
        objective=objective,
    )
    objective_version = _checked(
        ICTStrategicObjectiveVersion,
        objective=objective,
        plan_revision=plan_revision,
        title="Ampliar a confiabilidade dos serviços digitais",
        description="Reduzir interrupções e melhorar a experiência dos usuários.",
        target_description="Alcançar disponibilidade consolidada de 99,9%.",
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
        contribution="Ampliar a disponibilidade dos serviços prioritários ao cidadão.",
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
        code="DEMO-META-01",
        title="Assegurar disponibilidade dos serviços prioritários",
        description="Eliminar pontos únicos de falha na plataforma de serviços.",
        target_description="Alcançar disponibilidade de 99,9%.",
        target_date=plan_revision.end_date,
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(commitment)
    tactical_objective = _checked(
        PlanningTacticalObjective,
        plan_revision=plan_revision,
        code="DEMO-OT-01",
        title="Plataforma de serviços resiliente",
        description="Remover as causas estruturais de interrupção dos serviços.",
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    operational_objective = _checked(
        PlanningOperationalObjective,
        plan_revision=plan_revision,
        code="DEMO-OO-01",
        title="Componentes críticos redundantes",
        description="Eliminar pontos únicos de falha na plataforma de serviços.",
        owner=bruno,
        tactical_objective=tactical_objective,
        visibility=PlanningVisibility.PUBLIC,
    )
    action = _checked(
        PlanningAction,
        plan_revision=plan_revision,
        operational_objective=operational_objective,
        code="DEMO-ACAO-01",
        estimated_person_days=20,
        execution_unit=context.units["TIC"],
        monitoring_method="Medição mensal de disponibilidade aprovada e avaliada pelo responsável pelo serviço.",
        handover_requirements="Responsável pelo serviço aceita suporte, conhecimento, níveis de serviço e exercício de recuperação.",
        title="Implantar redundância na plataforma de serviços",
        description="Distribuir componentes críticos e testar a recuperação do portal.",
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
        code="DEMO-PESSOAL-01",
        title="Capacitar a equipe em recuperação de serviços",
        competency_gap="Operação do ambiente redundante.",
        planned_response="Capacitação e exercício de recuperação da plataforma.",
        owner=bruno,
        due_date=context.today + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningBudgetItem,
        plan_revision=plan_revision,
        action=action,
        fiscal_year=(context.today.replace(day=1) - timedelta(days=1)).year,
        category="Infraestrutura",
        funding_source="Orçamento institucional",
        expense_nature="3.3.90.40",
        planned_amount=action.estimated_cost,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningCriticalSuccessFactor,
        plan_revision=plan_revision,
        title="Disponibilidade de equipe e recursos",
        description="Reservar capacidade técnica e orçamento para a implantação da redundância.",
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningRisk,
        plan_revision=plan_revision,
        action=action,
        code="DEMO-RISCO-01",
        linked_risk=context.risk,
        title="Atraso na implantação da redundância",
        description="Indisponibilidade de componentes pode comprometer o cronograma.",
        probability=3,
        impact=4,
        response=PlanningRiskResponse.MITIGATE,
        treatment="Antecipar a contratação e testar os componentes antes da implantação.",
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
        title="Plano de controles e continuidade",
        purpose="Avaliar controles internos e recuperação dos serviços.",
    )
    action.annex = annex
    action.visibility = "INTERNAL"
    action.save()
    action.governance_risks.add(context.risk)
    PlanningManagementCommitment.objects.create(
        plan_revision=plan_revision,
        action=action,
        continuity_plan=ContinuityPlan.objects.get(code="DEMO-PCN-01"),
        scope="Portal de Atendimento Digital",
        expected_result="Recuperação dentro dos limites de RTO e RPO",
        verification_method="Exercício de mesa e verificação das correções",
        resources="Equipe e orçamento alocados na ação",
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
    action = PlanningAction.objects.get(plan_revision=revision, code="DEMO-ACAO-01")
    objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=revision)
    commitment = PlanningIndicatorCommitment.objects.get(plan_revision=revision)
    budget = PlanningBudgetItem.objects.get(plan_revision=revision)
    risk = PlanningRisk.objects.get(plan_revision=revision)
    # Use the last closed month and reuse the contractual measurement: one source of truth.
    measurement = IndicatorMeasurement.objects.get(source_reference="MON-DEMO-001")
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
        narrative="Disponibilidade de 99,7%, abaixo da meta de 99,9%; redundância ainda em implantação.",
        deviation_reason="A redundância foi parcialmente entregue, mas ainda não se refletiu na medição aprovada.",
        updated_by=bruno,
    )
    _checked(
        PlanningActionUpdate,
        period=period,
        action=action,
        status="AT_RISK",
        progress_percent=62,
        narrative="Implantação parcial; conectividade do segundo nó pendente e recuperação acima do RTO.",
        updated_by=bruno,
    )
    set_planning_indicator_measurement(
        period,
        bruno,
        commitment=commitment,
        existing_measurement=measurement,
        narrative="Medição aprovada do contrato de nuvem, com glosa de R$ 500,00.",
    )
    _checked(
        PlanningBudgetExecution,
        period=period,
        budget_item=budget,
        committed_amount=Decimal("70000.00"),
        executed_amount=Decimal("40000.00"),
        narrative="Empenho e execução financeira da implantação da redundância no período.",
        updated_by=bruno,
    )
    _checked(
        PlanningRiskUpdate,
        period=period,
        risk=risk,
        status="TREATING",
        probability=3,
        impact=4,
        narrative="Autorização de conectividade pendente; fornecedor acionado para proteger o cronograma.",
        updated_by=bruno,
    )
    review = _checked(
        PlanningManagementReview,
        period=period,
        action=action,
        has_deviation=True,
        analysis="Disponibilidade abaixo da meta e recuperação parcial no exercício de continuidade.",
        disposition="CORRECT",
        rationale="Corrigir o escalonamento ao fornecedor e repetir o exercício.",
        updated_by=bruno,
    )
    task = Task.objects.get(project__code="DEMO-PRJ-01", title="Repetir o exercício de recuperação do portal")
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
        reference="CGTIC-DEMO-MON-01",
        decided_on=context.today,
        opinion="Resultados reconhecidos; implementar a correção e verificar RTO e RPO.",
        evidence_url="https://sei.example.invalid/decisoes/demo-monitoramento-01",
    )
