from __future__ import annotations

from compliance.models import ComplianceReport
from compliance.services.reports import generate_report
from compliance.services.workflow import schedule_compliance_work
from core.jobs import job_handler


# Compatibility tombstones drain jobs queued before the upgrade without changing a catalog
# or its historical import record. New uploads and confirmation routes no longer exist.
@job_handler("compliance.catalog.validate")
@job_handler("compliance.catalog.import")
def retired_catalog_job(payload: dict) -> dict:
    return {"status": "RETIRED", "batch_id": payload.get("batch_id"), "reason": "builtin-catalog"}


@job_handler("compliance.schedule")
def compliance_schedule(payload: dict) -> dict:
    return schedule_compliance_work()


@job_handler("compliance.report.generate")
def report_generate(payload: dict) -> dict:
    report = generate_report(ComplianceReport.objects.get(pk=payload["report_id"]))
    return {"report_id": str(report.pk), "sha256": report.sha256, "filename": report.filename}
