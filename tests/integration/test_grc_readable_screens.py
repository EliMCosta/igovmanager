"""GRC pages read on any screen: tables turn into labelled cards, headings keep their order."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ExternalAuditDiligence, ExternalAuditEngagement, ExternalAuditReport
from governance.services import institutional_risks as risks
from tests.support import compliance as compliance_cases
from tests.support.client import institutional_url
from tests.support.institutional_grc import failed_assessment
from tests.support.institutional_grc import grc_case as _fixture_grc_case

grc_case = _fixture_grc_case
catalog_factory = compliance_cases.catalog_factory

pytestmark = pytest.mark.django_db

CARDS = 'class="panel ui-table-scroll operational-table"'


def _page(client, user, url):
    client.force_login(user)
    response = client.get(url)
    assert response.status_code == 200, url
    return response.content.decode()


def _labelled(html, *labels):
    return all(f'data-label="{label}"' in html for label in labels)


def test_compliance_lists_label_their_cells(grc_case, client, tmp_path, settings):
    from django.core.files.base import ContentFile

    from compliance.models import EvidenceArtifact, EvidenceKind

    settings.MEDIA_ROOT = tmp_path
    reader = grc_case[1]
    assessment = failed_assessment(grc_case)
    # bulk_create skips the attach guard: the evidence was attached before the approval.
    EvidenceArtifact.objects.bulk_create(
        [
            EvidenceArtifact(
                program=assessment.campaign.program,
                assessment=assessment,
                kind=EvidenceKind.FILE,
                title="Proof",
                file=ContentFile(b"%PDF-1.4 proof", name="proof.pdf"),
                original_name="proof.pdf",
                mime_type="application/pdf",
                uploaded_by=grc_case[0],
            )
        ]
    )
    pages = {
        "compliance:campaign-list": ("Program", "Deadline", "Evaluations", "Status"),
        "compliance:program-list": ("Code", "Scope", "Baseline", "Actions"),
        "compliance:evidence-list": ("Program/control", "Integrity", "Visibility"),
    }
    for name, labels in pages.items():
        html = _page(client, reader, institutional_url(reverse(name)))
        assert CARDS in html and _labelled(html, *labels), name


def test_external_audit_detail_tables_label_their_cells(grc_case, client):
    owner, reader, baseline, _, _ = grc_case
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=baseline.program,
        reference="EXT",
        title="External audit",
        audit_firm="Audit firm",
        scope="Controls",
        starts_on=today,
        registered_by=owner,
    )
    ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-1",
        title="Present evidence",
        request_text="Present evidence.",
        received_on=today,
        response_due_date=today + timedelta(days=3),
        owner=owner,
    )
    ExternalAuditReport.objects.create(
        engagement=engagement,
        program=baseline.program,
        reference="REL-EXT",
        title="Audit report",
        issuer="Audit firm",
        issued_on=today,
        received_on=today,
        response_due_date=today,
        file="external.pdf",
        original_name="external.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=owner,
    )
    html = _page(client, reader, reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert html.count('class="ui-table-scroll operational-table"') == 3
    assert _labelled(html, "Reference", "Owner", "Deadline", "Status", "Receipt", "Finding")


def test_risk_pages_label_cells_and_show_the_risk_code(grc_case, client):
    from governance.services.risks import record_risk_snapshot

    owner, _, _, _, risk = grc_case
    record_risk_snapshot(risk, owner, rationale="Periodic review.")
    html = _page(client, owner, reverse("management:risk-detail", args=[risk.pk]))
    assert 'class="ui-table-scroll operational-table mt-4"' in html
    assert _labelled(html, "Date", "Decision", "Assessed by", "Reason")

    risks.institutionalize(risk, owner)
    risk.refresh_from_db()
    program = _page(client, owner, reverse("management:risk-program"))
    assert risk.code in program and risk.institutional_id not in program
    assert CARDS in program and _labelled(program, "Unit", "Risk owner", "Mitigation", "Status")


def test_wide_lists_keep_cards_up_to_tablets(grc_case, client):
    owner, reader = grc_case[:2]
    failed_assessment(grc_case)
    for user, name in [
        (owner, "management:risk-list"),
        (reader, "compliance:effective-control-list"),
        (reader, "compliance:tracking-list"),
        (reader, "compliance:finding-list"),
        (reader, "compliance:exception-list"),
    ]:
        html = _page(client, user, institutional_url(reverse(name)))
        assert "operational-table operational-table--wide" in html, name


def test_dashboard_program_and_campaign_tables_turn_into_cards(grc_case, client):
    owner, reviewer, baseline = grc_case[:3]
    assessment = failed_assessment(grc_case)

    dashboard = _page(client, reviewer, institutional_url(reverse("compliance:dashboard")))
    assert dashboard.count('class="ui-table-scroll operational-table"') == 3
    assert _labelled(dashboard, "Class", "Partial", "Not conforming", "N/A")
    program = _page(client, owner, reverse("compliance:program-detail", args=[baseline.program_id]))
    assert 'class="ui-table-scroll operational-table"' in program
    assert _labelled(program, "Parent revision", "Controls")
    campaign = _page(client, owner, reverse("compliance:campaign-detail", args=[assessment.campaign_id]))
    assert "operational-table operational-table--wide" in campaign


def test_baseline_detail_starts_with_its_title(grc_case, client):
    baseline = grc_case[2]
    html = _page(client, grc_case[1], reverse("compliance:baseline-detail", args=[baseline.pk]))
    assert html.index("<h1") < html.index("Cycle planning")


def test_baseline_controls_table_turns_into_labelled_cards(grc_case, client):
    html = _page(client, grc_case[1], reverse("compliance:baseline-detail", args=[grc_case[2].pk]))
    assert 'operational-table operational-table--wide" id="baseline-controls"' in html
    assert _labelled(
        html,
        "Control",
        "Obligation",
        "Implementation/result",
        "Responsibilities",
        "Maturity",
        "Cadence",
        "Actions",
    )
