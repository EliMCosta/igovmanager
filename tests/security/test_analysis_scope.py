from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from core.models import Role
from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY
from tests.support.frontend import Elements
from tests.support.unit_scope import indicator_at, services_for_tree

pytestmark = pytest.mark.django_db


def collection(client, route, unit="all", mode="subtree", **params):
    return client.get(
        reverse(route), {"scope_unit": str(getattr(unit, "pk", unit)), "scope_mode": mode, **params}
    )


def service_ids(response):
    assert response.status_code == 200
    return {item.pk for item in response.context["page"]}


def test_canonical_entry_and_independent_urls(client, user_factory, scope_tree):
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    services = services_for_tree(scope_tree)
    entry = client.get(reverse("management:service-list"), follow_scope=False)
    assert entry.status_code == 302
    assert parse_qs(urlsplit(entry.url).query)["scope_unit"] == ["all"]
    assert service_ids(collection(client, "management:service-list", scope_tree["tic"])) == {
        services[k].pk for k in ("tic", "leaf")
    }
    changed = client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": scope_tree["adm"].pk, "next": reverse("management:service-list")},
    )
    assert changed.status_code == 302
    assert service_ids(collection(client, "management:service-list", scope_tree["tic"])) == {
        services[k].pk for k in ("tic", "leaf")
    }
    assert client.session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] == str(scope_tree["adm"].pk)
    assert service_ids(collection(client, "management:service-list", "all")) == {
        s.pk for s in services.values()
    }


@pytest.mark.parametrize("selected,expected", [("root", {"root"}), ("tic", {"tic"}), ("leaf", {"leaf"})])
def test_own_mode_includes_only_exact_unit(client, user_factory, scope_tree, selected, expected):
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    services = services_for_tree(scope_tree)
    assert service_ids(collection(client, "management:service-list", scope_tree[selected], "own")) == {
        services[k].pk for k in expected
    }


def test_detail_remains_authorized_outside_filter(client, user_factory, scope_tree):
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=scope_tree["root"])
    client.force_login(user)
    services = services_for_tree(scope_tree)
    target = reverse("management:service-detail", args=[services["adm"].pk])
    response = client.get(target, {"scope_unit": scope_tree["tic"].pk})
    assert response.status_code == 200
    assert b"analysis-note" in response.content
    forbidden = reverse("management:service-detail", args=[services["outside"].pk])
    assert client.get(forbidden, {"scope_unit": scope_tree["tic"].pk}).status_code == 404


@pytest.mark.parametrize("params", [{"scope_unit": "bad"}, {"scope_mode": "bad"}, {"scope_content": "bad"}])
def test_invalid_explicit_scope_never_falls_back(client, user_factory, params):
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    response = collection(client, "management:service-list", **params)
    assert response.status_code == 400
    assert "page" not in response.context


def test_api_scope_is_optional_and_does_not_filter_detail(client, user_factory, scope_tree):
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    services = services_for_tree(scope_tree)
    response = client.get(
        "/api/v1/portfolio/services/", {"scope_unit": scope_tree["tic"].pk, "scope_mode": "own"}
    )
    assert response.status_code == 200
    assert {item["id"] for item in response.json()["results"]} == {str(services["tic"].pk)}
    response = client.get(
        f"/api/v1/portfolio/services/{services['adm'].pk}/", {"scope_unit": scope_tree["tic"].pk}
    )
    assert response.status_code == 200


def test_institutional_indicators_join_the_list_and_stay_authorized(client, user_factory, scope_tree):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    local = indicator_at(scope_tree["tic"], owner)
    shared = indicator_at(None, owner)
    reader = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    client.force_login(reader)
    response = collection(client, "management:indicator-list", scope_tree["tic"])
    assert service_ids(response) == {local.pk, shared.pk}
    coverage = response.context["analysis"]["coverage"]
    assert [(option["value"], option["count"]) for option in coverage] == [
        ("all", 2),
        ("local", 1),
        ("institutional", 1),
    ]
    assert 'name="scope_content"' in response.content.decode()
    assert service_ids(
        collection(client, "management:indicator-list", scope_tree["tic"], scope_content="local")
    ) == {local.pk}
    response = collection(
        client, "management:indicator-list", scope_tree["tic"], scope_content="institutional"
    )
    assert service_ids(response) == {shared.pk}
    assert (
        client.get(
            reverse("management:indicator-detail", args=[shared.pk]), {"scope_unit": scope_tree["tic"].pk}
        ).status_code
        == 200
    )
    client.force_login(user_factory(role=Role.PROJECT_MANAGER, unit=scope_tree["tic"]))
    assert (
        collection(
            client, "management:indicator-list", scope_tree["tic"], scope_content="institutional"
        ).status_code
        == 403
    )


def test_personal_tasks_and_counts_ignore_general_scope(client, user_factory, scope_tree):
    from datetime import timedelta

    from django.utils import timezone

    from tests.support.work import grant_work_management
    from work.models import Task

    actor = user_factory(role=None)
    grant_work_management(actor, unit=scope_tree["root"])
    tasks = {
        key: Task.objects.create(
            title=key, unit=unit, assignee=actor, due_date=timezone.localdate() - timedelta(days=1)
        )
        for key, unit in scope_tree.items()
    }
    client.force_login(actor)
    response = collection(client, "management:task-list", scope_tree["tic"], "own")
    assert service_ids(response) == {task.pk for key, task in tasks.items() if key != "outside"}
    assert response.context["counters"]["overdue"] == 4
    response = collection(
        client,
        "management:task-list",
        scope_tree["tic"],
        personal_unit=str(scope_tree["adm"].pk),
        personal_mode="own",
    )
    assert service_ids(response) == {tasks["adm"].pk}
    assert response.context["counters"]["overdue"] == 1
    response = collection(client, "management:task-list", scope_tree["tic"], "own", tab="managed")
    assert service_ids(response) == set()  # read inheritance does not grant management in TIC
    grant_work_management(actor, unit=scope_tree["tic"])
    response = collection(client, "management:task-list", scope_tree["tic"], "own", tab="managed")
    assert service_ids(response) == {tasks["tic"].pk}


def test_scope_change_resets_dependent_filters_but_preserves_search(client, user_factory, scope_tree):
    from html.parser import HTMLParser
    from urllib.parse import urlencode

    actor = user_factory(role=Role.SERVICE_ARCHITECT)
    client.force_login(actor)
    target = (
        reverse("management:project-list")
        + "?"
        + urlencode({"unit": str(scope_tree["adm"].pk), "q": "hello", "sort": "title", "page": 4})
    )
    result = client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": scope_tree["tic"].pk, "scope_mode": "own", "next": target},
    )
    query = parse_qs(urlsplit(result.url).query)
    assert query["q"] == ["hello"] and query["sort"] == ["title"]
    assert "unit" not in query and "page" not in query
    result = collection(client, "management:service-list", scope_tree["tic"], "own")

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
            self.hidden = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            # The empty-state "show all units" link widens the scope on purpose.
            if (
                tag == "a"
                and attrs.get("href", "").startswith("/manage/")
                and "data-scope-widen" not in attrs
            ):
                self.links.append(attrs["href"])
            if tag == "input" and attrs.get("name") == "scope_unit":
                self.hidden.append(attrs.get("value"))

    parsed = Links()
    parsed.feed(result.content.decode())
    assert parsed.links
    assert not [
        link
        for link in parsed.links
        if parse_qs(urlsplit(link).query).get("scope_unit") != [str(scope_tree["tic"].pk)]
    ]
    assert str(scope_tree["tic"].pk) in parsed.hidden


def test_unavailable_unit_is_not_disclosed_and_stale_preference_resets(client, user_factory, scope_tree):
    actor = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    client.force_login(actor)
    invalid = collection(client, "management:service-list", scope_tree["outside"])
    assert invalid.status_code == 400
    assert scope_tree["outside"].name.encode() not in invalid.content
    session = client.session
    session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(scope_tree["outside"].pk)
    session.save()
    entry = client.get(reverse("management:service-list"), follow=True)
    assert entry.status_code == 200
    assert MANAGEMENT_UNIT_SCOPE_SESSION_KEY not in client.session


def test_export_freezes_scope_and_rechecks_action_permissions(user_factory, scope_tree):
    from core.models import OrganizationUnit, RoleAssignment
    from core.unit_scope import parse_scope
    from governance.models import Contract, Supplier
    from governance.services.exports import generate_export, request_export

    actor = user_factory(role=Role.CONTRACT_MANAGER)
    supplier = Supplier.objects.create(legal_name="Supplier")
    for key, unit in scope_tree.items():
        Contract.objects.create(number=key.upper(), year=2026, object=key, supplier=supplier, unit=unit)
    scope, _ = parse_scope(actor, {"scope_unit": str(scope_tree["tic"].pk)})
    export, _ = request_export(
        actor=actor, format="CSV", scope=scope, unit_id=str(scope_tree["tic"].pk), filters={"status": ""}
    )
    new = OrganizationUnit.objects.create(code="NEW", name="New", parent=scope_tree["tic"])
    Contract.objects.create(number="NEW", year=2026, object="new", supplier=supplier, unit=new)
    content = bytes(generate_export(export).content).decode("utf-8-sig")
    assert "TIC/2026" in content and "LEAF/2026" in content
    assert "ADM/2026" not in content and "NEW/2026" not in content
    RoleAssignment.objects.filter(user=actor).delete()
    with pytest.raises(PermissionError):
        generate_export(export)


def test_institutional_programs_keep_their_original_authorization(client, user_factory, scope_tree):
    from compliance.models import ComplianceProgram
    from core.models import RoleAssignment

    local = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=scope_tree["tic"])
    shared = ComplianceProgram.objects.create(code="SHARED", name="Shared")
    actor = user_factory(role=Role.COMPLIANCE_MANAGER, unit=scope_tree["tic"])
    client.force_login(actor)
    response = collection(client, "compliance:program-list", scope_tree["tic"], scope_content="institutional")
    assert not list(response.context["page"])
    assert client.get(reverse("compliance:program-detail", args=[shared.pk])).status_code == 403
    RoleAssignment.objects.create(user=actor, role=Role.COMPLIANCE_MANAGER)
    response = collection(client, "compliance:program-list", scope_tree["tic"])
    assert service_ids(response) == {local.pk, shared.pk}
    response = collection(client, "compliance:program-list", scope_tree["tic"], scope_content="local")
    assert service_ids(response) == {local.pk}
    response = collection(client, "compliance:program-list", scope_tree["tic"], scope_content="institutional")
    assert service_ids(response) == {shared.pk}


def test_organization_does_not_reveal_unauthorized_ancestors(client, user_factory, scope_tree):
    scope_tree["root"].name = "Restricted ancestor name"
    scope_tree["root"].save(update_fields=["name"])
    client.force_login(user_factory(role=Role.VIEWER, unit=scope_tree["tic"]))
    response = collection(client, "management:organization", scope_tree["tic"])
    assert response.status_code == 200
    assert {unit.pk for unit in response.context["units"]} == {scope_tree["tic"].pk, scope_tree["leaf"].pk}
    assert scope_tree["root"].name.encode() not in response.content
    assert scope_tree["outside"].name.encode() not in response.content


def test_filtered_export_reports_records_without_export_grant(user_factory, scope_tree):
    from core.models import AccessRole, Capability, RoleAssignment
    from core.unit_scope import parse_scope
    from governance.models import Contract, Supplier
    from governance.services.exports import generate_export, request_export

    actor = user_factory(role=None)
    for action, unit in [("read", scope_tree["root"]), ("export", scope_tree["tic"])]:
        role = AccessRole.objects.create(code="EXPORT_" + action, name=action)
        role.capabilities.add(
            *Capability.objects.filter(pk__in={"contracts.records.read", "contracts.records." + action})
        )
        RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Exporter")
    for key in ("tic", "leaf"):
        Contract.objects.create(
            number=key, year=2026, object="Matching", unit=scope_tree[key], supplier=supplier
        )
    scope, _ = parse_scope(actor, {"scope_unit": str(scope_tree["root"].pk)})
    export, _ = request_export(
        actor=actor, format="CSV", scope=scope, unit_id=str(scope_tree["root"].pk), filters={"q": "Matching"}
    )
    generated = generate_export(export)
    assert generated.parameters["excluded_count"] == 1
    content = bytes(generated.content).decode("utf-8-sig")
    assert "tic/2026" in content and "leaf/2026" not in content


def test_scope_change_keeps_compatible_unit_filter(client, user_factory, scope_tree):
    from urllib.parse import urlencode

    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    target = (
        reverse("management:service-list")
        + "?"
        + urlencode({"unit": scope_tree["leaf"].pk, "q": "infra", "page": 2})
    )
    response = client.post(
        reverse("management:unit-scope-select"), {"scope_unit": scope_tree["tic"].pk, "next": target}
    )
    params = parse_qs(urlsplit(response.url).query)
    assert params["unit"] == [str(scope_tree["leaf"].pk)]
    assert params["q"] == ["infra"] and "page" not in params


def test_report_list_ignores_scope_and_overviews_stay_local(client, user_factory, scope_tree):
    from compliance.models import ComplianceProgram, ComplianceReport, ReportFormat
    from core.models import RoleAssignment
    from core.unit_scope import scope_url

    actor = user_factory(role=Role.COMPLIANCE_MANAGER, unit=scope_tree["tic"])
    RoleAssignment.objects.create(user=actor, role=Role.COMPLIANCE_MANAGER)
    local = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=scope_tree["tic"])
    shared = ComplianceProgram.objects.create(code="SHARED", name="Shared")
    for program in (local, shared):
        ComplianceReport.objects.create(program=program, format=ReportFormat.values[0], requested_by=actor)
    client.force_login(actor)
    response = collection(client, "compliance:report-list", scope_content="institutional")
    assert {report.program_id for report in response.context["page"]} == {local.pk, shared.pk}
    target = scope_url(response.wsgi_request, reverse("management:governance-overview"))
    assert parse_qs(urlsplit(target).query)["scope_content"] == ["local"]


def test_api_scope_keeps_the_units_direct_finance_records(client, user_factory, unit, other_unit):
    # Direct entries and forecasts have no contract: their unit is the appropriation's.
    from datetime import date
    from decimal import Decimal

    from django.utils import timezone

    from governance.models import BudgetAppropriation, FinancialEntry, FinancialForecast, Supplier

    today = timezone.localdate()
    supplier = Supplier.objects.create(legal_name="Direct supplier")
    for code, owner in (("MINE", unit), ("THEIRS", other_unit)):
        appropriation = BudgetAppropriation.objects.create(
            fiscal_year=today.year, unit=owner, code=code, name="IT", initial_amount=Decimal("1000")
        )
        FinancialEntry.objects.create(
            supplier=supplier,
            appropriation=appropriation,
            description="Licences",
            entry_type="COMMITMENT",
            amount=Decimal("100"),
            reference=f"NE-{code}",
            occurred_on=today,
            fiscal_year=today.year,
        )
        FinancialForecast.objects.create(
            appropriation=appropriation,
            supplier=supplier,
            description="Expected",
            period=date(today.year, 5, 1),
            amount=Decimal("10"),
        )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER))
    for path in ("entries", "forecasts"):
        url = f"/api/v1/management/finance/{path}/"
        assert client.get(url).json()["count"] == 2
        assert client.get(url, {"scope_unit": unit.pk, "scope_mode": "own"}).json()["count"] == 1


def test_api_risk_list_keeps_risks_linked_to_findings_in_scope(client, user_factory, unit, other_unit):
    # The risk list also shows another unit's risk raised from a finding of the selected unit.
    from datetime import timedelta

    from django.utils import timezone

    from compliance.models import (
        ComplianceFinding,
        ComplianceProgram,
        ExternalAuditEngagement,
        ExternalAuditReport,
    )
    from governance.grc_models import RiskInstitutionalOrigin
    from tests.support.risk_governance import create_risk

    today = timezone.localdate()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit)
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-1",
        title="Audit",
        audit_firm="External Audit",
        scope="Program controls.",
        starts_on=today - timedelta(days=10),
        registered_by=manager,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-1",
        title="Report",
        issuer="External Audit",
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today + timedelta(days=10),
        file="compliance/external-audit-reports/report.pdf",
        original_name="report.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=manager,
    )
    finding = ComplianceFinding.objects.create(
        program=program, external_report=report, title="Control failure", description="Gap"
    )
    create_risk(unit, manager, code="R-OWN")
    linked = create_risk(other_unit, manager, code="R-LINKED")
    create_risk(other_unit, manager, code="R-OTHER")
    RiskInstitutionalOrigin.objects.create(risk=linked, finding=finding)
    client.force_login(manager)
    params = {"scope_unit": unit.pk, "scope_mode": "own"}
    page = client.get(reverse("management:risk-list"), params)
    api = client.get("/api/v1/management/risks/", params).json()["results"]
    assert {risk.code for risk in page.context["page"]} == {"R-OWN", "R-LINKED"}
    assert {row["code"] for row in api} == {"R-OWN", "R-LINKED"}


@pytest.mark.parametrize(
    ("route", "kwargs", "expected_policy", "canonical"),
    [
        ("management:finance", {}, "collection", True),
        ("management:finance-accrual", {}, "collection", True),
        ("management:finance-cash", {}, "collection", True),
        ("management:finance-carryover", {}, "collection", True),
        ("management:finance-export-appropriations", {}, "collection", False),
        ("management:finance-export-projection", {}, "collection", False),
        ("management:architecture", {}, "collection", True),
        ("management:architecture-matrices", {}, "collection", True),
        ("management:architecture-graph", {}, "collection", False),
        ("management:architecture-export", {}, "collection", False),
        ("management:acquisition-items", {}, "collection", True),
        ("management:risk-program", {}, "collection", True),
        ("management:scf-reference-list", {}, "global", False),
        ("management:scf-reference-kind-list", {"kind": "risks"}, "global", False),
        ("compliance:catalog-translation-list", {}, "global", False),
        ("management:task-template-list", {}, "global", False),
        ("management:project-template-list", {}, "global", False),
        ("management:process-connector-list", {}, "global", False),
        ("management:acquisition-catalog-list", {}, "global", False),
        ("management:help", {}, "global", False),
        ("management:notification-list", {}, "personal", False),
        ("management:notification-settings", {}, "personal", False),
        ("management:my-access", {}, "personal", False),
        ("management:my-mcp-keys", {}, "personal", False),
    ],
)
def test_route_policies_and_canonicalization(user_factory, route, kwargs, expected_policy, canonical):
    from django.test import RequestFactory
    from django.urls import resolve

    from core.unit_scope import bind_management_unit_scope

    path = reverse(route, kwargs=kwargs)
    request = RequestFactory().get(path)
    request.user = user_factory(role=Role.GOVERNANCE_MANAGER)
    request.session = {}
    request.resolver_match = resolve(path)
    bind_management_unit_scope(request)
    assert request.analysis_policy == expected_policy
    assert request.analysis_canonicalize is canonical


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/governance/architecture/elements/health/",
        "/api/v1/management/service-management/agreements/outcomes/",
        "/api/v1/management/finance/appropriations/export.xlsx/",
    ],
)
def test_api_aggregate_and_export_actions_enable_explicit_scope(user_factory, scope_tree, path):
    from django.test import RequestFactory
    from django.urls import resolve

    from core.unit_scope import bind_management_unit_scope

    request = RequestFactory().get(path, {"scope_unit": str(scope_tree["tic"].pk)})
    request.user = user_factory(role=Role.GOVERNANCE_MANAGER)
    request.session = {}
    request.resolver_match = resolve(path)
    bind_management_unit_scope(request)
    assert request.analysis_policy == "collection"
    assert request.user._analysis_enabled is True


def test_finance_overview_and_exports_follow_analysis_scope(client, user_factory, unit, other_unit):
    from decimal import Decimal
    from io import BytesIO

    from django.utils import timezone
    from openpyxl import load_workbook

    from governance.models import BudgetAppropriation

    year = timezone.localdate().year
    BudgetAppropriation.objects.create(
        code="APP-A",
        name="Appropriation A",
        unit=unit,
        fiscal_year=year,
        initial_amount=Decimal("100"),
    )
    BudgetAppropriation.objects.create(
        code="APP-B",
        name="Appropriation B",
        unit=other_unit,
        fiscal_year=year,
        initial_amount=Decimal("250"),
    )
    BudgetAppropriation.objects.create(
        code="APP-A-PREV",
        name="Prior appropriation A",
        unit=unit,
        fiscal_year=year - 1,
        initial_amount=Decimal("75"),
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER))
    finance_url = reverse("management:finance")
    client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": other_unit.pk, "scope_mode": "own", "next": finance_url},
    )

    overview = collection(client, "management:finance", unit, "own", year=year)
    assert overview.status_code == 200
    assert overview.context["totals"]["authorized"] == Decimal("100")
    year_form = next(
        part.rsplit("<form", 1)[-1] for part in overview.text.split("</form>") if 'id="finance-year"' in part
    )
    year_fields = {
        attrs["name"]: attrs["value"]
        for tag, attrs in Elements(year_form).elements
        if tag == "input" and attrs.get("type") == "hidden"
    }
    prior_year = client.get(finance_url, {**year_fields, "year": year - 1})
    assert prior_year.context["totals"]["authorized"] == Decimal("75")
    assert prior_year.wsgi_request.analysis_scope.mode == "own"

    direct_export = client.get(
        reverse("management:finance-export-appropriations"),
        {"year": year},
        follow_scope=False,
    )
    assert direct_export.status_code == 200

    scoped_export = client.get(
        reverse("management:finance-export-appropriations"),
        {"year": year, "scope_unit": str(unit.pk), "scope_mode": "own"},
        follow_scope=False,
    )
    assert scoped_export.status_code == 200
    sheet = load_workbook(BytesIO(scoped_export.content)).active
    codes = [row[0] for row in sheet.iter_rows(min_row=2, values_only=True)]
    assert codes == ["APP-A"]


def test_architecture_landing_matrices_graph_and_export_follow_analysis_scope(
    client, user_factory, unit, other_unit
):
    from governance.services import architecture as arch
    from tests.support.architecture import element

    owner = user_factory(role=Role.SERVICE_ARCHITECT)
    reviewer = user_factory(role=Role.SERVICE_ARCHITECT)
    el_a = element(owner, unit, code="ARC-A", title="Element A")
    el_b = element(owner, other_unit, code="ARC-B", title="Element B")
    arch.verify(reviewer, el_a, "Verified in review")
    arch.verify(reviewer, el_b, "Verified in review")
    client.force_login(owner)
    params = {"scope_unit": str(unit.pk), "scope_mode": "own"}
    client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": other_unit.pk, "scope_mode": "own", "next": reverse("management:architecture")},
    )

    landing = client.get(reverse("management:architecture"), params)
    assert landing.status_code == 200
    assert {item.code for item in landing.context["page"]} == {"ARC-A"}

    matrices = client.get(reverse("management:architecture-matrices"), params)
    assert matrices.status_code == 200
    assert {item.code for item in matrices.context["elements"]} == {"ARC-A"}
    assert f"scope_unit={unit.pk}" in matrices.content.decode()

    graph = client.get(reverse("management:architecture-graph"), params, follow_scope=False)
    assert graph.status_code == 200
    [node] = graph.json()["nodes"]
    assert node["data"]["label"] == "Element A"
    detail = client.get(node["data"]["url"])
    assert detail.status_code == 200
    assert detail.wsgi_request.analysis_scope.unit_id == str(unit.pk)
    assert detail.wsgi_request.analysis_scope.mode == "own"

    exported = client.get(
        reverse("management:architecture-export"), {**params, "format": "csv"}, follow_scope=False
    )
    assert exported.status_code == 200
    body = exported.content.decode()
    assert "ARC-A" in body and "ARC-B" not in body


def test_pool_policies_and_publication_sources_follow_analysis_scope(client, user_factory, unit, other_unit):
    from core.models import AccessRole
    from governance.models import InstitutionalPage, Service, ServiceType
    from work.models import TaskPoolPolicy

    role = AccessRole.objects.get(code=Role.VIEWER)
    manager = user_factory(role=Role.PROJECT_MANAGER)
    TaskPoolPolicy.objects.create(
        unit=unit, required_role=role, self_claim_enabled=True, configured_by=manager
    )
    TaskPoolPolicy.objects.create(
        unit=other_unit, required_role=role, self_claim_enabled=True, configured_by=manager
    )
    client.force_login(manager)
    pool_page = collection(client, "management:pool-policy-list", unit, "own")
    assert {policy.unit_id for policy in pool_page.context["page"]} == {unit.pk}

    owner = user_factory(role=Role.EDITOR)
    Service.objects.create(
        name="Svc Unit A",
        unit=unit,
        service_type=ServiceType.BUSINESS,
        description="A",
        owner=owner,
    )
    Service.objects.create(
        name="Svc Unit B",
        unit=other_unit,
        service_type=ServiceType.BUSINESS,
        description="B",
        owner=owner,
    )
    InstitutionalPage.objects.create(slug="org-page", title="Org Page", body="Body", active=True)

    client.force_login(owner)
    both = collection(client, "management:publication-source-list", unit, "own", scope_content="all")
    titles_all = {row["title"] for row in both.context["page"]}
    assert "Svc Unit A" in titles_all
    assert "Org Page" in titles_all
    assert "Svc Unit B" not in titles_all

    local_only = collection(client, "management:publication-source-list", unit, "own", scope_content="local")
    assert {row["title"] for row in local_only.context["page"]} == {"Svc Unit A"}

    org_only = collection(
        client, "management:publication-source-list", unit, "own", scope_content="institutional"
    )
    assert "Org Page" in {row["title"] for row in org_only.context["page"]}
    assert "Svc Unit A" not in {row["title"] for row in org_only.context["page"]}
    clear_url = next(
        attrs["href"]
        for tag, attrs in Elements(org_only.text).elements
        if tag == "a" and attrs.get("class") == "filter-clear"
    )
    cleared = client.get(clear_url)
    assert {row["title"] for row in cleared.context["page"]} == titles_all
    assert cleared.wsgi_request.analysis_scope.parameters() == {
        "scope_unit": str(unit.pk),
        "scope_mode": "own",
        "scope_content": "all",
    }


def test_selector_unchecking_inactive_and_invalid_scope_label(client, user_factory, scope_tree):
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    services_url = reverse("management:service-list")
    checked = client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": str(scope_tree["tic"].pk), "scope_inactive": "1", "next": services_url},
    )
    assert "scope_inactive=1" in checked.url

    unchecked = client.post(
        reverse("management:unit-scope-select"),
        {"scope_unit": str(scope_tree["tic"].pk), "next": checked.url},
    )
    assert "scope_inactive" not in unchecked.url

    invalid = client.get(services_url, {"scope_unit": "not-a-uuid"})
    assert invalid.status_code == 400
    assert "<strong>Invalid analysis scope</strong>" in invalid.content.decode()


def test_analysis_notice_state_direct_indirect_and_institutional_records(user_factory, scope_tree):
    from types import SimpleNamespace

    from django.test import RequestFactory
    from django.urls import resolve

    from compliance.models import ComplianceProgram
    from core.unit_scope import bind_management_unit_scope
    from governance.templatetags.analysis_scope import analysis_notice_state

    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    path = reverse("management:service-detail", args=[scope_tree["adm"].pk])
    request = RequestFactory().get(path, {"scope_unit": str(scope_tree["tic"].pk), "scope_mode": "own"})
    request.user = user
    request.session = {}
    request.resolver_match = resolve(path)
    bind_management_unit_scope(request)

    adm_obj = SimpleNamespace(unit_id=scope_tree["adm"].pk)
    tic_obj = SimpleNamespace(unit_id=scope_tree["tic"].pk)
    for key in ("decision", "change", "plan", "evaluation", "appropriation", "routine"):
        state = analysis_notice_state({"request": request, key: adm_obj})
        assert state["outside"] is True
        assert state.get("unit_url")

    # Indirect compliance lookups + list-typed evidence in finding_detail stay safe.
    adm_program = ComplianceProgram(code="ADM-P", name="ADM", unit=scope_tree["adm"])
    finding = SimpleNamespace(program=adm_program)
    assert analysis_notice_state({"request": request, "finding": finding, "evidence": []})["outside"] is True
    assessment = SimpleNamespace(campaign=SimpleNamespace(program=adm_program))
    assert analysis_notice_state({"request": request, "assessment": assessment})["outside"] is True
    assert (
        analysis_notice_state({"request": request, "entry": SimpleNamespace(contract=tic_obj)})["outside"]
        is False
    )

    # Organization-wide institutional records (unit_id=None) are not flagged as outside.
    org_program = ComplianceProgram(code="ORG-P", name="Org", unit=None)
    assert analysis_notice_state({"request": request, "program": org_program})["outside"] is False
    assert (
        analysis_notice_state({"request": request, "finding": SimpleNamespace(program=org_program)})[
            "outside"
        ]
        is False
    )
