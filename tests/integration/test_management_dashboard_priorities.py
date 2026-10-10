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
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingSeverity,
)
from core.models import GovernanceSettings, Role, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractObligation,
    EvaluationState,
    GovernanceRisk,
    ICTStrategicObjective,
    ITProcess,
    Lifecycle,
    ObjectiveStatus,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.services.dashboard import SCOPE_PRIORITY_LIMIT, _balanced_priorities
from tests.support.client import without_analysis_html
from tests.support.management_dashboard import _kpi, _reference, _select_unit
from tests.support.planning_helpers import planned_objective as planned_objective
from tests.support.work import deferred_responsibility_sync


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
def test_finding_action_owner_needs_compliance_permission_to_see_task(tmp_path, client, unit, user_factory):
    coordinator = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    action_owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(
        code="ACTION-TASK",
        name="Assigned action",
        unit=unit,
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-ACTION-TASK",
        title="Audit for the action",
        audit_firm="Independent Auditors",
        scope="Visibility of assigned actions.",
        starts_on=today,
        registered_by=coordinator,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference="REL-ACTION-TASK",
            title="Report for the action",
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
        title="Finding with an assigned action",
        description="The owner works only on the action.",
        severity=FindingSeverity.LOW,
        owner=coordinator,
        response_due_date=report.response_due_date,
        remediation_due_date=today + timedelta(days=10),
    )
    FindingAction.objects.create(
        finding=finding,
        title="Carry out the assigned fix",
        description="Fix the identified situation.",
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
            title=f"Objective {code}",
            description="Objective needing attention",
            unit=unit,
            owner=responsible,
            start_date=today - timedelta(days=30),
            target_date=today + timedelta(days=5),
            status=ObjectiveStatus.AT_RISK,
            target_description="Recover the objective",
            progress_percent=25,
        )
    client.force_login(owner)

    response = client.get(reverse("management:management-overview"))

    assert {item["title"] for item in response.context["priorities"]} >= {
        "MINE · Objective MINE",
        "OTHER · Objective OTHER",
    }
    planning = client.get(reverse("management:management-overview"), {"tab": "planning"})
    assert "--segment-size: 100.0%" in without_analysis_html(planning.content.decode())


@pytest.mark.django_db
def test_dashboard_keeps_distinct_obligations_with_the_same_title(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier")
    contract = Contract.objects.create(
        number="OBL-1",
        year=2026,
        object="Contract with recurring obligations",
        supplier=supplier,
        unit=unit,
    )
    due_date = timezone.localdate()
    ContractObligation.objects.bulk_create(
        [
            ContractObligation(
                contract=contract,
                title="Deliver monthly report",
                description=f"Report for period {index}.",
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
        if item["domain"] == "Obligations" and item["title"] == "Deliver monthly report"
    ]
    assert len(scope_obligations) == 2


@pytest.mark.django_db
def test_dashboard_keeps_supplier_actions_separate_by_unit(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Shared supplier")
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
            findings="Follow-up required.",
            action_plan="Resolve the unit's pending issues.",
            action_due=today - timedelta(days=1),
            state=EvaluationState.APPROVED,
            approved_by=manager,
            approved_at=timezone.now(),
        )
    client.force_login(manager)

    response = client.get(reverse("management:management-overview"))

    operation_items = response.context["domain_overview"][0]["items"]
    overdue_actions = next(item for item in operation_items if item["label"] == "Overdue supplier actions")
    assert overdue_actions["value"] == 2
    supplier_priorities = [item for item in response.context["priorities"] if item["domain"] == "Suppliers"]
    assert {item["unit"] for item in supplier_priorities} == {unit.code, other_unit.code}


@pytest.mark.django_db
def test_dashboard_keeps_older_approved_supplier_actions_until_they_are_resolved(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Evaluated supplier")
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
        findings="Insufficient performance.",
        action_plan="Resolve earlier pending issues.",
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
        findings="Current performance is satisfactory.",
        state=EvaluationState.APPROVED,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    client.force_login(manager)

    response = client.get(reverse("management:management-overview"))

    operation_items = response.context["domain_overview"][0]["items"]
    overdue_actions = next(item for item in operation_items if item["label"] == "Overdue supplier actions")
    supplier_score = next(item for item in operation_items if item["label"] == "Average supplier score")
    assert overdue_actions["value"] == 1
    assert supplier_score["value"] == Decimal("5")
    assert any(item["domain"] == "Suppliers" for item in response.context["priorities"])


@pytest.mark.django_db
def test_dashboard_does_not_prioritize_retired_processes(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    category = _reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION")
    today = timezone.localdate()
    for code, lifecycle in [("ACTIVE", Lifecycle.ACTIVE), ("RETIRED", Lifecycle.RETIRED)]:
        ITProcess.objects.create(
            code=code,
            name=f"Process {code}",
            description="Process used to validate the dashboard.",
            purpose="Validate review priorities.",
            category=category,
            unit=unit,
            owner=owner,
            criticality="MEDIUM",
            lifecycle=lifecycle,
            inputs="Inputs.",
            outputs="Outputs.",
            next_review=today,
        )
    client.force_login(owner)

    response = client.get(reverse("management:portfolio-overview"))

    process_titles = {
        item["title"] for item in response.context["priorities"] if item["domain"] == "Processes"
    }
    assert process_titles == {"ACTIVE · Process ACTIVE"}
    process_item = next(
        item
        for item in response.context["domain_overview"][0]["items"]
        if item["label"] == "Active processes"
    )
    overdue = next(item for item in process_item["details"] if item["label"] == "overdue reviews")
    assert "lifecycle=" in overdue["url"]


@pytest.mark.django_db
def test_dashboard_excludes_draft_continuity_plans_from_in_force_metrics(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Critical service",
        service_type=ServiceType.BUSINESS,
        description="Service covered by the plans.",
        unit=unit,
    )
    today = timezone.localdate()
    common = {
        "service": service,
        "unit": unit,
        "owner": owner,
        "strategy": _reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        "activation_criteria": "Service unavailability.",
        "recovery_procedure": "Restore and validate the service.",
        "communication_plan": "Notify the owners.",
        "next_review": today - timedelta(days=1),
    }
    ContinuityPlan.objects.create(
        code="DRAFT",
        title="Plan not yet approved",
        status=ContinuityPlanStatus.DRAFT,
        **common,
    )
    ContinuityPlan.objects.create(
        code="APPROVED",
        title="Plan in force",
        status=ContinuityPlanStatus.APPROVED,
        approved_by=approver,
        approved_at=timezone.now(),
        **common,
    )
    client.force_login(owner)

    response = client.get(reverse("management:management-overview"))

    continuity_kpi = _kpi(response, "Continuity plans needing attention")
    assert continuity_kpi["value"] == 1
    assert continuity_kpi["detail"] == "of 1 active plan"
    continuity_titles = {
        item["title"] for item in response.context["priorities"] if item["domain"] == "Continuity"
    }
    assert continuity_titles == {"APPROVED · Plan in force"}


@pytest.mark.django_db
def test_dashboard_uses_local_date_for_change_priorities(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    planned_start = datetime(2026, 8, 22, 2, 30, tzinfo=UTC)
    for reference, status in [("ASSESSED", ChangeStatus.ASSESSED), ("DRAFT", ChangeStatus.DRAFT)]:
        ChangeAssessment.objects.create(
            external_reference=reference,
            title=f"Change {reference}",
            description="Change planned for the end of the local day.",
            unit=unit,
            change_type=_reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
            owner=owner,
            planned_start=planned_start,
            planned_end=planned_start + timedelta(hours=2),
            likelihood=2,
            status=status,
        )
    client.force_login(owner)
    # The organization's time zone decides the local day: there the change starts late on 21 August.
    GovernanceSettings.load()
    GovernanceSettings.objects.update(time_zone="America/Sao_Paulo")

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


def test_priority_balancing_keeps_the_viewers_decisions_first():
    def item(key, urgency, due_date):
        return {
            "_key": key,
            "domain": key,
            "title": key,
            "url": f"/{key}",
            "urgency": urgency,
            "due_date": due_date,
        }

    # Twelve overdue items of other domains would fill every slot before a decision without a date.
    items = [item(domain, 0, timezone.localdate()) for domain in "ABCDEFGHIJKL"]
    items.append({**item("mine", 1, None), "group": "review", "kind": "decision-list"})
    # A dated report to review would sort before the undated list of decisions.
    items.append({**item("report", 1, timezone.localdate()), "group": "review"})

    selected = _balanced_priorities(items, limit=SCOPE_PRIORITY_LIMIT)

    assert len(selected) == SCOPE_PRIORITY_LIMIT
    assert [item["_key"] for item in selected[:2]] == ["mine", "report"]
    assert _balanced_priorities(items, limit=1)[0]["_key"] == "mine"


@pytest.mark.django_db
def test_dashboard_counts_unlinked_suppliers_visible_to_global_users(client, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER)
    Supplier.objects.create(
        legal_name="Supplier without a contract", status="BLOCKED", sanction="BARRED", sanction_reason="Fraud"
    )
    client.force_login(manager)

    response = client.get(reverse("management:portfolio-overview"))

    supplier_item = next(
        item
        for item in response.context["domain_overview"][0]["items"]
        if item["label"] == "Displayed suppliers"
    )
    assert supplier_item["value"] == 1
    assert supplier_item["detail"] == "1 blocked"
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
                title=f"Objective {index:02d}",
                description="Objective used to validate the loading limit.",
                unit=unit,
                owner=owner,
                start_date=today,
                target_date=today + timedelta(days=index + 1),
                status=ObjectiveStatus.AT_RISK,
                target_description="Recover the objective.",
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
    assert _kpi(response, "Objectives needing attention")["value"] == SCOPE_PRIORITY_LIMIT * 3
    assert loaded_records <= SCOPE_PRIORITY_LIMIT
    assert len(response.context["priorities"]) == SCOPE_PRIORITY_LIMIT


@pytest.mark.django_db
def test_risk_priorities_read_the_policy_once(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = _reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")
    risks = [
        GovernanceRisk.objects.create(
            code=f"R-HIGH-{index}",
            title="High risk on schedule",
            description="High risk with its review on schedule.",
            category=category,
            unit=unit,
            owner=owner,
            probability=level,
            impact=level,
            residual_probability=level,
            residual_impact=level,
            response=RiskResponse.MITIGATE,
            treatment_plan="Treat",
            next_review=timezone.localdate() + timedelta(days=30),
            status=RiskStatus.OPEN,
        )
        for index, level in enumerate((4, 4, 5))
    ]
    client.force_login(owner)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:grc-overview"))

    states = {item["title"]: item["state"] for item in response.context["priorities"]}
    assert [states[f"{risk.code} · {risk.title}"] for risk in risks] == [
        f"Risk: {risk.residual_level}" for risk in risks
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
        name="Finding deadlines",
        unit=unit,
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-DASH-DUE",
        title="Audit for the dashboard",
        audit_firm="Independent Auditors Ltd.",
        scope="Deadline ordering.",
        starts_on=today,
        status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
        registered_by=viewer,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = ExternalAuditReport.objects.create(
            engagement=engagement,
            program=program,
            reference="RAI-DASH-DUE",
            title="Report for the dashboard",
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
        title="Most urgent response",
        description="The formal response has the earliest deadline.",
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
                title=f"Overdue response {index:02d}",
                description="Finding that would fill the limit before the most urgent response.",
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
    response = client.get(reverse("management:grc-overview"))

    assert response.status_code == 200
    assert reverse("compliance:finding-detail", args=[target.pk]) in {
        item["url"] for item in response.context["priorities"]
    }
