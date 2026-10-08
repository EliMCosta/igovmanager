from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from compliance.forms import BaselineDefaultsForm
from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    DiligenceResponseStatus,
)
from compliance.services.diligences import (
    create_external_audit_diligence,
    create_external_audit_engagement,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.findings import create_external_audit_report, create_external_finding
from core.models import Role
from governance.models import ExportFormat, PlanningRisk, RiskStatus
from governance.services.exports import generate_export, request_export
from governance.templatetags.govtic import person_label, render_field
from tests.support.compliance import _passive_pdf_bytes
from tests.support.risk_governance import create_risk

pytestmark = pytest.mark.django_db


@pytest.fixture
def audit(user_factory, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    from django.core.files.uploadedfile import SimpleUploadedFile

    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner.first_name, owner.last_name = "Ana", "Souza"
    owner.save()
    program = ComplianceProgram.objects.create(code="QF", name="Quick fixes")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-QF",
        title="Audit",
        audit_firm="Audit Ltd.",
        scope="Controls",
        starts_on=timezone.localdate() - timedelta(days=3),
    )
    today = timezone.localdate()
    report = create_external_audit_report(
        engagement=engagement,
        actor=second_line,
        reference="RAI-QF",
        title="Report",
        issued_on=today - timedelta(days=2),
        received_on=today - timedelta(days=2),
        response_due_date=today + timedelta(days=10),
        upload=SimpleUploadedFile("r.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-QF",
        title="Quick finding",
        description="Description",
        severity="HIGH",
        owner=owner,
        response_due_date=today + timedelta(days=7),
    )
    return {
        "engagement": engagement,
        "finding": finding,
        "owner": owner,
        "second_line": second_line,
    }


def test_finding_edit_form_renders_response_due_date_value(client, audit):
    finding = audit["finding"]
    client.force_login(audit["second_line"])
    page = client.get(reverse("compliance:finding-edit", args=[finding.pk]))
    assert page.status_code == 200
    assert f'value="{finding.response_due_date.isoformat()}"' in page.content.decode()


@pytest.fixture
def diligence_response(audit, user_factory):
    today = timezone.localdate()
    diligence = create_external_audit_diligence(
        engagement=audit["engagement"],
        actor=audit["second_line"],
        reference="DIL-QF",
        title="Request",
        request_text="Request text",
        received_on=today,
        response_due_date=today + timedelta(days=5),
        owner=audit["owner"],
    )
    return submit_diligence_response(diligence, audit["owner"], response_text="Complete response")


def _messages(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


def test_diligence_return_without_notes_reports_the_error(client, audit, diligence_response):
    client.force_login(audit["second_line"])
    response = client.post(
        reverse(
            "compliance:external-audit-diligence-response-review", args=[diligence_response.pk, "return"]
        ),
        {"notes": ""},
    )
    assert response.status_code == 302
    assert _messages(response)
    diligence_response.refresh_from_db()
    assert diligence_response.status == DiligenceResponseStatus.SUBMITTED


def test_diligence_send_without_reference_reports_the_error(client, audit, diligence_response):
    review_diligence_response(diligence_response, audit["second_line"], approve=True)
    client.force_login(audit["second_line"])
    response = client.post(
        reverse("compliance:external-audit-diligence-response-send", args=[diligence_response.pk]),
        {"delivery_reference": ""},
    )
    assert response.status_code == 302
    assert _messages(response)
    diligence_response.refresh_from_db()
    assert diligence_response.status == DiligenceResponseStatus.APPROVED


def test_diligence_offers_only_the_documents_and_extension_its_state_accepts(
    client, audit, diligence_response
):
    diligence = diligence_response.diligence
    page = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
    upload = reverse("compliance:external-audit-diligence-artifact-upload", args=[diligence.pk])
    extension = reverse("compliance:external-audit-diligence-extension-request", args=[diligence.pk])

    def directions():
        return {value for value, _ in client.get(page).context["artifact_form"].fields["direction"].choices}

    client.force_login(audit["owner"])
    under_review = client.get(page).text
    assert upload not in under_review
    assert "cannot change after its submission to the review" in under_review
    client.force_login(audit["second_line"])
    assert directions() == {"RECEIVED"}

    review_diligence_response(diligence_response, audit["second_line"], approve=True)
    send_diligence_response(diligence_response, audit["second_line"], delivery_reference="MSG-1")
    # More than one type: the blank option makes the choice explicit.
    assert directions() == {"", "RECEIVED", "DELIVERY"}
    client.force_login(audit["owner"])
    assert extension not in client.get(page).text


def test_risk_export_applies_the_list_filters(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    open_risk = create_risk(unit, manager, code="R-OPEN")
    create_risk(unit, manager, code="R-CLOSED", status=RiskStatus.CLOSED)
    export, _job = request_export(
        actor=manager,
        format=ExportFormat.CSV,
        unit_id=None,
        filters={"focus": "open", "ignored": "x"},
        resource="RISKS",
    )
    assert export.parameters["filters"] == {"focus": "open"}
    generate_export(export)
    assert export.parameters["exported_ids"] == [str(open_risk.pk)]


def test_export_queued_notice_links_to_the_export_page(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.post(reverse("management:export-create", args=["CSV"]), {"resource": "RISKS"})
    export_path = response["Location"].split("?")[0]
    assert f'href="{export_path}"' in _messages(response)[0]


def test_finding_and_planning_risk_have_readable_names(audit):
    assert str(audit["finding"]) == "ACH-QF — Quick finding"
    assert str(PlanningRisk(code="PR-1", title="Vendor lock-in")) == "PR-1 — Vendor lock-in"
    assert str(ComplianceFinding(title="Untagged")) == "Untagged"


def test_person_label_filter_handles_none_and_full_names(audit):
    assert person_label(None) == ""
    assert person_label(audit["owner"]) == f"Ana Souza ({audit['owner'].username})"


def test_finding_detail_shows_owner_full_name(client, audit):
    client.force_login(audit["second_line"])
    page = client.get(reverse("compliance:finding-detail", args=[audit["finding"].pk]))
    assert f"Ana Souza ({audit['owner'].username})" in page.content.decode()


def test_baseline_defaults_checkbox_is_not_drawn_as_select():
    rendered = render_field(BaselineDefaultsForm()["only_unset"])
    assert "ui-choice" in rendered
    assert "ui-select" not in rendered
