from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from compliance.models import (
    ComplianceFinding,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingResponse,
    FindingResponseStatus,
    FindingSeverity,
)
from compliance.services.dashboard import FindingStatus, with_finding_status
from compliance.services.dispositions import decide_disposition
from core.models import Role
from governance.models import (
    Contract,
    ContractObligation,
    FinancialEntry,
    GovernanceRisk,
    ICTPlan,
    ICTPlanRevision,
    ObligationStatus,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningMonitoringPeriod,
    ReferenceValueKind,
    RiskResponse,
    Supplier,
)
from governance.services.planning import create_monitoring_periods, create_plan_revision
from tests.support.access_tokens import mcp_key, rpc
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.compliance_campaigns import later_assessment, running_campaign
from tests.support.governance_oversight import reference
from tests.support.it_processes import make_process
from tests.support.planning_workspace import planning_case as _planning_case
from tests.support.project_workspace import task_for

planning_case = _planning_case
catalog_factory = _catalog_factory
pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _api(user):
    if user.is_superuser and user.has_usable_password():
        # A superuser with a password must confirm TOTP; one signing in through SSO has none.
        user.set_unusable_password()
        user.save(update_fields=["password"])
    client = APIClient()
    client.force_authenticate(user)
    return client


def _ids(response):
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["results"]}


@pytest.fixture
def contracts(unit, other_unit):
    today = timezone.localdate()
    supplier = Supplier.objects.create(legal_name="Acme Supply", tax_id="11222333000181", tax_country="BR")
    soon = Contract.objects.create(
        number="7", year=2026, object="Cloud hosting", supplier=supplier, unit=unit
    )
    later = Contract.objects.create(
        number="8", year=2026, object="Printers", supplier=supplier, unit=other_unit
    )
    # The term comes from the instruments on save; set it directly.
    Contract.objects.filter(pk=soon.pk).update(current_end_date=today + timedelta(days=20))
    Contract.objects.filter(pk=later.pk).update(current_end_date=today + timedelta(days=200))
    return soon, later


def test_contract_filters_follow_the_contract_list(contracts, user_factory, other_unit):
    soon, later = contracts
    api = _api(user_factory(role=Role.CONTRACT_MANAGER))
    url = "/api/v1/portfolio/contracts/"
    assert _ids(api.get(url, {"q": "hosting"})) == {str(soon.pk)}
    assert _ids(api.get(url, {"q": "acme"})) == {str(soon.pk), str(later.pk)}
    assert _ids(api.get(url, {"unit": str(other_unit.pk)})) == {str(later.pk)}
    assert _ids(api.get(url, {"expires_within": 30})) == {str(soon.pk)}
    assert _ids(api.get(url, {"expires_within": 365})) == {str(soon.pk), str(later.pk)}
    Contract.objects.filter(pk=later.pk).update(current_end_date=timezone.localdate() - timedelta(days=1))
    assert _ids(api.get(url, {"status": "EXPIRED"})) == {str(later.pk)}
    assert _ids(api.get(url, {"status": "NORMAL"})) == {str(soon.pk)}
    refused = api.get(url, {"unit": "not-a-uuid", "expires_within": "-1"})
    assert refused.status_code == 400
    assert "unit" in refused.json()["error"]["detail"]
    assert "status" in api.get(url, {"status": "LATE"}).json()["error"]["detail"]


def test_obligation_and_ledger_filters(contracts, user_factory):
    soon, later = contracts
    today = timezone.localdate()
    late = ContractObligation.objects.create(
        contract=soon, title="Report", description="Monthly report", due_date=today - timedelta(days=1)
    )
    upcoming = ContractObligation.objects.create(
        contract=soon, title="Audit", description="Yearly audit", due_date=today + timedelta(days=9)
    )
    waived = ContractObligation.objects.create(
        contract=later,
        title="Backup",
        description="Backup test",
        due_date=today - timedelta(days=3),
        status=ObligationStatus.WAIVED,
        notes="Not applicable.",
    )
    assert late.is_overdue and not upcoming.is_overdue and not waived.is_overdue
    api = _api(user_factory(role=Role.CONTRACT_MANAGER))
    url = "/api/v1/portfolio/contracts/obligations/"
    assert _ids(api.get(url, {"contract": str(soon.pk)})) == {str(late.pk), str(upcoming.pk)}
    assert _ids(api.get(url, {"overdue": "true"})) == {str(late.pk)}
    assert _ids(api.get(url, {"overdue": "false"})) == {str(upcoming.pk), str(waived.pk)}
    assert _ids(api.get(url, {"status": "WAIVED"})) == {str(waived.pk)}
    assert "overdue" in api.get(url, {"overdue": "maybe"}).json()["error"]["detail"]
    assert "contract" in api.get(url, {"contract": "x"}).json()["error"]["detail"]

    entries = {
        kind: FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=contract,
            entry_type=kind,
            amount=Decimal("10"),
            reference=f"NE-{kind}",
            occurred_on=today,
            fiscal_year=today.year,
        )
        for kind, contract in (("COMMITMENT", soon), ("ADJUSTMENT", later))
    }
    url = "/api/v1/portfolio/contracts/financial-entries/"
    assert _ids(api.get(url, {"contract": str(later.pk)})) == {str(entries["ADJUSTMENT"].pk)}
    assert _ids(api.get(url, {"entry_type": "COMMITMENT"})) == {str(entries["COMMITMENT"].pk)}
    assert "entry_type" in api.get(url, {"entry_type": "GIFT"}).json()["error"]["detail"]


def test_process_search(user_factory, unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    match = make_process(unit, owner, code="INC-01", name="Incident handling")
    make_process(unit, owner, code="CHG-01", name="Change control")
    api = _api(owner)
    assert _ids(api.get("/api/v1/portfolio/processes/", {"q": "incident"})) == {str(match.pk)}
    assert _ids(api.get("/api/v1/portfolio/processes/", {"q": "inc-0"})) == {str(match.pk)}


@pytest.fixture
def findings(user_factory, unit, catalog_factory):
    from compliance.models import ComplianceProgram

    today = timezone.localdate()
    owner = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="FLT", name="Filtered program")
    verifier, verified_campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    other_program = verified_campaign.program
    risk = GovernanceRisk.objects.create(
        code="R-FLT",
        title="Data loss",
        description="Backups fail",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        unit=unit,
        owner=user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit),
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=1,
        response=RiskResponse.MITIGATE,
        treatment_plan="Follow up on the finding.",
        next_review=today + timedelta(days=30),
    )

    def report(target, suffix):
        engagement = ExternalAuditEngagement.objects.create(
            program=target,
            reference=f"AUD-{suffix}",
            title="Audit",
            audit_firm="External Audit",
            scope="Controls.",
            starts_on=today - timedelta(days=10),
            status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
            registered_by=owner,
        )
        return ExternalAuditReport.objects.create(
            engagement=engagement,
            program=target,
            reference=f"REL-{suffix}",
            title="Report",
            issuer="External Audit",
            issued_on=today - timedelta(days=5),
            received_on=today - timedelta(days=4),
            response_due_date=today + timedelta(days=10),
            file=f"compliance/external-audit-reports/{suffix}.pdf",
            original_name=f"{suffix}.pdf",
            mime_type="application/pdf",
            size=1,
            sha256="a" * 64,
            registered_by=owner,
        )

    source, other_source = report(program, "A"), report(other_program, "B")

    def finding(reference_code, target_report=source, **values):
        return ComplianceFinding.objects.create(
            program=target_report.program,
            external_report=target_report,
            reference=reference_code,
            title=f"Finding {reference_code}",
            description="Observation",
            owner=owner,
            **values,
        )

    awaiting = finding("F-AWAIT", response_due_date=today + timedelta(days=5), severity=FindingSeverity.HIGH)
    overdue = finding("F-LATE", response_due_date=today - timedelta(days=1))
    # Replied late: a sent reply is no longer overdue.
    replied = {"response_due_date": today - timedelta(days=2), "risk_disposition": "LINKED"}
    closed = finding("F-DONE", target_report=other_source, severity=FindingSeverity.MEDIUM, **replied)
    closed.risks.add(risk)
    FindingResponse.objects.create(
        finding=closed, revision=1, response_text="R", status=FindingResponseStatus.SENT, prepared_by=owner
    )
    # A sent external response alone cannot close follow-up: record the destination
    # and a later approved assessment of the linked control as well.
    assert with_finding_status(ComplianceFinding.objects.filter(pk=closed.pk)).get().finding_status == "OPEN"
    closed.related_controls.add(assessment.program_control.control)
    decide_disposition(
        closed, owner, decision="KEEP", rationale="Correction verified by the later assessment"
    )
    assert with_finding_status(ComplianceFinding.objects.filter(pk=closed.pk)).get().finding_status == "OPEN"
    later_assessment(verifier, assessment, "CONFORMS", finding=closed)
    remediating = finding(
        "F-OPEN",
        target_report=other_source,
        remediation_due_date=today + timedelta(days=9),
        **replied,
    )
    remediating.risks.add(risk)
    FindingResponse.objects.create(
        finding=remediating,
        revision=1,
        response_text="R",
        status=FindingResponseStatus.SENT,
        prepared_by=owner,
    )
    FindingAction.objects.create(
        finding=remediating,
        title="Fix",
        description="Fix it",
        owner=owner,
        due_date=today + timedelta(days=9),
    )
    return owner, program, {"awaiting": awaiting, "overdue": overdue, "closed": closed, "open": remediating}


def test_findings_have_the_tracking_status_and_filter_by_it(findings):
    owner, program, rows = findings
    api = _api(owner)
    url = "/api/v1/management/compliance/findings/"
    listed = {row["id"]: row for row in api.get(url).json()["results"]}
    expected = {
        "awaiting": FindingStatus.AWAITING_RESPONSE,
        "overdue": FindingStatus.OVERDUE,
        "closed": FindingStatus.CLOSED,
        "open": FindingStatus.OPEN,
    }
    for key, status in expected.items():
        row = listed[str(rows[key].pk)]
        assert (row["status"], row["status_label"]) == (status.value, str(status.label)), key
        assert _ids(api.get(url, {"status": status.value})) == {str(rows[key].pk)}
    # The tracking page lists exactly the findings that are not closed.
    from compliance.views import filter_tracking_rows

    tracked, _cleaned = filter_tracking_rows(owner, {"type": "finding"})
    assert {row["title"] for row in tracked} == {rows[key].title for key in ("awaiting", "overdue", "open")}

    assert _ids(api.get(url, {"program": str(program.pk)})) == {
        str(rows["awaiting"].pk),
        str(rows["overdue"].pk),
    }
    assert _ids(api.get(url, {"severity": "HIGH"})) == {str(rows["awaiting"].pk)}
    assert _ids(api.get(url, {"q": "F-DONE"})) == {str(rows["closed"].pk)}
    assert "program" in api.get(url, {"program": "nope"}).json()["error"]["detail"]

    # A detail read back unchanged saves; sending another status is still refused.
    detail = f"{url}{rows['open'].pk}/"
    body = api.get(detail).json()
    assert body["status"] == FindingStatus.OPEN
    saved = api.patch(detail, {"status": body["status"], "severity": "LOW"}, format="json")
    assert saved.status_code == 200, saved.content
    refused = api.patch(detail, {"status": FindingStatus.CLOSED}, format="json")
    assert refused.status_code == 400


def _approved_with_draft(planning_case):
    manager, _approver, _cycle, _foundation, _need, revision, action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    revision.refresh_from_db()
    period = create_monitoring_periods(revision)[0]
    PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status=PlanningActionStatus.AT_RISK,
        progress_percent=62,
        narrative="Supplier delayed.",
        updated_by=manager,
    )
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    draft = create_plan_revision(revision.plan, manager)
    return manager, revision, draft, action, period


def test_planning_rows_tell_the_revision_in_force_and_the_official_action_status(planning_case):
    manager, revision, draft, action, period = _approved_with_draft(planning_case)
    api = _api(manager)
    url = "/api/v1/management/planning/actions/"
    rows = {row["id"]: row for row in api.get(url).json()["results"]}
    current = rows[str(action.pk)]
    assert (current["plan_revision_state"], current["in_force"]) == ("APPROVED", True)
    assert current["plan_revision_state_label"] == "Approved"
    assert (current["current_status"], current["current_progress_percent"]) == ("AT_RISK", 62)
    assert current["status_period"] == str(period.pk)
    assert current["status_period_end"] == period.period_end.isoformat()
    copy = rows[str(draft.planningactions.get(code=action.code).pk)]
    assert (copy["plan_revision_state"], copy["in_force"], copy["current_status"]) == ("DRAFT", False, None)
    # A single read takes the same status without the list's prefetch.
    assert api.get(f"{url}{action.pk}/").json()["current_status"] == "AT_RISK"

    in_force = _ids(api.get(url, {"in_force": "true"}))
    assert str(action.pk) in in_force and copy["id"] not in in_force
    assert _ids(api.get(url, {"revision_state": "DRAFT"})) == set(
        str(pk) for pk in draft.planningactions.values_list("pk", flat=True)
    )
    assert _ids(api.get(url, {"plan_revision": str(revision.pk)})) == set(
        str(pk) for pk in revision.planningactions.values_list("pk", flat=True)
    )
    assert "plan_revision" in api.get(url, {"plan_revision": "bad"}).json()["error"]["detail"]
    assert "revision_state" in api.get(url, {"revision_state": "LIVE"}).json()["error"]["detail"]

    budget = api.get("/api/v1/management/planning/budget/", {"in_force": "true"}).json()["results"]
    assert budget and all(row["in_force"] and row["plan_revision_state"] == "APPROVED" for row in budget)
    drafts = api.get("/api/v1/management/planning/budget/", {"in_force": "false"}).json()["results"]
    assert drafts and not any(row["in_force"] for row in drafts)
    assert api.get("/api/v1/management/planning/risks/", {"in_force": "true"}).status_code == 200


def test_action_link_lists_are_plain_arrays_and_project_tasks_get_their_own_message(planning_case, unit):
    from work.services import create_project, create_task

    manager, revision, _draft, action, _period = _approved_with_draft(planning_case)
    api = _api(manager)
    base = f"/api/v1/management/planning/actions/{action.pk}"
    for name in ("tasks", "routines", "projects"):
        assert isinstance(api.get(f"{base}/{name}/").json(), list), name

    project = create_project(
        actor=manager,
        code="FLT",
        title="Filtered project",
        description="Test",
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        approach="TRADITIONAL",
    )
    in_project = task_for(manager, project, "Inside")
    refused = api.post(f"{base}/tasks/", {"task": str(in_project.pk)}, format="json")
    assert refused.status_code == 400
    assert refused.json()["error"]["detail"]["task"] == [
        "Only tasks without a project can be linked to a plan action. Link the task's project to the action "
        "instead."
    ]
    standalone = create_task(actor=manager, title="Alone", assignee=manager, unit=unit)
    linked = api.post(f"{base}/tasks/", {"task": str(standalone.pk)}, format="json")
    assert linked.status_code == 200 and [row["id"] for row in linked.json()] == [str(standalone.pk)]


def test_mcp_names_no_declared_filter_as_ignored(client, user_factory):
    _key, raw = mcp_key(user_factory(role=Role.ADMIN))
    queries = {
        "portfolio/contracts": {"q": "x", "unit": "", "expires_within": 30, "status": "NORMAL"},
        "portfolio/contracts/obligations": {"contract": "", "status": "PENDING", "overdue": "true"},
        "portfolio/contracts/financial-entries": {"contract": "", "entry_type": "PAYMENT"},
        "portfolio/processes": {"q": "x"},
        "management/compliance/findings": {"q": "x", "severity": "LOW", "program": "", "status": "OPEN"},
        "management/planning/actions": {"plan_revision": "", "revision_state": "DRAFT", "in_force": "true"},
        "management/planning/budget": {"plan_revision": "", "revision_state": "DRAFT", "in_force": "true"},
        "management/planning/risks": {"plan_revision": "", "revision_state": "DRAFT", "in_force": "true"},
    }
    for path, query in queries.items():
        result = rpc(client, raw, "tools/call", {"name": "get", "arguments": {"path": path, "query": query}})
        content = result.json()["result"]["content"]
        assert not content[0]["text"].startswith("400"), (path, content[0]["text"][:300])
        assert len(content) == 1, (path, content[1:])
    ignored = rpc(
        client,
        raw,
        "tools/call",
        {"name": "get", "arguments": {"path": "portfolio/processes", "query": {"owner_name": "x"}}},
    )
    assert "owner_name" in ignored.json()["result"]["content"][-1]["text"]
