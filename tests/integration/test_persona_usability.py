import csv
import io
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from core.navigation import help_navigation_destination
from core.unit_scope import parse_scope
from governance.models import (
    Contract,
    ContractInstrument,
    ContractPerformanceReview,
    ContractStatus,
    ExportRequest,
    Supplier,
)
from governance.services.audit_presentation import object_names
from governance.services.exports import export_criteria, generate_export, request_export
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.financial_permissions import grant_financial_operator
from work.reconciliation import reconcile_responsibilities

catalog_factory = _fixture_catalog_factory
pytestmark = pytest.mark.django_db


@pytest.fixture
def export_case(unit, user_factory):
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Export sample supplier")
    today = timezone.localdate()
    for number, end in (("ACTIVE", today + timedelta(days=20)), ("EXPIRED", today - timedelta(days=2))):
        record = Contract.objects.create(
            number=number, year=2026, object="Service", supplier=supplier, unit=unit
        )
        ContractInstrument.objects.create(
            contract=record,
            instrument_type="ORIGINAL",
            sequence=0,
            start_date=today - timedelta(days=60),
            end_date=end,
            value=100,
        )
    scope, _ = parse_scope(actor, {"scope_unit": str(unit.pk)})
    return actor, scope


@pytest.mark.parametrize(
    "filters,expected",
    [
        ({}, ["ACTIVE/2026"]),
        ({"status": ""}, ["ACTIVE/2026", "EXPIRED/2026"]),
        ({"state": "EXPIRED"}, ["EXPIRED/2026"]),
        ({"q": "does-not-exist"}, []),
        ({"state": "invalid", "horizon": "invalid", "focus": "invalid"}, ["ACTIVE/2026"]),
    ],
)
def test_export_captures_actual_default_selection_and_written_count(export_case, filters, expected):
    actor, scope = export_case
    export, _ = request_export(actor=actor, format="CSV", scope=scope, filters=filters)
    export = generate_export(export)
    rows = list(csv.reader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";"))
    assert sorted(row[0] for row in rows[1:]) == expected
    assert export.parameters["result_summary"]["count"] == len(expected)
    assert len(export.parameters["exported_scope"]["contract_ids"]) == len(expected)
    assert export.parameters["criteria_version"] == 1
    if not filters:
        assert export.parameters["filters"]["status"] == ContractStatus.NORMAL
    if filters.get("state") == "EXPIRED":
        assert export.parameters["filters"]["status"] == ""
    if filters.get("state") == "invalid":
        assert all(export.parameters["filters"][name] == "" for name in ("state", "horizon", "focus"))


def test_historical_export_criteria_are_not_inferred_and_audit_name_is_readable(export_case):
    from types import SimpleNamespace

    actor, _ = export_case
    export = ExportRequest.objects.create(requested_by=actor, format="CSV")
    assert export_criteria(export) is None
    event = SimpleNamespace(object_type="governance.exportrequest", object_id=str(export.pk))
    label = object_names([event])[(event.object_type, event.object_id)]
    assert "Contracts" in label and "CSV" in label and "object (" not in label


def test_help_uses_current_paths_and_hides_links_for_unavailable_permissions(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reader = user_factory(role=None, unit=unit)
    path = help_navigation_destination(manager, "risks")
    assert path == {"label": "Risks and compliance → Risks", "url": reverse("management:risk-list")}
    assert (
        help_navigation_destination(manager, "compliance-programs")["label"]
        == "Risks and compliance → Compliance → Prepare"
    )
    assert not help_navigation_destination(reader, "compliance-programs")["url"]


def test_decision_and_task_links_match_the_review_responsibility(client, catalog_factory, user_factory, unit):
    case = beginner_campaign(catalog_factory, user_factory, unit)
    reconcile_responsibilities(user_ids={case.reviewer.pk})
    client.force_login(case.reviewer)
    page = client.get(reverse("management:task-list"))
    row = next(
        row for row in page.context["urgent_decisions"] if row["source_object_id"] == str(case.submitted.pk)
    )
    assert row["task_url"]
    task = next(task for task in page.context["page"] if task.source_object_id == str(case.submitted.pk))
    assert task.related_decision_url == row["url"]
    decisions = client.get(reverse("compliance:awaiting-decision-list"))
    assert row["task_url"] in decisions.content.decode()
    board = client.get(reverse("management:task-list"), {"view": "kanban"})
    assert b"Same work in Decisions" in board.content


def test_returned_monitoring_and_financial_work_have_different_next_actors(client, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    finance = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    grant_financial_operator(finance, unit=unit)
    supplier = Supplier.objects.create(legal_name="Monitoring supplier")
    contract = Contract.objects.create(number="PENDING", object="Service", supplier=supplier, unit=unit)
    today = timezone.localdate()
    returned = ContractPerformanceReview.objects.create(
        contract=contract,
        kind="MONTHLY",
        period_start=today.replace(day=1),
        period_end=today,
        summary="Returned",
        gross_amount=100,
        recommendation="ACCEPT",
        prepared_by=inspector,
        state="RETURNED",
        return_reason="Include formal user acceptance",
    )
    ContractPerformanceReview.objects.create(
        contract=contract,
        kind="ON_DEMAND",
        period_start=today.replace(day=1),
        period_end=today,
        summary="Approved",
        gross_amount=100,
        recommendation="ACCEPT",
        prepared_by=inspector,
        state="APPROVED",
    )
    client.force_login(inspector)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    attention = response.context["monitoring_attention"]
    assert attention["mine"][0]["reason"] == returned.return_reason
    assert attention["mine"][0]["url"] == reverse(
        "management:contract-review-edit", args=[contract.pk, returned.pk]
    )
    assert attention["waiting"][0]["responsible"] == "Financial operators of this unit"
    client.force_login(inspector)
    page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    html = page.content.decode()
    assert html.index(returned.return_reason) < html.index('id="contract-monitoring"')
