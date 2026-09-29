from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingSeverity,
    ProgramControl,
    RequirementClass,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from core.models import BackgroundJob, JobStatus, ModuleConfiguration, OrganizationUnit, Role, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractObligation,
    ContractStatus,
    Criticality,
    DecisionStatus,
    EvaluationState,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    ICTStrategicObjective,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    ITProcess,
    Lifecycle,
    MeasurementResult,
    MeasurementState,
    ObjectiveStatus,
    PerformanceIndicator,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
)
from governance.services.dashboard import (
    SCOPE_PRIORITY_LIMIT,
    _balanced_priorities,
    _breakdown_rows,
    _unit_breakdown,
)
from governance.services.publication import prepare_draft, submit_for_review
from tests.support.client import without_analysis, without_analysis_html
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective
from tests.support.work import deferred_responsibility_sync
from tests.support.work import grant_work_management as grant_work_management


def _reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def _kpi(response, label: str) -> dict:
    return next(item for item in response.context["kpis"] if item["label"] == label)


def _select_unit(client, unit, *, next_url=None):
    return client.post(
        reverse("management:unit-scope-select"),
        {
            "unit": str(unit.pk) if unit else "",
            "next": next_url or reverse("management:index"),
        },
    )


def _planned_objective(
    *,
    code,
    title,
    description,
    unit,
    owner,
    start_date,
    target_date,
    status,
    target_description,
    progress_percent,
):
    return planned_objective(
        code=code,
        title=title,
        description=description,
        unit=unit,
        owner=owner,
        start_date=start_date,
        target_date=target_date,
        status=status,
        target_description=target_description,
        progress_percent=progress_percent,
    )


@pytest.mark.django_db
def test_management_dashboard_renders_accessible_empty_states(client, unit, user_factory):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(viewer)

    response = client.get(reverse("management:management-overview"))

    assert response.status_code == 200
    for key in {
        "filters",
        "kpis",
        "charts",
        "domain_overview",
        "priorities",
        "planning_overview",
    }:
        assert response.context[key] is not None
    assert response.context["charts"]["compliance"]["state"] == "empty"
    body = without_analysis_html(response.content.decode())
    assert response.context["overview_section"] == "management"
    # A single-unit scope offers no choice, so the selector stays hidden.
    assert 'aria-label="Selecionar unidade analisada"' not in body
    assert "Nenhuma prioridade crítica identificada neste escopo" in body
    assert "Prioridades pessoais" not in body
    assert "Meu trabalho" not in body
    for removed in [
        "Minhas tarefas vencidas",
        "Filas disponíveis",
        "Trabalho em andamento",
        "Topologia e publicação",
        "Visão da governança",
    ]:
        assert removed not in body


@pytest.mark.django_db
def test_management_dashboard_omits_processing_queue_even_for_admins(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    BackgroundJob.objects.create(job_type="example.completed", status=JobStatus.SUCCEEDED)
    BackgroundJob.objects.create(job_type="example.failed", status=JobStatus.DEAD)
    client.force_login(admin)

    response = client.get(reverse("management:management-overview"))

    assert "system_alerts" not in response.context
    body = without_analysis_html(response.content.decode())
    assert "Há 1 trabalho com erro definitivo" not in body
    assert f"{reverse('management:job-list')}?status=DEAD" not in body


@pytest.mark.django_db
def test_management_dashboard_keeps_empty_scope_query_budget(client, unit, user_factory):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    GovernanceSettings.load()
    client.force_login(viewer)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:management-overview"), {"scope_unit": "all"})

    assert response.status_code == 200
    # Includes the compliance details now displayed on the Management overview.
    assert len(queries) <= 60


@pytest.mark.django_db
def test_management_dashboard_unit_filter_is_authorized_and_applies_to_all_blocks(
    tmp_path, client, unit, other_unit, user_factory
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=viewer, role=Role.VIEWER, unit=other_unit)
    inactive_unit = OrganizationUnit.objects.create(code="LEGACY", name="Unidade inativa", active=False)
    RoleAssignment.objects.create(user=viewer, role=Role.VIEWER, unit=inactive_unit)
    forbidden_unit = OrganizationUnit.objects.create(code="FIN", name="Finanças")
    Service.objects.create(
        name="Serviço TIC",
        service_type=ServiceType.BUSINESS,
        description="Serviço da TIC",
        unit=unit,
    )
    Service.objects.create(
        name="Serviço ADM",
        service_type=ServiceType.BUSINESS,
        description="Serviço da ADM",
        unit=other_unit,
    )
    Service.objects.create(
        name="Serviço legado",
        service_type=ServiceType.BUSINESS,
        description="Serviço da unidade inativa",
        unit=inactive_unit,
    )
    institutional_program = ComplianceProgram.objects.create(
        code="INST-FILTRO",
        name="Programa institucional para filtro",
    )
    unit_program = ComplianceProgram.objects.create(
        code="FILTRO-TIC",
        name="Programa TIC",
        unit=unit,
        parent=institutional_program,
    )
    other_unit_program = ComplianceProgram.objects.create(
        code="FILTRO-ADM",
        name="Programa ADM",
        unit=other_unit,
        parent=institutional_program,
    )

    def create_priority_finding(program, reference, title):
        engagement = ExternalAuditEngagement.objects.create(
            program=program,
            reference=f"AUD-{reference}",
            title=f"Auditoria {reference}",
            audit_firm="Auditoria Independente",
            scope="Escopo do teste de filtro.",
            starts_on=timezone.localdate(),
            registered_by=viewer,
        )
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference=f"REL-{reference}",
            title=f"Relatório {reference}",
            issuer="Auditoria Independente",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            file=SimpleUploadedFile(
                f"{reference}.pdf",
                b"%PDF-1.4\n%%EOF",
                content_type="application/pdf",
            ),
            original_name=f"{reference}.pdf",
            mime_type="application/pdf",
            size=1,
            sha256="a" * 64,
            registered_by=viewer,
        )
        return ComplianceFinding.objects.create(
            program=program,
            external_report=report,
            reference=f"ACH-{reference}",
            title=title,
            description="Achado usado para validar o filtro por unidade.",
            severity=FindingSeverity.HIGH,
            owner=viewer,
            response_due_date=report.response_due_date,
            remediation_due_date=timezone.localdate() + timedelta(days=20),
        )

    with override_settings(MEDIA_ROOT=tmp_path):
        unit_finding = create_priority_finding(unit_program, "TIC", "Achado da TIC")
        other_unit_finding = create_priority_finding(
            other_unit_program,
            "ADM",
            "Achado da Administração",
        )
    client.force_login(viewer)

    aggregate = client.get(reverse("management:portfolio-overview"))
    assert _select_unit(client, unit).status_code == 302
    selected = client.get(reverse("management:portfolio-overview"))
    assert _select_unit(client, inactive_unit).status_code == 302
    selected_inactive = client.get(reverse("management:portfolio-overview"))

    aggregate_services = next(
        item
        for item in aggregate.context["domain_overview"][0]["items"]
        if item["label"] == "Serviços ativos"
    )
    selected_services = next(
        item for item in selected.context["domain_overview"][0]["items"] if item["label"] == "Serviços ativos"
    )
    inactive_services = next(
        item
        for item in selected_inactive.context["domain_overview"][0]["items"]
        if item["label"] == "Serviços ativos"
    )
    assert aggregate_services["value"] == 3
    assert selected_services["value"] == 1
    assert inactive_services["value"] == 1
    assert inactive_unit in list(aggregate.context["filters"]["units"])
    assert selected.context["filters"]["selected_unit"] == unit
    assert selected.context["charts"]["compliance"]["state"] == "empty"
    _select_unit(client, unit)
    management = client.get(reverse("management:management-overview"))
    selected_priority_urls = {item["url"] for item in management.context["priorities"]}
    assert reverse("compliance:finding-detail", args=[unit_finding.pk]) in selected_priority_urls
    assert reverse("compliance:finding-detail", args=[other_unit_finding.pk]) not in selected_priority_urls
    assert _select_unit(client, forbidden_unit).status_code == 400
    assert (
        client.post(
            reverse("management:unit-scope-select"),
            {"unit": "invalid"},
        ).status_code
        == 400
    )


@pytest.mark.django_db
def test_dashboard_uses_current_open_and_approved_data_only(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Portal",
        service_type=ServiceType.BUSINESS,
        description="Portal institucional",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    indicator = PerformanceIndicator.objects.create(
        code="DISP",
        name="Disponibilidade",
        description="Disponibilidade mensal",
        unit=unit,
        owner=owner,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=_reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.5"),
        warning_value=Decimal("99.0"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Disponibilidade apurada no período.",
    )
    today = timezone.localdate()
    plan_execution(indicator=indicator)
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today - timedelta(days=60),
        period_end=today - timedelta(days=31),
        actual_value=Decimal("98.0"),
        measured_by=owner,
        state=MeasurementState.APPROVED,
        approved_by=owner,
        approved_at=timezone.now(),
    )
    plan_execution(indicator=indicator)
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today - timedelta(days=30),
        period_end=today,
        actual_value=Decimal("100.0"),
        measured_by=owner,
        state=MeasurementState.DRAFT,
    )
    risk_category = _reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")
    for code, status in [("R-OPEN", RiskStatus.OPEN), ("R-CLOSED", RiskStatus.CLOSED)]:
        GovernanceRisk.objects.create(
            code=code,
            title=code,
            description="Risco de teste",
            category=risk_category,
            unit=unit,
            owner=owner,
            probability=5,
            impact=5,
            residual_probability=5,
            residual_impact=5,
            response=RiskResponse.MITIGATE,
            treatment_plan="Tratar",
            next_review=today + timedelta(days=90),
            status=status,
        )
    supplier = Supplier.objects.create(legal_name="Fornecedor")
    active = Contract.objects.create(number="1", year=2026, object="Ativo", supplier=supplier, unit=unit)
    inactive = Contract.objects.create(
        number="2", year=2026, object="Inativo", supplier=supplier, unit=unit, status=ContractStatus.CLOSED
    )
    Contract.objects.filter(pk__in=[active.pk, inactive.pk]).update(
        current_end_date=today - timedelta(days=1),
        current_value=Decimal("100.00"),
    )
    TopologyEdge.objects.create(
        source=service.topology_node,
        target=active.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    client.force_login(owner)

    response = client.get(reverse("management:management-overview"))

    assert response.context["charts"]["risk_matrix"]["total"] == 1
    # The closed contract stays on the renewal chart while its expiry is recent.
    assert response.context["charts"]["renewals"]["total"] == 2
    portfolio = client.get(reverse("management:portfolio-overview"))
    contract_kpi = _kpi(portfolio, "Contratos críticos exigindo ação")
    assert contract_kpi["value"] == 1
    assert contract_kpi["format"] == "number"
    assert "Valor contratual em risco" not in without_analysis_html(response.content.decode())
    indicator_segments = {
        item["key"]: item["count"] for item in response.context["charts"]["indicators"]["segments"]
    }
    assert indicator_segments[MeasurementResult.MISSED] == 1
    assert indicator_segments[MeasurementResult.MET] == 0

    high_risks = client.get(_kpi(response, "Riscos altos ou críticos")["value_url"])
    assert high_risks.status_code == 200
    assert high_risks.context["filter_total"] == 1
    critical_cell = next(
        cell
        for row in response.context["charts"]["risk_matrix"]["rows"]
        for cell in row["cells"]
        if cell["probability"] == 5 and cell["impact"] == 5
    )
    assert client.get(critical_cell["url"]).context["filter_total"] == critical_cell["count"] == 1

    missed_segment = next(
        item
        for item in response.context["charts"]["indicators"]["segments"]
        if item["key"] == MeasurementResult.MISSED
    )
    missed_list = client.get(missed_segment["url"])
    assert missed_list.context["filter_total"] == missed_segment["count"] == 1
    assert missed_list.context["page"].object_list[0].dashboard_actual == Decimal("98.0")
    met_segment = next(
        item
        for item in response.context["charts"]["indicators"]["segments"]
        if item["key"] == MeasurementResult.MET
    )
    assert client.get(met_segment["url"]).context["filter_total"] == met_segment["count"] == 0

    renewal_segments = {item["key"]: item for item in response.context["charts"]["renewals"]["segments"]}
    recent_contracts = client.get(renewal_segments["EXPIRED_RECENT"]["url"])
    assert recent_contracts.context["filter_total"] == renewal_segments["EXPIRED_RECENT"]["count"] == 2
    assert recent_contracts.context["filter_summary"] == Decimal("200.00")
    older_contracts = client.get(renewal_segments["EXPIRED"]["url"])
    assert older_contracts.context["filter_total"] == renewal_segments["EXPIRED"]["count"] == 0


@pytest.mark.django_db
def test_dashboard_contract_links_include_all_active_statuses(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Dashboard contracts supplier")
    contracts = [
        Contract.objects.create(
            number=str(index), year=2026, object=status.label, supplier=supplier, unit=unit, status=status
        )
        for index, status in enumerate(ContractStatus, start=1)
        if status != ContractStatus.CLOSED
    ]
    Contract.objects.create(
        number="inactive",
        year=2026,
        object="Inactive",
        supplier=supplier,
        unit=unit,
        status=ContractStatus.CLOSED,
    )
    Contract.objects.create(
        number="outside", year=2026, object="Outside scope", supplier=supplier, unit=other_unit
    )
    Contract.objects.filter(pk__in=[contract.pk for contract in contracts]).update(
        current_end_date=timezone.localdate() + timedelta(days=100), current_value=Decimal("100.00")
    )
    client.force_login(owner)
    response = client.get(reverse("management:portfolio-overview"))
    chart = response.context["charts"]["renewals"]
    assert chart["total"] == len(contracts)
    contract_metric = next(
        metric
        for domain in response.context["domain_overview"]
        for metric in domain["items"]
        if metric["label"] == "Contratos ativos"
    )
    for url in (chart["url"], contract_metric["url"], contract_metric["details"][0]["url"]):
        listing = client.get(url)
        assert listing.status_code == 200
        assert {contract.pk for contract in listing.context["page"]} == {
            contract.pk for contract in contracts
        }
        assert listing.context["filter_summary"] == Decimal("100.00") * len(contracts)
    for segment in chart["segments"]:
        listing = client.get(segment["url"])
        assert listing.status_code == 200
        assert listing.context["filter_total"] == segment["count"]
    statuses = response.context["charts"]["contract_status"]
    assert statuses["total"] == len(contracts) + 1
    assert {item["key"]: item["count"] for item in statuses["segments"]} == dict.fromkeys(ContractStatus, 1)
    for segment in statuses["segments"]:
        assert client.get(segment["url"]).context["filter_total"] == 1
    assert "conic-gradient" in chart["style"]
    assert response.content.decode().count('class="dashboard-donut"') == 2


@pytest.mark.django_db
def test_risk_list_preserves_controls_and_combines_all_selected_filters(
    client,
    unit,
    user_factory,
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = _reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")
    today = timezone.localdate()

    def create_risk(code, title, *, status, probability, impact):
        return GovernanceRisk.objects.create(
            code=code,
            title=title,
            description="Risco usado para validar filtros combinados.",
            category=category,
            unit=unit,
            owner=owner,
            probability=5,
            impact=5,
            residual_probability=probability,
            residual_impact=impact,
            response=RiskResponse.MITIGATE,
            treatment_plan="Tratar",
            next_review=today + timedelta(days=30),
            status=status,
        )

    expected = create_risk(
        "R-FILTER-1",
        "Interrupção do portal",
        status=RiskStatus.OPEN,
        probability=4,
        impact=3,
    )
    create_risk(
        "R-FILTER-2",
        "Interrupção do portal com baixa exposição",
        status=RiskStatus.OPEN,
        probability=5,
        impact=2,
    )
    create_risk(
        "R-FILTER-3",
        "Interrupção do portal encerrada",
        status=RiskStatus.CLOSED,
        probability=4,
        impact=3,
    )
    create_risk(
        "R-FILTER-4",
        "Falha de outro canal",
        status=RiskStatus.OPEN,
        probability=4,
        impact=4,
    )
    client.force_login(owner)

    response = client.get(
        reverse("management:risk-list"),
        {
            "q": "portal",
            "focus": "high",
            "status": RiskStatus.OPEN,
            "probability": "4",
            "impact": "3",
        },
    )

    assert response.status_code == 200
    assert list(response.context["page"].object_list) == [expected]
    assert response.context["filter_total"] == 1
    assert response.context["active_filter"] == (
        "busca: “portal” · riscos abertos altos ou críticos · Aberto · "
        "probabilidade residual 4 · impacto residual 3"
    )
    body = without_analysis_html(response.content.decode())
    assert 'aria-label="Filtrar lista"' in body
    assert '<option value="high" selected>Abertos altos ou críticos</option>' in body
    assert 'name="probability"' in body
    assert 'name="impact"' in body

    cleared = client.get(response.context["clear_filter_url"])
    cleared_body = without_analysis_html(cleared.content.decode())
    assert cleared.status_code == 200
    assert len(cleared.context["filter_controls"]) == 6
    assert 'aria-label="Filtrar lista"' in cleared_body
    assert "Filtro aplicado:" not in cleared_body
    assert 'href="{}">Limpar filtro</a>'.format(reverse("management:risk-list")) in body
    assert "Limpar filtro</a>" not in cleared_body


@pytest.mark.django_db
def test_change_list_shows_risk_level_tone_and_label_by_code(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change_type = _reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL")
    planned_start = timezone.now()
    scored = ChangeAssessment.objects.create(
        external_reference="MUD-SCORED",
        title="Mudança com pontuação de risco",
        description="Mudança usada para validar o selo de risco por código.",
        unit=unit,
        change_type=change_type,
        owner=owner,
        planned_start=planned_start,
        planned_end=planned_start + timedelta(hours=2),
        likelihood=5,
        impact_score=5,
        status=ChangeStatus.ASSESSED,
    )
    unscored = ChangeAssessment.objects.create(
        external_reference="MUD-UNSCORED",
        title="Mudança sem pontuação de risco",
        description="Mudança sem impacto avaliado ainda.",
        unit=unit,
        change_type=change_type,
        owner=owner,
        planned_start=planned_start,
        planned_end=planned_start + timedelta(hours=2),
        likelihood=5,
        status=ChangeStatus.DRAFT,
    )
    assert scored.risk_level_code == Criticality.CRITICAL
    assert unscored.risk_level_code == ""

    client.force_login(owner)
    response = client.get(reverse("management:change-list"))

    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert 'ui-tone-danger">Crítico' in body
    assert 'ui-tone-secondary">Não avaliado' in body


@pytest.mark.django_db
def test_contract_list_combines_renewal_state_with_expiration_horizon(
    client,
    unit,
    user_factory,
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor dos filtros")
    today = timezone.localdate()

    def create_contract(number, end_date):
        contract = Contract.objects.create(
            number=number,
            year=today.year,
            object=f"Contrato {number}",
            supplier=supplier,
            unit=unit,
        )
        Contract.objects.filter(pk=contract.pk).update(
            current_end_date=end_date,
            current_value=Decimal("100.00"),
        )
        return contract

    expected = create_contract("FILTER-START", today + timedelta(days=150))
    create_contract("FILTER-URGENT", today + timedelta(days=100))
    create_contract("FILTER-LATER", today + timedelta(days=220))
    client.force_login(viewer)

    response = client.get(
        reverse("management:contract-list"),
        {"state": "START", "horizon": "180"},
    )

    assert response.status_code == 200
    assert list(response.context["page"].object_list) == [expected]
    assert response.context["filter_total"] == 1
    assert "Iniciar renovação" in response.context["active_filter"]
    assert "vigência nos próximos 180 dias" in response.context["active_filter"]


@pytest.mark.django_db
def test_critical_contract_kpi_and_filter_share_scoped_transitive_rule(
    client,
    unit,
    other_unit,
    user_factory,
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor de serviços críticos")
    today = timezone.localdate()
    settings = GovernanceSettings.load()
    settings.start_renewal_days = 180
    settings.urgent_renewal_days = 120
    settings.save()

    def create_service(
        name, *, service_unit=unit, criticality=Criticality.CRITICAL, lifecycle=Lifecycle.ACTIVE
    ):
        return Service.objects.create(
            name=name,
            service_type=ServiceType.TECHNICAL,
            description=f"Serviço {name}",
            unit=service_unit,
            criticality=criticality,
            lifecycle=lifecycle,
        )

    def create_contract(
        number,
        *,
        end_date,
        contract_unit=unit,
        status=ContractStatus.NORMAL,
    ):
        contract = Contract.objects.create(
            number=number,
            year=today.year,
            object=f"Contrato {number}",
            supplier=supplier,
            unit=contract_unit,
            status=status,
        )
        Contract.objects.filter(pk=contract.pk).update(
            current_end_date=end_date,
            current_value=Decimal("100.00"),
        )
        return contract

    critical_root = Service.objects.create(
        name="Serviço crítico de negócio",
        service_type=ServiceType.BUSINESS,
        description="Serviço crítico raiz",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    critical_dependency = create_service("Dependência crítica")
    high_service = create_service("Serviço alto", criticality=Criticality.HIGH)
    retired_critical_service = create_service(
        "Serviço crítico retirado",
        lifecycle=Lifecycle.RETIRED,
    )
    other_critical_service = create_service(
        "Serviço crítico fora do escopo",
        service_unit=other_unit,
    )
    TopologyEdge.objects.create(
        source=critical_root.topology_node,
        target=critical_dependency.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )

    start = create_contract("CRITICAL-START", end_date=today + timedelta(days=150))
    urgent = create_contract("CRITICAL-URGENT", end_date=today + timedelta(days=100))
    expired = create_contract("CRITICAL-EXPIRED", end_date=today - timedelta(days=1))
    no_date = create_contract("CRITICAL-NO-DATE", end_date=None)
    renewing = create_contract(
        "CRITICAL-RENEWING",
        end_date=today - timedelta(days=10),
        status=ContractStatus.RENEWING,
    )
    renewal_started = create_contract(
        "CRITICAL-RENEWAL-STARTED",
        end_date=today - timedelta(days=10),
    )
    Contract.objects.filter(pk=renewal_started.pk).update(renewal_started_at=today - timedelta(days=20))
    on_track = create_contract("CRITICAL-ON-TRACK", end_date=today + timedelta(days=181))
    inactive = create_contract(
        "CRITICAL-INACTIVE",
        end_date=today + timedelta(days=100),
        status=ContractStatus.CLOSED,
    )
    high_only = create_contract("HIGH-URGENT", end_date=today + timedelta(days=100))
    retired_only = create_contract("RETIRED-URGENT", end_date=today + timedelta(days=100))
    outside_scope = create_contract(
        "OTHER-URGENT",
        end_date=today + timedelta(days=100),
        contract_unit=other_unit,
    )

    for contract in [
        start,
        urgent,
        expired,
        no_date,
        renewing,
        renewal_started,
        on_track,
        inactive,
    ]:
        TopologyEdge.objects.create(
            source=critical_dependency.topology_node,
            target=contract.topology_node,
            relation=RelationKind.SUPPORTED_BY,
        )
    TopologyEdge.objects.create(
        source=high_service.topology_node,
        target=high_only.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    TopologyEdge.objects.create(
        source=retired_critical_service.topology_node,
        target=retired_only.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    TopologyEdge.objects.create(
        source=other_critical_service.topology_node,
        target=outside_scope.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    client.force_login(viewer)

    dashboard = client.get(reverse("management:portfolio-overview"))
    kpi = _kpi(dashboard, "Contratos críticos exigindo ação")

    assert kpi["value"] == 4
    assert kpi["detail"] == "1 contrato urgente · 1 contrato vencido · 1 contrato sem data de término"
    assert kpi["tone"] == "danger"
    assert kpi["format"] == "number"
    assert kpi["url"] == kpi["value_url"] == kpi["detail_url"]
    assert "status=" in kpi["url"]

    filtered = client.get(kpi["value_url"])

    assert filtered.status_code == 200
    assert filtered.context["filter_total"] == kpi["value"]
    assert {item.pk for item in filtered.context["page"].object_list} == {
        start.pk,
        urgent.pk,
        expired.pk,
        no_date.pk,
    }
    assert filtered.context["active_filter"] == "contratos críticos que exigem ação"
    assert '<option value="critical-action" selected>Críticos que exigem ação</option>' in (
        without_analysis_html(filtered.content.decode())
    )


@pytest.mark.django_db
def test_dashboard_compliance_posture_uses_effective_current_controls(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release = SCFCatalogRelease.objects.create(
        version="dashboard-1",
        source_hash="d" * 64,
        source_name="scf.csv",
        imported_by=manager,
        summary={},
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governança", sort_order=1)
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governança",
        description="Definir controles.",
        weight=5,
        content_hash="e" * 64,
    )
    program = ComplianceProgram.objects.create(code="UNIT", name="Programa", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    program_control = ProgramControl.objects.create(
        baseline=baseline,
        control=control,
        classification=RequirementClass.MCR,
    )
    BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
    ComplianceProgram.objects.filter(pk=program.pk).update(current_baseline=baseline)
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Campanha",
        starts_on=timezone.localdate() - timedelta(days=30),
        due_date=timezone.localdate(),
        created_by=manager,
    )
    ControlAssessment.objects.create(
        campaign=campaign,
        program_control=program_control,
        executor=manager,
        due_date=timezone.localdate(),
        state=AssessmentState.APPROVED,
        result=ConformityResult.NONCONFORMING,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    cancelled_campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Campanha cancelada",
        starts_on=timezone.localdate() - timedelta(days=30),
        due_date=timezone.localdate(),
        status=CampaignStatus.CANCELLED,
        created_by=manager,
    )
    ControlAssessment.objects.create(
        campaign=cancelled_campaign,
        program_control=program_control,
        executor=manager,
        due_date=timezone.localdate(),
    )
    client.force_login(manager)

    _select_unit(client, unit)
    response = client.get(reverse("management:management-overview"))

    compliance = response.context["charts"]["compliance"]
    assert compliance["state"] == "ready"
    assert compliance["coverage"] == 100
    assert compliance["evaluated"] == 1
    assert (
        next(item for item in compliance["segments"] if item["key"] == ConformityResult.NONCONFORMING)[
            "count"
        ]
        == 1
    )
    assert not any(item["domain"] == "Conformidade" for item in response.context["priorities"])


@pytest.mark.django_db
def test_selected_unit_persists_from_management_dashboard_to_compliance(
    client, unit, other_unit, user_factory
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release = SCFCatalogRelease.objects.create(
        version="global-scope-1",
        source_hash="1" * 64,
        source_name="scf.csv",
        imported_by=manager,
        summary={},
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governança", sort_order=1)
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governança",
        description="Definir controles.",
        weight=5,
        content_hash="2" * 64,
    )

    def current_control(program_unit, code):
        program = ComplianceProgram.objects.create(code=code, name=code, unit=program_unit)
        baseline = BaselineRevision.objects.create(
            program=program,
            release=release,
            revision=1,
            created_by=manager,
        )
        program_control = ProgramControl.objects.create(
            baseline=baseline,
            control=control,
            classification=RequirementClass.MCR,
        )
        BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
        ComplianceProgram.objects.filter(pk=program.pk).update(current_baseline=baseline)
        return program, baseline, program_control

    program, baseline, program_control = current_control(unit, "TIC")
    current_control(other_unit, "ADM")
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Campanha TIC",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        created_by=manager,
    )
    ControlAssessment.objects.create(
        campaign=campaign,
        program_control=program_control,
        executor=manager,
        due_date=timezone.localdate(),
        state=AssessmentState.APPROVED,
        result=ConformityResult.CONFORMS,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    client.force_login(manager)

    aggregate = client.get(reverse("management:management-overview"))
    assert _kpi(aggregate, "Cobertura de conformidade")["value"] == 50

    compliance_url = reverse("management:management-overview") + "?tab=compliance"
    selection = _select_unit(client, unit, next_url=compliance_url)
    assert selection.status_code == 302
    assert without_analysis(selection.url) == compliance_url

    compliance = client.get(compliance_url)
    assert compliance.context["compliance_dashboard"]["coverage"] == 100
    assert compliance.context["compliance_dashboard"]["control_count"] == 1
    assert compliance.context["compliance_dashboard"]["approved_count"] == 1
    assert compliance.context["management_unit_scope"]["selected_id"] == str(unit.pk)

    root = OrganizationUnit.objects.create(code="ROOT", name="Organização inteira")
    for child in [unit, other_unit]:
        child.parent = root
        child.save(update_fields=["parent"])
    current_control(None, "INSTITUTIONAL")
    assert _select_unit(client, None).status_code == 302
    consolidated = client.get(reverse("management:management-overview"))
    compliance = client.get(compliance_url)
    assert compliance.context["compliance_dashboard"]["control_count"] == 2
    assert compliance.context["compliance_dashboard"]["approved_count"] == 1
    assert (
        compliance.context["compliance_dashboard"]["coverage"]
        == _kpi(consolidated, "Cobertura de conformidade")["value"]
    )
    assert compliance.context["compliance_dashboard"]["coverage"] == 50


@pytest.mark.django_db
def test_dashboard_leaves_out_compliance_for_unrelated_role(client, unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)

    _select_unit(client, unit)
    response = client.get(reverse("management:management-overview"))

    assert response.status_code == 200
    # Like the menu, the overview leaves out the compliance domain the role cannot read.
    assert "Cobertura de conformidade" not in {kpi["label"] for kpi in response.context["kpis"]}
    assert "Módulo não autorizado" not in without_analysis_html(response.content.decode())


@pytest.mark.django_db
def test_finding_action_owner_needs_compliance_permission_to_see_task(tmp_path, client, unit, user_factory):
    coordinator = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    action_owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(
        code="ACTION-TASK",
        name="Providência atribuída",
        unit=unit,
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-ACTION-TASK",
        title="Auditoria para providência",
        audit_firm="Auditoria Independente",
        scope="Visibilidade das providências atribuídas.",
        starts_on=today,
        registered_by=coordinator,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference="REL-ACTION-TASK",
            title="Relatório para providência",
            issuer=engagement.audit_firm,
            issued_on=today,
            received_on=today,
            response_due_date=today + timedelta(days=10),
            file=SimpleUploadedFile(
                "action-task.pdf",
                b"%PDF-1.4\n%%EOF",
                content_type="application/pdf",
            ),
            original_name="action-task.pdf",
            mime_type="application/pdf",
            size=1,
            sha256="f" * 64,
            registered_by=coordinator,
        )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="ACH-ACTION-TASK",
        title="Achado com providência atribuída",
        description="O responsável atua somente na providência.",
        severity=FindingSeverity.LOW,
        owner=coordinator,
        response_due_date=report.response_due_date,
        remediation_due_date=today + timedelta(days=10),
    )
    FindingAction.objects.create(
        finding=finding,
        title="Executar correção atribuída",
        description="Corrigir a situação identificada.",
        owner=action_owner,
        due_date=today + timedelta(days=5),
    )
    finding_url = reverse("compliance:finding-detail", args=[finding.pk])
    client.force_login(action_owner)

    task_response = client.get(
        reverse("management:task-list"),
        {"domain": "conformidade"},
    )
    dashboard_response = client.get(reverse("management:management-overview"))

    assert task_response.status_code == 200
    assert list(task_response.context["page"]) == []
    assert finding_url not in without_analysis_html(dashboard_response.content.decode())
    assert dashboard_response.context["charts"]["compliance"]["state"] == "restricted"


@pytest.mark.django_db
def test_dashboard_scope_priorities_include_assigned_and_unassigned_attention_items(
    client, unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    for code, responsible in [("MINE", owner), ("OTHER", other)]:
        _planned_objective(
            code=code,
            title=f"Objetivo {code}",
            description="Objetivo em atenção",
            unit=unit,
            owner=responsible,
            start_date=today - timedelta(days=30),
            target_date=today + timedelta(days=5),
            status=ObjectiveStatus.AT_RISK,
            target_description="Recuperar o objetivo",
            progress_percent=25,
        )
    client.force_login(owner)

    response = client.get(reverse("management:management-overview"))

    assert {item["title"] for item in response.context["priorities"]} >= {
        "MINE · Objetivo MINE",
        "OTHER · Objetivo OTHER",
    }
    planning = client.get(reverse("management:management-overview"), {"tab": "planning"})
    assert "--segment-size: 100.0%" in without_analysis_html(planning.content.decode())


@pytest.mark.django_db
def test_dashboard_keeps_distinct_obligations_with_the_same_title(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor")
    contract = Contract.objects.create(
        number="OBL-1",
        year=2026,
        object="Contrato com obrigações recorrentes",
        supplier=supplier,
        unit=unit,
    )
    due_date = timezone.localdate()
    ContractObligation.objects.bulk_create(
        [
            ContractObligation(
                contract=contract,
                title="Entregar relatório mensal",
                description=f"Relatório referente ao período {index}.",
                owner=owner,
                due_date=due_date,
            )
            for index in range(2)
        ]
    )
    client.force_login(owner)

    response = client.get(reverse("management:portfolio-overview"))

    scope_obligations = [
        item
        for item in response.context["priorities"]
        if item["domain"] == "Obrigações" and item["title"] == "Entregar relatório mensal"
    ]
    assert len(scope_obligations) == 2


@pytest.mark.django_db
def test_dashboard_keeps_supplier_actions_separate_by_unit(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor compartilhado")
    today = timezone.localdate()
    for index, evaluation_unit in enumerate([unit, other_unit]):
        SupplierEvaluation.objects.create(
            supplier=supplier,
            unit=evaluation_unit,
            period_start=today - timedelta(days=60 - index),
            period_end=today - timedelta(days=index),
            evaluator=manager,
            quality_score=4,
            timeliness_score=4,
            support_score=4,
            compliance_score=4,
            findings="Acompanhamento necessário.",
            action_plan="Corrigir pendências da unidade.",
            action_due=today - timedelta(days=1),
            state=EvaluationState.APPROVED,
            approved_by=manager,
            approved_at=timezone.now(),
        )
    client.force_login(manager)

    response = client.get(reverse("management:management-overview"))

    operation_items = response.context["domain_overview"][0]["items"]
    overdue_actions = next(
        item for item in operation_items if item["label"] == "Ações de fornecedores vencidas"
    )
    assert overdue_actions["value"] == 2
    supplier_priorities = [
        item for item in response.context["priorities"] if item["domain"] == "Fornecedores"
    ]
    assert {item["unit"] for item in supplier_priorities} == {unit.code, other_unit.code}


@pytest.mark.django_db
def test_dashboard_keeps_older_approved_supplier_actions_until_they_are_resolved(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor avaliado")
    today = timezone.localdate()
    SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=today - timedelta(days=90),
        period_end=today - timedelta(days=61),
        evaluator=manager,
        quality_score=1,
        timeliness_score=1,
        support_score=1,
        compliance_score=1,
        findings="Desempenho insuficiente.",
        action_plan="Corrigir pendências anteriores.",
        action_due=today - timedelta(days=1),
        state=EvaluationState.APPROVED,
        approved_by=manager,
        approved_at=timezone.now() - timedelta(days=60),
    )
    SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=today - timedelta(days=30),
        period_end=today,
        evaluator=manager,
        quality_score=5,
        timeliness_score=5,
        support_score=5,
        compliance_score=5,
        findings="Desempenho atual satisfatório.",
        state=EvaluationState.APPROVED,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    client.force_login(manager)

    response = client.get(reverse("management:management-overview"))

    operation_items = response.context["domain_overview"][0]["items"]
    overdue_actions = next(
        item for item in operation_items if item["label"] == "Ações de fornecedores vencidas"
    )
    supplier_score = next(item for item in operation_items if item["label"] == "Nota média dos fornecedores")
    assert overdue_actions["value"] == 1
    assert supplier_score["value"] == Decimal("5")
    assert any(item["domain"] == "Fornecedores" for item in response.context["priorities"])


@pytest.mark.django_db
def test_dashboard_does_not_prioritize_retired_processes(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    category = _reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION")
    today = timezone.localdate()
    for code, lifecycle in [("ACTIVE", Lifecycle.ACTIVE), ("RETIRED", Lifecycle.RETIRED)]:
        ITProcess.objects.create(
            code=code,
            name=f"Processo {code}",
            description="Processo usado para validar o painel.",
            purpose="Validar prioridades de revisão.",
            category=category,
            unit=unit,
            owner=owner,
            criticality="MEDIUM",
            lifecycle=lifecycle,
            inputs="Entradas.",
            outputs="Saídas.",
            next_review=today,
        )
    client.force_login(owner)

    response = client.get(reverse("management:portfolio-overview"))

    process_titles = {
        item["title"] for item in response.context["priorities"] if item["domain"] == "Processos"
    }
    assert process_titles == {"ACTIVE · Processo ACTIVE"}
    process_item = next(
        item
        for item in response.context["domain_overview"][0]["items"]
        if item["label"] == "Processos ativos"
    )
    overdue = next(item for item in process_item["details"] if item["label"] == "Revisões atrasadas")
    assert "lifecycle=" in overdue["url"]


@pytest.mark.django_db
def test_dashboard_excludes_draft_continuity_plans_from_in_force_metrics(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Serviço crítico",
        service_type=ServiceType.BUSINESS,
        description="Serviço coberto pelos planos.",
        unit=unit,
    )
    today = timezone.localdate()
    common = {
        "service": service,
        "unit": unit,
        "owner": owner,
        "strategy": _reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        "activation_criteria": "Indisponibilidade do serviço.",
        "recovery_procedure": "Restaurar e validar o serviço.",
        "communication_plan": "Acionar os responsáveis.",
        "next_review": today - timedelta(days=1),
    }
    ContinuityPlan.objects.create(
        code="DRAFT",
        title="Plano ainda não aprovado",
        status=ContinuityPlanStatus.DRAFT,
        **common,
    )
    ContinuityPlan.objects.create(
        code="APPROVED",
        title="Plano vigente",
        status=ContinuityPlanStatus.APPROVED,
        approved_by=approver,
        approved_at=timezone.now(),
        **common,
    )
    client.force_login(owner)

    response = client.get(reverse("management:management-overview"))

    continuity_kpi = _kpi(response, "Continuidade em atenção")
    assert continuity_kpi["value"] == 1
    assert continuity_kpi["detail"] == "de 1 plano ativo"
    continuity_titles = {
        item["title"] for item in response.context["priorities"] if item["domain"] == "Continuidade"
    }
    assert continuity_titles == {"APPROVED · Plano vigente"}


@pytest.mark.django_db
def test_dashboard_uses_local_date_for_change_priorities(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    planned_start = datetime(2026, 8, 22, 2, 30, tzinfo=UTC)
    for reference, status in [("ASSESSED", ChangeStatus.ASSESSED), ("DRAFT", ChangeStatus.DRAFT)]:
        ChangeAssessment.objects.create(
            external_reference=reference,
            title=f"Mudança {reference}",
            description="Mudança planejada no fim do dia local.",
            unit=unit,
            change_type=_reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
            owner=owner,
            planned_start=planned_start,
            planned_end=planned_start + timedelta(hours=2),
            likelihood=2,
            status=status,
        )
    client.force_login(owner)

    with timezone.override("America/Sao_Paulo"):
        response = client.get(reverse("management:management-overview"))

    assert next(item for item in response.context["priorities"] if item["title"].startswith("ASSESSED"))[
        "due_date"
    ] == date(2026, 8, 21)


def test_priority_balancing_reserves_space_for_each_domain():
    items = []
    for domain in ["A", "B", "C", "D", "E", "F"]:
        for index in range(3):
            items.append(
                {
                    "_key": f"{domain}-{index}",
                    "domain": domain,
                    "title": f"Item {index}",
                    "url": f"/{domain}/{index}",
                    "urgency": 0,
                    "due_date": timezone.localdate(),
                }
            )

    selected = _balanced_priorities(items, limit=12)

    assert len(selected) == 12
    counts = {domain: sum(item["domain"] == domain for item in selected) for domain in "ABCDEF"}
    assert set(counts.values()) == {2}


def test_priority_balancing_visits_each_domain_before_selecting_second_items():
    items = []
    for domain in "ABCDEFGH":
        for index in range(2):
            items.append(
                {
                    "_key": f"{domain}-{index}",
                    "domain": domain,
                    "title": f"Item {index}",
                    "url": f"/{domain}/{index}",
                    "urgency": 0,
                    "due_date": timezone.localdate(),
                }
            )

    selected = _balanced_priorities(items, limit=8)

    assert {item["domain"] for item in selected} == set("ABCDEFGH")


@pytest.mark.django_db
def test_dashboard_counts_unlinked_suppliers_visible_to_global_users(client, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER)
    Supplier.objects.create(legal_name="Fornecedor sem contrato", status="BLOCKED")
    client.force_login(manager)

    response = client.get(reverse("management:portfolio-overview"))

    supplier_item = next(
        item
        for item in response.context["domain_overview"][0]["items"]
        if item["label"] == "Fornecedores visíveis"
    )
    assert supplier_item["value"] == 1
    assert supplier_item["detail"] == "1 impedido(s)"
    assert "status=" in supplier_item["url"]
    assert "status=BLOCKED" in supplier_item["details"][0]["url"]


@pytest.mark.django_db
def test_dashboard_bounds_loaded_priority_records(client, unit, user_factory, monkeypatch):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    with deferred_responsibility_sync(owner):
        for index in range(SCOPE_PRIORITY_LIMIT * 3):
            _planned_objective(
                code=f"BOUND-{index:02d}",
                title=f"Objetivo {index:02d}",
                description="Objetivo usado para validar o limite de carregamento.",
                unit=unit,
                owner=owner,
                start_date=today,
                target_date=today + timedelta(days=index + 1),
                status=ObjectiveStatus.AT_RISK,
                target_description="Recuperar o objetivo.",
                progress_percent=25,
            )
    loaded_records = 0
    original_from_db = ICTStrategicObjective.from_db

    def tracking_from_db(cls, db, field_names, values):
        nonlocal loaded_records
        loaded_records += 1
        return original_from_db(db, field_names, values)

    monkeypatch.setattr(ICTStrategicObjective, "from_db", classmethod(tracking_from_db))
    client.force_login(viewer)

    response = client.get(reverse("management:management-overview"))

    assert response.status_code == 200
    assert _kpi(response, "Objetivos que requerem atenção")["value"] == SCOPE_PRIORITY_LIMIT * 3
    assert loaded_records <= SCOPE_PRIORITY_LIMIT
    assert len(response.context["priorities"]) == SCOPE_PRIORITY_LIMIT


@pytest.mark.django_db
def test_risk_priorities_read_the_policy_once(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = _reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")
    risks = [
        GovernanceRisk.objects.create(
            code=f"R-HIGH-{index}",
            title="Risco alto em dia",
            description="Risco alto com revisão em dia.",
            category=category,
            unit=unit,
            owner=owner,
            probability=level,
            impact=level,
            residual_probability=level,
            residual_impact=level,
            response=RiskResponse.MITIGATE,
            treatment_plan="Tratar",
            next_review=timezone.localdate() + timedelta(days=30),
            status=RiskStatus.OPEN,
        )
        for index, level in enumerate((4, 4, 5))
    ]
    client.force_login(owner)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:management-overview"))

    states = {item["title"]: item["state"] for item in response.context["priorities"]}
    assert [states[f"{risk.code} · {risk.title}"] for risk in risks] == [
        f"Risco {risk.residual_level.lower()}" for risk in risks
    ]
    assert sum("governance_riskpolicy" in query["sql"] for query in queries.captured_queries) == 1


@pytest.mark.django_db
def test_dashboard_prioritizes_the_earliest_finding_deadline_before_bounding(
    tmp_path, client, unit, user_factory
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(
        code="DASH-DUE",
        name="Prazos de achados",
        unit=unit,
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-DASH-DUE",
        title="Auditoria para o painel",
        audit_firm="Auditoria Independente Ltda.",
        scope="Ordenação dos prazos.",
        starts_on=today,
        status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
        registered_by=viewer,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference="RAI-DASH-DUE",
            title="Relatório para o painel",
            issuer=engagement.audit_firm,
            issued_on=today,
            received_on=today,
            response_due_date=today + timedelta(days=100),
            file=SimpleUploadedFile(
                "dashboard-due.pdf",
                b"%PDF-1.4\n%%EOF",
                content_type="application/pdf",
            ),
            original_name="dashboard-due.pdf",
            mime_type="application/pdf",
            size=1,
            sha256="d" * 64,
            registered_by=viewer,
        )
    target = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="ACH-RESPOSTA-MAIS-URGENTE",
        title="Resposta mais urgente",
        description="A resposta formal possui o prazo mais antigo.",
        severity=FindingSeverity.LOW,
        owner=viewer,
        response_due_date=today - timedelta(days=100),
    )
    ComplianceFinding.objects.bulk_create(
        [
            ComplianceFinding(
                program=program,
                external_report=report,
                reference=f"ACH-RESPOSTA-{index:02d}",
                title=f"Resposta vencida {index:02d}",
                description="Achado que preencheria o limite antes da resposta mais urgente.",
                severity=FindingSeverity.LOW,
                owner=viewer,
                response_due_date=today - timedelta(days=index + 1),
                remediation_due_date=today + timedelta(days=100),
            )
            for index in range(SCOPE_PRIORITY_LIMIT)
        ]
    )
    client.force_login(viewer)

    _select_unit(client, unit)
    response = client.get(reverse("management:management-overview"))

    assert response.status_code == 200
    assert reverse("compliance:finding-detail", args=[target.pk]) in {
        item["url"] for item in response.context["priorities"]
    }


@pytest.mark.django_db
def test_executive_project_attention_link_includes_overdue_and_attention_only(client, unit, user_factory):
    from work.models import Project, ProjectStatus, Task, TaskStatus

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    today = timezone.localdate()
    projects = {}
    for code, task_status, due in [
        ("OVERDUE", TaskStatus.TODO, today - timedelta(days=1)),
        ("ATTENTION", TaskStatus.BLOCKED, today + timedelta(days=10)),
        ("ONTRACK", TaskStatus.TODO, today + timedelta(days=10)),
    ]:
        project = Project.objects.create(
            code=code,
            title=code,
            description=code,
            unit=unit,
            manager=owner,
            created_by=owner,
            updated_by=owner,
            status=ProjectStatus.PLANNED,
            planned_start=today - timedelta(days=10),
            planned_end=today + timedelta(days=60),
        )
        plan_execution(project=project)
        project.status = ProjectStatus.ACTIVE
        project.save()
        Task.objects.create(
            title=code, unit=unit, project=project, assignee=owner, status=task_status, due_date=due
        )
        projects[code] = project
    client.force_login(owner)
    response = client.get(reverse("management:portfolio-overview"))
    metrics = {item["label"]: item for item in response.context["domain_overview"][0]["items"]}
    assert metrics["Projetos ativos"]["value"] == 3
    assert metrics["Projetos em atenção"]["value"] == 2
    listing = client.get(metrics["Projetos em atenção"]["url"])
    assert {item.pk for item in listing.context["page"]} == {
        projects[key].pk for key in ["OVERDUE", "ATTENTION"]
    }
    assert listing.context["selected_health"] == "ACTION_REQUIRED"
    assert "status=ACTIVE" in metrics["Projetos em atenção"]["url"]
    assert "automatic_health=ACTION_REQUIRED" in metrics["Projetos em atenção"]["url"]


@pytest.mark.django_db
@pytest.mark.parametrize("section", ["governance", "management", "portfolio", "operation"])
def test_group_overviews_preserve_scope_and_navigation(client, unit, user_factory, section):
    from urllib.parse import urlsplit

    from django.urls import resolve

    from core.navigation import ITEMS, ROUTES
    from tests.support.frontend import assert_references_resolve

    unit.parent = OrganizationUnit.objects.create(code="ORG", name="Organização")
    unit.save(update_fields=["parent"])
    client.force_login(user_factory(role=Role.VIEWER, unit=unit))
    url = reverse(f"management:{section}-overview")
    assert without_analysis(without_analysis(_select_unit(client, unit, next_url=url).url)) == url
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["overview_section"] == section
    assert response.context["filters"]["selected_unit"] == unit
    body = without_analysis_html(response.content.decode())
    assert 'aria-current="page" href="' + url + '"' in body
    assert 'aria-label="Overview tabs"' not in body
    assert_references_resolve(body)
    for metric in response.context["kpis"]:
        match = resolve(urlsplit(metric["url"]).path)
        assert ITEMS[ROUTES[(match.namespace, match.url_name)].item].section == section
    sidebar = response.context["management_sidebar"]
    assert all(group["items"][0]["key"] == f"{group['key']}-overview" for group in sidebar)


@pytest.mark.django_db
def test_governance_overview_shows_decision_kpi_with_filtered_link(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV", name="Comitê de Governança", unit=unit, mandate="Dirigir o GRC.", chair=owner
    )
    today = timezone.localdate()
    overdue = GovernanceDecision.objects.create(
        reference="DEC-VENCIDA",
        title="Decisão vencida",
        unit=unit,
        decision_body=body,
        decided_on=today,
        decision="Pendente",
        rationale="Teste",
        owner=owner,
        due_date=today - timedelta(days=5),
        status=DecisionStatus.OPEN,
    )
    GovernanceDecision.objects.create(
        reference="DEC-EM-DIA",
        title="Decisão em dia",
        unit=unit,
        decision_body=body,
        decided_on=today,
        decision="Pendente",
        rationale="Teste",
        owner=owner,
        due_date=today + timedelta(days=5),
        status=DecisionStatus.OPEN,
    )
    client.force_login(owner)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:governance-overview"))
    assert response.status_code == 200

    kpi = _kpi(response, "Decisões vencidas")
    assert kpi["value"] == 1
    assert kpi["detail"] == "de 2 decisões abertas"
    assert kpi["tone"] == "attention"
    assert kpi["format"] == "number"
    assert "focus=overdue" in kpi["value_url"]

    filtered = client.get(kpi["value_url"])
    assert filtered.status_code == 200
    assert {item.pk for item in filtered.context["page"]} == {overdue.pk}
    decisions = response.context["charts"]["decisions"]
    open_segment = next(item for item in decisions["segments"] if item["key"] == DecisionStatus.OPEN)
    assert (decisions["total"], open_segment["count"]) == (2, 2)
    assert client.get(open_segment["url"]).context["page"].paginator.count == 2
    assert response.context["donuts"] == [("decisions", decisions)]
    # Governance overview query budget: existing decision/guiding-document aggregates plus one
    # extra count() for the guiding-document KPI detail (see governance/services/dashboard.py).
    assert len(queries) <= 60


@pytest.mark.django_db
def test_portfolio_overview_shows_service_process_supplier_kpis(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    Service.objects.create(
        name="Serviço crítico",
        service_type=ServiceType.BUSINESS,
        description="Serviço crítico",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    Service.objects.create(
        name="Serviço padrão",
        service_type=ServiceType.BUSINESS,
        description="Serviço padrão",
        unit=unit,
        criticality=Criticality.LOW,
    )
    today = timezone.localdate()
    category = _reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION")
    ITProcess.objects.create(
        code="PROC-ATRASADO",
        name="Processo atrasado",
        description="Processo",
        purpose="Teste",
        category=category,
        unit=unit,
        owner=owner,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Entradas.",
        outputs="Saídas.",
        next_review=today - timedelta(days=1),
    )
    ITProcess.objects.create(
        code="PROC-EM-DIA",
        name="Processo em dia",
        description="Processo",
        purpose="Teste",
        category=category,
        unit=unit,
        owner=owner,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Entradas.",
        outputs="Saídas.",
        next_review=today + timedelta(days=90),
    )
    supplier = Supplier.objects.create(legal_name="Fornecedor impedido", status=SupplierStatus.BLOCKED)
    Contract.objects.create(number="1", year=2026, object="Objeto", supplier=supplier, unit=unit)
    client.force_login(owner)

    response = client.get(reverse("management:portfolio-overview"))
    assert response.status_code == 200

    services_kpi = _kpi(response, "Serviços críticos ou de alta criticidade")
    assert services_kpi["value"] == 1
    assert services_kpi["detail"] == "de 2 serviços ativos"
    assert "focus=high" in services_kpi["value_url"]

    processes_kpi = _kpi(response, "Revisões de processo atrasadas")
    assert processes_kpi["value"] == 1
    assert "focus=overdue" in processes_kpi["value_url"]
    filtered_processes = client.get(processes_kpi["value_url"])
    assert filtered_processes.context["filter_total"] == 1

    suppliers_kpi = _kpi(response, "Fornecedores impedidos")
    assert suppliers_kpi["value"] == 1
    assert "status=BLOCKED" in suppliers_kpi["value_url"]
    filtered_suppliers = client.get(suppliers_kpi["value_url"])
    assert filtered_suppliers.context["filter_total"] == 1


@pytest.mark.django_db
def test_operation_overview_shows_publication_and_job_kpis(client, unit, user_factory):
    owner = user_factory(role=Role.PUBLISHER, unit=None)
    RoleAssignment.objects.create(user=owner, role=Role.AUDITOR, unit=None)
    supplier = Supplier.objects.create(legal_name="Fornecedor")
    contract = Contract.objects.create(number="1", year=2026, object="Objeto", supplier=supplier, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, owner)
    BackgroundJob.objects.create(job_type="example.failed", status=JobStatus.DEAD)
    client.force_login(owner)

    response = client.get(reverse("management:operation-overview"))
    assert response.status_code == 200

    publications_kpi = _kpi(response, "Publicações aguardando revisão")
    assert publications_kpi["value"] == 1
    assert "state=REVIEW" in publications_kpi["value_url"]

    jobs_kpi = _kpi(response, "Trabalhos com erro")
    assert jobs_kpi["value"] == 1
    assert "status=DEAD" in jobs_kpi["value_url"]
    assert [key for key, _ in response.context["donuts"]] == ["publications", "jobs"]
    jobs = response.context["charts"]["jobs"]
    assert next(item for item in jobs["segments"] if item["key"] == JobStatus.DEAD)["count"] == 1
    assert response.content.decode().count('class="dashboard-donut"') == 2


@pytest.mark.django_db
def test_dashboard_hides_empty_domain_overview_and_drops_priority_suffix(client, user_factory):
    viewer = user_factory(role=None)
    client.force_login(viewer)

    response = client.get(reverse("management:governance-overview"))

    assert response.status_code == 200
    assert response.context["domain_overview"] == []
    body = without_analysis_html(response.content.decode())
    assert "Panorama por domínio" not in body
    assert "Pulso executivo" not in body
    assert '<span class="dashboard-count">0</span>' in body
    assert "de até 12" not in body


@pytest.mark.django_db
def test_overviews_show_only_domains_the_user_reads(client, unit, user_factory):
    from urllib.parse import urlsplit

    from django.urls import resolve

    from core.navigation import navigation_readable, route_read_key, user_allows

    manager = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    allows = user_allows(manager)
    client.force_login(manager)

    def readable(url):
        match = resolve(urlsplit(url).path)
        return navigation_readable(route_read_key(match.namespace, match.url_name), allows)

    contexts = {
        section: client.get(reverse(f"management:{section}-overview")).context
        for section in ("governance", "management", "portfolio")
    }
    for context in contexts.values():
        urls = [item["url"] for item in context["kpis"] + context["priorities"]]
        urls += [item["url"] for domain in context["domain_overview"] for item in domain["items"]]
        urls += [chart["url"] for chart in context["charts"].values() if "url" in chart]
        assert all(readable(url) for url in urls)
        assert context["planning_overview"] == []
    # The role reads projects, services and products only: no zero cards elsewhere.
    assert contexts["governance"]["kpis"] == contexts["management"]["kpis"] == []
    assert set(contexts["management"]["charts"]) <= {"compliance"}
    assert contexts["portfolio"]["kpis"]


@pytest.mark.django_db
def test_removed_global_overview_returns_not_found(client, user_factory):
    from django.urls import NoReverseMatch

    client.force_login(user_factory())
    for suffix in ("", "?tab=planning", "?tab=compliance"):
        assert client.get("/manage/overview/" + suffix).status_code == 404
    assert client.get("/manage/overview").status_code == 404
    with pytest.raises(NoReverseMatch):
        reverse("management:dashboard")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role,allowed",
    [(Role.VIEWER, True), (Role.AUDITOR, True), (Role.SERVICE_ARCHITECT, False), (None, False)],
)
def test_management_overview_compliance_follows_permissions(client, unit, user_factory, role, allowed):
    client.force_login(user_factory(role=role, unit=unit))
    response = client.get(reverse("management:management-overview"))
    assert response.status_code == 200
    assert ("compliance_dashboard" in response.context) is allowed


@pytest.mark.django_db
def test_other_groups_do_not_build_compliance_details(client, user_factory, monkeypatch):
    from governance.management_views import overview

    client.force_login(user_factory())

    def unexpected_load(user):
        pytest.fail("Unrelated groups must not load compliance details")

    monkeypatch.setattr(overview, "build_compliance_dashboard", unexpected_load)
    for section in ["governance", "portfolio", "operation"]:
        assert client.get(reverse(f"management:{section}-overview")).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("global_access", [False, True])
def test_operation_queue_requires_global_job_access(client, unit, user_factory, global_access):
    user = user_factory(role=Role.AUDITOR, unit=None if global_access else unit)
    BackgroundJob.objects.create(job_type="overview.failed", status=JobStatus.DEAD)
    client.force_login(user)
    response = client.get(reverse("management:operation-overview"))
    queue_url = reverse("management:job-list") + "?status=DEAD"
    assert (queue_url in without_analysis_html(response.content.decode())) is global_access
    assert any(item["url"] == queue_url for item in response.context["priorities"]) is global_access


@pytest.mark.django_db
def test_disabled_governance_does_not_change_tasks_landing(client, user_factory):
    from core.models import ModuleConfiguration

    client.force_login(user_factory())
    ModuleConfiguration.objects.create(disabled_keys=["section-governance"])
    assert client.get(reverse("management:governance-overview")).status_code == 403
    response = client.get(reverse("management:index"))
    assert without_analysis(response.url) == reverse("management:task-list")
    response = client.get(response.url)
    assert "governance" not in {group["key"] for group in response.context["management_sidebar"]}


def test_unit_breakdown_rows_follow_the_tree_and_need_a_child_with_counts():
    # (pk, parent_id, code, name), as the selector query returns them; X and Y form a cycle.
    units = [
        ("r", None, "ROOT", "Raiz"),
        ("a", "r", "DIR-A", "A"),
        ("a1", "a", "A1", "A1"),
        ("b", "r", "DIR-B", "B"),
        ("x", "y", "X", "X"),
        ("y", "x", "Y", "Y"),
    ]
    assert [(row["label"], row["unit"]) for row in _breakdown_rows(units)] == [
        ("Institucional", ""),
        ("ROOT — Raiz (registros próprios)", ""),
        ("DIR-A — A", "a"),
        ("DIR-B — B", "b"),
    ]
    assert [row["unit"] for row in _breakdown_rows([*units, ("o", None, "OUT", "Fora")])] == ["", "r", "o"]
    assert [row["unit_ids"] for row in _breakdown_rows(units, "a")] == [{None}, {"a"}, {"a1"}]

    kpis = [
        {"label": "K1", "by_unit": {None: 1, "a1": 2, "b": 1}},
        {"label": "K2", "by_unit": lambda: {"a": 1, "outside": 5}},
        {"label": "Percentual"},
    ]
    breakdown = _unit_breakdown(kpis, _breakdown_rows(units))
    assert breakdown["columns"] == ["K1", "K2"]
    assert [(row["label"], row["values"]) for row in breakdown["rows"]] == [
        ("Institucional", [1, 0]),
        ("DIR-A — A", [2, 1]),
        ("DIR-B — B", [1, 0]),
    ]
    assert all("by_unit" not in kpi for kpi in kpis)
    # One row, or no child row with counts, is no breakdown; a leaf never evaluates its columns.
    assert _unit_breakdown([{"label": "K", "by_unit": {"a1": 1}}], _breakdown_rows(units)) is None
    assert _unit_breakdown([{"label": "K", "by_unit": {None: 1, "r": 1}}], _breakdown_rows(units)) is None

    def unexpected():
        raise AssertionError("A leaf has nothing to break down")

    leaf = _breakdown_rows([("l", None, "LEAF", "Folha")])
    assert _unit_breakdown([{"label": "K", "by_unit": unexpected}], leaf) is None


@pytest.fixture
def directorates():
    root = OrganizationUnit.objects.create(code="ROOT", name="Organização")
    tree = {"root": root}
    for key, parent in [
        ("dir-a", "root"),
        ("dir-b", "root"),
        ("a1", "dir-a"),
        ("a2", "dir-a"),
        ("b1", "dir-b"),
    ]:
        tree[key] = OrganizationUnit.objects.create(
            code=key.upper(), name=f"Unidade {key.upper()}", parent=tree[parent]
        )
    return tree


def _critical_services(tree, counts):
    for key, count in counts.items():
        for index in range(count):
            Service.objects.create(
                name=f"Serviço {key} {index}",
                service_type=ServiceType.BUSINESS,
                description="Crítico",
                unit=tree[key],
                criticality=Criticality.CRITICAL,
            )


def _breakdown(response):
    breakdown = response.context["unit_breakdown"]
    return [
        (row["label"], dict(zip(breakdown["columns"], row["values"], strict=True)))
        for row in breakdown["rows"]
    ]


@pytest.mark.django_db
def test_portfolio_breakdown_drills_down_one_level_at_a_time(client, user_factory, directorates):
    tree = directorates
    _critical_services(tree, {"root": 1, "dir-a": 1, "a1": 2, "b1": 1})
    shared, orphan = (
        Supplier.objects.create(legal_name=name, status=SupplierStatus.BLOCKED)
        for name in ("Com contratos", "Sem contrato")
    )
    for number, key in [("1", "a1"), ("2", "a1"), ("3", "b1")]:
        Contract.objects.create(number=number, year=2026, object=number, supplier=shared, unit=tree[key])
    client.force_login(user_factory(role=Role.VIEWER))
    url = reverse("management:portfolio-overview")
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    services, suppliers = "Serviços críticos ou de alta criticidade", "Fornecedores impedidos"
    kpis = response.context["kpis"]
    assert response.context["unit_breakdown"]["columns"] == [kpi["label"] for kpi in kpis]
    rows = _breakdown(response)
    assert [(label, values[services], values[suppliers]) for label, values in rows] == [
        ("Institucional", 0, 1),
        ("ROOT — Organização (registros próprios)", 1, 0),
        ("DIR-A — Unidade DIR-A", 3, 1),
        ("DIR-B — Unidade DIR-B", 1, 1),
    ]
    # Rows add up to the card, except suppliers, counted in every unit where they have a contract.
    for kpi in kpis:
        if kpi["label"] != suppliers:
            assert sum(values[kpi["label"]] for _, values in rows) == kpi["value"]
    content = without_analysis_html(response.content.decode())
    assert 'id="unit-breakdown-title"' in content
    assert f'name="unit" value="{tree["dir-a"].pk}"' in content
    assert "sem contrato, conta na linha Institucional" in content

    target = f"{url}#unit-breakdown-title"
    assert (
        without_analysis(without_analysis(_select_unit(client, tree["dir-a"], next_url=target)["Location"]))
        == target
    )
    assert [
        (label, values[services], values[suppliers]) for label, values in _breakdown(client.get(url))
    ] == [
        ("DIR-A — Unidade DIR-A (registros próprios)", 1, 0),
        ("A1 — Unidade A1", 2, 1),
    ]

    # More directorates cost no extra query.
    _select_unit(client, None)
    extra = OrganizationUnit.objects.create(code="DIR-C", name="Unidade DIR-C", parent=tree["root"])
    tree["c1"] = OrganizationUnit.objects.create(code="C1", name="Unidade C1", parent=extra)
    _critical_services(tree, {"c1": 1})
    with CaptureQueriesContext(connection) as grown:
        assert "DIR-C — Unidade DIR-C" in dict(_breakdown(client.get(url)))
    assert len(grown) == len(queries)

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    columns = client.get(url).context["unit_breakdown"]["columns"]
    assert "Revisões de processo atrasadas" not in columns and services in columns


@pytest.mark.django_db
def test_breakdown_follows_the_read_subtree_and_skips_leaf_units(client, user_factory, directorates):
    tree = directorates
    _critical_services(tree, {"dir-a": 1, "a1": 2, "b1": 1})
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=tree["dir-a"]))
    response = client.get(reverse("management:portfolio-overview"))
    assert [label for label, _ in _breakdown(response)] == [
        "DIR-A — Unidade DIR-A (registros próprios)",
        "A1 — Unidade A1",
    ]
    client.force_login(user_factory(role=Role.VIEWER, unit=tree["a1"]))
    for section in ("governance", "management", "portfolio"):
        response = client.get(reverse(f"management:{section}-overview"))
        assert response.context["unit_breakdown"] is None
        assert "unit-breakdown-title" not in without_analysis_html(response.content.decode())


@pytest.mark.django_db
def test_renewal_chart_links_match_recent_expiry_partition(client, unit, other_unit, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Renewal partition")
    today = timezone.localdate()
    expected_ids = set()
    for scope in (unit, other_unit):
        for status in ContractStatus:
            for days in (None, -31, -30, -1, 0, 100):
                contract = Contract.objects.create(
                    number=f"{scope.pk}-{status}-{days}",
                    year=2026,
                    object="Renewal boundary",
                    supplier=supplier,
                    unit=scope,
                    status=status,
                )
                Contract.objects.filter(pk=contract.pk).update(
                    current_end_date=today + timedelta(days=days) if days is not None else None
                )
                if scope == unit and (contract.active or days in (-30, -1)):
                    expected_ids.add(contract.pk)
    client.force_login(user)
    response = client.get(reverse("management:portfolio-overview"))
    chart = response.context["charts"]["renewals"]
    listing = client.get(chart["url"])
    assert listing.context["filter_total"] == chart["total"] == len(expected_ids)
    assert set(listing.context["page"].paginator.object_list.values_list("pk", flat=True)) == expected_ids
    seen = set()
    for segment in chart["segments"]:
        listing = client.get(segment["url"])
        ids = set(listing.context["page"].paginator.object_list.values_list("pk", flat=True))
        assert len(ids) == segment["count"]
        assert not seen & ids
        seen.update(ids)
    assert seen == expected_ids
