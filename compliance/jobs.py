from __future__ import annotations

from compliance.models import ComplianceReport, SCFCatalogImport
from compliance.services.catalog import confirm_catalog_import, stage_catalog_import
from compliance.services.reports import generate_report
from compliance.services.workflow import schedule_compliance_work
from core.jobs import job_handler


@job_handler("compliance.catalog.validate")
def validate_catalog(payload: dict) -> dict:
    batch = stage_catalog_import(SCFCatalogImport.objects.get(pk=payload["batch_id"]))
    return {"status": batch.status, **batch.summary}


@job_handler("compliance.catalog.import")
def import_catalog(payload: dict) -> dict:
    release = confirm_catalog_import(SCFCatalogImport.objects.get(pk=payload["batch_id"]))
    return {"release_id": str(release.pk), **release.summary}


@job_handler("compliance.schedule")
def compliance_schedule(payload: dict) -> dict:
    return schedule_compliance_work()


@job_handler("compliance.report.generate")
def report_generate(payload: dict) -> dict:
    report = generate_report(ComplianceReport.objects.get(pk=payload["report_id"]))
    return {"report_id": str(report.pk), "sha256": report.sha256, "filename": report.filename}
