from __future__ import annotations

from django.core.mail import send_mail
from django.utils.translation import gettext

from core.jobs import job_handler
from core.models import EmailState, Notification
from governance.models import ExportRequest, ICTPlanRevision, ImportBatch
from governance.services.contracts import schedule_renewal_alerts
from governance.services.exports import generate_export
from governance.services.guiding_documents import schedule_guiding_document_alerts
from governance.services.imports import confirm_import, stage_import_batch
from governance.services.planning import generate_plan_artifacts, schedule_planning_alerts
from governance.services.risks import schedule_risk_reviews


@job_handler("risk.schedule_reviews")
def risk_reviews(payload: dict) -> dict:
    return schedule_risk_reviews()


@job_handler("contract.renewal_alerts")
def renewal_alerts(payload: dict) -> dict:
    return schedule_renewal_alerts()


@job_handler("guiding_document.schedule_alerts")
def guiding_document_alerts(payload: dict) -> dict:
    return schedule_guiding_document_alerts()


@job_handler("planning.schedule_alerts")
def planning_alerts(payload: dict) -> dict:
    return schedule_planning_alerts()


@job_handler("planning.generate_artifacts")
def planning_generate_artifacts(payload: dict) -> dict:
    return generate_plan_artifacts(ICTPlanRevision.objects.get(pk=payload["plan_revision_id"]))


@job_handler("notification.email")
def send_notification_email(payload: dict) -> dict:
    notification = Notification.objects.select_related("recipient").get(pk=payload["notification_id"])
    if notification.email_state == EmailState.SENT:
        return {"already_sent": True}
    if not notification.recipient.is_active or not notification.recipient.email:
        notification.email_state = EmailState.SKIPPED
        notification.email_error = (
            gettext("Inactive user.")
            if not notification.recipient.is_active
            else gettext("User without e-mail address.")
        )
        notification.save(update_fields=["email_state", "email_error", "updated_at"])
        return {"skipped": True}
    try:
        sent = send_mail(
            notification.title,
            f"{notification.message}\n\n{notification.link}",
            None,
            [notification.recipient.email],
            fail_silently=False,
        )
        if sent != 1:
            raise RuntimeError(gettext("The e-mail server did not confirm sending the message."))
    except Exception as exc:
        notification.email_state = EmailState.FAILED
        notification.email_error = str(exc)[:8000]
        notification.save(update_fields=["email_state", "email_error", "updated_at"])
        raise
    notification.email_state = EmailState.SENT
    notification.email_error = ""
    notification.save(update_fields=["email_state", "email_error", "updated_at"])
    return {"sent": sent}


@job_handler("contract.import_batch")
def import_contract_batch(payload: dict) -> dict:
    batch = confirm_import(ImportBatch.objects.get(pk=payload["batch_id"]))
    return batch.summary


@job_handler("contract.stage_import")
def stage_contract_import(payload: dict) -> dict:
    batch = stage_import_batch(ImportBatch.objects.get(pk=payload["batch_id"]))
    return {"status": batch.status, **batch.summary}


@job_handler("export.generate")
def export_generate(payload: dict) -> dict:
    export = generate_export(ExportRequest.objects.get(pk=payload["export_id"]))
    return {"filename": export.filename, "size": len(export.content or b"")}


@job_handler("grc.report.generate")
def grc_report_generate(payload):
    from governance.models import GRCReport
    from governance.services.grc_reports import generate_report

    report = generate_report(GRCReport.objects.get(pk=payload["report_id"]))
    return {"report_id": str(report.pk), "state": report.generation_state}


@job_handler("grc.report.schedule")
def grc_report_schedule(payload):
    from governance.services.grc_reports import schedule_reports

    return schedule_reports()
