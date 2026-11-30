from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import Contract, Supplier
from governance.services.global_search import _contracts
from tests.support import compliance as compliance_cases
from tests.support.work import grant_work_management
from work.services import create_task

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def test_search_returns_only_records_the_user_can_open(client, unit, other_unit, user_factory):
    mine = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(mine, unit=unit)
    other = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    grant_work_management(other, unit=other_unit)
    visible = create_task(actor=mine, title="Renew firewall licence", unit=unit, assignee=mine)
    create_task(actor=other, title="Renew firewall elsewhere", unit=other_unit, assignee=other)

    client.force_login(mine)
    url = reverse("management:global-search")
    results = client.get(url, {"q": "firewall"}).json()["results"]
    urls = [row["url"] for row in results]
    assert reverse("management:task-detail", args=[visible.pk]) in urls
    assert all("elsewhere" not in row["label"] for row in results)
    assert client.get(url, {"q": "fi"}).json()["results"] == []
    assert client.get(url, {"q": "x" * 101}).json()["results"] == []


def test_search_finds_task_after_bulk_rename(client, unit, user_factory):
    from work.models import Task

    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(user, unit=unit)
    task = create_task(actor=user, title="Replace old switch", unit=unit, assignee=user)
    Task.objects.filter(pk=task.pk).update(title="Upgrade fibre circuit")

    client.force_login(user)
    results = client.get(reverse("management:global-search"), {"q": "fibre circuit"}).json()["results"]
    assert reverse("management:task-detail", args=[task.pk]) in {row["url"] for row in results}


def test_search_ranks_mirror_tasks_after_their_source_record(client, unit, user_factory):
    from datetime import date

    from work.models import Task
    from work.services import create_project

    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(user, unit=unit)
    project = create_project(
        actor=user,
        manager=user,
        unit=unit,
        code="FW-1",
        title="Firewall refresh",
        description="Refresh",
        planned_start=date(2026, 1, 5),
        planned_end=date(2026, 3, 31),
    )
    mirror = create_task(actor=user, title="Firewall refresh follow-up", unit=unit, assignee=user)
    Task.objects.filter(pk=mirror.pk).update(source_type="project", source_object_id=str(project.pk))

    client.force_login(user)
    results = client.get(reverse("management:global-search"), {"q": "firewall"}).json()["results"]
    urls = [row["url"] for row in results]
    assert urls.index(reverse("management:project-detail", args=[project.pk])) < urls.index(
        reverse("management:task-detail", args=[mirror.pk])
    )


def test_search_finds_grc_records_by_code(client, catalog_factory, user_factory, unit):
    from datetime import timedelta

    from django.utils import timezone

    from compliance.models import ExternalAuditDiligence, ExternalAuditEngagement
    from tests.support.compliance_campaigns import running_campaign

    _manager, campaign, _assessment = running_campaign(catalog_factory, user_factory, unit)
    program = campaign.program
    reader = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="CAMP-AUD",
        title="Annual audit",
        audit_firm="Auditors Ltd.",
        scope="Controls",
        starts_on=today,
        registered_by=reader,
    )
    diligence = ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="GRC8-DIL-01",
        title="Access review evidence",
        request_text="Present evidence.",
        received_on=today,
        response_due_date=today + timedelta(days=5),
        owner=reader,
    )
    url = reverse("management:global-search")

    client.force_login(reader)
    found = {row["url"]: row["section"] for row in client.get(url, {"q": "CAMP"}).json()["results"]}
    assert found[reverse("compliance:program-detail", args=[program.pk])] == "Compliance programs"
    assert found[reverse("compliance:campaign-detail", args=[campaign.pk])] == "Campaigns"
    assert found[reverse("compliance:external-audit-engagement-detail", args=[engagement.pk])] == (
        "External audits"
    )
    # The diligence comes before the task that mirrors it.
    results = client.get(url, {"q": "GRC8-DIL-01"}).json()["results"]
    assert results[0] == {
        "label": "CAMP-AUD · GRC8-DIL-01 — Access review evidence",
        "url": reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]),
        "section": "Audit requests",
        "icon": "audit",
    }

    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT))
    assert client.get(url, {"q": "CAMP"}).json()["results"] == []


def test_search_finds_processes_and_architecture_without_cross_unit_disclosure(
    client, unit, other_unit, user_factory
):
    from governance.models import ITProcess, ReferenceValue
    from tests.support.architecture import element

    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    category = ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="SEARCH", defaults={"label": "Search"}
    )[0]
    mine = ITProcess.objects.create(
        code="SEARCH-P",
        name="Searchable process",
        unit=unit,
        owner=architect,
        next_review=timezone.localdate(),
        category=category,
    )
    foreign = ITProcess.objects.create(
        code="SEARCH-X",
        name="Searchable private process",
        unit=other_unit,
        owner=architect,
        next_review=timezone.localdate(),
        category=category,
    )
    item = element(architect, unit, "SEARCH-E", title="Case handling blueprint")
    client.force_login(architect)
    results = client.get(reverse("management:global-search"), {"q": "SEARCH"}).json()["results"]
    by_url = {row["url"]: row["label"] for row in results}
    urls = set(by_url)
    assert reverse("management:process-detail", args=[mine.pk]) in urls
    architecture_url = reverse("management:architecture-detail", args=["elements", item.pk])
    assert by_url.get(architecture_url) == "SEARCH-E — Case handling blueprint"
    assert reverse("management:process-detail", args=[foreign.pk]) not in urls
    assert all(client.get(url).status_code == 200 for url in urls)


def test_search_requires_sign_in(client):
    response = client.get(reverse("management:global-search"), {"q": "firewall"})
    assert response.status_code in {302, 401, 403}


def test_palette_knows_the_search_endpoint(client, user_factory):
    client.force_login(user_factory(role=Role.VIEWER))
    page = client.get(reverse("management:task-list")).content.decode()
    assert f'data-search-url="{reverse("management:global-search")}"' in page


def test_search_reaches_a_readable_grc_report_behind_unreadable_matches(client, unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from governance.models import GRCReport

    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    today = timezone.localdate()

    def report(days_ago, state):
        end = today - timedelta(days=days_ago)
        return GRCReport.objects.create(
            kind="PERFORMANCE",
            unit=unit,
            period_start=end - timedelta(days=30),
            period_end=end,
            due_date=end,
            recipients="Board",
            state=state,
            created_by=owner,
        )

    drafts = [report(days, "DRAFT") for days in range(60)]
    validated = report(60, "VALIDATED")
    client.force_login(user_factory(role=Role.AUDITOR))

    results = client.get(reverse("management:global-search"), {"q": unit.name}).json()["results"]

    urls = {row["url"] for row in results}
    assert reverse("management:grc-report-detail", args=[validated.pk]) in urls
    assert not urls & {reverse("management:grc-report-detail", args=[item.pk]) for item in drafts}


def test_search_names_risk_policies(client, user_factory):
    from governance.models import RiskPolicy

    policy = RiskPolicy.current()
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    results = client.get(reverse("management:global-search"), {"q": policy.semver}).json()["results"]
    assert f"Risk policy {policy.semver} — {policy.get_state_display()}" in [row["label"] for row in results]


def test_the_palette_lists_the_exact_number_then_open_contracts_before_closed_ones(unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Alpha Supplier")
    today = timezone.localdate()
    for index in range(5):
        old = Contract.objects.create(
            number=f"OLD-{index}", year=2018 + index, object="Alpha hosting", supplier=supplier, unit=unit
        )
        Contract.objects.filter(pk=old.pk).update(
            current_end_date=today - timedelta(days=2000 - index), status="CLOSED", active=False
        )
    current = Contract.objects.create(
        number="NEW-1", year=today.year, object="Alpha hosting", supplier=supplier, unit=unit
    )
    Contract.objects.filter(pk=current.pk).update(current_end_date=today + timedelta(days=200))

    assert [label for label, *_ in _contracts(manager, "Alpha")][0].startswith("NEW-1")
    # An exact number outranks an open contract whose number only contains it.
    longer = Contract.objects.create(
        number="OLD-30", year=today.year, object="Other", supplier=supplier, unit=unit
    )
    Contract.objects.filter(pk=longer.pk).update(current_end_date=today + timedelta(days=300))
    labels = [label for label, *_ in _contracts(manager, "OLD-3")]
    assert labels[0].startswith("OLD-3/") and labels[1].startswith("OLD-30")


def test_search_finds_current_and_draft_plans_without_leaking_other_units(
    client, user_factory, unit, other_unit
):
    from urllib.parse import parse_qs, urlsplit

    from governance.models import ICTPlan, ICTPlanRevision
    from tests.support.planning_helpers import planned_objective

    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    planned_objective(code="SEARCH-MINE", title="Searchable objective", owner=owner, unit=unit)
    plan = ICTPlan.objects.get(cycle__covered_units=unit)
    ICTPlan.objects.filter(pk=plan.pk).update(code="SEARCH-PLAN", title="Searchable plan")
    plan.refresh_from_db()
    current = plan.current_revision
    draft = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=current.foundation,
        revision=2,
        semver="2.0.0",
        start_date=current.start_date,
        end_date=current.end_date,
        next_review=current.next_review,
        presentation="Draft",
        introduction="Draft",
        created_by=owner,
    )
    planned_objective(code="SEARCH-HIDDEN", owner=owner, unit=other_unit)
    hidden = ICTPlan.objects.get(cycle__covered_units=other_unit)
    ICTPlan.objects.filter(pk=hidden.pk).update(code="SEARCH-SECRET")
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    results = client.get(reverse("management:global-search"), {"q": "SEARCH"}).json()["results"]
    plans = [row for row in results if row["section"] == "IT planning"]
    assert len(plans) == 2
    assert {parse_qs(urlsplit(row["url"]).query)["revision"][0] for row in plans} == {
        str(current.pk),
        str(draft.pk),
    }
    assert any("Revision 1 · Approved" in row["label"] for row in plans)
    assert any("Revision 2 · Draft" in row["label"] for row in plans)
    assert all("SECRET" not in row["label"] for row in results)
    for row in plans:
        assert client.get(row["url"]).status_code == 200

    from core.models import ModuleConfiguration

    ModuleConfiguration.objects.create(disabled_keys=["planning"])
    assert not [
        row
        for row in client.get(reverse("management:global-search"), {"q": "SEARCH"}).json()["results"]
        if row["section"] == "IT planning"
    ]


def test_search_finds_change_assessments_by_external_reference(client, unit, other_unit, user_factory):
    from governance.models import ChangeAssessment, ReferenceValue

    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    change_type = ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    now = timezone.now()
    mine = ChangeAssessment.objects.create(
        external_reference="CHG-2026-991",
        title="Upgrade core router",
        unit=unit,
        owner=architect,
        requester=architect,
        change_type=change_type,
        planned_start=now,
        planned_end=now + timedelta(hours=1),
        likelihood=1,
    )
    foreign = ChangeAssessment.objects.create(
        external_reference="CHG-2026-992",
        title="Upgrade foreign router",
        unit=other_unit,
        owner=architect,
        requester=architect,
        change_type=change_type,
        planned_start=now,
        planned_end=now + timedelta(hours=1),
        likelihood=1,
    )

    client.force_login(architect)
    results = client.get(reverse("management:global-search"), {"q": "CHG-2026"}).json()["results"]
    urls = {row["url"] for row in results}
    assert reverse("management:change-detail", args=[mine.pk]) in urls
    assert reverse("management:change-detail", args=[foreign.pk]) not in urls


def test_search_returns_visible_planning_demands_only(client, unit, other_unit, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from tests.support.planning_value import demand

    role, _ = AccessRole.objects.get_or_create(
        code="PLANNING_DEMAND_SEARCH_TEST", name="Planning demand reader"
    )
    role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    planner = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=planner, role=role, unit=unit)
    other_planner = user_factory(role=Role.VIEWER, unit=other_unit)
    RoleAssignment.objects.create(user=other_planner, role=role, unit=other_unit)

    visible = demand(planner, unit, title="DemandAlpha Portal")
    hidden = demand(other_planner, other_unit, title="DemandAlpha Restricted", visibility="RESTRICTED")

    client.force_login(planner)
    results = client.get(reverse("management:global-search"), {"q": "DemandAlpha"}).json()["results"]
    urls = {row["url"] for row in results}
    assert reverse("management:planning-value-detail", args=["needs", visible.pk]) in urls
    assert reverse("management:planning-value-detail", args=["needs", hidden.pk]) not in urls
