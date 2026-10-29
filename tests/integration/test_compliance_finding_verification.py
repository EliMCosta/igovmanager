from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from compliance.models import ComplianceFinding, FindingDisposition
from compliance.services.findings import finding_verifications
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import later_assessment as _later_assessment
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("result,state", [("CONFORMS", "verified"), ("PARTIAL", "not_verified")])
def test_later_assessment_verifies_a_finding(client, catalog_factory, user_factory, unit, result, state):
    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program,
        assessment=first,
        title="Weak passwords",
        description="D",
    )
    assert finding_verifications([finding])[finding.pk]["state"] is None
    second = _later_assessment(manager, first, result)
    verification = finding_verifications([finding])[finding.pk]
    assert verification["state"] == state
    assert verification["assessments"] == [second]
    client.force_login(manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.context["verification"]["state"] == state
    # Verification does not waive the owner's administrative obligations.
    action = page.context["next_action"]
    assert b'class="workflow-stepper"' in page.content
    assert action["step"] == 1
    source = reverse("compliance:assessment-detail", args=[first.pk])
    detail = reverse("compliance:finding-detail", args=[finding.pk])
    assessment_page = client.get(source)
    assert detail in assessment_page.text
    assert page.context["management_navigation"]["item"] == "compliance-assessments"
    assert source in page.text.split('aria-label="Navigation trail"', 1)[1].split("</nav>", 1)[0]
    assert 'id="finding-actions"' in page.text
    assert 'id="finding-verification"' in page.text
    assert "Correct and verify" not in page.text
    ComplianceFinding.objects.filter(pk=finding.pk).update(owner=manager)
    for route in ("finding-action-create", "finding-disposition", "finding-edit"):
        form_page = client.get(reverse("compliance:" + route, args=[finding.pk]))
        assert form_page.status_code == 200
        assert form_page.context["management_navigation"]["item"] == "compliance-assessments"
        assert source in form_page.text.split('aria-label="Navigation trail"', 1)[1].split("</nav>", 1)[0]


def test_not_applicable_does_not_verify(catalog_factory, user_factory, unit):
    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program, assessment=first, title="Weak passwords", description="D"
    )
    _later_assessment(manager, first, "NOT_APPLICABLE")
    assert finding_verifications([finding])[finding.pk]["state"] is None


def test_verified_finding_offers_no_extension_triage_or_deadline_change(
    client, catalog_factory, user_factory, unit
):
    from django.core.exceptions import ValidationError

    from compliance.services.findings import request_deadline_extension, set_finding_risks
    from tests.support.risk_governance import create_risk

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    due = timezone.localdate() + timedelta(days=30)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program,
        assessment=first,
        title="Weak passwords",
        description="D",
        owner=manager,
        remediation_due_date=due,
    )
    _later_assessment(manager, first, "CONFORMS")
    client.force_login(manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk])).text
    assert reverse("compliance:finding-deadline-extension-request", args=[finding.pk]) not in page
    assert reverse("compliance:finding-link-risks", args=[finding.pk]) in page
    reason = "The correction of this finding is verified: its remediation deadline no longer changes; outstanding administrative work remains actionable."
    assert reason in page
    with pytest.raises(ValidationError, match="is verified"):
        request_deadline_extension(
            finding,
            manager,
            kind="REMEDIATION",
            requested_due_date=due + timedelta(days=5),
            justification="x",
        )
    set_finding_risks(finding, manager, [create_risk(unit, manager)])
    assert finding.risks.exists()
    # The edit page stays for owner and severity; the deadlines are frozen with the reason.
    deadline = client.get(reverse("compliance:finding-edit", args=[finding.pk])).context["form"][
        "remediation_due_date"
    ]
    assert deadline.field.disabled and deadline.help_text == reason


def test_verified_external_finding_keeps_its_unsent_reply_open(client, catalog_factory, user_factory, unit):
    from django.core.exceptions import ValidationError

    from compliance.models import ExternalAuditEngagement, ExternalAuditReport
    from compliance.services.findings import request_deadline_extension, set_finding_risks
    from tests.support.risk_governance import create_risk

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    program = first.campaign.program
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="EXT",
        title="Audit",
        audit_firm="Firm",
        scope="Controls",
        starts_on=today,
        registered_by=manager,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL",
        title="Report",
        issuer="Firm",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file="r.pdf",
        original_name="r.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=manager,
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        title="Weak passwords",
        description="D",
        owner=manager,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=30),
    )
    finding.related_controls.add(first.program_control.control)
    _later_assessment(manager, first, "CONFORMS")
    client.force_login(manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.context["can_reassess"]
    reassess = client.get(reverse("compliance:finding-reassess", args=[finding.pk]))
    assert reassess.status_code == 200
    assert reassess.context["finding"].pk == finding.pk
    assert reassess.context["form"].initial["controls"] == [first.program_control_id]
    # The reply to the audit is still owed: its owner, deadline and extension stay available.
    assert page.context["settled"] and page.context["can_edit"] and page.context["can_request_extension"]
    assert [kind for kind, _ in page.context["deadline_extension_form"].fields["kind"].choices] == [
        "RESPONSE"
    ]
    assert reverse("compliance:finding-link-risks", args=[finding.pk]) in page.text
    assert gettext("Triage closed by verification") not in page.text
    assert page.context["followup"]["risks"] == "pending"
    assert client.get(reverse("compliance:finding-edit", args=[finding.pk])).status_code == 200
    request_deadline_extension(
        finding, manager, kind="RESPONSE", requested_due_date=today + timedelta(days=15), justification="x"
    )
    with pytest.raises(ValidationError, match="is verified"):
        request_deadline_extension(
            finding,
            manager,
            kind="REMEDIATION",
            requested_due_date=today + timedelta(days=40),
            justification="x",
        )
    set_finding_risks(finding, manager, [create_risk(unit, manager)])
    assert finding.risks.exists()


def test_verified_unowned_finding_still_takes_its_owner(client, catalog_factory, user_factory, unit):
    from core.models import Role

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program, assessment=first, title="Weak passwords", description="D"
    )
    _later_assessment(manager, first, "CONFORMS")
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    detail = reverse("compliance:finding-detail", args=[finding.pk])
    edit = reverse("compliance:finding-edit", args=[finding.pk])

    def listed():
        page = client.get(reverse("compliance:awaiting-decision-list"), {"scope_content": "local"})
        return {row["url"] for row in page.context["page"]}

    # "Assign an owner" stays decidable: only the deadlines are frozen by the verification.
    assert detail in listed() and edit in client.get(detail).text
    form = client.get(edit).context["form"]
    assert form.fields["remediation_due_date"].disabled and not form.fields["owner"].disabled
    owner = form.fields["owner"].queryset.first()
    response = client.post(edit, {"severity": finding.severity, "owner": owner.pk})
    assert response.status_code == 302
    finding.refresh_from_db()
    assert finding.owner == owner and finding.remediation_due_date is None
    assert detail not in listed()
    refused = client.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {"remediation_due_date": (timezone.localdate() + timedelta(days=9)).isoformat()},
        content_type="application/json",
    )
    assert refused.status_code == 400 and "is verified" in refused.text


def _external_finding(manager, first):
    from compliance.models import ExternalAuditEngagement, ExternalAuditReport

    program, today = first.campaign.program, timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="EXT",
        title="Audit",
        audit_firm="Firm",
        scope="Controls",
        starts_on=today,
        registered_by=manager,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL",
        title="Report",
        issuer="Firm",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file="r.pdf",
        original_name="r.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=manager,
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        title="Weak passwords",
        description="D",
        owner=manager,
        response_due_date=today + timedelta(days=10),
    )
    finding.related_controls.add(first.program_control.control)
    return finding


@pytest.mark.locale("en")
def test_verified_finding_still_lists_the_dispatch_and_hides_the_frozen_triage_text(
    client, catalog_factory, user_factory, unit
):
    from compliance.models import FindingResponse
    from compliance.services.findings import finding_next_action

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = _external_finding(manager, first)
    FindingResponse.objects.create(
        finding=finding, revision=1, response_text="R", status="APPROVED", prepared_by=manager
    )
    _later_assessment(manager, first, "CONFORMS")
    verification = finding_verifications([finding])[finding.pk]
    action = finding_next_action(finding, verification)
    assert [str(item) for item in action["pending"]] == [
        "Register the external submission of the approved response"
    ]
    client.force_login(manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.context["next_action"]["can_act"] and "#finding-response" in page.text
    assert "Link with pending risk" in page.text


@pytest.mark.locale("en")
def test_external_finding_without_controls_asks_to_link_them_and_hides_assessment_texts(
    client, catalog_factory, user_factory, unit
):
    from compliance.models import FindingAction, FindingActionStatus
    from compliance.services.dispositions import create_pending

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = _external_finding(manager, first)
    finding.related_controls.clear()
    FindingAction.objects.create(
        finding=finding,
        title="Fix",
        description="D",
        owner=manager,
        due_date=timezone.localdate(),
        status=FindingActionStatus.COMPLETED,
    )
    from tests.support.risk_governance import create_risk

    finding.risks.add(create_risk(unit, manager))
    FindingDisposition.objects.create(finding=finding, decision="KEEP", rationale="No planning change")
    client.force_login(manager)
    url = reverse("compliance:finding-detail", args=[finding.pk])
    page = client.get(url)
    assert (
        page.context["next_action"]["action"]
        == "Link the controls this finding concerns so later assessments can verify it."
    )
    assert "#finding-link-controls" in page.text and 'id="finding-link-controls"' in page.text
    assert "Analyze control adjustment" not in page.text
    assert "Assessment log" not in page.text

    finding.related_controls.add(first.program_control.control)
    page = client.get(url)
    assert "Analyze control adjustment" not in page.text
    assert page.context["next_action"]["action"] == "Verify the remediation in a new control assessment"

    create_pending(finding, manager)
    FindingDisposition.objects.filter(finding=finding).update(decision="KEEP")
    assert "Analyze control adjustment" not in client.get(url).text


@pytest.mark.locale("en")
def test_tracking_list_names_the_verified_finding(client, catalog_factory, user_factory, unit):
    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = _external_finding(manager, first)
    _later_assessment(manager, first, "CONFORMS")
    client.force_login(manager)
    rows = client.get(reverse("compliance:tracking-list")).context["page"]
    assert [row["status"] for row in rows if row["url"].endswith(str(finding.pk) + "/")] == ["Verified"]


@pytest.mark.parametrize("origin", ["internal", "external"])
def test_verification_counts_completed_and_live_actions(client, catalog_factory, user_factory, unit, origin):
    from compliance.models import FindingAction, FindingActionStatus

    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = (
        _external_finding(manager, first)
        if origin == "external"
        else ComplianceFinding.objects.create(
            program=first.campaign.program, assessment=first, title="Weak passwords", description="D"
        )
    )
    for status in (FindingActionStatus.OPEN, FindingActionStatus.COMPLETED, FindingActionStatus.CANCELLED):
        FindingAction.objects.create(
            finding=finding,
            title=f"Action {status}",
            description="D",
            owner=manager,
            due_date=timezone.localdate(),
            status=status,
        )
    verification = finding_verifications([finding])[finding.pk]
    # Cancelled actions count for neither, as in the finding list.
    assert (verification["actions_done"], verification["actions_total"]) == (1, 2)
    client.force_login(manager)
    response = client.get(
        reverse("compliance:finding-list"),
        {"scope_unit": "all", "scope_mode": "subtree", "scope_content": "all"},
    )
    assert response.status_code == 200
    page = response.context[f"{origin}_findings"]
    assert page.paginator.count == 1
    row = page.object_list[0]
    assert row.pk == finding.pk
    assert (row.actions_done, row.actions_total) == (1, 2)
    assert row.verification == verification["state"]
    assert row.followup["actions"] == "pending"
