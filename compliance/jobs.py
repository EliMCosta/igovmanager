from __future__ import annotations

from compliance.models import ComplianceReport
from compliance.services.reports import generate_report
from compliance.services.workflow import schedule_compliance_work
from core.jobs import job_handler


# Legacy CSV compatibility tombstones drain historical jobs without changing catalogs.
@job_handler("compliance.catalog.validate")
@job_handler("compliance.catalog.import")
def retired_catalog_job(payload: dict) -> dict:
    return {"status": "RETIRED", "batch_id": payload.get("batch_id"), "reason": "builtin-catalog"}


@job_handler("compliance.catalog.validate_xlsx")
def validate_scf_xlsx(payload: dict) -> dict:
    from compliance.services.scf_ui_import import run_validate_xlsx_job

    return run_validate_xlsx_job(payload["batch_id"])


@job_handler("compliance.catalog.install_xlsx")
def install_scf_xlsx(payload: dict) -> dict:
    from compliance.services.scf_ui_import import run_install_xlsx_job

    return run_install_xlsx_job(payload["batch_id"], confirmed_at=payload.get("confirmed_at"))


@job_handler("compliance.schedule")
def compliance_schedule(payload: dict) -> dict:
    return schedule_compliance_work()


@job_handler("compliance.report.generate")
def report_generate(payload: dict) -> dict:
    report = generate_report(ComplianceReport.objects.get(pk=payload["report_id"]))
    return {"report_id": str(report.pk), "sha256": report.sha256, "filename": report.filename}
