from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingSeverity,
)
from core.models import BackgroundJob, JobStatus, OrganizationUnit, Role, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    Contract,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    GovernanceRisk,
    GovernanceSettings,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    Lifecycle,
    MeasurementResult,
    MeasurementState,
    PerformanceIndicator,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    TopologyEdge,
)
from tests.support.client import without_analysis_html
from tests.support.management_dashboard import _kpi, _reference, _select_unit
from tests.support.planning_helpers import plan_execution as plan_execution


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
        "priorities",
        "planning_overview",
    }:
        assert response.context[key] is not None
    assert response.context["charts"]["compliance"]["state"] == "empty"
    body = without_analysis_html(response.content.decode())
    assert response.context["overview_section"] == "management"
    # A single-unit scope offers no choice, so the selector stays hidden.
    assert 'aria-label="Select analyzed unit"' not in body
    assert "No critical priority identified in this scope" in body
    assert "Personal priorities" not in body
    main = body.split('<main id="content"', 1)[1].split("</main>", 1)[0]
    assert "My work" not in main
    for removed in [
        "My overdue tasks",
        "Task pools",
        "Work in progress",
        "Topology and publication",
        "Governance view",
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
    assert "Work with definitive error" not in body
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
    inactive_unit = OrganizationUnit.objects.create(code="LEGACY", name="Inactive unit", active=False)
    RoleAssignment.objects.create(user=viewer, role=Role.VIEWER, unit=inactive_unit)
    forbidden_unit = OrganizationUnit.objects.create(code="FIN", name="Finance")
    Service.objects.create(
        name="IT service",
        service_type=ServiceType.BUSINESS,
        description="IT unit service",
        unit=unit,
    )
    Service.objects.create(
        name="Administration service",
        service_type=ServiceType.BUSINESS,
        description="Administration unit service",
        unit=other_unit,
    )
    Service.objects.create(
        name="Legacy service",
        service_type=ServiceType.BUSINESS,
        description="Inactive unit service",
        unit=inactive_unit,
    )
    institutional_program = ComplianceProgram.objects.create(
        code="INST-FILTRO",
        name="Organizational program for the filter",
    )
    unit_program = ComplianceProgram.objects.create(
        code="FILTRO-TIC",
        name="IT program",
        unit=unit,
        parent=institutional_program,
    )
    other_unit_program = ComplianceProgram.objects.create(
        code="FILTRO-ADM",
        name="Administration program",
        unit=other_unit,
        parent=institutional_program,
    )

    def create_priority_finding(program, reference, title):
        engagement = ExternalAuditEngagement.objects.create(
            program=program,
            reference=f"AUD-{reference}",
            title=f"Audit {reference}",
            audit_firm="Independent Auditors",
            scope="Filter test scope.",
            starts_on=timezone.localdate(),
            registered_by=viewer,
        )
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference=f"REL-{reference}",
            title=f"Report {reference}",
            issuer="Independent Auditors",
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
            description="Finding used to validate the unit filter.",
            severity=FindingSeverity.HIGH,
            owner=viewer,
            response_due_date=report.response_due_date,
            remediation_due_date=timezone.localdate() + timedelta(days=20),
        )

    with override_settings(MEDIA_ROOT=tmp_path):
        unit_finding = create_priority_finding(unit_program, "TIC", "IT finding")
        other_unit_finding = create_priority_finding(
            other_unit_program,
            "ADM",
            "Administration finding",
        )
    client.force_login(viewer)

    aggregate = client.get(reverse("management:portfolio-overview"))
    assert _select_unit(client, unit).status_code == 302
    selected = client.get(reverse("management:portfolio-overview"))
    assert _select_unit(client, inactive_unit).status_code == 302
    selected_inactive = client.get(reverse("management:portfolio-overview"))

    def services(response):
        return next(
            kpi["detail"]
            for kpi in response.context["kpis"]
            if kpi["label"] == "Critical or high-criticality services"
        )

    assert services(aggregate) == "of 3 active services"
    assert services(selected) == "of 1 active service"
    assert services(selected_inactive) == "of 1 active service"
    assert inactive_unit in list(aggregate.context["filters"]["units"])
    assert selected.context["filters"]["selected_unit"] == unit
    assert selected.context["charts"]["compliance"]["state"] == "empty"
    _select_unit(client, unit)
    management = client.get(reverse("management:grc-overview"))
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
        description="Organizational portal",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    indicator = PerformanceIndicator.objects.create(
        code="DISP",
        name="Availability",
        description="Monthly availability",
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
        calculation_method="Availability measured in the period.",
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
            description="Test risk",
            category=risk_category,
            unit=unit,
            owner=owner,
            probability=5,
            impact=5,
            residual_probability=5,
            residual_impact=5,
            response=RiskResponse.MITIGATE,
            treatment_plan="Treat",
            next_review=today + timedelta(days=90),
            status=status,
        )
    supplier = Supplier.objects.create(legal_name="Supplier")
    active = Contract.objects.create(number="1", year=2026, object="Active", supplier=supplier, unit=unit)
    inactive = Contract.objects.create(
        number="2", year=2026, object="Inactive", supplier=supplier, unit=unit, status=ContractStatus.CLOSED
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
    grc = client.get(reverse("management:grc-overview"))

    assert grc.context["charts"]["risk_matrix"]["total"] == 1
    # The closed contract stays on the renewal chart while its expiry is recent.
    assert response.context["charts"]["renewals"]["total"] == 1
    portfolio = client.get(reverse("management:portfolio-overview"))
    contract_kpi = _kpi(portfolio, "Critical contracts requiring action")
    assert contract_kpi["value"] == 1
    assert contract_kpi["format"] == "number"
    assert "Contract value at risk" not in without_analysis_html(response.content.decode())
    indicator_segments = {
        item["key"]: item["count"] for item in response.context["charts"]["indicators"]["segments"]
    }
    assert indicator_segments[MeasurementResult.MISSED] == 1
    assert indicator_segments[MeasurementResult.MET] == 0

    high_risks = client.get(_kpi(grc, "High or critical risks")["value_url"])
    assert high_risks.status_code == 200
    assert high_risks.context["filter_total"] == 1
    critical_cell = next(
        cell
        for row in grc.context["charts"]["risk_matrix"]["rows"]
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
    # The closed contract that expired with it stays off the dashboard.
    assert recent_contracts.context["filter_total"] == renewal_segments["EXPIRED_RECENT"]["count"] == 1
    assert recent_contracts.context["filter_summary"] == Decimal("100.00")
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
    # Past its end date and not formally closed: no longer active, still open.
    expired = Contract.objects.create(
        number="expired", year=2026, object="Expired", supplier=supplier, unit=unit
    )
    Contract.objects.filter(pk__in=[contract.pk for contract in contracts]).update(
        current_end_date=timezone.localdate() + timedelta(days=100), current_value=Decimal("100.00")
    )
    Contract.objects.filter(pk=expired.pk).update(
        current_end_date=timezone.localdate() - timedelta(days=1), current_value=Decimal("100.00")
    )
    client.force_login(owner)
    response = client.get(reverse("management:portfolio-overview"))
    chart = response.context["charts"]["renewals"]
    assert chart["total"] == len(contracts) + 1
    assert {contract.pk for contract in client.get(chart["url"]).context["page"]} == {
        contract.pk for contract in [*contracts, expired]
    }
    # The active-contracts filter the contract list offers counts the same contracts and value.
    listing = client.get(reverse("management:contract-list"), {"focus": "active", "status": ""})
    assert {contract.pk for contract in listing.context["page"]} == {contract.pk for contract in contracts}
    assert listing.context["filter_summary"] == Decimal("100.00") * len(contracts)
    for segment in chart["segments"]:
        listing = client.get(segment["url"])
        assert listing.status_code == 200
        assert listing.context["filter_total"] == segment["count"]
    statuses = response.context["charts"]["contract_status"]
    assert statuses["total"] == len(contracts) + 1
    assert {item["key"]: item["count"] for item in statuses["segments"]} == {
        **{contract.status: 1 for contract in contracts},
        "EXPIRED": 1,
    }
    for segment in statuses["segments"]:
        listing = client.get(segment["url"])
        assert listing.context["filter_total"] == 1
        if segment["key"] == "EXPIRED":
            listed = listing.context["page"].object_list[0]
            assert listed.pk == expired.pk
            assert listed.effective_status_label == "Expired, closure pending"
    assert "conic-gradient" in chart["style"]
    # Three statuses in use draw the ring; the renewal chart follows the same rule.
    assert statuses["donut"] is True
    assert response.content.decode().count('class="dashboard-donut"') == 1 + chart["donut"]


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
            description="Risk used to validate combined filters.",
            category=category,
            unit=unit,
            owner=owner,
            probability=5,
            impact=5,
            residual_probability=probability,
            residual_impact=impact,
            response=RiskResponse.MITIGATE,
            treatment_plan="Treat",
            next_review=today + timedelta(days=30),
            status=status,
        )

    expected = create_risk(
        "R-FILTER-1",
        "Portal outage",
        status=RiskStatus.OPEN,
        probability=4,
        impact=3,
    )
    create_risk(
        "R-FILTER-2",
        "Portal outage with low exposure",
        status=RiskStatus.OPEN,
        probability=5,
        impact=2,
    )
    create_risk(
        "R-FILTER-3",
        "Closed portal outage",
        status=RiskStatus.CLOSED,
        probability=4,
        impact=3,
    )
    create_risk(
        "R-FILTER-4",
        "Failure of another channel",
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
        "search: “portal” · high or critical risks not closed · Open · residual probability 4 · residual impact 3"
    )
    body = without_analysis_html(response.content.decode())
    assert 'aria-label="Filter list"' in body
    assert '<option value="high" selected>High or critical, not closed</option>' in body
    assert 'name="probability"' in body
    assert 'name="impact"' in body

    cleared = client.get(response.context["clear_filter_url"])
    cleared_body = without_analysis_html(cleared.content.decode())
    assert cleared.status_code == 200
    assert len(cleared.context["filter_controls"]) == 6
    assert 'aria-label="Filter list"' in cleared_body
    assert "Filter applied:" not in cleared_body
    assert 'href="{}">Clear filters</a>'.format(reverse("management:risk-list")) in body
    assert "Clear filters</a>" not in cleared_body


@pytest.mark.django_db
def test_change_list_shows_risk_level_tone_and_label_by_code(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change_type = _reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL")
    planned_start = timezone.now()
    scored = ChangeAssessment.objects.create(
        external_reference="MUD-SCORED",
        title="Change with a risk score",
        description="Change used to validate the risk badge by code.",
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
        title="Change without a risk score",
        description="Change whose impact is not assessed yet.",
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
    assert 'ui-tone-danger">Critical' in body
    assert 'ui-tone-secondary">Not evaluated' in body


@pytest.mark.django_db
def test_contract_list_combines_renewal_state_with_expiration_horizon(
    client,
    unit,
    user_factory,
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Filter supplier")
    today = timezone.localdate()

    def create_contract(number, end_date):
        contract = Contract.objects.create(
            number=number,
            year=today.year,
            object=f"Contract {number}",
            supplier=supplier,
            unit=unit,
        )
        Contract.objects.filter(pk=contract.pk).update(
            current_end_date=end_date,
            current_value=Decimal("100.00"),
        )
        return contract

    GovernanceSettings.objects.update_or_create(
        singleton=1, defaults={"start_renewal_days": 180, "urgent_renewal_days": 120}
    )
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
    assert "Renewal decision due" in response.context["active_filter"]
    assert "Expires within 180 days" in response.context["active_filter"]


@pytest.mark.django_db
def test_critical_contract_kpi_and_filter_share_scoped_transitive_rule(
    client,
    unit,
    other_unit,
    user_factory,
):
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Critical services supplier")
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
            description=f"Service {name}",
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
        renewal_decision=ContractRenewalDecision.UNDECIDED,
    ):
        contract = Contract.objects.create(
            number=number,
            year=today.year,
            object=f"Contract {number}",
            supplier=supplier,
            unit=contract_unit,
            status=status,
            renewal_decision=renewal_decision,
        )
        Contract.objects.filter(pk=contract.pk).update(
            current_end_date=end_date,
            current_value=Decimal("100.00"),
        )
        return contract

    critical_root = Service.objects.create(
        name="Critical business service",
        service_type=ServiceType.BUSINESS,
        description="Root critical service",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    critical_dependency = create_service("Critical dependency")
    high_service = create_service("High service", criticality=Criticality.HIGH)
    retired_critical_service = create_service(
        "Retired critical service",
        lifecycle=Lifecycle.RETIRED,
    )
    other_critical_service = create_service(
        "Out-of-scope critical service",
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
        renewal_decision=ContractRenewalDecision.RENEW,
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
    kpi = _kpi(dashboard, "Critical contracts requiring action")

    # An expired contract needs action whatever its renewal decision (docs/workflows/governance.md).
    assert kpi["value"] == 6
    assert kpi["detail"] == "1 urgent contract · 3 expired contracts · 1 contract without an end date"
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
        renewing.pk,
        renewal_started.pk,
    }
    assert filtered.context["active_filter"] == "critical contracts requiring action"
    assert '<option value="critical-action" selected>Critical contracts requiring action</option>' in (
        without_analysis_html(filtered.content.decode())
    )


@pytest.mark.django_db
def test_critical_contract_kpi_ignores_the_analysis_scope_like_its_list(client, unit, user_factory):
    from core.models import OrganizationUnit

    child = OrganizationUnit.objects.create(code="DEP", name="Department", parent=unit)
    viewer = user_factory(role=Role.VIEWER, unit=None)
    today = timezone.localdate()
    service = Service.objects.create(
        name="Central critical service",
        service_type=ServiceType.TECHNICAL,
        description="x",
        unit=unit,
        criticality=Criticality.CRITICAL,
        lifecycle=Lifecycle.ACTIVE,
    )
    contract = Contract.objects.create(
        number="C-1",
        year=today.year,
        object="Expired",
        supplier=Supplier.objects.create(legal_name="Supplier"),
        unit=child,
    )
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today - timedelta(days=1))
    TopologyEdge.objects.create(
        source=service.topology_node, target=contract.topology_node, relation=RelationKind.SUPPORTED_BY
    )
    client.force_login(viewer)
    # The child unit's contract supports a critical service of its parent, outside the narrowed scope.
    scope = {"scope_unit": str(child.pk), "scope_mode": "subtree"}

    kpi = _kpi(
        client.get(reverse("management:portfolio-overview"), scope), "Critical contracts requiring action"
    )
    listing = client.get(
        reverse("management:contract-list"), {"focus": "critical-action", "status": "", **scope}
    )

    assert kpi["value"] == listing.context["filter_total"] == 1


@pytest.mark.django_db
def test_supplier_score_tile_rounds_half_up_like_the_evaluation_list(client, unit, user_factory):
    import re

    from governance.models import EvaluationState, SupplierEvaluation

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    for name, score in (("A", 4), ("B", 4), ("C", 3)):
        SupplierEvaluation.objects.create(
            supplier=Supplier.objects.create(legal_name=name),
            unit=unit,
            period_start=today - timedelta(days=30),
            period_end=today,
            evaluator=manager,
            quality_score=score,
            timeliness_score=score,
            support_score=score,
            compliance_score=score,
            findings="x",
            state=EvaluationState.APPROVED,
            approved_by=manager,
            approved_at=timezone.now(),
        )
    client.force_login(manager)

    overview = client.get(reverse("management:management-overview"))
    tile = _kpi(overview, "Overdue supplier actions")["detail"]
    listing = client.get(reverse("management:supplier-evaluation-list"), {"focus": "latest-approved"})
    shown = re.search(r"Average score of the set:</strong>\s*([0-9.,]+)", listing.content.decode())

    assert tile == "Average supplier score 3.67"
    assert shown and shown.group(1) == "3.67"
