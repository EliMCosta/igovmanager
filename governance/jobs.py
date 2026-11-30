from __future__ import annotations

import logging
from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext, ngettext

from core.email_templates import render_digest_email, render_notification_email
from core.email_transport import EmailDeliveryError, deliver_email
from core.jobs import job_handler
from core.models import EmailServiceConfiguration, EmailState, Notification
from core.module_access import current_availability
from governance.models import ExportRequest, GRCReport, ICTPlanRevision, ImportBatch
from governance.services.contracts import schedule_renewal_alerts
from governance.services.exports import generate_export
from governance.services.guiding_documents import schedule_guiding_document_alerts
from governance.services.imports import confirm_import, stage_import_batch
from governance.services.planning import generate_plan_artifacts, schedule_planning_alerts
from governance.services.risks import schedule_risk_reviews

logger = logging.getLogger(__name__)


@job_handler("service_management.reviews")
def service_management_reviews(payload):
    from governance.services.service_management import schedule_reviews

    return schedule_reviews()


@job_handler("service_management.collect_evidence")
def service_management_collect_evidence(payload):
    from governance.services.service_management import collect_execution_evidence

    return collect_execution_evidence(payload["collection_id"], payload["execution_id"])


@job_handler("service_management.rollback")
def service_management_rollback(payload):
    from governance.services.releases import lock_releases, start_execution
    from governance.services.service_management import authorization_blockers
    from integrations.release_models import ReleaseExecution

    with transaction.atomic():
        lock_releases()
        operation = ReleaseExecution.objects.get(pk=payload["execution_id"])
        stage = operation.stage
        if stage.state != "FAILED":
            return {"state": stage.state}
        policy = stage.change.policy if stage.change_id else None
        if not policy or not policy.automatic_rollback:
            raise ValidationError(gettext("Automatic rollback has not been authorized."))
        errors = authorization_blockers(stage.change, operation.requested_by)
        if errors:
            raise ValidationError(errors)
        result = start_execution(
            actor=operation.requested_by,
            stage=stage,
            action="ROLLBACK",
            notes="Automatic rollback under the approved change policy.",
        )
        result.bindings["automatic_policy"] = str(policy.pk)
        result.save(update_fields=["bindings", "updated_at"])
        return {"execution_id": str(result.pk)}


@job_handler("risk.schedule_reviews")
def risk_reviews(payload: dict) -> dict:
    return schedule_risk_reviews()


@job_handler("contract.renewal_alerts")
def renewal_alerts(payload: dict) -> dict:
    if not current_availability().enabled("contracts-register"):
        return {"skipped": "contracts disabled"}
    return schedule_renewal_alerts()


@job_handler("guiding_document.schedule_alerts")
def guiding_document_alerts(payload: dict) -> dict:
    return schedule_guiding_document_alerts()


@job_handler("architecture.schedule_reviews")
def architecture_reviews(payload: dict) -> dict:
    if not current_availability().enabled("architecture"):
        return {"skipped": "architecture disabled"}
    from governance.services.architecture import schedule_architecture_alerts

    return schedule_architecture_alerts()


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
    email = render_notification_email(notification)
    try:
        result = deliver_email(email)
    except EmailDeliveryError as exc:
        notification.email_state = EmailState.FAILED
        notification.email_error = str(exc)[:8000]
        notification.save(update_fields=["email_state", "email_error", "updated_at"])
        if exc.permanent:
            return {"failed": True, "permanent": True}
        raise
    except Exception as exc:
        notification.email_state = EmailState.FAILED
        notification.email_error = str(exc)[:8000]
        notification.save(update_fields=["email_state", "email_error", "updated_at"])
        raise
    if result.skipped:
        notification.email_state = EmailState.SKIPPED
        notification.email_error = result.reason[:8000]
        notification.save(update_fields=["email_state", "email_error", "updated_at"])
        return {"skipped": True}
    notification.email_state = EmailState.SENT
    notification.email_error = ""
    notification.save(update_fields=["email_state", "email_error", "updated_at"])
    return {"sent": result.sent}


@job_handler("notification.digest")
def send_notification_digests(payload: dict) -> dict:
    """One e-mail per person with the notifications they chose to receive as a daily digest."""
    pending = defaultdict(list)
    for notification in (
        Notification.objects.filter(email_state=EmailState.DIGEST)
        .select_related("recipient")
        .order_by("created_at", "pk")
    ):
        pending[notification.recipient].append(notification)
    active_config = EmailServiceConfiguration.load()
    sent = 0
    failures = []
    from core.email_transport import EmailBatchTransport

    # Preserve test monkeypatching of governance.jobs.deliver_email while pooling real SMTP/REST batches.
    use_batch = deliver_email.__module__ == "core.email_transport"
    with EmailBatchTransport(active_config) as batch_transport:
        for recipient, items in pending.items():
            ids = [item.pk for item in items]
            if not recipient.is_active or not recipient.email:
                Notification.objects.filter(pk__in=ids).update(
                    email_state=EmailState.SKIPPED,
                    email_error=gettext("Inactive user.")
                    if not recipient.is_active
                    else gettext("User without e-mail address."),
                )
                continue
            try:
                email = render_digest_email(recipient, items)
                result = (
                    batch_transport.send(email) if use_batch else deliver_email(email, config=active_config)
                )
            except EmailDeliveryError as exc:
                if exc.permanent:
                    Notification.objects.filter(pk__in=ids).update(
                        email_state=EmailState.FAILED, email_error=str(exc)[:8000]
                    )
                    continue
                Notification.objects.filter(pk__in=ids).update(email_error=str(exc)[:8000])
                failures.append(exc)
                continue
            except Exception as exc:
                # Kept for the digest: the job retry (or tomorrow's run) sends them; sent digests are not repeated.
                Notification.objects.filter(pk__in=ids).update(email_error=str(exc)[:8000])
                failures.append(exc)
                continue
            if result.skipped:
                Notification.objects.filter(pk__in=ids).update(
                    email_state=EmailState.SKIPPED, email_error=result.reason[:8000]
                )
                continue
            Notification.objects.filter(pk__in=ids).update(email_state=EmailState.SENT, email_error="")
            sent += 1
    if failures:
        raise RuntimeError(
            ngettext(
                "{count} digest could not be sent; the job will retry.",
                "{count} digests could not be sent; the job will retry.",
                len(failures),
            ).format(count=len(failures))
        ) from failures[0]
    return {"digests": sent}


@job_handler("contract.import_batch")
def import_contract_batch(payload: dict) -> dict:
    batch = confirm_import(ImportBatch.objects.get(pk=payload["batch_id"]))
    return {"status": batch.status, **batch.summary}


@job_handler("contract.stage_import")
def stage_contract_import(payload: dict) -> dict:
    batch = stage_import_batch(ImportBatch.objects.get(pk=payload["batch_id"]))
    return {"status": batch.status, **batch.summary}


@job_handler("export.generate")
def export_generate(payload: dict) -> dict:
    export = generate_export(ExportRequest.objects.get(pk=payload["export_id"]))
    if export.file:
        try:
            size = export.file.size
        except OSError:
            size = 0
    else:
        size = len(export.legacy_content or b"")
    return {"filename": export.filename, "size": size}


@job_handler("export.purge")
def export_purge(payload: dict) -> dict:
    from governance.services.exports import purge_expired_exports

    return {"exports": purge_expired_exports()}


@job_handler("grc.report.generate")
def grc_report_generate(payload):
    from governance.services.grc_reports import generate_report

    report = generate_report(GRCReport.objects.get(pk=payload["report_id"]))
    return {"report_id": str(report.pk), "state": report.generation_state}


@job_handler("grc.report.schedule")
def grc_report_schedule(payload):
    from governance.services.grc_reports import schedule_reports

    return schedule_reports()


@job_handler("acquisition.import")
def acquisition_import(payload):
    if not current_availability().allows(("acquisition-catalogs",)):
        raise RuntimeError(
            gettext("The acquisition catalogs module is disabled; re-run this job once it is enabled.")
        )
    from governance.services.acquisitions import import_version

    return import_version(payload["version_id"])


@job_handler("acquisition.compatibility")
def acquisition_compatibility(payload):
    if not current_availability().allows(("acquisition-catalogs",)):
        raise RuntimeError(
            gettext("The acquisition catalogs module is disabled; re-run this job once it is enabled.")
        )
    from governance.services.acquisitions import reconcile

    return reconcile(payload["version_id"])


@job_handler("acquisition.item_compatibility")
def acquisition_item_compatibility(payload):
    if not current_availability().allows(("acquisition-catalogs",)):
        raise RuntimeError(
            gettext("The acquisition catalogs module is disabled; re-run this job once it is enabled.")
        )
    from governance.services.acquisitions import reconcile_item

    return reconcile_item(payload["item_id"])


@job_handler("bpms.signal")
def bpms_signal(payload):
    if not current_availability().enabled("processes"):
        # Each signal is a one-time fact: fail (retry, then dead) so it can be re-run once enabled.
        raise RuntimeError(gettext("The processes module is disabled; re-run this job once it is enabled."))
    from governance.services.bpms_engine import signal

    return signal(payload)


@job_handler("bpms.http")
def bpms_http(payload):
    if not current_availability().enabled("processes"):
        # Nothing was sent yet: failing lets it be re-run once the module is enabled.
        raise RuntimeError(gettext("The processes module is disabled; re-run this job once it is enabled."))
    from governance.services.bpms_engine import http_call

    return http_call(payload)


@job_handler("bpms.start_timers")
def bpms_start_timers(payload):
    if not current_availability().enabled("processes"):
        return {"skipped": "processes module disabled"}  # due triggers fire once it is enabled
    from governance.services.bpms_engine import start_timers

    return start_timers()


@job_handler("bpms.date_starts")
def bpms_date_starts(payload):
    if not current_availability().enabled("processes"):
        return {"skipped": "processes module disabled"}  # its seven-day window catches up once enabled
    from governance.services.bpms_engine import start_dates

    return start_dates()


@job_handler("bpms.reproject")
def bpms_reproject(payload):
    if not current_availability().enabled("processes"):
        return {"skipped": "processes module disabled"}  # the next day's run catches up
    from governance.services.bpms_engine import reconcile_contexts
    from governance.services.bpms_plan import context_start_alerts, reproject_all
    from governance.services.bpms_projection import reconcile_instances

    # Instances of closed records end first, then the rest is projected and the records' starts are warned of;
    # each part runs whatever happened to the one before, and the job fails (to be retried: every part is
    # idempotent) once all ran if any of them failed.
    result = {}
    for name, part in (
        ("reconcile", reconcile_contexts),
        ("reproject", reproject_all),
        ("start_alerts", context_start_alerts),
        ("monitoring", reconcile_instances),
    ):
        try:
            result[name] = part()
        except Exception:
            logger.exception("Daily process job part failed: %s", name)
            result[name] = {"failed": True}
    if failed := [name for name, value in result.items() if value.get("failed") or value.get("failures")]:
        raise RuntimeError(f"Daily process job parts failed: {', '.join(failed)}; the others ran: {result}")
    return result


@job_handler("bpms.purge")
def bpms_purge(payload):
    # Not gated on the processes module: retention applies to the data already held while it is disabled.
    from governance.services.bpms_engine import purge

    return purge()


@job_handler("process_monitoring.maintain")
def process_monitoring_maintain(payload):
    from governance.services.process_execution import maintain

    return maintain()


@job_handler("process_monitoring.alerts")
def process_monitoring_alerts(payload):
    if not current_availability().enabled("processes"):
        return {"skipped": "processes module disabled"}  # its pages answer 403 meanwhile
    from governance.services.process_execution import alert_overdue

    return alert_overdue()
