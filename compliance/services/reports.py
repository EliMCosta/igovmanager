from __future__ import annotations

import hashlib
import io

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext
from weasyprint import HTML

from compliance.models import (
    AssessmentState,
    ComplianceFinding,
    ComplianceReport,
    ControlAssessment,
    ExecutionMode,
    ProgramControl,
    ReportFormat,
    ReportStatus,
)
from core.spreadsheets import safe_csv_writer


def build_report_snapshot(report: ComplianceReport) -> dict:
    program = report.program
    baseline = report.campaign.baseline if report.campaign_id else program.current_baseline
    if baseline is None:
        raise ValidationError(gettext("The program has no baseline for the report."))

    assessment_queryset = (
        ControlAssessment.objects.filter(campaign__program=program, state=AssessmentState.APPROVED)
        .select_related(
            "campaign",
            "program_control__control",
            "approved_by",
            "executor",
        )
        .prefetch_related("evidence")
    )
    selected: list[tuple[ControlAssessment, ProgramControl, bool]] = []
    if report.campaign_id:
        selected = [
            (assessment, assessment.program_control, False)
            for assessment in assessment_queryset.filter(campaign=report.campaign).order_by(
                "program_control__control__source_order", "approved_at"
            )
        ]
    elif baseline:
        controls = list(baseline.controls.select_related("control").prefetch_related("exceptions").all())
        latest_local = {}
        for assessment in assessment_queryset.filter(program_control__baseline=baseline).order_by(
            "program_control_id", "-approved_at"
        ):
            latest_local.setdefault(str(assessment.program_control_id), assessment)
        central_control_ids = {
            item.control_id
            for item in controls
            if item.execution_mode == ExecutionMode.CENTRAL and baseline.parent_revision_id
        }
        latest_central = {}
        if central_control_ids:
            central_queryset = (
                ControlAssessment.objects.filter(
                    program_control__baseline=baseline.parent_revision,
                    program_control__control_id__in=central_control_ids,
                    state=AssessmentState.APPROVED,
                )
                .select_related(
                    "campaign",
                    "program_control__control",
                    "approved_by",
                    "executor",
                )
                .prefetch_related("evidence")
                .order_by("program_control__control_id", "-approved_at")
            )
            for assessment in central_queryset:
                latest_central.setdefault(str(assessment.program_control.control_id), assessment)
        for item in controls:
            if any(exception.effective for exception in item.exceptions.all()):
                continue
            inherited = item.execution_mode == ExecutionMode.CENTRAL and baseline.parent_revision_id
            assessment = (
                latest_central.get(str(item.control_id)) if inherited else latest_local.get(str(item.pk))
            )
            if assessment:
                selected.append((assessment, item, bool(inherited)))
    results = []
    evidence_manifest = []
    for assessment, effective_control, inherited in selected:
        results.append(
            {
                "assessment_id": str(assessment.pk),
                "campaign": assessment.campaign.name,
                "control": effective_control.control.code,
                "title": effective_control.control.title,
                "classification": effective_control.classification,
                "inherited": inherited,
                "result": assessment.result,
                "result_label": assessment.get_result_display(),
                "maturity": assessment.actual_maturity,
                "target_maturity": effective_control.target_maturity,
                "executor": assessment.executor.get_username(),
                "approver": assessment.approved_by.get_username() if assessment.approved_by else "",
                "approved_at": assessment.approved_at.isoformat() if assessment.approved_at else "",
                "justification": assessment.justification,
            }
        )
        for evidence in assessment.evidence.all():
            if inherited and not evidence.shared_with_descendants:
                continue
            evidence_manifest.append(
                {
                    "assessment_id": str(assessment.pk),
                    "control": effective_control.control.code,
                    "title": evidence.title,
                    "kind": evidence.kind,
                    "original_name": evidence.original_name,
                    "mime_type": evidence.mime_type,
                    "size": evidence.size,
                    "sha256": evidence.sha256,
                    "erl_code": evidence.erl_code,
                    "supersedes": str(evidence.supersedes_id or ""),
                    "url": evidence.url if evidence.kind == "LINK" else "",
                }
            )
    finding_queryset = (
        ComplianceFinding.objects.filter(program=program)
        .select_related(
            "assessment__campaign",
            "assessment__program_control__baseline",
            "assessment__program_control__control",
            "external_report",
            "owner",
        )
        .prefetch_related("risks", "actions__evidence", "responses")
    )
    if report.campaign_id:
        finding_queryset = finding_queryset.filter(assessment__campaign=report.campaign)
    findings = [
        {
            "id": str(finding.pk),
            "assessment_id": str(finding.assessment_id or ""),
            "campaign": finding.assessment.campaign.name if finding.assessment_id else "",
            "baseline_revision": (
                finding.assessment.program_control.baseline.revision if finding.assessment_id else ""
            ),
            "control": finding.source_label,
            "origin": gettext("External report")
            if finding.external_report_id
            else gettext("Control assessment"),
            "external_report": finding.external_report.reference if finding.external_report_id else "",
            "reference": finding.reference,
            "title": finding.title,
            "severity": finding.severity,
            "severity_label": finding.get_severity_display(),
            "risk_link": finding.risk_link_label,
            "owner": finding.owner.get_username() if finding.owner else "",
            "response_due_date": (finding.response_due_date.isoformat() if finding.response_due_date else ""),
            "remediation_due_date": (
                finding.remediation_due_date.isoformat() if finding.remediation_due_date else ""
            ),
            "remediation_plan": "; ".join(action.title for action in finding.actions.all()),
            "latest_response_status": (
                finding.responses.all()[0].get_status_display() if finding.responses.all() else ""
            ),
            "risks": [risk.code for risk in finding.risks.all()],
        }
        for finding in finding_queryset
    ]
    for finding in finding_queryset:
        for action in finding.actions.all():
            for evidence in action.evidence.all():
                evidence_manifest.append(
                    {
                        "assessment_id": str(finding.assessment_id or ""),
                        "control": finding.source_label,
                        "title": evidence.title,
                        "kind": evidence.kind,
                        "original_name": evidence.original_name,
                        "mime_type": evidence.mime_type,
                        "size": evidence.size,
                        "sha256": evidence.sha256,
                        "erl_code": "",
                        "supersedes": str(evidence.supersedes_id or ""),
                        "url": evidence.url if evidence.kind == "LINK" else "",
                    }
                )
    return {
        "generated_at": timezone.now().isoformat(),
        "program": {"id": str(program.pk), "code": program.code, "name": program.name},
        "catalog_version": baseline.release.version if baseline else "",
        "baseline": {
            "id": str(baseline.pk) if baseline else "",
            "revision": baseline.revision if baseline else None,
            "semver": baseline.semver if baseline else None,
            "snapshot_hash": baseline.snapshot_hash if baseline else "",
        },
        "campaign": (
            {"id": str(report.campaign_id), "name": report.campaign.name} if report.campaign_id else None
        ),
        "results": results,
        "findings": findings,
        "evidence_manifest": evidence_manifest,
    }


def _csv_content(snapshot: dict) -> bytes:
    output = io.StringIO(newline="")
    writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(
        [
            gettext("Program"),
            gettext("SCF version"),
            gettext("Baseline"),
            gettext("Campaign"),
            gettext("Control"),
            gettext("Title"),
            gettext("Classification"),
            gettext("Implementation"),
            gettext("Result"),
            gettext("Current maturity"),
            gettext("Target maturity"),
            gettext("Executor"),
            gettext("Approver"),
            gettext("Approved at"),
            gettext("Reason"),
        ]
    )
    for item in snapshot["results"]:
        writer.writerow(
            [
                snapshot["program"]["name"],
                snapshot["catalog_version"],
                snapshot["baseline"]["revision"],
                item["campaign"],
                item["control"],
                item["title"],
                item["classification"],
                gettext("Central inherited") if item["inherited"] else gettext("Own"),
                item["result_label"],
                item["maturity"],
                item["target_maturity"],
                item["executor"],
                item["approver"],
                item["approved_at"],
                item["justification"],
            ]
        )
    writer.writerow([])
    writer.writerow(["ACHADOS"])
    writer.writerow(
        [
            gettext("Origin"),
            gettext("Reference"),
            gettext("Campaign"),
            gettext("Baseline"),
            gettext("Title"),
            gettext("Severity"),
            gettext("Risk recording"),
            gettext("Owner"),
            gettext("Time limit for reply"),
            gettext("Response status"),
            gettext("Deadline for action"),
            gettext("Provisions"),
            gettext("Linked risks"),
        ]
    )
    for item in snapshot["findings"]:
        writer.writerow(
            [
                item["origin"],
                item["control"],
                item["campaign"],
                item["baseline_revision"],
                item["title"],
                item["severity_label"],
                item["risk_link"],
                item["owner"],
                item["response_due_date"],
                item["latest_response_status"],
                item["remediation_due_date"],
                item["remediation_plan"],
                ", ".join(item["risks"]),
            ]
        )
    writer.writerow([])
    writer.writerow([gettext("MANIFESTMENT OF EVIDENCE")])
    writer.writerow(
        [
            gettext("Control"),
            gettext("Title"),
            gettext("Type"),
            gettext("Original name"),
            "MIME",
            gettext("Size"),
            "ERL",
            gettext("Evidence Successes"),
            "SHA-256",
            "URL",
        ]
    )
    for item in snapshot["evidence_manifest"]:
        writer.writerow(
            [
                item["control"],
                item["title"],
                item["kind"],
                item["original_name"],
                item["mime_type"],
                item["size"],
                item["erl_code"],
                item["supersedes"],
                item["sha256"],
                item["url"],
            ]
        )
    return ("\ufeff" + output.getvalue()).encode("utf-8")


def _pdf_content(snapshot: dict) -> bytes:
    from django.template.loader import render_to_string

    html = render_to_string("exports/compliance_report_pdf.html", {"snapshot": snapshot})
    return HTML(string=html).write_pdf()


def generate_report(report: ComplianceReport) -> ComplianceReport:
    with transaction.atomic():
        report = (
            ComplianceReport.objects.select_for_update(of=("self",))
            .select_related("program__current_baseline__release", "campaign__baseline__release")
            .get(pk=report.pk)
        )
        if report.status == ReportStatus.READY:
            return report
        report.status = ReportStatus.PROCESSING
        report.error = ""
        report.save(update_fields=["status", "error", "updated_at"])
    try:
        snapshot = report.snapshot or build_report_snapshot(report)
        if report.format == ReportFormat.CSV:
            content = _csv_content(snapshot)
            extension = "csv"
        else:
            if snapshot.get("rta"):
                from governance.services.grc_reports import render_pdf

                content = render_pdf(snapshot)
            else:
                content = _pdf_content(snapshot)
            extension = "pdf"
        filename = f"compliance-{report.program.code.casefold()}-{report.pk}.{extension}"
        with transaction.atomic():
            report = ComplianceReport.objects.select_for_update(of=("self",)).get(pk=report.pk)
            if report.status == ReportStatus.READY:
                return report
            report.snapshot = snapshot
            report.filename = filename
            report.sha256 = hashlib.sha256(content).hexdigest()
            report.file.save(filename, ContentFile(content), save=False)
            report.status = ReportStatus.READY
            report.generated_at = timezone.now()
            report.save()
    except Exception as exc:
        with transaction.atomic():
            failed_report = ComplianceReport.objects.select_for_update(of=("self",)).get(pk=report.pk)
            if failed_report.status != ReportStatus.READY:
                failed_report.status = ReportStatus.FAILED
                failed_report.error = str(exc)[:8000]
                failed_report.save(update_fields=["status", "error", "updated_at"])
        raise
    return report


@transaction.atomic
def create_rta(a, actor):
    from compliance.permissions import can_export_program
    from core.models import BackgroundJob

    if a.state != "APROVADA":
        raise ValidationError(gettext("The RTA requires approved evaluation."))
    if not can_export_program(actor, a.campaign.program):
        raise ValidationError(gettext("The user is not allowed to export in this scope."))
    rows = []
    for run in a.test_runs.all():
        rows.append(
            [
                run.test_snapshot.get("name", ""),
                "\n".join(
                    f"{label}: {run.test_snapshot.get(key, chr(8212))}"
                    for key, label in [
                        ("version", gettext("Version")),
                        ("objective", gettext("Objective")),
                        ("procedure", gettext("Procedure")),
                        ("expected_result", gettext("Expected result")),
                    ]
                ),
                run.get_result_display(),
                run.notes,
            ]
        )
    rows.append(
        [
            gettext("Conclusion"),
            a.justification,
            a.get_result_display(),
            gettext("Maturity {value0}; target {value1}").format(
                value0=f"{a.actual_maturity}", value1=f"{a.snapshot.get('target_maturity')}"
            ),
        ]
    )
    for e in a.evidence.all():
        rows.append([gettext("Evidence"), e.title, e.sha256, e.original_name or e.url])
    snapshot = {
        "rta": True,
        "title": f"RTA — {a.snapshot.get('control_code')} · {a.snapshot.get('control_title')}",
        "period_start": a.campaign.starts_on.isoformat(),
        "period_end": a.due_date.isoformat(),
        "as_of": a.approved_at.date().isoformat(),
        "recipients": gettext("Executor: {value0}; Reviewer: {value1}").format(
            value0=f"{a.executor}", value1=f"{a.approved_by}"
        ),
        "version": 1,
        "consolidated_at": a.approved_at.isoformat(),
        "layout": "CARDS",
        "headers": [
            gettext("Test / record"),
            gettext("Procedure / evidence"),
            gettext("Result / hash"),
            gettext("Observation"),
        ],
        "rows": rows,
    }
    report = ComplianceReport.objects.create(
        program=a.campaign.program, campaign=a.campaign, format="PDF", requested_by=actor, snapshot=snapshot
    )
    BackgroundJob.enqueue(
        "compliance.report.generate",
        {"report_id": str(report.pk)},
        unique_key=f"compliance-report:{report.pk}",
    )
    return report
