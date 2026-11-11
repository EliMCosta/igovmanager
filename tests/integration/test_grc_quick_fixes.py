from __future__ import annotations

import re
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
from core.forms import picker_label
from core.models import Role
from governance.models import ExportFormat, ExportStatus, PlanningRisk, RiskStatus
from governance.services.exports import generate_export, request_export
from governance.templatetags.igovmanager import person_label, render_field
from tests.support.compliance import _passive_pdf_bytes
from tests.support.frontend import has_control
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


def test_diligence_header_badge_follows_the_approved_reply_awaiting_dispatch(
    client, audit, diligence_response
):
    from django.utils.translation import gettext

    page = reverse("compliance:external-audit-diligence-detail", args=[diligence_response.diligence_id])
    badge = gettext("Reply approved, awaiting dispatch")
    client.force_login(audit["second_line"])
    assert badge not in client.get(page).text
    review_diligence_response(diligence_response, audit["second_line"], approve=True)
    assert badge in client.get(page).text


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


def test_export_request_opens_its_queued_status_page(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.post(
        reverse("management:export-create", args=["CSV"]), {"resource": "RISKS"}, follow=True
    )
    export = response.context["export"]
    assert export.status == ExportStatus.PENDING and export.requested_by == manager
    assert response.redirect_chain[0][0].split("?")[0] == reverse(
        "management:export-detail", args=[export.pk]
    )
    assert 'id="export-status"' in response.text and "Your export is queued." in response.text


def test_finding_and_planning_risk_have_readable_names(audit):
    assert str(audit["finding"]) == "ACH-QF — Quick finding"
    assert str(PlanningRisk(code="PR-1", title="Vendor lock-in")) == "PR-1 — Vendor lock-in"
    assert str(ComplianceFinding(title="Untagged")) == "Untagged"


def test_person_label_filter_handles_none_and_full_names(audit):
    assert person_label(None) == ""
    # Text and lists name the person; only pickers add the login, to tell namesakes apart.
    assert person_label(audit["owner"]) == "Ana Souza"
    assert picker_label(audit["owner"]) == f"Ana Souza ({audit['owner'].username})"
    audit["owner"].first_name = audit["owner"].last_name = ""
    assert person_label(audit["owner"]) == picker_label(audit["owner"]) == audit["owner"].username


def test_finding_detail_shows_owner_full_name(client, audit):
    client.force_login(audit["second_line"])
    page = client.get(reverse("compliance:finding-detail", args=[audit["finding"].pk]))
    content = page.content.decode()
    assert "Ana Souza" in content
    # Pickers aside (their options carry the login), the page names her without it.
    without_options = re.sub(r"<option[^>]*>.*?</option>", "", content, flags=re.S)
    assert f"({audit['owner'].username})" not in without_options


def test_baseline_defaults_checkbox_is_not_drawn_as_select():
    rendered = render_field(BaselineDefaultsForm()["only_unset"])
    assert "ui-choice" in rendered
    assert "ui-select" not in rendered


def test_diligence_names_what_each_decision_button_decides_and_who_decided(client, audit, diligence_response):
    from compliance.services.diligences import decide_diligence_extension, request_diligence_extension

    diligence = diligence_response.diligence
    extension = request_diligence_extension(
        diligence,
        audit["owner"],
        requested_due_date=diligence.response_due_date + timedelta(days=5),
        justification="More time",
    )
    page = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
    client.force_login(audit["second_line"])
    text = client.get(page).text
    # The extension and the response each say what they decide: no bare "Approve" to confuse.
    for label in ("Approve extension", "Reject extension", "Approve reply", "Return reply"):
        assert has_control(text, label, tag="button")
    assert not has_control(text, "Approve", tag="button")
    assert f"Requested by {person_label(audit['owner'])} on " in text

    decide_diligence_extension(extension, audit["second_line"], approve=True)
    assert f"Decided by {person_label(audit['second_line'])} on " in client.get(page).text


def test_finding_extension_shows_who_decided_it(client, audit):
    from compliance.services.findings import decide_deadline_extension, request_deadline_extension

    finding = audit["finding"]
    extension = request_deadline_extension(
        finding,
        audit["owner"],
        kind="RESPONSE",
        requested_due_date=finding.response_due_date + timedelta(days=5),
        justification="More time",
    )
    client.force_login(audit["second_line"])
    page = reverse("compliance:finding-detail", args=[finding.pk])
    assert has_control(client.get(page).text, "Approve extension", tag="button")
    decide_deadline_extension(extension, audit["second_line"], approve=False, notes="Not needed")
    assert f"Decided by {person_label(audit['second_line'])} on " in client.get(page).text


def test_external_finding_without_owner_is_not_announced_as_assigned(client, audit):
    report = audit["finding"].external_report
    client.force_login(audit["second_line"])
    response = client.post(
        reverse("compliance:external-finding-create", args=[report.pk]),
        {
            "reference": "ACH-NO-OWNER",
            "title": "Unowned",
            "description": "D",
            "severity": "LOW",
            "response_due_date": (timezone.localdate() + timedelta(days=7)).isoformat(),
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    assert _messages(response) == ["External finding recorded without a person responsible: assign one next."]


def test_the_finding_deadline_has_one_name_in_the_form_and_the_report(client, audit):
    from django.template.loader import render_to_string
    from django.utils.translation import override

    report = audit["finding"].external_report
    client.force_login(audit["second_line"])
    form = client.get(reverse("compliance:external-finding-create", args=[report.pk])).context["form"]
    assert form["remediation_due_date"].label == "Finding deadline"
    with override("pt-br"):
        pdf = render_to_string("exports/compliance_report_pdf.html", {"snapshot": {}})
    # Like the CSV and the finding page: the deadline is the finding's, and its actions are "Ações".
    assert "<th>Prazo do achado</th>" in pdf and "<th>Ações</th>" in pdf
    assert "providências" not in pdf and "Remediação" not in pdf


def test_finding_risk_picker_leaves_closed_risks_out_and_marks_linked_ones(audit, unit):
    from compliance.forms import RiskLinkForm

    owner, finding = audit["owner"], audit["finding"]
    open_risk = create_risk(unit, owner, code="R-OPEN")
    closed = create_risk(unit, owner, code="R-CLOSED", status=RiskStatus.CLOSED)

    field = RiskLinkForm(program=finding.program, finding=finding, user=owner).fields["risks"]
    assert open_risk in field.queryset and closed not in field.queryset
    finding.risks.add(closed)
    field = RiskLinkForm(program=finding.program, finding=finding, user=owner).fields["risks"]
    assert closed in field.queryset
    assert field.label_from_instance(closed) == f"{closed} · Closed"
