"""Read APIs of the compliance worklists, the control search and the finance reports: they answer whoever reads
the page, with the page's filters and data, so MCP reads what the person reads."""

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingDeadlineExtension,
)
from compliance.services.programs import activate_baseline
from core.models import Role
from governance import models as m
from tests.support.access_tokens import mcp_key, rpc
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.compliance import configured_baseline
from tests.support.contract_integrity import financial_entry
from tests.support.planning_helpers import plan_execution

catalog_factory = _catalog_factory
pytestmark = pytest.mark.django_db
YEAR = timezone.localdate().year


def call(client, raw, path, **query):
    arguments = {"path": path, "query": query} if query else {"path": path}
    result = rpc(client, raw, "tools/call", {"name": "get", "arguments": arguments}).json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    return status, json.loads(body) if body.startswith(("{", "[")) else body


def page(user, name, **query):
    browser = Client()
    browser.force_login(user)
    return browser.get(reverse(name), query, follow=True)


@pytest.fixture
def program_with_findings(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="TRACK", name="Tracked program")
    baseline, _item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    today = timezone.localdate()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-API",
        title="Audit",
        audit_firm="External Audit",
        scope="Program controls.",
        starts_on=today - timedelta(days=10),
        status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
        registered_by=manager,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-API",
        title="Report",
        issuer=engagement.audit_firm,
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today + timedelta(days=10),
        file="compliance/external-audit-reports/api.pdf",
        original_name="api.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=manager,
    )
    finding = {"program": program, "external_report": report, "owner": owner, "description": "Found."}
    late = ComplianceFinding.objects.create(
        **finding, reference="AE-01", title="Late finding", remediation_due_date=today - timedelta(days=2)
    )
    ComplianceFinding.objects.create(**finding, reference="AE-02", title="Open finding")
    FindingDeadlineExtension.objects.create(
        finding=late,
        previous_due_date=today - timedelta(days=2),
        requested_due_date=today + timedelta(days=20),
        justification="More time.",
        requested_by=owner,
    )
    # The second line reads the pending items and decides the extension.
    return user_factory(role=Role.COMPLIANCE_MANAGER), release


@pytest.mark.parametrize(
    ("path", "name", "query"),
    [
        ("management/compliance/tracking", "compliance:tracking-list", {}),
        ("management/compliance/tracking", "compliance:tracking-list", {"deadline": "remediation-overdue"}),
        ("management/compliance/decisions", "compliance:awaiting-decision-list", {}),
    ],
)
def test_compliance_worklists_read_like_their_pages(
    client, user_factory, program_with_findings, path, name, query
):
    manager, _release = program_with_findings
    _key, raw = mcp_key(manager)
    rows = page(manager, name, **query).context["page"].object_list
    status, body = call(client, raw, path, **query)
    assert status == "HTTP 200" and body["count"] == len(rows) >= 1
    assert [(row["title"], row["url"], row["status"]) for row in body["results"]] == [
        (row["title"], row["url"], str(row["status"])) for row in rows
    ]

    outsider = user_factory(role=Role.CONTRACT_MANAGER)
    assert page(outsider, name).status_code == 403
    assert call(client, mcp_key(outsider)[1], path)[0] == "HTTP 403"


def test_effective_controls_read_like_their_page(client, user_factory, program_with_findings):
    manager, _release = program_with_findings
    _key, raw = mcp_key(manager)
    response = page(manager, "compliance:effective-control-list", evaluation="pending")
    status, body = call(client, raw, "management/compliance/effective-controls", evaluation="pending")
    assert status == "HTTP 200" and body["count"] == response.context["total"] >= 1
    assert [row["program_control"] for row in body["results"]] == [
        str(row["program_control"].pk) for row in response.context["page"].object_list
    ]
    assert body["results"][0]["result_label"] == "Not evaluated"
    assert body["posture"]["control_count"] == response.context["posture"]["control_count"]
    status, body = call(client, raw, "management/compliance/effective-controls", evaluation="evaluated")
    assert body["count"] == 0

    outsider = user_factory(role=Role.CONTRACT_MANAGER)
    assert page(outsider, "compliance:effective-control-list").status_code == 403
    assert call(client, mcp_key(outsider)[1], "management/compliance/effective-controls")[0] == "HTTP 403"


def test_control_search_reads_like_its_page(client, user_factory, program_with_findings):
    manager, release = program_with_findings
    _key, raw = mcp_key(manager)
    found = page(manager, "management:control-search", release=str(release.pk), q="GOV").context["page"]
    status, body = call(client, raw, "governance/controls/search", release=str(release.pk), q="GOV")
    assert status == "HTTP 200"
    assert [row["id"] for row in body["results"]] == [str(control.pk) for control in found]
    assert body["results"][0]["domain"] == str(found[0].domain)
    assert (
        call(client, raw, "governance/controls/search", release=str(release.pk), q="nothing")[1]["count"] == 0
    )
    # The page asks for the catalog first; the API refuses the request without one.
    assert call(client, raw, "governance/controls/search")[0] == "HTTP 400"

    outsider = user_factory(role=Role.CONTRACT_MANAGER)
    assert page(outsider, "management:control-search", release=str(release.pk)).status_code == 403
    assert call(client, mcp_key(outsider)[1], "governance/controls/search", release=str(release.pk))[0] == (
        "HTTP 403"
    )


def _contract(unit, number, start, end, value="12000"):
    supplier = m.Supplier.objects.create(legal_name=f"Supplier {number}")
    contract = m.Contract.objects.create(
        number=number, year=start.year, object="Service", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=start,
        end_date=end,
        value=Decimal(value),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.parametrize(("path", "name"), [("accrual", "finance-accrual"), ("cash", "finance-cash")])
def test_finance_projections_read_like_their_pages(client, user_factory, unit, path, name):
    contract = _contract(unit, "FIN-API", date(YEAR, 1, 1), date(YEAR, 12, 31))
    financial_entry(contract, "COMMITMENT", "12000", "NE-1")
    financial_entry(contract, "SETTLEMENT", "900", "NL-FEB", accrual_period=date(YEAR, 2, 1))
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    _key, raw = mcp_key(reader)
    data = page(reader, f"management:{name}", year=YEAR).context["data"]
    status, body = call(client, raw, f"management/finance/{path}", year=str(YEAR))
    assert status == "HTTP 200" and (body["year"], body["basis"]) == (YEAR, path)
    assert body["total"] == str(data["total"]) and body["totals"] == [str(value) for value in data["totals"]]
    [group] = body["groups"]
    [row] = group["rows"]
    assert (group["group"], row["label"], row["contract"]) == ("contract", str(contract), str(contract.pk))
    assert [cell["value"] for cell in row["cells"]] == [
        str(cell["value"]) for cell in data["rows"][0]["cells"]
    ]
    assert {cell["kind_label"] for cell in row["cells"]} <= {"actual", "adjusted month", "forecast", ""}
    # Another year shows that year, as the page's year picker does.
    assert call(client, raw, f"management/finance/{path}", year=str(YEAR + 5))[1]["groups"] == []

    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    assert page(outsider, f"management:{name}").status_code == 403
    assert call(client, mcp_key(outsider)[1], f"management/finance/{path}")[0] == "HTTP 403"


def test_carried_over_commitments_read_like_their_page(client, user_factory, unit):
    contract = _contract(unit, "FIN-OLD", date(YEAR - 1, 1, 1), date(YEAR - 1, 12, 31))
    last = {"fiscal_year": YEAR - 1}
    financial_entry(contract, "COMMITMENT", "1000", "NE-1", occurred_on=date(YEAR - 1, 3, 1), **last)
    financial_entry(contract, "SETTLEMENT", "400", "NL-1", occurred_on=date(YEAR - 1, 11, 1), **last)
    financial_entry(contract, "PAYMENT", "300", "OB-2", occurred_on=date(YEAR, 1, 15), **last)
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    _key, raw = mcp_key(reader)
    context = page(reader, "management:finance-carryover", year=YEAR).context
    status, body = call(client, raw, "management/finance/carried-over", year=str(YEAR))
    assert status == "HTTP 200"
    [row] = body["rows"]
    [expected] = context["rows"]
    assert (row["fiscal_year"], row["contract"], row["opening"], row["paid"], row["closing"]) == (
        YEAR - 1,
        str(contract.pk),
        str(expected["opening"]),
        str(expected["paid"]),
        str(expected["closing"]),
    )
    assert body["totals"] == {key: str(value) for key, value in context["totals"].items()}

    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    assert page(outsider, "management:finance-carryover").status_code == 403
    assert call(client, mcp_key(outsider)[1], "management/finance/carried-over")[0] == "HTTP 403"


@pytest.mark.parametrize("contract_access", [False, True])
def test_carryover_contract_links_follow_contract_read_access(client, user_factory, unit, contract_access):
    from core.models import AccessRole, Capability, RoleAssignment

    contract = _contract(unit, "CARRY-PRIVATE", date(YEAR - 1, 1, 1), date(YEAR - 1, 12, 31))
    financial_entry(
        contract, "COMMITMENT", "1000", "NE-PRIVATE", occurred_on=date(YEAR - 1, 3, 1), fiscal_year=YEAR - 1
    )
    role = AccessRole.objects.create(code="CARRY_READER", name="Budget reader")
    role.capabilities.add(Capability.objects.get(code="governance.budget.read"))
    reader = user_factory(role=role, unit=unit)
    if contract_access:
        RoleAssignment.objects.create(user=reader, role_id=Role.CONTRACT_INSPECTOR, unit=unit)
    response = page(reader, "management:finance-carryover", year=YEAR)
    assert response.status_code == 200
    assert str(contract) in response.text
    contract_url = reverse("management:contract-detail", args=[contract.pk])
    assert (contract_url in response.text) == contract_access
    status, body = call(client, mcp_key(reader)[1], "management/finance/carried-over", year=str(YEAR))
    assert status == "HTTP 200"
    assert body["rows"][0]["contract"] == (str(contract.pk) if contract_access else None)
