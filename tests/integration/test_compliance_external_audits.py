from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    CLOSED_ACTION_STATUSES,
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingActionStatus,
    FindingDeadlineKind,
    FindingResponseStatus,
    RiskDisposition,
)
from compliance.services.diligences import (
    close_external_audit_engagement,
    create_external_audit_diligence,
    create_external_audit_engagement,
)
from compliance.services.evidence import create_action_evidence
from compliance.services.findings import (
    cancel_finding_action,
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.workflow import schedule_compliance_work
from core.models import AccessRole, AuditEvent, BackgroundJob, Capability, Notification, Role, RoleAssignment
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.client import without_analysis_html
from tests.support.compliance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.compliance import evidence_file


@pytest.mark.django_db
def test_external_audit_manager_can_open_creation_without_program_review_capability(
    client,
    user_factory,
):
    role = AccessRole.objects.create(
        code="EXTERNAL_AUDIT_MANAGER",
        name="External audit manager",
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.external-audits.read",
                "compliance.external-audits.create",
            }
        )
    )
    manager = user_factory(role=None)
    RoleAssignment.objects.create(user=manager, role=role, unit=None)
    program = ComplianceProgram.objects.create(
        code="EXT-CAPABILITY",
        name="Audit by capability",
    )
    client.force_login(manager)

    response = client.get(reverse("compliance:external-audit-engagement-create", args=[program.pk]))

    assert response.status_code == 200


@pytest.mark.django_db
def test_external_audit_finding_tracks_response_and_providences_separately(
    client, tmp_path, user_factory, unit
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    other_action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-EXT", name="External findings")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-2026",
        title="Annual audit",
        audit_firm="Contracted Audit Ltd.",
        scope="IT governance and controls.",
        starts_on=timezone.localdate() - timedelta(days=3),
    )
    upload = SimpleUploadedFile(
        "report.pdf",
        _passive_pdf_bytes(),
        content_type="application/pdf",
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-2026-01",
            title="Annual report",
            issued_on=timezone.localdate() - timedelta(days=2),
            received_on=timezone.localdate() - timedelta(days=2),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=upload,
        )
        assert ExternalAuditReport.objects.get(pk=report.pk).sha256
        with pytest.raises(ValidationError, match="shall not precede receipt of the report"):
            create_external_finding(
                report=report,
                actor=second_line,
                reference="ACH-PRAZO-ANTERIOR",
                title="Deadline before receipt",
                description="The informed deadline precedes the report receipt.",
                severity="HIGH",
                owner=owner,
                response_due_date=report.received_on - timedelta(days=1),
            )
        deadline_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-PRAZO",
            title="Inconsistent deadline",
            description="The finding deadline has not been defined yet.",
            severity="HIGH",
            owner=owner,
        )
        deadline_finding.risk_disposition = RiskDisposition.NOT_APPLICABLE
        deadline_finding.risk_justification = "Triage completed without an additional link."
        deadline_finding.save()
        create_finding_action(
            finding=deadline_finding,
            actor=owner,
            title="Action with a later deadline",
            description="Execute the action after the deadline proposed for the finding.",
            owner=action_owner,
            due_date=timezone.localdate() + timedelta(days=30),
        )
        deadline_finding.remediation_due_date = timezone.localdate() + timedelta(days=20)
        with pytest.raises(ValidationError, match="deadline of an existing action"):
            deadline_finding.full_clean()
        ComplianceFinding.objects.filter(pk=deadline_finding.pk).update(
            remediation_due_date=deadline_finding.remediation_due_date
        )
        deadline_finding.refresh_from_db()

        unanswered_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-SEM-RESPOSTA",
            title="Action without external response",
            description="The action is finished, but the external response is still pending.",
            severity="LOW",
            owner=owner,
            response_due_date=timezone.localdate() - timedelta(days=1),
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
        unanswered_finding.refresh_from_db()
        assert any(
            item["url"] == reverse("compliance:finding-detail", args=[unanswered_finding.pk])
            for item in collect_open_responsibilities(owner, raw_domain="conformidade")["tasks"]
        )

        finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-01",
            title="Missing periodic review",
            description="The review was not evidenced.",
            recommendation="Formalize and execute the review.",
            severity="HIGH",
            owner=owner,
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
        for manager in (owner, second_line):
            client.force_login(manager)
            detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
            assert detail.status_code == 200
            assert detail.context["can_submit_response"]
            assert detail.context["can_request_extension"]

        scoped_role = AccessRole.objects.create(code="FINDING_CONTROLS", name="Finding controls")
        reader = user_factory(role=None)
        RoleAssignment.objects.create(user=reader, role=scoped_role)
        client.force_login(reader)
        for action in ("read", "create", "update", "publish"):
            scoped_role.capabilities.set(
                {"compliance.read", "compliance.findings.read", f"compliance.findings.{action}"}
            )
            detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
            assert detail.status_code == 200
            assert detail.context["can_submit_response"] == (action == "update")
            assert detail.context["can_request_extension"] == (action == "create")

        finding_notification = Notification.objects.get(
            recipient=owner,
            dedup_key=(f"compliance-external-finding-assigned:{finding.pk}:{finding.owner_id}"),
        )
        assert BackgroundJob.objects.filter(
            job_type="notification.email",
            unique_key=f"email:{finding_notification.dedup_key}",
        ).exists()
        from tests.support.risk_governance import create_risk

        finding.risks.add(create_risk(unit, owner))
        finding.risk_disposition = RiskDisposition.LINKED
        finding.save()
        action = create_finding_action(
            finding=finding,
            actor=owner,
            title="R" * 240,
            description="Review and approve the procedure.",
            owner=action_owner,
            due_date=finding.remediation_due_date,
        )
        with pytest.raises(ValidationError, match="Separation of duties matrix"):
            RoleAssignment.objects.create(user=action_owner, role=Role.AUDITOR)
        action_notification = Notification.objects.get(
            recipient=action_owner,
            dedup_key=f"compliance-finding-action-assigned:{action.pk}:{action.owner_id}",
        )
        notification_title_max_length = Notification._meta.get_field("title").max_length
        assert action.title == "R" * 240
        assert (
            action_notification.title == (f"Assigned action: {action.title}"[:notification_title_max_length])
        )
        assert BackgroundJob.objects.filter(
            job_type="notification.email",
            unique_key=f"email:{action_notification.dedup_key}",
        ).exists()
        with pytest.raises(ValidationError, match="cannot register arrangements"):
            create_finding_action(
                finding=finding,
                actor=action_owner,
                title="Unauthorized action",
                description="Must not be created by the owner of another action.",
                owner=action_owner,
                due_date=finding.remediation_due_date,
            )
        other_action = create_finding_action(
            finding=finding,
            actor=owner,
            title="Update the procedure",
            description="Publish the revised version.",
            owner=other_action_owner,
            due_date=finding.remediation_due_date,
        )
        with pytest.raises(ValidationError, match="cannot add evidence to this action"):
            create_action_evidence(
                actor=action_owner,
                action=other_action,
                title="Evidence on someone else's action",
                upload=evidence_file("https://example.org/improper-evidence"),
            )
        extended_due_date = finding.response_due_date + timedelta(days=5)
        extension = request_deadline_extension(
            finding,
            owner,
            kind="RESPONSE",
            requested_due_date=extended_due_date,
            justification="The area needs to consolidate additional evidence.",
        )
        assert Notification.objects.filter(
            recipient=second_line,
            dedup_key=f"compliance-finding-extension:{extension.pk}:{second_line.pk}",
        ).exists()
        decide_deadline_extension(
            extension,
            second_line,
            approve=True,
            notes="Extension approved before the due date.",
        )
        extension.refresh_from_db()
        assert Notification.objects.filter(
            recipient=owner,
            dedup_key=f"compliance-finding-extension-decided:{extension.pk}:{extension.status}",
        ).exists()
        finding.refresh_from_db()
        assert finding.response_due_date == extended_due_date
        extension.justification = "Attempt to change the history."
        with pytest.raises(ValidationError, match="unchangeable"):
            extension.save()

        response = submit_finding_response(
            finding,
            owner,
            response_text="We agree and will execute the action by the informed deadline.",
        )
        assert response.status == FindingResponseStatus.SUBMITTED
        assert Notification.objects.filter(
            recipient=second_line,
            dedup_key=f"compliance-finding-response-review:{response.pk}:{second_line.pk}",
        ).exists()
        with pytest.raises(ValidationError, match="second line"):
            review_finding_response(response, owner, approve=True)
        review_finding_response(response, second_line, approve=True)
        response.refresh_from_db()
        assert Notification.objects.filter(
            recipient=owner,
            dedup_key=f"compliance-finding-response-reviewed:{response.pk}:{response.status}",
        ).exists()
        pending_response_extension = request_deadline_extension(
            finding,
            owner,
            kind="RESPONSE",
            requested_due_date=finding.response_due_date + timedelta(days=2),
            justification="Request created while the response was under review.",
        )
        with pytest.raises(ValidationError, match="pending extension"):
            send_finding_response(
                response,
                second_line,
                delivery_reference="PROTOCOL-BLOCKED",
            )
        decide_deadline_extension(
            pending_response_extension,
            second_line,
            approve=False,
            notes="The response is already ready to send.",
        )
        send_finding_response(response, second_line, delivery_reference="PROTOCOL-123")
        response.refresh_from_db()
        finding.refresh_from_db()
        assert response.status == FindingResponseStatus.SENT
        assert finding.response_overdue is False
        assert Notification.objects.filter(
            recipient=finding.owner,
            dedup_key=f"compliance-finding-response-sent:{response.pk}",
        ).exists()
        with pytest.raises(ValidationError, match="already been sent"):
            submit_finding_response(
                finding,
                owner,
                response_text="Attempt to create a version after sending.",
            )
        response.response_text = "Attempt to change the already sent response."
        with pytest.raises(ValidationError, match="unchangeable"):
            response.save()
        stale_extension = request_deadline_extension(
            finding,
            owner,
            kind="REMEDIATION",
            requested_due_date=finding.remediation_due_date + timedelta(days=5),
            justification="Pending request during the action execution.",
        )

        create_action_evidence(
            actor=action_owner,
            action=action,
            title="Review minutes",
            upload=evidence_file("https://example.org/review-minutes"),
        )
        transition_finding_action(
            action,
            action_owner,
            FindingActionStatus.COMPLETED,
            completion_notes="Procedure reviewed and approved.",
        )
        create_action_evidence(
            actor=other_action_owner,
            action=other_action,
            title="Published procedure",
            upload=evidence_file("https://example.org/published-procedure"),
        )
        transition_finding_action(
            other_action,
            other_action_owner,
            FindingActionStatus.COMPLETED,
            completion_notes="New version published.",
        )
        decide_deadline_extension(
            stale_extension,
            second_line,
            approve=False,
            notes="The actions were already completed within the current deadline.",
        )
        with pytest.raises(ValidationError, match="after dispatch"):
            request_deadline_extension(
                finding,
                owner,
                kind="RESPONSE",
                requested_due_date=finding.response_due_date + timedelta(days=1),
                justification="Attempt to extend an already sent response.",
            )
        finding.refresh_from_db()
        with pytest.raises(ValidationError, match="already been decided"):
            decide_deadline_extension(
                stale_extension,
                second_line,
                approve=True,
                notes="Attempt to approve an obsolete request.",
            )


@pytest.mark.django_db
def test_finding_owner_gets_response_task_before_the_deadline(tmp_path, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C8-PRAZO", name="Response before the deadline")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-C8-2026",
        title="Audit with future response",
        audit_firm="Contracted Audit Ltd.",
        scope="Control with pending response.",
        starts_on=timezone.localdate(),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-C8-2026",
            title="Report with finding to answer",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=30),
            upload=SimpleUploadedFile("report-c8.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
    future_due_date = timezone.localdate() + timedelta(days=15)
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-C8",
        title="Finding with future response",
        description="The response is not yet due.",
        severity="HIGH",
        owner=owner,
        response_due_date=future_due_date,
    )

    finding_url = reverse("compliance:finding-detail", args=[finding.pk])
    tasks = collect_open_responsibilities(owner, raw_domain="conformidade")["tasks"]
    task = next(item for item in tasks if item["url"] == finding_url)
    assert task["due_date"] == future_due_date
    assert task["urgency"] != 0


@pytest.mark.django_db
def test_finding_action_cancel_and_edit_permissions_and_extension_moves_qualifying_due_dates(
    client, tmp_path, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    bystander = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-ACT", name="Actions and deadlines")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-ACT-2026",
        title="Actions audit",
        audit_firm="Audit Firm",
        scope="Test scope.",
        starts_on=timezone.localdate() - timedelta(days=2),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-ACT-01",
            title="Actions report",
            issued_on=timezone.localdate() - timedelta(days=1),
            received_on=timezone.localdate() - timedelta(days=1),
            response_due_date=timezone.localdate() + timedelta(days=15),
            upload=SimpleUploadedFile("r.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
        finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-ACT",
            title="Finding with actions",
            description="Actions for cancellation and extension testing.",
            severity="HIGH",
            owner=owner,
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
    previous_due_date = finding.remediation_due_date
    early_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Action before the current deadline",
        description="Must not move with the extension.",
        owner=action_owner,
        due_date=previous_due_date - timedelta(days=20),
    )
    qualifying_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Action on the current deadline",
        description="Must move with the extension.",
        owner=action_owner,
        due_date=previous_due_date,
    )
    cancelled_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Cancelled action",
        description="Must no longer count as open.",
        owner=action_owner,
        due_date=previous_due_date,
    )

    # Permissions: a user unrelated to the finding or the action cannot edit or cancel it.
    client.force_login(bystander)
    edit_url = reverse("compliance:finding-action-edit", args=[cancelled_action.pk])
    cancel_url = reverse("compliance:finding-action-cancel", args=[cancelled_action.pk])
    assert client.get(edit_url).status_code == 403
    assert client.post(cancel_url, {"reason": "Unrelated to the action."}).status_code == 403

    # The action owner can edit it (including reassigning the owner) and cancel it.
    client.force_login(action_owner)
    edit_response = client.post(
        edit_url,
        {
            "title": cancelled_action.title,
            "description": cancelled_action.description,
            "owner": new_owner.pk,
            "due_date": cancelled_action.due_date.isoformat(),
        },
    )
    assert edit_response.status_code == 302
    cancelled_action.refresh_from_db()
    assert cancelled_action.owner_id == new_owner.pk
    assert Notification.objects.filter(
        recipient=new_owner,
        dedup_key__startswith=f"compliance-finding-action-reassigned:{cancelled_action.pk}:",
    ).exists()

    with pytest.raises(ValidationError, match="reason for the cancellation"):
        cancel_finding_action(cancelled_action, new_owner, reason="")
    cancel_finding_action(cancelled_action, new_owner, reason="No longer needed.")
    cancelled_action.refresh_from_db()
    assert cancelled_action.status == FindingActionStatus.CANCELLED

    with pytest.raises(ValidationError, match="immutable"):
        cancel_finding_action(cancelled_action, new_owner, reason="Double cancellation attempt.")

    # A cancelled action no longer counts as open anywhere: not in the finding's open-action
    # check, and not in the owner's open-responsibilities list.
    assert (
        not finding.actions.exclude(status__in=CLOSED_ACTION_STATUSES).filter(pk=cancelled_action.pk).exists()
    )
    assert not any(
        "Cancelled action" in str(item["title"])
        for item in collect_open_responsibilities(new_owner, raw_domain="conformidade")["tasks"]
    )

    # Approving a REMEDIATION extension only moves the still-open action whose due date was
    # at or after the previous deadline; the earlier and the cancelled actions are untouched.
    extension = request_deadline_extension(
        finding,
        owner,
        kind=FindingDeadlineKind.REMEDIATION,
        requested_due_date=previous_due_date + timedelta(days=10),
        justification="Additional actions needed.",
    )
    decide_deadline_extension(extension, second_line, approve=True, notes="Extension granted.")
    early_action.refresh_from_db()
    qualifying_action.refresh_from_db()
    cancelled_action.refresh_from_db()
    assert early_action.due_date == previous_due_date - timedelta(days=20)
    assert qualifying_action.due_date == previous_due_date + timedelta(days=10)
    assert cancelled_action.due_date == previous_due_date


@pytest.mark.django_db
def test_external_audit_engagement_can_be_closed_after_pending_work_is_resolved(
    tmp_path, client, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-CLOSE", name="Audit closure")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-CLOSE-2026",
        title="Audit ready for closure",
        audit_firm="Contracted Audit Ltd.",
        scope="Closure controls.",
        starts_on=timezone.localdate(),
    )
    with pytest.raises(ValidationError, match="Justify closing the audit without a report"):
        close_external_audit_engagement(engagement, second_line)

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-CLOSE-2026",
            title="Report without pending items",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "closure-report.pdf",
                _passive_pdf_bytes(),
                content_type="application/pdf",
            ),
        )

    client.force_login(second_line)
    response = client.post(reverse("compliance:external-audit-engagement-close", args=[engagement.pk]))

    assert response.status_code == 302
    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    detail = client.get(reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert "Close audit" not in without_analysis_html(detail.content.decode())
    with pytest.raises(ValidationError, match="The external audit is closed"):
        create_external_audit_diligence(
            engagement=engagement,
            actor=second_line,
            reference="DIL-AFTER-CLOSE",
            title="Late request",
            request_text="Must not be registered.",
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=5),
            owner=owner,
        )
    with pytest.raises(ValidationError, match="The external audit is closed"):
        create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-AFTER-CLOSE",
            title="Late finding",
            description="Must not be registered.",
            owner=owner,
        )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_closing_an_audit_with_report_asks_confirmation_and_shows_who_closed_it(
    tmp_path, client, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-CONF", name="Audit confirmation")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-CONF-2026",
        title="Audit with report",
        audit_firm="Contracted Audit Ltd.",
        scope="Closure controls.",
        starts_on=timezone.localdate(),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-CONF-2026",
            title="Report",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile("report.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
    client.force_login(second_line)
    url = reverse("compliance:external-audit-engagement-detail", args=[engagement.pk])
    html = client.get(url).content.decode()
    assert "workflow-popover" in html
    assert "data-confirm" in html
    assert "required" not in html.split('id="audit-close-justification"')[1].split("</textarea>")[0]
    assert "<dt>Closure</dt>" not in html

    client.post(
        reverse("compliance:external-audit-engagement-close", args=[engagement.pk]),
        {"justification": "All responses were sent."},
    )

    engagement.refresh_from_db()
    assert engagement.closure_justification == "All responses were sent."
    html = client.get(url).content.decode()
    assert "<dt>Closure</dt>" in html
    assert second_line.get_full_name() in html.split("<dt>Closure</dt>")[1].split("</dd>")[0]


@pytest.mark.django_db
def test_external_audit_engagement_closes_without_report_given_a_justification(client, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-NOREP", name="Audit without report")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-NOREP-2026",
        title="Audit closed without report",
        audit_firm="Contracted Audit Ltd.",
        scope="Controls without report.",
        starts_on=timezone.localdate(),
    )

    with pytest.raises(ValidationError, match="Justify closing the audit without a report"):
        close_external_audit_engagement(engagement, second_line)

    client.force_login(second_line)
    detail = client.get(reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert b"Close audit" in detail.content

    close_external_audit_engagement(
        engagement, second_line, justification="Contract ended without delivery of the final report."
    )

    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    assert engagement.closure_justification == "Contract ended without delivery of the final report."
    assert AuditEvent.objects.filter(
        action="WORKFLOW_CLOSE",
        object_type="compliance.externalauditengagement",
        object_id=str(engagement.pk),
    ).exists()


@pytest.mark.django_db
def test_expected_report_overdue_alert_fires_once_per_milestone(tmp_path, user_factory, monkeypatch):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-REP-DUE", name="Expected report")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-REP-DUE-2026",
        title="Audit with late report",
        audit_firm="Contracted Audit Ltd.",
        scope="Controls with overdue report.",
        starts_on=today - timedelta(days=20),
        expected_report_on=today - timedelta(days=10),
    )

    prefix = f"external-audit-report-overdue:{engagement.pk}:overdue:"

    def milestones():
        keys = Notification.objects.filter(dedup_key__startswith=prefix).values_list("dedup_key", flat=True)
        return sorted(key.rsplit(":", 2)[1] for key in keys)

    schedule_compliance_work()
    assert milestones() == ["7"]

    # A later run within the same milestone sends nothing new.
    schedule_compliance_work()
    assert milestones() == ["7"]

    # Crossing into the next milestone fires a new, distinct alert.
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=21))
    schedule_compliance_work()
    assert milestones() == ["30", "7"]

    # Once the report is received, no further alerts are due.
    with override_settings(MEDIA_ROOT=tmp_path):
        create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-REP-DUE-2026",
            title="Report received",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "late-report.pdf", _passive_pdf_bytes(), content_type="application/pdf"
            ),
        )
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=60))
    schedule_compliance_work()
    assert milestones() == ["30", "7"]


@pytest.mark.django_db
def test_audit_role_cannot_be_combined_with_compliance_roles(user_factory):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)

    with pytest.raises(ValidationError, match="cannot be attributed"):
        RoleAssignment.objects.create(user=audit_user, role=Role.COMPLIANCE_MANAGER)
    with pytest.raises(ValidationError, match="cannot be attributed"):
        RoleAssignment.objects.create(user=second_line, role=Role.AUDITOR)


@pytest.mark.django_db
def test_diligence_and_action_owner_pickers_offer_only_who_the_records_accept(user_factory):
    from compliance.forms import ExternalAuditDiligenceForm, FindingActionForm

    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    coordinator = user_factory(role=Role.GOVERNANCE_MANAGER)
    reader, admin = user_factory(role=Role.VIEWER), user_factory(role=Role.ADMIN)
    program = ComplianceProgram.objects.create(code="AUD-PICKERS", name="Pickers")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-PICK",
        title="Annual audit",
        audit_firm="Contracted Audit Ltd.",
        scope="IT governance and controls.",
        starts_on=timezone.localdate(),
    )
    for field in (
        ExternalAuditDiligenceForm(engagement=engagement).fields["owner"],
        FindingActionForm(finding=ComplianceFinding(program=program)).fields["owner"],
    ):
        # The reader holds compliance read but not findings coordination, which clean() requires.
        assert coordinator in field.queryset
        assert reader not in field.queryset and admin not in field.queryset


@pytest.mark.django_db
def test_overdue_response_of_a_finding_without_owner_escalates_to_the_second_line(
    tmp_path, user_factory, monkeypatch
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C8-NOOWNER", name="Finding without owner")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-NOOWNER-2026",
        title="Audit with an untriaged finding",
        audit_firm="Contracted Audit Ltd.",
        scope="Controls.",
        starts_on=timezone.localdate(),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-NOOWNER-2026",
            title="Report",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=1),
            upload=SimpleUploadedFile("report.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-NOOWNER",
        title="Finding nobody owns yet",
        description="Not triaged.",
        response_due_date=timezone.localdate() + timedelta(days=1),
    )
    today = timezone.localdate()
    monkeypatch.setattr(timezone, "localdate", lambda *args: today + timedelta(days=3))
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=second_line,
        dedup_key__startswith=f"compliance-finding-response-escalation:{finding.pk}:",
    ).exists()
