"""GRC navigation: the compliance dashboard, the exception list, palette tabs and overview priorities."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ControlException, ExceptionStatus, ProgramControl
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign
from tests.support.frontend import has_control

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _exception(assessment, requester, *, days, status=ExceptionStatus.REQUESTED):
    return ControlException.objects.create(
        program_control=assessment.program_control,
        requested_by=requester,
        justification="Legacy system",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=days),
        status=status,
    )


@pytest.fixture
def requested(catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ProgramControl.objects.filter(pk=assessment.program_control_id).update(classification="MCS")
    return manager, assessment, _exception(assessment, manager, days=90)


def test_compliance_dashboard_is_the_first_tab_and_counts_my_decisions(client, user_factory, requested):
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))

    response = client.get(reverse("compliance:dashboard"))

    assert response.status_code == 200
    assert response.context["compliance_dashboard"]["program_count"] == 1
    assert response.context["decision_count"] == 1
    navigation = response.context["management_navigation"]
    first = navigation["local_navigation"]["primary"][0]
    assert (first["url"], first["active"]) == (reverse("compliance:dashboard"), True)
    assert [str(crumb["label"]) for crumb in navigation["breadcrumbs"]][-2:] == ["Compliance", "Summary"]
    # Links keep the analysis scope, which adds its own parameters.
    assert f'href="{reverse("compliance:awaiting-decision-list")}' in response.content.decode()


def test_dashboard_decision_card_opens_all_its_decisions_from_a_narrowed_coverage(
    client, user_factory, requested
):
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    institutional = reverse("compliance:dashboard") + "?scope_unit=all&scope_content=institutional"

    html = client.get(institutional).content.decode()

    # The card opens every decision it counts, whatever coverage the dashboard is filtered to.
    href = (
        re.search(r'class="metric-value-link" href="([^"]*decisions/[^"]*)"', html)
        .group(1)
        .replace("&amp;", "&")
    )
    assert "scope_content=all" in href and "scope_content=institutional" not in href
    assert client.get(href).context["total"] == 1


def test_exception_list_focuses_and_links_the_decision(client, user_factory, requested):
    manager, assessment, waiting = requested
    expiring = _exception(assessment, manager, days=10, status=ExceptionStatus.APPROVED)
    expired = _exception(assessment, manager, days=1, status=ExceptionStatus.EXPIRED)
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    url = reverse("compliance:exception-list")

    def listed(**query):
        response = client.get(url, query)
        assert response.status_code == 200
        return {item.pk for item in response.context["page"]}

    assert listed(focus="expiring") == {expiring.pk}
    # An approved renewal takes over: neither it nor the exception it renews is expiring.
    _exception(assessment, manager, days=200, status=ExceptionStatus.APPROVED)
    assert listed(focus="expiring") == set()
    assert len(listed()) == 4
    assert listed(focus="decision") == {waiting.pk}
    assert listed(focus="expired") == {expired.pk}
    body = client.get(url, {"focus": "decision"}).content.decode()
    program = assessment.program_control.baseline.program
    decide = [
        re.search(r'href="([^"]*)"', anchor)[1]
        for anchor in re.findall(r"<a\b[^>]*>.*?</a>", body, re.S)
        if has_control(anchor, "Decide exception request", tag="a")
    ]
    assert len(decide) == 1
    assert decide[0].startswith(reverse("compliance:program-detail", args=[program.pk]))
    assert decide[0].endswith(f"#exception-{waiting.pk}")
    secondary = client.get(url).context["management_navigation"]["local_navigation"]["secondary"]
    assert [(link["url"], link["active"]) for link in secondary] == [
        (reverse("compliance:program-list"), False),
        (url, True),
    ]


def test_palette_lists_compliance_and_risk_tabs_the_reader_may_open(client, user_factory, unit):
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    entries = client.get(reverse("management:task-list")).context["command_palette_entries"]
    sections = {entry["url"].split("?")[0]: entry["section"] for entry in entries}
    assert sections[reverse("compliance:exception-list")] == "Compliance"
    assert sections[reverse("compliance:report-list")] == "Compliance"
    assert sections[reverse("management:grc-report-list")] == "Risks"
    # Policies need the governance management capability the compliance manager lacks.
    assert reverse("management:risk-policy-list") not in sections

    # The dashboard and the lists people look for by name are found under their own names.
    labels = {entry["label"]: entry["url"].split("?")[0] for entry in entries}
    assert labels["Summary"] == reverse("compliance:dashboard")
    assert labels["Findings and actions"] == reverse("compliance:finding-list")
    assert labels["Awaiting my decision"] == reverse("compliance:awaiting-decision-list")
    # "Overview" is reserved for the section overviews, not module landing tabs.
    assert reverse("compliance:dashboard") not in [
        entry["url"].split("?")[0] for entry in entries if entry["label"] == "Overview"
    ]

    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=unit))
    entries = client.get(reverse("management:task-list")).context["command_palette_entries"]
    assert not any("/compliance/" in entry["url"] for entry in entries)


def test_overview_opens_compliance_and_lists_decisions_for_who_can_act(client, user_factory, requested):
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    response = client.get(reverse("management:grc-overview"))
    assert '<details class="panel mb-4" open>' in response.content.decode()
    # Scope priorities read as labelled cards on phones.
    assert 'class="ui-table-scroll operational-table"' in response.content.decode()
    assert 'data-label="Unit"' in response.content.decode()
    # The exception request is counted with the other decisions, first among the priorities.
    first = response.context["priorities"][0]
    assert (
        first["url"].startswith(reverse("compliance:awaiting-decision-list"))
        and first["state"] == "1 waiting"
    )

    client.force_login(user_factory(role=Role.VIEWER))
    response = client.get(reverse("management:grc-overview"))
    assert '<details class="panel mb-4">' in response.content.decode()
    assert not any(
        item["url"].startswith(reverse("compliance:awaiting-decision-list"))
        for item in response.context["priorities"]
    )


def test_overview_lists_overdue_audits_only_where_the_user_manages_audits(
    client, user_factory, unit, other_unit
):
    from compliance.models import ComplianceProgram, ExternalAuditDiligence, ExternalAuditEngagement
    from core.models import RoleAssignment

    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.VIEWER, unit=other_unit)
    today = timezone.localdate()
    engagements = {}
    for code, program_unit in (("MANAGED", unit), ("READ-ONLY", other_unit)):
        program = ComplianceProgram.objects.create(code=code, name=code, unit=program_unit)
        engagements[code] = ExternalAuditEngagement.objects.create(
            program=program,
            reference=f"AUD-{code}",
            title="Audit",
            audit_firm="Auditors Ltd.",
            scope="Controls",
            starts_on=today - timedelta(days=20),
            registered_by=manager,
        )
        ExternalAuditDiligence.objects.create(
            engagement=engagements[code],
            reference=f"DIL-{code}",
            title="Request",
            request_text="Present evidence.",
            received_on=today - timedelta(days=10),
            response_due_date=today - timedelta(days=1),
            owner=manager,
        )
    client.force_login(manager)

    urls = {item["url"] for item in client.get(reverse("management:grc-overview")).context["priorities"]}

    detail = "compliance:external-audit-engagement-detail"
    assert reverse(detail, args=[engagements["MANAGED"].pk]) in urls
    assert reverse(detail, args=[engagements["READ-ONLY"].pk]) not in urls


def test_governance_decision_register_has_no_compliance_partition_tabs(client, user_factory):
    # The compliance "Awaiting my decision" list is partitioned; the governance register is not.
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.get(reverse("management:decision-list"))
    assert page.status_code == 200
    assert 'aria-label="Information coverage"' not in page.text
