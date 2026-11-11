"""Keep actionable work visible while moving general guidance out of the working area."""

from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.models import ContractAssignment, ContractInstrument, ContractPerformanceReview
from governance.services import publication_corrections
from tests.support.contracts import contract as _contract
from tests.support.contracts import supplier as _supplier
from tests.support.publication_corrections import editorial_case as _editorial_case

editorial_case = _editorial_case
contract = _contract
supplier = _supplier
pytestmark = pytest.mark.django_db


class DisclosureParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.disclosures = []
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.disclosures.append(dict(attrs))
        elif tag == "a":
            self.links.append(dict(attrs))


@pytest.mark.parametrize(
    "route",
    [
        "management:task-list",
        "management:planning-list",
        "management:indicator-list",
        "management:risk-list",
        "compliance:dashboard",
        "management:contract-list",
        "management:finance-cash",
        "management:project-list",
        "management:service-list",
        "management:process-reference-list",
        "management:configuration-item-list",
        "management:publication-list",
        "management:export-list",
        "management:unit-list",
    ],
)
def test_common_help_has_one_entry_and_leaves_each_workspace_clear(client, user_factory, unit, route):
    viewer = user_factory(role=None)
    role = AccessRole.objects.create(code="CLARITY_ALL", name="Full workspace reader")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=viewer, role=role)
    client.force_login(viewer)
    response = client.get(reverse(route), follow=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert html.count('data-dialog-open="page-help"') == 1
    main = html.split('<main id="content"', 1)[1].split("</main>", 1)[0]
    assert "<h1" in main
    assert 'class="journey-guide"' not in main
    assert 'class="feature-workflows' not in main
    help_body = html.split('id="page-help"', 1)[1].split("</dialog>", 1)[0]
    assert "Open the step-by-step guide" in help_body


@pytest.mark.parametrize(
    "days,complete,primary", [(400, True, True), (20, True, False), (-1, True, False), (400, False, False)]
)
def test_contract_has_one_primary_action_without_losing_other_priorities(
    client, contract, unit, user_factory, days, complete, primary
):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=days),
        value=1000,
    )
    if complete:
        for role in ("MANAGER", "INSPECTOR", "ADMINISTRATIVE_INSPECTOR"):
            person = manager if role == "MANAGER" else inspector
            ContractAssignment.objects.create(contract=contract, role=role, user=person, name=person.username)
    returned = ContractPerformanceReview.objects.create(
        contract=contract,
        kind="ON_DEMAND",
        period_start=today - timedelta(days=2),
        period_end=today,
        prepared_by=inspector,
        summary="Execution evidence",
        gross_amount=100,
        recommendation="ACCEPT",
        state="RETURNED",
        return_reason="Include the acceptance record",
    )
    ContractPerformanceReview.objects.create(
        contract=contract,
        kind="MONTHLY",
        period_start=today.replace(day=1),
        period_end=today,
        prepared_by=inspector,
        summary="Approved period",
        gross_amount=100,
        recommendation="ACCEPT",
        state="APPROVED",
    )
    client.force_login(inspector)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert response.status_code == 200
    assert bool(response.context["primary_monitoring"]) is primary
    html = response.content.decode()
    leading = html.split('class="detail-layout"', 1)[0]
    correction_url = reverse("management:contract-review-edit", args=[contract.pk, returned.pk])
    assert (
        sum(urlsplit(a.get("href", "")).path == correction_url for a in DisclosureParser(leading).links) == 1
    )
    assert "Include the acceptance record" in leading
    assert "Financial operators of this unit" in leading
    financial_url = reverse("management:financial-create", args=[contract.pk])
    assert not any(urlsplit(a.get("href", "")).path == financial_url for a in DisclosureParser(leading).links)
    roadmaps = [d for d in DisclosureParser(html).disclosures if d.get("class") == "workflow-roadmap"]
    if complete:
        [roadmap] = roadmaps
        assert "open" not in roadmap
    else:
        assert not roadmaps and 'id="contract-setup-title"' in leading
    if primary:
        action_body = leading.split('id="workflow-next-action"', 1)[1].split(
            '<details class="workflow-roadmap"', 1
        )[0]
        assert "Include the acceptance record" in action_body
        assert not response.context["other_monitoring"]
        assert reverse("management:contract-review-submit", args=[returned.pk]) in html


def test_editor_sees_active_correction_and_can_open_previous_requests(client, editorial_case):
    editor, owner, outsider, _, publication = editorial_case
    previous = publication_corrections.request_correction(
        publication, editor, description="Previous hours correction", assignee=owner
    )
    previous = publication_corrections.transition_correction(
        previous, editor, action="cancel", text="Superseded"
    )
    active = publication_corrections.request_correction(
        publication, editor, description="Correct request instructions", assignee=owner
    )
    client.force_login(editor)
    response = client.get(reverse("management:publication-detail", args=[publication.pk]))
    assert response.context["active_correction_requests"] == [active]
    assert response.context["past_correction_requests"] == [previous]
    main = response.text.split('<main id="content"', 1)[1]
    assert "Publication path:" not in main
    assert reverse("management:publication-correction-create", args=[publication.pk]) not in main
    previous_disclosure = main.split("Previous requests", 1)[0].rsplit("<details", 1)[1]
    assert "open" not in previous_disclosure
    client.force_login(outsider)
    denied = client.get(reverse("management:publication-detail", args=[publication.pk]))
    assert denied.status_code in (403, 404)
