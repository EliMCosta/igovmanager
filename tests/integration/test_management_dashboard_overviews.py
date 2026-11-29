from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ProgramControl,
    RequirementClass,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from core.models import BackgroundJob, JobStatus, ModuleConfiguration, OrganizationUnit, Role, RoleAssignment
from governance.models import (
    Contract,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
    ITProcess,
    Lifecycle,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierStatus,
)
from governance.services.dashboard import _breakdown_rows, _unit_breakdown
from governance.services.publication import prepare_draft, submit_for_review
from tests.support.client import without_analysis, without_analysis_html
from tests.support.management_dashboard import _kpi, _reference, _select_unit
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management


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
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance", sort_order=1)
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governance",
        description="Define controls.",
        weight=5,
        content_hash="e" * 64,
    )
    program = ComplianceProgram.objects.create(code="UNIT", name="Program", unit=unit)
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
        name="Campaign",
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
        name="Cancelled campaign",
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
    assert not any(item["domain"] == "Compliance" for item in response.context["priorities"])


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
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance", sort_order=1)
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governance",
        description="Define controls.",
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
        name="IT campaign",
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

    aggregate = client.get(reverse("management:grc-overview"))
    assert _kpi(aggregate, "Compliance coverage")["value"] == 50

    compliance_url = reverse("management:grc-overview") + "?tab=compliance"
    selection = _select_unit(client, unit, next_url=compliance_url)
    assert selection.status_code == 302
    assert without_analysis(selection.url) == compliance_url

    compliance = client.get(compliance_url)
    assert compliance.context["compliance_dashboard"]["coverage"] == 100
    assert compliance.context["compliance_dashboard"]["control_count"] == 1
    assert compliance.context["compliance_dashboard"]["approved_count"] == 1
    assert compliance.context["management_unit_scope"]["selected_id"] == str(unit.pk)

    root = OrganizationUnit.objects.create(code="ROOT", name="Whole organization")
    for child in [unit, other_unit]:
        child.parent = root
        child.save(update_fields=["parent"])
    current_control(None, "INSTITUTIONAL")
    assert _select_unit(client, None).status_code == 302
    consolidated = client.get(reverse("management:grc-overview"))
    compliance = client.get(compliance_url)
    # The whole scope counts the organizational control with the units' ones.
    assert compliance.context["compliance_dashboard"]["control_count"] == 3
    assert compliance.context["compliance_dashboard"]["approved_count"] == 1
    assert (
        compliance.context["compliance_dashboard"]["coverage"]
        == _kpi(consolidated, "Compliance coverage")["value"]
    )
    assert compliance.context["compliance_dashboard"]["coverage"] == 33


@pytest.mark.django_db
def test_overview_and_compliance_dashboard_report_the_same_posture(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release = SCFCatalogRelease.objects.create(
        version="same-posture", source_hash="3" * 64, source_name="scf.csv", imported_by=manager, summary={}
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance", sort_order=1)
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governance",
        description="Define controls.",
        weight=5,
        content_hash="4" * 64,
    )
    for program_unit, code in ((unit, "TIC"), (None, "INSTITUTIONAL")):
        program = ComplianceProgram.objects.create(code=code, name=code, unit=program_unit)
        baseline = BaselineRevision.objects.create(
            program=program, release=release, revision=1, created_by=manager
        )
        ProgramControl.objects.create(baseline=baseline, control=control, classification=RequirementClass.MCR)
        BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
        ComplianceProgram.objects.filter(pk=program.pk).update(current_baseline=baseline)
    client.force_login(manager)

    keys = ("program_count", "control_count", "approved_count", "coverage")
    overview = client.get(reverse("management:grc-overview")).context
    dashboard = client.get(reverse("compliance:dashboard")).context

    # Both count the organizational program with the unit's, so they always agree.
    assert [overview["compliance_dashboard"][key] for key in keys] == [2, 2, 0, 0]
    assert [dashboard["compliance_dashboard"][key] for key in keys] == [2, 2, 0, 0]
    coverage = dashboard["analysis"]["coverage"]
    assert [(option["value"], option["count"]) for option in coverage] == [
        ("all", 2),
        ("local", 1),
        ("institutional", 1),
    ]
    institutional = client.get(reverse("compliance:dashboard"), {"scope_content": "institutional"})
    assert [institutional.context["compliance_dashboard"][key] for key in keys] == [1, 1, 0, 0]
    # A narrowed coverage says so under the heading, with the way back to everything.
    html = institutional.content.decode()
    assert html.index("<h1>") < html.index("Coverage: <strong>Organizational only</strong>")
    assert html.count("Coverage: <strong>") == 1


@pytest.mark.django_db
def test_dashboard_leaves_out_compliance_for_unrelated_role(client, unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)

    _select_unit(client, unit)
    response = client.get(reverse("management:grc-overview"))

    assert response.status_code == 200
    # Like the menu, the overview leaves out the compliance domain the role cannot read.
    assert "Compliance coverage" not in {kpi["label"] for kpi in response.context["kpis"]}
    assert "Unauthorized module" not in without_analysis_html(response.content.decode())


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
    projects_kpi = next(
        kpi for kpi in response.context["kpis"] if kpi["label"] == "Projects needing attention"
    )
    assert projects_kpi["value"] == 2
    assert projects_kpi["detail"] == "of 3 active projects"
    listing = client.get(projects_kpi["value_url"])
    assert {item.pk for item in listing.context["page"]} == {
        projects[key].pk for key in ["OVERDUE", "ATTENTION"]
    }
    assert listing.context["selected_health"] == "ACTION_REQUIRED"
    assert "status=ACTIVE" in projects_kpi["value_url"]
    assert "automatic_health=ACTION_REQUIRED" in projects_kpi["value_url"]


@pytest.mark.django_db
@pytest.mark.parametrize("section", ["governance", "management", "portfolio", "transparency", "operation"])
def test_group_overviews_preserve_scope_and_navigation(client, unit, user_factory, section):
    from urllib.parse import urlsplit

    from django.urls import resolve

    from core.navigation import ITEMS, ROUTES
    from tests.support.frontend import assert_references_resolve

    unit.parent = OrganizationUnit.objects.create(code="ORG", name="Organization")
    unit.save(update_fields=["parent"])
    # The processing queue requires global job access and is the only content of the Data overview.
    client.force_login(
        user_factory(role=Role.AUDITOR, unit=None)
        if section == "operation"
        else user_factory(role=Role.VIEWER, unit=unit)
    )
    url = reverse(f"management:{section}-overview")
    assert without_analysis(without_analysis(_select_unit(client, unit, next_url=url).url)) == url
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["overview_section"] == section
    assert response.context["filters"]["selected_unit"] == unit
    assert response.context["management_unit_scope"]["exempt"] is (section == "operation")
    assert response.context["kpis"]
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
        code="CGOV", name="Governance Committee", unit=unit, mandate="Direct GRC.", chair=owner
    )
    today = timezone.localdate()
    overdue = GovernanceDecision.objects.create(
        reference="DEC-VENCIDA",
        title="Overdue decision",
        unit=unit,
        decision_body=body,
        decided_on=today,
        decision="Pending",
        rationale="Test",
        owner=owner,
        due_date=today - timedelta(days=5),
        status=DecisionStatus.OPEN,
    )
    GovernanceDecision.objects.create(
        reference="DEC-EM-DIA",
        title="Decision on schedule",
        unit=unit,
        decision_body=body,
        decided_on=today,
        decision="Pending",
        rationale="Test",
        owner=owner,
        due_date=today + timedelta(days=5),
        status=DecisionStatus.OPEN,
    )
    client.force_login(owner)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("management:governance-overview"))
    assert response.status_code == 200

    kpi = _kpi(response, "Overdue decisions")
    assert kpi["value"] == 1
    assert kpi["detail"] == "of 2 open decisions"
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
    # One status in use draws a bar, not a ring.
    assert decisions["donut"] is False
    # A count at zero that would flag attention joins one "Nothing pending in" line; a raised one keeps its figure.
    assert [item["label"] for item in response.context["kpis_clear"]] == ["Guiding documents in attention"]
    html = without_analysis_html(response.content.decode())
    clear = html.split('class="dashboard-clear"', 1)[1].split("</p>", 1)[0]
    assert "Nothing pending in:" in clear and "Guiding documents in attention" in clear
    assert html.count('<article class="metric-card') == 1
    # Governance overview query budget: existing decision/guiding-document aggregates plus one
    # extra count() for the guiding-document KPI detail (see governance/services/dashboard.py).
    assert len(queries) <= 60


@pytest.mark.django_db
def test_portfolio_overview_shows_service_process_supplier_kpis(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.CONTRACT_MANAGER, unit=unit)
    Service.objects.create(
        name="Critical service",
        service_type=ServiceType.BUSINESS,
        description="Critical service",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    Service.objects.create(
        name="Standard service",
        service_type=ServiceType.BUSINESS,
        description="Standard service",
        unit=unit,
        criticality=Criticality.LOW,
    )
    today = timezone.localdate()
    category = _reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION")
    ITProcess.objects.create(
        code="PROC-ATRASADO",
        name="Overdue process",
        description="Process",
        purpose="Test",
        category=category,
        unit=unit,
        owner=owner,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Inputs.",
        outputs="Outputs.",
        next_review=today - timedelta(days=1),
    )
    ITProcess.objects.create(
        code="PROC-EM-DIA",
        name="Process on schedule",
        description="Process",
        purpose="Test",
        category=category,
        unit=unit,
        owner=owner,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Inputs.",
        outputs="Outputs.",
        next_review=today + timedelta(days=90),
    )
    supplier = Supplier.objects.create(
        legal_name="Blocked supplier",
        status=SupplierStatus.BLOCKED,
        sanction="BARRED",
        sanction_reason="Fraud",
        sanction_reference="PROC-1",
    )
    Contract.objects.create(number="1", year=2026, object="Subject", supplier=supplier, unit=unit)
    client.force_login(owner)

    response = client.get(reverse("management:portfolio-overview"))
    assert response.status_code == 200

    services_kpi = _kpi(response, "Critical or high-criticality services")
    assert services_kpi["value"] == 1
    assert services_kpi["detail"] == "of 2 active services"
    assert "focus=high" in services_kpi["value_url"]

    processes_kpi = _kpi(response, "Overdue process reviews")
    assert processes_kpi["value"] == 1
    assert "focus=overdue" in processes_kpi["value_url"]
    filtered_processes = client.get(processes_kpi["value_url"])
    assert filtered_processes.context["filter_total"] == 1

    suppliers_kpi = _kpi(response, "Blocked suppliers")
    assert suppliers_kpi["value"] == 1
    assert "status=BLOCKED" in suppliers_kpi["value_url"]
    filtered_suppliers = client.get(suppliers_kpi["value_url"])
    assert filtered_suppliers.context["filter_total"] == 1


@pytest.mark.django_db
def test_transparency_and_operation_overviews_split_publication_and_job_kpis(client, unit, user_factory):
    owner = user_factory(role=Role.PUBLISHER, unit=None)
    RoleAssignment.objects.create(user=owner, role=Role.AUDITOR, unit=None)
    supplier = Supplier.objects.create(legal_name="Supplier")
    contract = Contract.objects.create(number="1", year=2026, object="Subject", supplier=supplier, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, owner)
    BackgroundJob.objects.create(job_type="example.failed", status=JobStatus.DEAD)
    client.force_login(owner)

    transparency = client.get(reverse("management:transparency-overview"))
    assert transparency.status_code == 200
    publications_kpi = _kpi(transparency, "Publications awaiting review")
    assert publications_kpi["value"] == 1
    assert "state=REVIEW" in publications_kpi["value_url"]
    assert [key for key, _ in transparency.context["donuts"]] == ["publications"]
    assert transparency.context["charts"]["publications"]["donut"] is False

    response = client.get(reverse("management:operation-overview"))
    assert response.status_code == 200
    jobs_kpi = _kpi(response, "Jobs in error state")
    assert jobs_kpi["value"] == 1
    assert "status=DEAD" in jobs_kpi["value_url"]
    assert [key for key, _ in response.context["donuts"]] == ["jobs"]
    jobs = response.context["charts"]["jobs"]
    assert next(item for item in jobs["segments"] if item["key"] == JobStatus.DEAD)["count"] == 1
    # A distribution draws a ring from three categories in use; below that, one bar.
    content = response.content.decode()
    donuts = [chart["donut"] for _, chart in response.context["donuts"]]
    assert content.count('class="dashboard-donut"') == donuts.count(True)
    assert content.count('<div class="dashboard-stacked-bar" aria-hidden="true">') == donuts.count(False)


@pytest.mark.django_db
def test_empty_dashboard_hides_the_pulse_and_drops_priority_suffix(client, user_factory):
    viewer = user_factory(role=None)
    client.force_login(viewer)

    response = client.get(reverse("management:governance-overview"))

    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert "Executive pulse" not in body
    assert '<span class="dashboard-count">0</span>' in body
    assert "of up to 12" not in body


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
def test_grc_overview_compliance_follows_permissions(client, unit, user_factory, role, allowed):
    client.force_login(user_factory(role=role, unit=unit))
    response = client.get(reverse("management:grc-overview"))
    assert response.status_code == 200
    assert ("compliance_dashboard" in response.context) is allowed


@pytest.mark.django_db
def test_other_groups_do_not_build_compliance_details(client, user_factory, monkeypatch):
    from governance.management_views import overview

    client.force_login(user_factory())

    def unexpected_load(user):
        pytest.fail("Unrelated groups must not load compliance details")

    monkeypatch.setattr(overview, "build_compliance_dashboard", unexpected_load)
    for section in ["governance", "management", "portfolio", "transparency", "operation"]:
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
def test_reader_lands_on_the_first_area_they_read_and_workers_on_tasks(client, unit, user_factory):
    from core.models import ModuleConfiguration
    from work.models import Task

    reader = user_factory()
    client.force_login(reader)
    response = client.get(reverse("management:index"))
    assert without_analysis(response.url) == reverse("management:governance-overview")
    ModuleConfiguration.objects.create(disabled_keys=["section-governance"])
    assert client.get(reverse("management:governance-overview")).status_code == 403
    response = client.get(reverse("management:index"))
    assert without_analysis(response.url) == reverse("management:grc-overview")
    response = client.get(response.url)
    assert "governance" not in {group["key"] for group in response.context["management_sidebar"]}
    # The task list leaves out what a reader cannot use.
    page = client.get(reverse("management:task-list")).content.decode()
    assert "tab=managed" not in page and "tab=operation" not in page
    assert reverse("management:flow-run-list") not in page and reverse("management:routine-list") not in page

    Task.objects.create(title="Confirm the inventory", unit=unit, assignee=reader)
    response = client.get(reverse("management:index"))
    assert without_analysis(response.url) == reverse("management:task-list")


def test_unit_breakdown_rows_follow_the_tree_and_need_a_child_with_counts():
    # (pk, parent_id, code, name), as the selector query returns them; X and Y form a cycle.
    units = [
        ("r", None, "ROOT", "Root"),
        ("a", "r", "DIR-A", "A"),
        ("a1", "a", "A1", "A1"),
        ("b", "r", "DIR-B", "B"),
        ("x", "y", "X", "X"),
        ("y", "x", "Y", "Y"),
    ]
    assert [(row["label"], row["unit"]) for row in _breakdown_rows(units)] == [
        ("Organizational", ""),
        ("ROOT — Root (own records)", ""),
        ("DIR-A — A", "a"),
        ("DIR-B — B", "b"),
    ]
    assert [row["unit"] for row in _breakdown_rows([*units, ("o", None, "OUT", "Outside")])] == ["", "r", "o"]
    assert [row["unit_ids"] for row in _breakdown_rows(units, "a")] == [{None}, {"a"}, {"a1"}]

    kpis = [
        {"label": "K1", "by_unit": {None: 1, "a1": 2, "b": 1}},
        {"label": "K2", "by_unit": lambda: {"a": 1, "outside": 5}},
        {"label": "Percentage"},
    ]
    breakdown = _unit_breakdown(kpis, _breakdown_rows(units))
    assert breakdown["columns"] == ["K1", "K2"]
    assert [(row["label"], [count for _, count in row["cells"]]) for row in breakdown["rows"]] == [
        ("Organizational", [1, 0]),
        ("DIR-A — A", [2, 1]),
        ("DIR-B — B", [1, 0]),
    ]
    assert all("by_unit" not in kpi for kpi in kpis)
    # One row, or no child row with counts, is no breakdown; a leaf never evaluates its columns.
    assert _unit_breakdown([{"label": "K", "by_unit": {"a1": 1}}], _breakdown_rows(units)) is None
    assert _unit_breakdown([{"label": "K", "by_unit": {None: 1, "r": 1}}], _breakdown_rows(units)) is None

    def unexpected():
        raise AssertionError("A leaf has nothing to break down")

    leaf = _breakdown_rows([("l", None, "LEAF", "Leaf")])
    assert _unit_breakdown([{"label": "K", "by_unit": unexpected}], leaf) is None


@pytest.fixture
def directorates():
    root = OrganizationUnit.objects.create(code="ROOT", name="Organization")
    tree = {"root": root}
    for key, parent in [
        ("dir-a", "root"),
        ("dir-b", "root"),
        ("a1", "dir-a"),
        ("a2", "dir-a"),
        ("b1", "dir-b"),
    ]:
        tree[key] = OrganizationUnit.objects.create(
            code=key.upper(), name=f"Unit {key.upper()}", parent=tree[parent]
        )
    return tree


def _critical_services(tree, counts):
    for key, count in counts.items():
        for index in range(count):
            Service.objects.create(
                name=f"Service {key} {index}",
                service_type=ServiceType.BUSINESS,
                description="Critical",
                unit=tree[key],
                criticality=Criticality.CRITICAL,
            )


def _breakdown(response):
    breakdown = response.context["unit_breakdown"]
    return [(row["label"], dict(row["cells"])) for row in breakdown["rows"]]


@pytest.mark.django_db
def test_portfolio_breakdown_drills_down_one_level_at_a_time(client, user_factory, directorates):
    tree = directorates
    _critical_services(tree, {"root": 1, "dir-a": 1, "a1": 2, "b1": 1})
    shared, orphan = (
        Supplier.objects.create(
            legal_name=name,
            status=SupplierStatus.BLOCKED,
            sanction="BARRED",
            sanction_reason="Fraud",
            sanction_reference="PROC-1",
        )
        for name in ("With contracts", "Without a contract")
    )
    for number, key in [("1", "a1"), ("2", "a1"), ("3", "b1")]:
        Contract.objects.create(number=number, year=2026, object=number, supplier=shared, unit=tree[key])
    client.force_login(user_factory(role=Role.VIEWER))
    url = reverse("management:portfolio-overview")
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    services, suppliers = "Critical or high-criticality services", "Blocked suppliers"
    kpis = response.context["kpis"]
    assert response.context["unit_breakdown"]["columns"] == [kpi["label"] for kpi in kpis]
    rows = _breakdown(response)
    assert [(label, values[services], values[suppliers]) for label, values in rows] == [
        ("Organizational", 0, 1),
        ("ROOT — Organization (own records)", 1, 0),
        ("DIR-A — Unit DIR-A", 3, 1),
        ("DIR-B — Unit DIR-B", 1, 1),
    ]
    # Rows add up to the card, except suppliers, counted in every unit where they have a contract.
    for kpi in kpis:
        if kpi["label"] != suppliers:
            assert sum(values[kpi["label"]] for _, values in rows) == kpi["value"]
    content = without_analysis_html(response.content.decode())
    assert 'id="unit-breakdown-title"' in content
    assert 'class="ui-table-scroll operational-table"' in content and f'data-label="{suppliers}"' in content
    assert f'name="unit" value="{tree["dir-a"].pk}"' in content
    assert "without a contract, it counts in the Organizational row" in content

    target = f"{url}#unit-breakdown-title"
    assert (
        without_analysis(without_analysis(_select_unit(client, tree["dir-a"], next_url=target)["Location"]))
        == target
    )
    assert [
        (label, values[services], values[suppliers]) for label, values in _breakdown(client.get(url))
    ] == [
        ("DIR-A — Unit DIR-A (own records)", 1, 0),
        ("A1 — Unit A1", 2, 1),
    ]

    # More directorates cost no extra query.
    _select_unit(client, None)
    extra = OrganizationUnit.objects.create(code="DIR-C", name="Unit DIR-C", parent=tree["root"])
    tree["c1"] = OrganizationUnit.objects.create(code="C1", name="Unit C1", parent=extra)
    _critical_services(tree, {"c1": 1})
    with CaptureQueriesContext(connection) as grown:
        assert "DIR-C — Unit DIR-C" in dict(_breakdown(client.get(url)))
    assert len(grown) == len(queries)

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    columns = client.get(url).context["unit_breakdown"]["columns"]
    assert "Overdue process reviews" not in columns and services in columns


@pytest.mark.django_db
def test_breakdown_follows_the_read_subtree_and_skips_leaf_units(client, user_factory, directorates):
    tree = directorates
    _critical_services(tree, {"dir-a": 1, "a1": 2, "b1": 1})
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=tree["dir-a"]))
    response = client.get(reverse("management:portfolio-overview"))
    assert [label for label, _ in _breakdown(response)] == [
        "DIR-A — Unit DIR-A (own records)",
        "A1 — Unit A1",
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
        combinations = [(status, ContractRenewalDecision.UNDECIDED) for status in ContractStatus] + [
            (ContractStatus.NORMAL, decision)
            for decision in ContractRenewalDecision
            if decision != ContractRenewalDecision.UNDECIDED
        ]
        for status, decision in combinations:
            for days in (None, -31, -30, -1, 0, 100):
                contract = Contract.objects.create(
                    number=f"{scope.code}-{status}-{decision}-{days}",
                    year=2026,
                    object="Renewal boundary",
                    supplier=supplier,
                    unit=scope,
                    status=status,
                    renewal_decision=decision,
                )
                Contract.objects.filter(pk=contract.pk).update(
                    current_end_date=today + timedelta(days=days) if days is not None else None
                )
                # Closed contracts stay off the chart, even when they expired recently.
                if scope == unit and contract.active:
                    expected_ids.add(contract.pk)
    client.force_login(user)
    response = client.get(reverse("management:portfolio-overview"))
    chart = response.context["charts"]["renewals"]
    segments = {item["key"]: item for item in chart["segments"]}
    for state, decision in (("RENEWING", "RENEW"), ("NEW_PROCUREMENT", "NEW_PROCUREMENT")):
        segment = segments[state]
        assert segment["count"] == 2
        state_listing = client.get(segment["url"])
        assert set(
            state_listing.context["page"].paginator.object_list.values_list("renewal_decision", flat=True)
        ) == {decision}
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
