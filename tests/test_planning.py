from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlsplit

import pytest
from django.contrib import admin as django_admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.urls import resolve, reverse
from django.utils import timezone
from pypdf import PdfWriter

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    Notification,
    Role,
    RoleAssignment,
)
from governance.admin import ICTStrategicObjectiveAdmin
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
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningMode,
    PlanningMonitoringState,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedScore,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningPersonnelAction,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskResponse,
    PlanningScope,
    PlanningStrategicTheme,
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
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    ensure_cycle_update_scope,
    ensure_monitor_contributor,
    generate_plan_artifacts,
    initialize_cycle,
    monitoring_payload,
    open_need_campaign,
    register_legacy_plan,
    scoped_planning_cycles,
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
from governance.services.publication import (
    approve,
    prepare_draft,
    resource_payload,
    submit_for_review,
)
from governance.services.responsibilities import collect_open_responsibilities
from tests.test_frontend import Elements


def _future_year(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


def _blank_pdf(name: str = "documento.pdf", *, javascript: bool = False, encrypted: bool = False):
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    if javascript:
        writer.add_js("app.alert('conteudo ativo')")
    if encrypted:
        writer.encrypt("senha")
    writer.write(output)
    return SimpleUploadedFile(name, output.getvalue(), content_type="application/pdf")


def _decision(reference: str) -> dict:
    return {
        "outcome": PlanningDecisionOutcome.APPROVED,
        "reference": reference,
        "decided_on": timezone.localdate(),
        "opinion": "Aprovado após análise colegiada.",
        "evidence_url": f"https://atas.example.invalid/{reference.lower()}",
    }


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


def _cycle(*, mode: str, manager, approver, unit=None, suffix: str = "A") -> PlanningCycle:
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
        name=f"Comitê de planejamento {suffix}",
        mandate="Deliberar o planejamento de TIC.",
        chair=approver,
    )
    body.members.add(approver)
    cycle = PlanningCycle.objects.create(
        code=f"PLAN-{suffix}",
        title=f"Planejamento de TIC {suffix}",
        mode=mode,
        scope=PlanningScope.SELECTED_UNITS if unit else PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get_or_create(
            code="SISP", defaults={"name": "SISP — PETI/PDTI", "is_default": True}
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
    initialize_cycle(cycle, manager)
    cycle.plans.update(approval_body=body)
    return cycle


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
        title=f"Plano Estratégico Institucional de {cycle.code}",
        summary="Plano institucional usado como fonte da cascata estratégica.",
        issuer="Senior management",
        reference=f"PEI-{cycle.code}-R1",
        jurisdiction="Institucional",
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
                    "Ampliar a continuidade dos serviços institucionais"
                    if number == 1
                    else "Elevar a qualidade dos serviços institucionais"
                ),
                description=(
                    "Orientar capacidades institucionais resilientes e mensuráveis."
                    if number == 1
                    else "Orientar resultados institucionais confiáveis e verificáveis."
                ),
                expected_outcome=(
                    "Serviços prioritários com continuidade demonstrada."
                    if number == 1
                    else "Serviços prioritários com qualidade demonstrada."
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

    with pytest.raises(PermissionDenied, match="mover o planejamento"):
        ensure_cycle_update_scope(
            manager,
            cycle,
            requested_scope=PlanningScope.SELECTED_UNITS,
            requested_units=[other_unit],
            requested_owner=manager,
        )


def _approved_foundation(
    cycle: PlanningCycle,
    manager,
    approver,
    unit,
    *,
    institutional_objective_count: int = 1,
):
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Oficinas participativas e análise documental.",
        organizational_strategies="Institutional strategy e governo digital.",
        work_plan="Preparar, diagnosticar, planejar, deliberar e publicar.",
        preparation_visibility=PlanningVisibility.PUBLIC,
        work_start=today,
        work_end=today + timedelta(days=120),
        previous_plan_results="O plano anterior alcançou resultados parciais.",
        ict_organization="Unidade central de TIC.",
        execution_capacity="Capacidade dimensionada para as ações priorizadas.",
        diagnosis_visibility=PlanningVisibility.PUBLIC,
        created_by=manager,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="SISP",
        title="Guia SISP",
        description="Referência metodológica.",
        url="https://www.gov.br/governodigital/",
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="VALOR",
        title="Valor público",
        description="Priorizar resultados mensuráveis.",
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
        name="Valor público",
        description="Contribuição para os resultados institucionais.",
        weight=Decimal("100.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Coleta de necessidades",
        instructions="Descreva problema e resultado esperado.",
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
        title="Elevar a resiliência dos serviços",
        description="Eliminar pontos únicos de falha.",
        justification="Serviços críticos dependem de componentes sem redundância.",
        expected_outcome="Recuperação testada e mensurada.",
        alignment_rationale="Digital service reliability.",
        visibility=PlanningVisibility.PUBLIC,
    )
    for institutional_objective_version in institutional_revision.institutional_objective_versions.all():
        PlanningNeedAlignment.objects.create(
            need=need,
            institutional_objective_version=institutional_objective_version,
            rationale=(
                "A necessidade contribui diretamente para o resultado institucional "
                f"{institutional_objective_version.code}."
            ),
            visibility=PlanningVisibility.PUBLIC,
        )
    submit_need(need, manager)
    triage_need(need, manager, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, manager)
    score_need(need, manager, {criterion.code: (5, "Impacto institucional elevado.")})
    consolidate_need_campaign(campaign, manager)
    submit_inventory(foundation, manager, approver)
    decide_inventory(foundation, approver, **_decision("ATA-INVENTARIO"))
    foundation.refresh_from_db()
    need.refresh_from_db()
    assert foundation.state == PlanningFoundationState.READY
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
        presentation="Planejamento orientado a valor público.",
        introduction="O plano integra estratégia, ações, recursos e riscos.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=manager,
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
        title="Elevar a confiabilidade digital",
        description=("Descrição estratégica revisada." if changed else "Reduzir interrupções relevantes."),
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
        contribution="O OETIC transforma o resultado institucional em disponibilidade mensurável.",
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
            "name": "Disponibilidade",
            "description": "Disponibilidade consolidada dos serviços críticos.",
            "owner": manager,
            "objective": identity,
            "unit_of_measure": unit_of_measure,
            "management_level": IndicatorManagementLevel.STRATEGIC,
            "nature": IndicatorNature.OUTCOME,
            "direction": IndicatorDirection.AT_LEAST,
            "target_value": Decimal("99.9000"),
            "periodicity": revision.plan.cycle.monitoring_cadence,
            "calculation_method": "Minutos disponíveis divididos pelos minutos previstos.",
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
    if revision.plan.kind == ICTPlanKind.PETI:
        macro_goal = PlanningGoal.objects.create(
            plan_revision=revision,
            code=f"MACRO-{code}",
            title="Resultado estratégico",
            description="Capacidade institucional pretendida",
            target_description="Disponibilidade institucional",
            target_date=revision.end_date,
            owner=manager,
            strategic_objective=objective,
        )
        macro_goal.indicator_commitments.add(indicator)
        macro = PlanningAction.objects.create(
            plan_revision=revision,
            goal=macro_goal,
            code=f"MACRO-{code}",
            title="Elevar capacidade institucional",
            description="Escopo macro aprovado",
            owner=manager,
            planned_start=revision.start_date,
            planned_end=revision.end_date,
            estimated_cost=Decimal("100000.00"),
            preliminary_analysis="Catálogo e alternativas avaliados preliminarmente",
            monitoring_method="Avaliação anual pelo indicador institucional",
        )
        if revision.predecessor_id:
            macro.predecessor_action = revision.predecessor.planningactions.filter(code=macro.code).first()
            macro.save()
        PlanningBudgetItem.objects.create(
            plan_revision=revision,
            action=macro,
            fiscal_year=revision.start_date.year,
            category="Limite estratégico",
            funding_source="Orçamento institucional",
            planned_amount=Decimal("100000.00"),
        )
    return objective, indicator


def _tactical_content(revision, objective, indicator, need, manager):
    goal = PlanningGoal.objects.create(
        plan_revision=revision,
        code="META-001",
        title="Aumentar disponibilidade",
        description="Meta tática do período.",
        target_description="Atingir 99,9%.",
        target_date=revision.start_date + timedelta(days=120),
        owner=manager,
        strategic_objective=objective,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(indicator)
    action = PlanningAction.objects.create(
        execution_unit=need.unit,
        plan_revision=revision,
        goal=goal,
        code="ACAO-001",
        title="Implantar redundância",
        description="Eliminar pontos únicos de falha.",
        owner=manager,
        planned_start=revision.start_date,
        planned_end=revision.start_date + timedelta(days=100),
        estimated_cost=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
        estimated_person_days=Decimal("2"),
        monitoring_method="Acompanhamento mensal pela coordenação e avaliação do resultado em 90 dias.",
        handover_requirements="Responsável operacional confirma suporte, conhecimento, monitoramento e recuperação.",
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
        title="Capacitar equipe",
        competency_gap="Operação resiliente.",
        planned_response="Treinamento e exercício prático.",
        owner=manager,
        due_date=revision.start_date + timedelta(days=80),
        visibility=PlanningVisibility.PUBLIC,
    )
    budget = PlanningBudgetItem.objects.create(
        plan_revision=revision,
        action=action,
        fiscal_year=revision.start_date.year,
        category="Infraestrutura",
        funding_source="Institutional budget",
        planned_amount=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningCriticalSuccessFactor.objects.create(
        plan_revision=revision,
        title="Patrocínio executivo",
        description="Decisões tempestivas sobre recursos.",
        visibility=PlanningVisibility.PUBLIC,
    )
    risk = PlanningRisk.objects.create(
        plan_revision=revision,
        action=action,
        code="RISCO-001",
        title="Atraso na contratação",
        description="O processo pode exceder o prazo planejado.",
        probability=3,
        impact=3,
        risk_register_justification="Desvio restrito ao cronograma da ação, abaixo dos limites de escalada; acompanhamento no plano.",
        response=PlanningRiskResponse.MITIGATE,
        treatment="Antecipar estudos técnicos.",
        owner=manager,
        due_date=revision.start_date + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    from governance import models as assurance_models
    from governance.services import planning_assurance, planning_value

    assurance_models.PlanningResourceEnvelope.objects.get_or_create(
        plan_revision=revision,
        unit=need.unit,
        fiscal_year=revision.start_date.year,
        defaults={
            "available_budget": 100000,
            "available_person_days": 100,
            "operating_person_days": 20,
            "assumptions": "Capacidade e orçamento confirmados para a equipe",
        },
    )
    need.refresh_from_db()
    choice = assurance_models.PlanningSolutionOption.objects.create(
        demand=need.inventory_item,
        title="Sustentar capacidade atual",
        approach="NO_CHANGE",
        description="Capacidade existente atende ao horizonte",
        expected_benefit="Disponibilidade",
        risks="Adoção monitorada",
        person_days=2,
        assumptions="Comparação documentada de alternativas",
    )
    planning_value.select_option(
        revision.plan.cycle.owner,
        need.inventory_item,
        choice,
        "Alternativas avaliadas e situação atual selecionada",
    )
    assessment = planning_assurance.save_assessment(
        revision.plan.cycle.owner,
        assurance_models.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "demand": need.inventory_item,
            "option": choice,
            "requirements": "Disponibilidade institucional",
            "catalog_analysis": "Catálogo, iniciativas existentes e alternativas avaliados",
            "conclusion": "GAP",
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": "Análise concluída",
                    "evidence": "Evidência da equipe e área responsável",
                }
                for key in planning_assurance.DIMENSIONS
            },
        },
    )
    planning_assurance.complete_assessment(revision.plan.cycle.owner, assessment)
    return action, budget, risk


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
        methodology="Método",
        organizational_strategies="Estratégia",
        work_plan="Plano de trabalho",
        work_start=timezone.localdate(),
        work_end=timezone.localdate() + timedelta(days=30),
        created_by=manager,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campanha contextual",
        instructions="Instruções",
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
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    linked_service = Service.objects.create(
        name="Serviço vinculado ao objetivo",
        service_type="BUSINESS",
        description="Serviço usado para validar a imutabilidade do vínculo.",
        unit=unit,
    )
    objective.services.add(linked_service)
    action, _budget, _risk = _tactical_content(revision, objective, indicator, need, manager)
    goal = action.goal
    hash_with_indicator_mapping = _plan_content_hash(revision)
    goal.indicator_commitments.clear()
    assert _plan_content_hash(revision) != hash_with_indicator_mapping
    goal.indicator_commitments.add(indicator)
    restricted_action = PlanningAction.objects.create(
        execution_unit=need.unit,
        plan_revision=revision,
        goal=goal,
        code="ACAO-RESTRITA",
        estimated_person_days=1,
        monitoring_method="Monitoramento mensal reservado",
        handover_requirements="Aceite operacional documentado",
        title="Ação reservada",
        description="Detalhes reservados da ação.",
        owner=manager,
        planned_start=revision.start_date,
        planned_end=revision.start_date + timedelta(days=90),
        visibility=PlanningVisibility.RESTRICTED,
    )
    restricted_action.needs.add(need)
    PlanningStrategicTheme.objects.create(
        plan_revision=revision,
        code="SEGREDO",
        title="Tema que não pode sair no portal",
        description="CONTEUDO-RESTRITO-NAO-PUBLICAR",
        visibility=PlanningVisibility.RESTRICTED,
    )

    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-MINUTA"))
    revision.refresh_from_db()
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert len(revision.snapshot_sha256) == 64
    assert "CONTEUDO-RESTRITO-NAO-PUBLICAR" in str(revision.snapshot["restricted"])
    assert "CONTEUDO-RESTRITO-NAO-PUBLICAR" not in str(revision.snapshot["public"])
    assert revision.snapshot["restricted"]["indicators"]
    assert revision.snapshot["public"]["indicators"] == []
    assert all(goal["indicators"] for goal in revision.snapshot["public"]["goals"])
    client.force_login(editor)
    api_revision = client.get(f"/api/v1/governance/planning/plan-revisions/{revision.pk}/")
    assert api_revision.status_code == 200
    assert "CONTEUDO-RESTRITO-NAO-PUBLICAR" not in str(api_revision.json()["snapshot"])
    client.logout()
    client.force_login(editor)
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
        body = management_page.content.decode()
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
    with pytest.raises(ValidationError, match="imutáveis"):
        revision.presentation = "Tentativa de adulteração"
        revision.save()
    with pytest.raises(ValidationError, match="imutáveis"):
        with transaction.atomic():
            objective.services.clear()
    with pytest.raises(ValidationError, match="imutáveis"):
        score_need(need, manager, {"VALOR": (0, "Tentativa tardia")})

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
    assert "CONTEUDO-RESTRITO-NAO-PUBLICAR" not in detail.content.decode()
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
        upload=_blank_pdf("plano-assinado.pdf"),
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
        narrative="Execução provisória em andamento.",
        evidence_url="https://evidencias.example.invalid/execucao",
        updated_by=manager,
    )
    PlanningActionUpdate.objects.create(
        period=period,
        action=restricted_action,
        status=PlanningActionStatus.ACTIVE,
        progress_percent=10,
        narrative="ACOMPANHAMENTO-RESTRITO-NAO-EXIBIR",
        updated_by=manager,
    )
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    objective_update_api = client.post(
        f"/api/v1/governance/planning/periods/{period.pk}/update-objective/",
        {
            "objective_version": str(objective.pk),
            "status": "ACTIVE",
            "progress_percent": 25,
            "narrative": "Objetivo acompanhado no período.",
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
        narrative="Disponibilidade apurada no período.",
    )
    submit_monitoring_period(period, manager, approver)
    indicator_measurement.measurement.refresh_from_db()
    assert indicator_measurement.measurement.state == "REVIEW"
    assert not collect_open_responsibilities(
        approver,
        raw_domain="indicadores",
    )["tasks"]
    period.refresh_from_db()
    assert "ACOMPANHAMENTO-RESTRITO-NAO-EXIBIR" in str(period.snapshot["restricted"])
    assert "ACOMPANHAMENTO-RESTRITO-NAO-EXIBIR" not in str(period.snapshot["internal"])
    client.force_login(editor)
    monitoring_api = client.get(f"/api/v1/governance/planning/periods/{period.pk}/")
    assert monitoring_api.status_code == 200
    assert "ACOMPANHAMENTO-RESTRITO-NAO-EXIBIR" not in str(monitoring_api.json()["snapshot"])
    monitoring_page = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert monitoring_page.status_code == 200
    assert b"ACOMPANHAMENTO-RESTRITO-NAO-EXIBIR" not in monitoring_page.content
    decide_monitoring_period(period, approver, **_decision("ATA-MONITORAMENTO"))
    indicator_measurement.measurement.refresh_from_db()
    assert indicator_measurement.measurement.state == "APPROVED"
    period.refresh_from_db()
    assert period.state == "APPROVED"
    objective.objective.refresh_from_db()
    assert objective.objective.status == "ACTIVE"
    assert objective.objective.progress_percent == 25
    assert objective.objective.last_monitoring_period == period
    with pytest.raises(ValidationError, match="não aceita atualizações"):
        update.narrative = "Adulteração posterior"
        update.save()
    with pytest.raises(ValidationError, match="não aceita exclusões"):
        update.delete()

    remaining_periods = list(revision.monitoring_periods.order_by("period_start")[1:4])

    def fill_monitoring(candidate, *, status, progress):
        for monitored_action in (action, restricted_action):
            PlanningActionUpdate.objects.create(
                period=candidate,
                action=monitored_action,
                status=PlanningActionStatus.ACTIVE,
                progress_percent=progress,
                narrative="Atualização completa do período.",
                updated_by=manager,
            )
        PlanningObjectiveUpdate.objects.create(
            period=candidate,
            objective_version=objective,
            status=status,
            progress_percent=progress,
            narrative="Atualização cronológica do objetivo.",
            updated_by=manager,
        )
        set_planning_indicator_measurement(
            candidate,
            manager,
            commitment=indicator,
            actual_value=Decimal("99.8000"),
            narrative="Atualização completa do indicador.",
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

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager)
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


@pytest.mark.django_db
def test_separate_flow_requires_peti_and_invalidates_dependent_pdti(client, unit, user_factory):
    manager = user_factory(superuser=True, username="separate.manager")
    approver = user_factory(superuser=True, username="separate.approver")
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        suffix="SEPARATE",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    peti = cycle.plans.get(kind=ICTPlanKind.PETI)
    pdti = cycle.plans.get(kind=ICTPlanKind.PDTI)
    peti_v1 = _revision(peti, foundation, manager)
    objective_v1, indicator_v1 = _strategic_content(peti_v1, manager)

    with pytest.raises(ValidationError, match="deve estar aprovado"):
        _revision(pdti, foundation, manager, strategic=peti_v1)

    submit_plan_revision(peti_v1, manager, approver)
    _approve_plan(peti_v1, approver, **_decision("ATA-PETI-1"))
    peti_v1.refresh_from_db()
    pdti_v1 = _revision(pdti, foundation, manager, strategic=peti_v1)
    _tactical_content(pdti_v1, objective_v1, indicator_v1, need, manager)
    submit_plan_revision(pdti_v1, manager, approver)
    _approve_plan(pdti_v1, approver, **_decision("ATA-PDTI-1"))
    pdti.refresh_from_db()
    assert pdti.current_revision == pdti_v1

    peti_v2 = _revision(peti, foundation, manager, predecessor=peti_v1)
    objective_v2, indicator_v2 = _strategic_content(peti_v2, manager, changed=True)
    duplicate_code_objective = ICTStrategicObjective.objects.create(
        code=objective_v2.code,
        unit=unit,
    )
    duplicate_code_objective_version = ICTStrategicObjectiveVersion.objects.create(
        objective=duplicate_code_objective,
        plan_revision=peti_v2,
        title="Objetivo homônimo de outra unidade",
        description="Comprova que o realinhamento usa a identidade do objetivo.",
        target_description="Preservar o vínculo com o objetivo canônico correto.",
        start_date=peti_v2.start_date,
        target_date=peti_v2.end_date,
        owner=manager,
        visibility=PlanningVisibility.PUBLIC,
    )
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=duplicate_code_objective_version,
        institutional_objective_version=(
            objective_v2.institutional_alignments.get().institutional_objective_version
        ),
        contribution="O objetivo homônimo mantém alinhamento institucional próprio.",
        visibility=PlanningVisibility.PUBLIC,
    )
    duplicate_code_indicator = PerformanceIndicator.objects.create(
        code=indicator_v2.indicator.code,
        name="Indicador homônimo de outra unidade",
        description="Comprova que o realinhamento usa a identidade canônica.",
        unit=unit,
        owner=manager,
        objective=duplicate_code_objective,
        unit_of_measure=indicator_v2.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Cálculo do indicador homônimo.",
    )
    duplicate_code_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=peti_v2,
        objective=duplicate_code_objective_version,
        indicator=duplicate_code_indicator,
        target_value=Decimal("95"),
        target_date=peti_v2.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    pdti_v2 = _revision(
        pdti,
        foundation,
        manager,
        strategic=peti_v1,
        predecessor=pdti_v1,
    )
    goal_v2, indicator_for_goal = objective_v1, indicator_v1
    _tactical_content(pdti_v2, goal_v2, indicator_for_goal, need, manager)
    pdti_indicator = PerformanceIndicator.objects.create(
        code="IND-PDTI-LOCAL",
        name="Indicador tático próprio do PDTI",
        description="Indicador usado para validar a revisão anual do PDTI.",
        unit=unit,
        owner=manager,
        objective=objective_v1.objective,
        unit_of_measure=indicator_v1.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.TACTICAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Percentual de execução tática.",
    )
    pdti_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=pdti_v2,
        objective=objective_v1,
        indicator=pdti_indicator,
        target_value=Decimal("85"),
        target_date=pdti_v2.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    pdti_v2.presentation = "Planejamento tático revisado para o novo período."
    pdti_v2.save()
    submit_plan_revision(pdti_v2, manager, approver)
    pdti_v2.refresh_from_db()
    assert pdti_v2.state == ICTPlanRevisionState.APPRAISAL

    submit_plan_revision(peti_v2, manager, approver)
    _approve_plan(peti_v2, approver, **_decision("ATA-PETI-2"))
    pdti.refresh_from_db()
    pdti_v1.refresh_from_db()
    pdti_v2.refresh_from_db()
    retargeted_goal = PlanningGoal.objects.get(plan_revision=pdti_v2, code="META-001")
    assert pdti.current_revision is None
    assert pdti_v1.state == ICTPlanRevisionState.SUPERSEDED
    assert pdti_v2.state == ICTPlanRevisionState.RETURNED
    assert pdti_v2.strategic_plan_revision == peti_v2
    assert retargeted_goal.strategic_objective == objective_v2
    assert list(retargeted_goal.indicator_commitments.all()) == [indicator_v2]
    assert duplicate_code_commitment not in retargeted_goal.indicator_commitments.all()
    pdti_commitment.refresh_from_db()
    assert pdti_commitment.objective == objective_v2
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {"tab": "plan", "section": "strategy"},
    )
    assert strategy_page.status_code == 200
    assert (
        reverse(
            "management:planning-content-create",
            args=["indicator", pdti_v2.pk],
        )
        in strategy_page.content.decode()
    )

    submit_plan_revision(pdti_v2, manager, approver)
    _approve_plan(pdti_v2, approver, **_decision("ATA-PDTI-2"))
    pdti.refresh_from_db()
    peti_v2.refresh_from_db()
    assert pdti.current_revision == pdti_v2

    peti_v3 = _revision(peti, foundation, manager, predecessor=peti_v2)
    objective_v3, indicator_v3 = _strategic_content(
        peti_v3,
        manager,
        changed=True,
        code="OBJ-NOVO",
    )
    pdti_v3 = _revision(
        pdti,
        foundation,
        manager,
        strategic=peti_v2,
        predecessor=pdti_v2,
    )
    _tactical_content(pdti_v3, objective_v2, indicator_v2, need, manager)

    submit_plan_revision(peti_v3, manager, approver)
    _approve_plan(peti_v3, approver, **_decision("ATA-PETI-3"))
    peti_v3.refresh_from_db()
    pdti_v3.refresh_from_db()
    stale_goal = PlanningGoal.objects.get(plan_revision=pdti_v3, code="META-001")
    assert pdti_v3.strategic_plan_revision == peti_v2
    assert stale_goal.strategic_objective == objective_v2
    assert list(stale_goal.indicator_commitments.all()) == [indicator_v2]

    pdti_v3.strategic_plan_revision = peti_v3
    pdti_v3.save()
    with pytest.raises(ValidationError, match="objetivo estratégico de TI inválido"):
        submit_plan_revision(pdti_v3, manager, approver)


@pytest.mark.django_db
def test_annual_clone_preserves_pdti_commitment_to_peti_objective(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="pdti.clone.manager")
    approver = user_factory(superuser=True, username="pdti.clone.approver")
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        suffix="PDTI-CLONE",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    peti = cycle.plans.get(kind=ICTPlanKind.PETI)
    peti_revision = _revision(peti, foundation, manager)
    objective, strategic_commitment = _strategic_content(peti_revision, manager)
    submit_plan_revision(peti_revision, manager, approver)
    _approve_plan(peti_revision, approver, **_decision("ATA-PETI-CLONE"))
    peti_revision.refresh_from_db()

    pdti = cycle.plans.get(kind=ICTPlanKind.PDTI)
    pdti_revision = _revision(
        pdti,
        foundation,
        manager,
        strategic=peti_revision,
    )
    _tactical_content(
        pdti_revision,
        objective,
        strategic_commitment,
        need,
        manager,
    )
    pdti_indicator = PerformanceIndicator.objects.create(
        code="IND-PDTI-CLONE",
        name="Indicador tático clonado",
        description="Indicador usado para validar a revisão anual do PDTI.",
        unit=unit,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=strategic_commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.TACTICAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Percentual de execução tática.",
    )
    PlanningIndicatorCommitment.objects.create(
        plan_revision=pdti_revision,
        objective=objective,
        indicator=pdti_indicator,
        target_value=Decimal("85"),
        target_date=pdti_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    submit_plan_revision(pdti_revision, manager, approver)
    _approve_plan(pdti_revision, approver, **_decision("ATA-PDTI-CLONE"))

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager)
    cloned_pdti = next(item for item in cloned_revisions if item.plan.kind == ICTPlanKind.PDTI)
    cloned_pdti_commitment = PlanningIndicatorCommitment.objects.get(
        plan_revision=cloned_pdti,
        indicator=pdti_indicator,
    )
    assert cloned_foundation.predecessor == foundation
    assert cloned_pdti.predecessor == pdti_revision
    assert cloned_pdti.strategic_plan_revision == peti_revision
    assert cloned_pdti_commitment.objective == objective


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
        contribution="O OETIC também converte qualidade institucional em resultado mensurável.",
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
        title="Plano institucional externo ao ciclo",
        summary="Fonte institucional não selecionada.",
        issuer="Senior management",
        reference="PEI-EXTERNO-MULTI-R1",
        jurisdiction="Institucional",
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
        title="Resultado institucional externo",
        description="Objetivo que não fundamenta este ciclo.",
        expected_outcome="Resultado externo demonstrado.",
    )
    submit_guiding_document_revision(external_revision, manager, approver)
    approve_guiding_document_revision(external_revision, approver)

    with pytest.raises(ValidationError, match="documento selecionado para o ciclo|inventário consolidado"):
        ICTObjectiveAlignment.objects.create(
            ict_objective_version=objective,
            institutional_objective_version=external_objective,
            contribution="Contribuição externa indevida.",
        )

    unsubmitted_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        code="NEC-EXTERNA",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Necessidade com tentativa de vínculo externo",
        description="Necessidade mantida em rascunho.",
        justification="Validar o limite do contexto estratégico.",
        expected_outcome="Vínculo externo rejeitado.",
    )
    with pytest.raises(ValidationError, match="documento selecionado para o ciclo|inventário consolidado"):
        PlanningNeedAlignment.objects.create(
            need=unsubmitted_need,
            institutional_objective_version=external_objective,
            rationale="Justificativa externa indevida.",
        )

    _tactical_content(revision, objective, indicator, need, manager)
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
        indicator,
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
        title=f"{previous_institutional_revision.title} — revisão 2",
        summary="Revisão da estratégia institucional.",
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
    current_objective.title = "Ampliar a continuidade e a qualidade institucional"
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
    with pytest.raises(ValidationError, match="Realinhamento estratégico pendente"):
        submit_plan_revision(stale_revision, manager, approver)
    stale_revision.delete()

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager)
    cloned_source = PlanningGuidingDocument.objects.get(foundation=cloned_foundation)
    cloned_objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=cloned_revisions[0])
    assert cloned_source.document_revision == current_revision
    assert cloned_objective.institutional_alignments.get().institutional_objective_version == (
        current_objective
    )


@pytest.mark.django_db
@pytest.mark.parametrize("scope", [PlanningScope.SELECTED_UNITS, PlanningScope.INSTITUTIONAL])
def test_contributor_updates_owned_monitoring_item_without_monitor_role(client, unit, user_factory, scope):
    manager = user_factory(superuser=True, username="monitoring.manager")
    approver = user_factory(superuser=True, username="monitoring.approver")
    contributor_role = AccessRole.objects.create(
        code="PLANNING_MONITOR_CONTRIB_TEST",
        name="Contribuidor de acompanhamento",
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
        indicator,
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
    assert update_url in detail.content.decode()
    assert "Fechar período e submeter" not in detail.content.decode()

    response = client.post(
        update_url,
        {
            "action": str(action.pk),
            "status": PlanningActionStatus.ACTIVE,
            "progress_percent": 20,
            "narrative": "Atualização registrada pelo responsável.",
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
            title=f"Definição {number}",
            description=f"Descrição {number}",
            target_description=f"Resultado {number}",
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
            presentation="Definição futura.",
            introduction="Definição futura.",
            created_by=manager,
        ),
        title="Definição futura",
        description="Ainda não vigente.",
        target_description="Resultado futuro.",
        start_date=start + timedelta(days=100),
        target_date=start + timedelta(days=150),
        owner=manager,
    )
    process = ITProcess.objects.create(
        code="PRC-CATALOGO-FUTURO",
        name="Processo ligado a objetivo futuro",
        description="Processo usado na resolução do catálogo.",
        purpose="Validar objetivos ainda não vigentes.",
        category=ReferenceValue.objects.get(
            kind=ReferenceValueKind.PROCESS_CATEGORY,
            code="OPERATION",
        ),
        unit=unit,
        owner=manager,
        inputs="Entradas.",
        outputs="Saídas.",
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
    assert upcoming_identity.code in process_response.content.decode()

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
        title="Rascunho invisível",
        description="Rascunho.",
        target_description="Rascunho.",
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
    versions_url = "/api/v1/governance/planning/ict-objective-versions/"
    # Existing identities must be in the catalog with a previously approved
    # definition before they can be reused in a new plan revision.
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    approved_revision = _revision(plan, foundation, manager)
    existing_identity = ICTStrategicObjective.objects.create(
        code="API-EXISTENTE",
        unit=unit,
    )
    ICTStrategicObjectiveVersion.objects.create(
        objective=existing_identity,
        plan_revision=approved_revision,
        title="Objetivo incorporável",
        description="Definição aprovada na revisão anterior.",
        target_description="Resultado aprovado.",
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
            "title": "Objetivo incorporado",
            "description": "Definição formal incorporada.",
            "target_description": "Resultado formal.",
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
            "title": "Objetivo criado pela API",
            "description": "Definição versionada.",
            "target_description": "Resultado esperado.",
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
    version.objective.code = "API-ALTERADO"
    with pytest.raises(ValidationError, match="imutáveis"):
        version.objective.save()

    immutable = client.patch(
        f"{versions_url}{version.pk}/",
        {"new_code": "API-ALTERADO"},
        content_type="application/json",
    )
    assert immutable.status_code == 400
    assert (
        client.post(
            "/api/v1/governance/planning/ict-objectives/",
            {},
        ).status_code
        == 405
    )
    assert client.get("/api/v1/governance/objectives/").status_code == 404
    assert client.get("/management/governance/objectives/").status_code == 404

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
        _tactical_content(revision, objective, indicator, need, manager)
        return revision

    first = complete_revision("OVERLAP-1")
    second = complete_revision("OVERLAP-2")
    submit_plan_revision(first, manager, approver)
    submit_plan_revision(second, manager, approver)
    _approve_plan(first, approver, **_decision("ATA-OVERLAP-1"))

    with pytest.raises(ValidationError, match="vigência sobreposta"):
        _approve_plan(second, approver, **_decision("ATA-OVERLAP-2"))
    second.refresh_from_db()
    assert second.state == ICTPlanRevisionState.APPRAISAL
    assert not second.decisions.exists()

    third = complete_revision("OVERLAP-3")
    with pytest.raises(ValidationError, match="vigência sobreposta"):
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
    api_response = client.get("/api/v1/governance/planning/")
    assert api_response.status_code == 200
    assert str(cycle.pk) not in {item["id"] for item in api_response.json()["results"]}
    html_response = client.get(reverse("management:planning-list"))
    assert html_response.status_code == 200
    assert cycle.code not in html_response.content.decode()


@pytest.mark.django_db
def test_cycle_owner_must_be_able_to_manage_the_scope(user_factory):
    manager_role = AccessRole.objects.create(
        code="PLANNING_OWNER_VALIDATION_TEST",
        name="Gestor de planejamento para validação do responsável",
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
        name="Comitê para validação do responsável",
        mandate="Deliberar.",
        chair=approver,
    )
    cycle = PlanningCycle.objects.create(
        code="OWNER-VALIDATION",
        title="Validação do responsável",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get_or_create(
            code="SISP", defaults={"name": "SISP — PETI/PDTI", "is_default": True}
        )[0],
        owner=owner_without_capability,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=creator,
    )

    with pytest.raises(ValidationError, match="responsável deve possuir"):
        initialize_cycle(cycle, creator)
    assert not cycle.team_memberships.exists()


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
        methodology="Método",
        organizational_strategies="Estratégia",
        work_plan="Plano de trabalho",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campanha com validação de estado",
        instructions="Contribua durante a coleta.",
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
        title="Necessidade pendente",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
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
            "title": "Necessidade tardia",
            "description": "Descrição",
            "justification": "Justificativa",
            "expected_outcome": "Resultado",
            "alignment_rationale": "",
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert response.status_code == 200
    assert "A campanha não está aberta" in response.content.decode()
    assert list(campaign.needs.values_list("code", flat=True)) == ["PENDING"]


@pytest.mark.django_db
def test_selected_unit_contribution_requires_capability_team_and_unit(client, unit, other_unit, user_factory):
    manager = user_factory(superuser=True, username="scope.manager")
    approver = user_factory(superuser=True, username="scope.approver")
    contributor_role = AccessRole.objects.create(
        code="PLANNING_CONTRIBUTOR_TEST",
        name="Contribuidor de planejamento",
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
        methodology="Método",
        organizational_strategies="Estratégia",
        work_plan="Plano de trabalho",
        work_start=timezone.localdate(),
        work_end=timezone.localdate() + timedelta(days=30),
        created_by=manager,
    )
    preparation_reference = PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="REF",
        title="Referência",
        visibility=PlanningVisibility.RESTRICTED,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="PRI",
        title="Princípio",
        description="Descrição",
        source="Fonte",
    )
    _institutional_revision, institutional_objective_version = _institutional_context(
        foundation, manager, approver
    )
    submit_work_plan(foundation, manager, approver)
    decide_work_plan(foundation, approver, **_decision("ATA-ESCOPO"))
    with pytest.raises(ValidationError, match="preparação já foi aprovada"):
        preparation_reference.delete()
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campanha por unidade",
        instructions="Contribuição autorizada.",
        starts_on=timezone.localdate(),
        ends_on=timezone.localdate() + timedelta(days=10),
        created_by=manager,
    )
    open_need_campaign(campaign, manager)
    own_service = Service.objects.create(
        name="Serviço da unidade autorizada",
        service_type="BUSINESS",
        description="Serviço visível ao contribuidor.",
        unit=unit,
    )
    outside_service = Service.objects.create(
        name="Serviço de outra unidade",
        service_type="BUSINESS",
        description="Serviço fora do escopo do contribuidor.",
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
        "/api/v1/governance/planning/needs/",
        {
            "campaign": str(campaign.pk),
            "code": "CROSS-SCOPE",
            "unit": str(unit.pk),
            "category": PlanningNeedCategory.INFORMATION,
            "title": "Vínculo fora do escopo",
            "description": "Descrição",
            "justification": "Justificativa",
            "expected_outcome": "Resultado",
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
        title="Necessidade da unidade",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=institutional_objective_version,
        rationale="A necessidade da unidade contribui para o OEI selecionado.",
    )
    submit_need(need, contributor)
    need.refresh_from_db()
    assert need.state == PlanningNeedState.SUBMITTED
    with pytest.raises(PermissionDenied):
        submit_need(need, outsider)
    client.force_login(reader)
    listed_cycles = client.get("/api/v1/governance/planning/")
    assert listed_cycles.status_code == 200
    assert str(cycle.pk) in {item["id"] for item in listed_cycles.json()["results"]}
    restricted_references = client.get("/api/v1/governance/planning/references/")
    assert restricted_references.status_code == 200
    assert not restricted_references.json()["results"]
    delete_need = client.delete(f"/api/v1/governance/planning/needs/{need.pk}/")
    assert delete_need.status_code == 403
    assert PlanningNeed.objects.filter(pk=need.pk).exists()
    with pytest.raises(ValidationError, match="histórico de decisão"):
        need.delete()


@pytest.mark.django_db
def test_team_membership_cannot_be_moved_between_cycles(client, user_factory):
    owner = user_factory(superuser=True, username="immutable.owner")
    approver = user_factory(superuser=True, username="immutable.approver")
    manager_role = AccessRole.objects.create(
        code="PLANNING_MANAGER_IMMUTABLE_TEST",
        name="Gestor de planejamento para teste",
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
        f"/api/v1/governance/planning/team/{membership.pk}/",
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
        methodology="Método",
        organizational_strategies="Estratégia",
        work_plan="Plano de trabalho",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    criterion = PlanningPriorityCriterion.objects.create(
        foundation=foundation,
        code="VALOR",
        name="Valor",
        description="Valor institucional.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campanha encerrada",
        instructions="Priorizar necessidades.",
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
        title="Maior pontuação",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
        state=PlanningNeedState.ACCEPTED,
    )
    manual_need = PlanningNeed.objects.create(
        campaign=campaign,
        code="MANUAL",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Posição reservada",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
        state=PlanningNeedState.ACCEPTED,
        manual_rank=1,
        rank_override_reason="Priorização deliberada.",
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
        presentation="Plano aprovado antes da adoção do GovTIC.",
        introduction="Registro histórico sem estrutura retroativa.",
        reference="ATA-HISTORICA",
        decided_on=start,
        opinion="Decisão histórica registrada.",
        decision_evidence_url="https://atas.example.invalid/historica",
        signed_upload=_blank_pdf("plano-historico.pdf"),
        public=True,
    )
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert not revision.monitoring_periods.exists()
    assert revision.artifacts.get().kind == PlanningArtifactKind.SIGNED_PUBLIC
    with pytest.raises(ValidationError, match="imutáveis"):
        revision.introduction = "Alteração indevida"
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
    peti = cycle.plans.get(kind=ICTPlanKind.PETI)
    revision = _revision(peti, foundation, manager)
    objective, commitment = _strategic_content(revision, manager)
    commitment.target_value = Decimal("99.0000")
    commitment.visibility = PlanningVisibility.RESTRICTED
    commitment.save()

    wrong_cadence = PerformanceIndicator.objects.create(
        code="IND-WRONG-CADENCE",
        name="Indicador com cadência incompatível",
        description="Não pode ser vinculado ao ciclo.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Cálculo mensal.",
    )
    with pytest.raises(ValidationError, match="periodicidade"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_cadence,
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    wrong_level = PerformanceIndicator.objects.create(
        code="IND-WRONG-LEVEL",
        name="Indicador operacional no PETI",
        description="Nível incompatível.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Cálculo.",
    )
    with pytest.raises(ValidationError, match="plano estratégico de TI aceita somente"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_level,
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    supplier = Supplier.objects.create(legal_name="Fornecedor do indicador restrito")
    contract = Contract.objects.create(
        number="77",
        year=2026,
        object="Serviço medido no planejamento",
        supplier=supplier,
        unit=unit,
    )
    contract_indicator = PerformanceIndicator.objects.create(
        code="IND-CONTRACT-RESTRICTED",
        name="Indicador contratual restrito",
        description="Indicador usado para validar consumidores do acompanhamento.",
        unit=unit,
        owner=manager,
        contract=contract,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.INPUT,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Cálculo contratual consolidado.",
    )
    contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=objective,
        indicator=contract_indicator,
        target_value=Decimal("95"),
        target_date=revision.end_date,
        visibility=PlanningVisibility.RESTRICTED,
    )

    accepted_hash = commitment.definition_hash
    accepted_name = commitment.indicator.name
    manager.first_name = "Gestora"
    manager.last_name = "Renomeada"
    manager.save(update_fields=["first_name", "last_name"])
    commitment.indicator.name = "Nome alterado apenas em memória"
    commitment.indicator.active = False
    commitment.indicator.save(update_fields=["active"])
    commitment.indicator.refresh_from_db()
    commitment.refresh_from_db()
    assert commitment.indicator.name == accepted_name
    assert commitment.indicator.definition_hash == accepted_hash
    assert not commitment.definition_stale

    commitment.indicator.active = True
    commitment.indicator.description = "Definição canônica revisada pelo gestor de indicadores."
    commitment.indicator.save()
    commitment.refresh_from_db()
    assert commitment.definition_stale
    assert commitment.definition_hash == accepted_hash
    with pytest.raises(ValidationError, match="Aceite a definição atual"):
        submit_plan_revision(revision, manager, approver)
    sync_indicator_commitment(commitment, manager)
    commitment.refresh_from_db()
    assert not commitment.definition_stale
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {"tab": "plan", "section": "strategy"},
    )
    strategy_body = strategy_page.content.decode()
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
        reverse(
            "management:planning-content-edit",
            args=["indicator", revision.pk, commitment.pk],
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

    pdti = cycle.plans.get(kind=ICTPlanKind.PDTI)
    pdti_revision = _revision(
        pdti,
        foundation,
        manager,
        strategic=revision,
    )
    with pytest.raises(ValidationError, match="plano tático de TI"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=pdti_revision,
            objective=objective,
            indicator=commitment.indicator,
            target_value=Decimal("99"),
            target_date=pdti_revision.end_date,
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
        narrative="Medição central reutilizada.",
    )
    contract_link = set_planning_indicator_measurement(
        period,
        manager,
        commitment=contract_commitment,
        actual_value=Decimal("96"),
        narrative="Medição contratual restrita.",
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
        reference_month=period.period_end.replace(day=1),
        prepared_by=manager,
        summary="Fiscalização baseada no acompanhamento restrito.",
        gross_amount=Decimal("1000"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    contract_review.measurements.add(contract_link.measurement)
    with pytest.raises(ValidationError, match="fora do escopo visível"):
        submit_contract_review(contract_review, manager, contract_reviewer)
    submit_contract_review(contract_review, manager, approver)
    with pytest.raises(ValidationError, match="fora do escopo visível"):
        reassign_contract_review(
            contract_review,
            manager,
            contract_reviewer,
            reason="Redistribuição sem acesso ao conteúdo restrito.",
        )
    with pytest.raises(ValidationError, match="permissão para reatribuir"):
        reassign_contract_review(
            contract_review,
            restricted_blind_admin,
            backup_approver,
            reason="Administrador sem acesso ao conteúdo restrito.",
        )
    approve_contract_review(contract_review, approver)
    client.force_login(contract_reviewer)
    assert client.get(f"/api/v1/contract-performance-reviews/{contract_review.pk}/").status_code == 404
    contract_page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert contract_page.status_code == 200
    assert contract_review.pk not in {item.pk for item in contract_page.context["performance_reviews"]}
    with pytest.raises(ValidationError, match="ao menos uma medição aprovada"):
        resource_payload(commitment.indicator)
    accepted_monitoring = monitoring_payload(period)
    commitment.indicator.code = "IND-CANONICAL-RENAMED"
    commitment.indicator.save(update_fields=["code"])
    assert monitoring_payload(period) == accepted_monitoring
    assert accepted_monitoring["indicators"][0]["code"] == "IND-001"
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    monitoring_page = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert monitoring_page.status_code == 200
    assert "IND-001" in monitoring_page.content.decode()
    assert "IND-CANONICAL-RENAMED" not in monitoring_page.content.decode()
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {"tab": "plan", "section": "strategy", "revision": revision.pk},
    )
    assert strategy_page.status_code == 200
    assert "IND-001" in strategy_page.content.decode()
    assert "IND-CANONICAL-RENAMED" not in strategy_page.content.decode()

    provisional_period = revision.monitoring_periods.order_by("period_start")[1]
    provisional_link = set_planning_indicator_measurement(
        provisional_period,
        manager,
        commitment=commitment,
        actual_value=Decimal("98.5000"),
        source_reference="RESTRICTED-PLANNING-SOURCE",
        narrative="Medição provisória que será cancelada.",
    )
    with pytest.raises(ValidationError, match="originadas no planejamento"):
        submit_individual_measurement(
            provisional_link.measurement,
            manager,
            approver,
        )
    edit_response = client.get(
        reverse(
            "management:planning-monitoring-update-edit",
            args=[provisional_period.pk, "indicator", provisional_link.pk],
        )
    )
    assert edit_response.status_code == 200
    assert edit_response.context["form"].fields["commitment"].disabled
    indicator_page = client.get(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id in {item.pk for item in indicator_page.context["measurements"]}
    assert commitment.pk in {item.pk for item in indicator_page.context["commitments"]}

    client.force_login(outsider)
    assert (
        client.get(f"/api/v1/governance/measurements/{provisional_link.measurement_id}/").status_code == 404
    )
    indicator_page = client.get(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id not in {item.pk for item in indicator_page.context["measurements"]}
    assert not list(indicator_page.context["commitments"])
    indicator_list = client.get(reverse("management:indicator-list"))
    listed_indicator = next(
        item for item in indicator_list.context["page"] if item.pk == commitment.indicator_id
    )
    assert listed_indicator.dashboard_actual is None
    assert listed_indicator.dashboard_result == "NO_DATA"

    second_revision = _revision(
        peti,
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
        target_value=Decimal("99.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    broadened_contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=second_revision,
        objective=second_objective,
        indicator=contract_indicator,
        target_value=Decimal("95.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    with pytest.raises(ValidationError, match="compromisso.*imutável"):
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
        name="Contribuidor sem acesso restrito",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    RoleAssignment.objects.create(
        user=outsider,
        role=contributor_role,
        unit=unit,
    )
    forbidden_edit = client.get(
        reverse(
            "management:planning-monitoring-update-edit",
            args=[provisional_period.pk, "indicator", provisional_link.pk],
        )
    )
    assert forbidden_edit.status_code == 403
    commitment.indicator.owner = outsider
    commitment.indicator.save(update_fields=["owner"])
    matching_period = second_revision.monitoring_periods.get(
        period_start=period.period_start,
        period_end=period.period_end,
    )
    with pytest.raises(ValidationError, match="ampliar a visibilidade"):
        set_planning_indicator_measurement(
            matching_period,
            manager,
            commitment=broadened_contract_commitment,
            existing_measurement=contract_link.measurement,
        )
    with pytest.raises(PermissionDenied, match="fora do seu escopo"):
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
    with pytest.raises(ValidationError, match="conteúdo ativo"):
        inspect_safe_pdf(_blank_pdf(javascript=True), document_label="ata")
    with pytest.raises(ValidationError, match="criptografado"):
        inspect_safe_pdf(_blank_pdf(encrypted=True), document_label="ata")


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
    identity = ICTStrategicObjective.objects.create(code="SEM-PLANO", unit=unit)

    definition = ICTStrategicObjectiveVersion(
        objective=identity,
        title="Objetivo apócrifo",
        description="Definição sem revisão de plano.",
        target_description="Resultado sem plano.",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=manager,
    )
    with pytest.raises(ValidationError, match="revisão de plano"):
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
def test_pdti_realignment_preserves_links_and_skips_unproven_legacy_carry(
    unit, user_factory, missing_macro, monkeypatch
):
    from governance.services.planning import _retarget_dependent_pdti

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="RETARGET")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    peti = cycle.plans.get(kind=ICTPlanKind.PETI)
    pdti = cycle.plans.get(kind=ICTPlanKind.PDTI)
    peti_v1 = _revision(peti, foundation, manager)
    objective_v1, indicator_v1 = _strategic_content(peti_v1, manager)
    submit_plan_revision(peti_v1, manager, approver)
    _approve_plan(peti_v1, approver, **_decision("PETI-RETARGET"))
    peti_v1.refresh_from_db()
    pdti_v1 = _revision(pdti, foundation, manager, strategic=peti_v1)
    _tactical_content(pdti_v1, objective_v1, indicator_v1, need, manager)
    # An imported legacy approval has no committee/final decision pair.
    ICTPlanRevision.objects.filter(pk=pdti_v1.pk).update(state=ICTPlanRevisionState.APPROVED)
    pdti_v1.refresh_from_db()
    pdti_v2 = _revision(pdti, foundation, manager, strategic=peti_v1, predecessor=pdti_v1)
    action, _, _ = _tactical_content(pdti_v2, objective_v1, indicator_v1, need, manager)
    old_macro_id = action.strategic_action_id
    assert old_macro_id is not None
    peti_v2 = _revision(peti, foundation, manager, predecessor=peti_v1)
    _strategic_content(peti_v2, manager)
    macro = peti_v2.planningactions.get()
    if missing_macro:
        PlanningAction.objects.filter(pk=macro.pk).update(predecessor_action=None)
    # Isolate approval evidence eligibility from the content equivalence calculation.
    ICTPlanRevision.objects.filter(pk=pdti_v1.pk).update(content_hash="a" * 64)
    hash_calls = []

    def unchanged_content(item):
        hash_calls.append(item.pk)
        return "a" * 64

    monkeypatch.setattr("governance.services.planning._plan_content_hash", unchanged_content)

    ICTPlanRevision.objects.filter(pk=peti_v1.pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=peti_v2.pk).update(state=ICTPlanRevisionState.APPROVED)
    peti_v2.refresh_from_db()
    _retarget_dependent_pdti(peti_v2, manager, carry_unchanged=not missing_macro)

    pdti_v2.refresh_from_db()
    action.refresh_from_db()
    action.goal.refresh_from_db()
    assert pdti_v2.state == ICTPlanRevisionState.DRAFT
    assert not pdti_v2.decisions.exists()
    assert hash_calls == ([] if missing_macro else [pdti_v2.pk])
    assert action.strategic_action_id == (old_macro_id if missing_macro else macro.pk)
    assert pdti_v2.strategic_plan_revision_id == (peti_v1.pk if missing_macro else peti_v2.pk)
    assert action.goal.strategic_objective.plan_revision_id == (peti_v1.pk if missing_macro else peti_v2.pk)
