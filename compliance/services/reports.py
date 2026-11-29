from __future__ import annotations

import hashlib
import io
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import prefetch_related_objects
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext, ngettext

from compliance.models import (
    AssessmentMethod,
    AssessmentState,
    ComplianceFinding,
    ComplianceReport,
    ControlAssessment,
    EvidenceKind,
    ProgramControl,
    ReportFormat,
    ReportStatus,
)
from compliance.services.assessment_objectives import objective_review_rows
from core.forms import person_label
from core.holders import holder_label
from core.models import BackgroundJob, JobStatus
from core.pdf import render_pdf_from_html
from core.spreadsheets import safe_csv_writer


def _risk_link(finding: ComplianceFinding) -> str:
    """The finding's risk register state, naming the risks it is linked to."""
    codes = [risk.code for risk in finding.risks.all()]
    if not codes:
        return finding.risk_link_label
    return ngettext("Linked risk: {value0}", "Linked risks: {value0}", len(codes)).format(
        value0=", ".join(codes)
    )


def _confirmation_record(confirmation, current_ids):
    """Freeze the decision and the exact evidence reviewed, including earlier returns."""
    return {
        "id": str(confirmation.pk),
        "reviewer": person_label(confirmation.reviewer),
        "reviewer_id": str(confirmation.reviewer_id),
        "created_at": confirmation.created_at.isoformat(),
        "result": confirmation.result,
        "result_label": confirmation.get_result_display(),
        "current": confirmation.pk in current_ids,
        "notes": confirmation.notes,
        "controls": [control.code for control in confirmation.controls.all()],
        "evidence": [
            {
                "id": str(e.pk),
                "title": e.title,
                "sha256": e.sha256,
                "original_name": e.original_name,
                "url": e.url if e.kind == EvidenceKind.LINK else "",
            }
            for e in confirmation.evidence.all()
        ],
    }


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
            "executor_holder__position__unit",
            "executor_holder__position__career_position",
            "executor_holder__position__function",
            "executor_holder__role",
            "executor_holder__unit",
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
        from compliance.services.dashboard import latest_approved_assessments

        controls = list(
            baseline.controls.select_related("control", "baseline__parent_revision").prefetch_related(
                "exceptions"
            )
        )
        latest = latest_approved_assessments(
            [
                item
                for item in controls
                if not any(exception.effective for exception in item.exceptions.all())
            ],
            ControlAssessment.objects.select_related(
                "campaign",
                "program_control__control",
                "approved_by",
                "executor",
                "executor_holder__position__unit",
                "executor_holder__position__career_position",
                "executor_holder__position__function",
                "executor_holder__role",
                "executor_holder__unit",
            ),
        )
        for item in controls:
            if item.pk in latest:
                assessment, inherited, _revision = latest[item.pk]
                selected.append((assessment, item, inherited))
        # Evidence only for the chosen results, not every historical approval.
        prefetch_related_objects([assessment for assessment, _item, _inherited in selected], "evidence")
    from compliance.services.scf_translations import attach_control_translations, resolve_field

    attach_control_translations(
        [effective_control.control for _assessment, effective_control, _inherited in selected],
        include_domains=False,
    )
    results = []
    evidence_manifest = []
    for assessment, effective_control, inherited in selected:
        results.append(
            {
                "assessment_id": str(assessment.pk),
                "campaign": assessment.campaign.name,
                "control": effective_control.control.code,
                "title": effective_control.local_title or resolve_field(effective_control.control, "title"),
                "classification": effective_control.classification,
                "inherited": inherited,
                "result": assessment.result,
                "result_label": assessment.get_result_display(),
                "maturity": assessment.actual_maturity,
                "target_maturity": effective_control.target_maturity,
                "executor": holder_label(assessment, "executor"),
                "approver": person_label(assessment.approved_by) if assessment.approved_by else "",
                "approved_at": assessment.approved_at.isoformat() if assessment.approved_at else "",
                "justification": assessment.justification,
                "examination_notes": assessment.examination_notes,
                "correction_proposal": assessment.correction_proposal,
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
                    "url": evidence.url if evidence.kind == EvidenceKind.LINK else "",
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
            "owner_holder__position__unit",
            "owner_holder__position__career_position",
            "owner_holder__position__function",
            "owner_holder__role",
            "owner_holder__unit",
        )
        .prefetch_related(
            "risks",
            "actions__evidence",
            "actions__completed_by",
            "responses",
            "confirmations__reviewer",
            "confirmations__controls",
            "confirmations__evidence",
        )
    )
    if report.campaign_id:
        finding_queryset = finding_queryset.filter(assessment__campaign=report.campaign)
    from compliance.services.followup import finding_followup, with_followup

    finding_queryset = with_followup(finding_queryset)
    from compliance.services.confirmation import current_confirmations

    current_ids = set(
        current_confirmations().filter(finding__in=finding_queryset).values_list("pk", flat=True)
    )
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
            "title": finding.display_title,
            "severity": finding.severity,
            "severity_label": finding.get_severity_display(),
            "risk_link": _risk_link(finding),
            "followup": finding_followup(finding),
            "owner": holder_label(finding, "owner"),
            "response_due_date": (finding.response_due_date.isoformat() if finding.response_due_date else ""),
            "remediation_due_date": (
                finding.remediation_due_date.isoformat() if finding.remediation_due_date else ""
            ),
            "remediation_plan": "; ".join(action.title for action in finding.actions.all()),
            "latest_response_status": (
                finding.responses.all()[0].get_status_display() if finding.responses.all() else ""
            ),
            "risks": [risk.code for risk in finding.risks.all()],
            "confirmations": [_confirmation_record(c, current_ids) for c in finding.confirmations.all()],
            "action_records": [
                {
                    "id": str(a.pk),
                    "title": a.title,
                    "description": a.description,
                    "owner": holder_label(a, "owner"),
                    "status": a.status,
                    "status_label": a.get_status_display(),
                    "due_date": a.due_date.isoformat(),
                    "completed_by": person_label(a.completed_by) if a.completed_by else "",
                    "completed_at": a.completed_at.isoformat() if a.completed_at else "",
                    "completion_notes": a.completion_notes,
                }
                for a in finding.actions.all()
            ],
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
                        "url": evidence.url if evidence.kind == EvidenceKind.LINK else "",
                    }
                )
    return {
        "generated_at": timezone.now().isoformat(),
        "program": {"id": str(program.pk), "code": program.code, "name": program.name},
        "catalog_version": baseline.release.version if baseline else "",
        "catalog_is_builtin": baseline.release.is_builtin,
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
                gettext("Inherited central control") if item["inherited"] else gettext("Local control"),
                item["result_label"],
                item["maturity"],
                item["target_maturity"],
                item["executor"],
                item["approver"],
                # Local time to the minute, like the ISO dates beside it; the snapshot keeps the UTC instant.
                (
                    timezone.localtime(datetime.fromisoformat(item["approved_at"])).strftime("%Y-%m-%d %H:%M")
                    if item["approved_at"]
                    else ""
                ),
                item["justification"],
            ]
        )
    writer.writerow([])
    writer.writerow([gettext("Findings").upper()])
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
            gettext("Reply deadline"),
            gettext("Response status"),
            gettext("Finding deadline"),
            gettext("Actions"),
            gettext("Related institutional risks"),
            gettext("Correction verification"),
            gettext("Corrective measures decision"),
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
                item.get("followup", {}).get("verification", ""),
                item.get("followup", {}).get("disposition", ""),
            ]
        )
    writer.writerow([])
    writer.writerow([gettext("Correction decision record")])
    writer.writerow(
        [
            gettext("Reference"),
            gettext("Reviewer"),
            gettext("Date"),
            gettext("Result"),
            gettext("Current"),
            gettext("Controls"),
            gettext("Evidence review and conclusion"),
            gettext("Evidence"),
            "SHA-256",
        ]
    )
    for finding in snapshot["findings"]:
        for decision in finding.get("confirmations", []):
            writer.writerow(
                [
                    finding["control"],
                    decision["reviewer"],
                    decision["created_at"],
                    decision["result_label"],
                    decision["current"],
                    ", ".join(decision["controls"]),
                    decision["notes"],
                    "; ".join(
                        f"{e['id']}: {e['title']} ({e['original_name'] or e['url']})"
                        for e in decision["evidence"]
                    ),
                    "; ".join(e["sha256"] for e in decision["evidence"]),
                ]
            )
    writer.writerow([])
    writer.writerow([gettext("Corrective action record")])
    writer.writerow(
        [
            gettext("Reference"),
            gettext("Action"),
            gettext("Work to perform"),
            gettext("Owner"),
            gettext("Deadline"),
            gettext("Status"),
            gettext("Completed by"),
            gettext("Date"),
            gettext("Conclusion of action"),
        ]
    )
    for finding in snapshot["findings"]:
        for action in finding.get("action_records", []):
            writer.writerow(
                [
                    finding["control"],
                    action["title"],
                    action["description"],
                    action["owner"],
                    action["due_date"],
                    action.get("status_label", action["status"]),
                    action["completed_by"],
                    action["completed_at"],
                    action["completion_notes"],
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
            gettext("Supersedes evidence"),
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
    html = render_to_string("exports/compliance_report_pdf.html", {"snapshot": snapshot})
    return render_pdf_from_html(html)


def report_quota_exceeded(user, *, requested=1) -> bool:
    """Count outstanding report work and recent requests under the caller's user lock."""
    reports = ComplianceReport.objects.filter(requested_by=user)
    active_keys = [
        f"compliance-report:{pk}"
        for pk in reports.filter(status__in=[ReportStatus.PENDING, ReportStatus.PROCESSING]).values_list(
            "pk", flat=True
        )
    ]
    # Reports whose job died stay unfinished but no longer occupy a worker slot.
    dead = BackgroundJob.objects.filter(unique_key__in=active_keys, status=JobStatus.DEAD).count()
    active = len(active_keys) - dead
    recent = reports.filter(created_at__gte=timezone.now() - timedelta(minutes=10)).count()
    return active + requested > 4 or recent + requested > 10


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

    if a.state != AssessmentState.APPROVED:
        raise ValidationError(gettext("The RTA requires approved evaluation."))
    if not can_export_program(actor, a.campaign.program):
        raise ValidationError(gettext("The user is not allowed to export in this scope."))
    rows = [
        [str(method.label), notes, "", ""]
        for method, notes in (
            (AssessmentMethod.EXAMINE, a.examination_notes),
            (AssessmentMethod.INTERVIEW, a.interview_notes),
        )
        if notes
    ]
    runs = list(a.test_runs.all())
    for run in runs:
        rows.append(
            [
                run.reference_label,
                "\n".join(
                    f"{label}: {run.test_snapshot.get(key, chr(8212))}"
                    for key, label in [
                        ("version", gettext("Version")),
                        ("objective", gettext("Objective")),
                        ("procedure", gettext("Procedure")),
                        ("expected_result", gettext("Expected result")),
                    ]
                ),
                gettext("Not run") if run.skip_reason else run.get_result_display(),
                "\n".join(filter(None, [run.skip_reason, run.notes])),
            ]
        )
    for row in objective_review_rows(a, runs):
        if row["result_label"]:
            rows.append(
                [
                    row["objective"]["code"],
                    row["objective"]["statement"],
                    row["result_label"],
                    "\n".join(filter(None, [row["notes"], ", ".join(row["sources"])])),
                ]
            )
    rows.append(
        [
            gettext("Conclusion"),
            a.justification,
            a.get_result_display(),
            gettext("Maturity {value0}; target {value1}").format(
                value0=a.actual_maturity if a.actual_maturity is not None else "—",
                value1=a.snapshot.get("target_maturity", "—"),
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
        "recipients": gettext("Assessor: {value0}; reviewer: {value1}").format(
            value0=holder_label(a, "executor"), value1=person_label(a.approved_by)
        ),
        "version": 1,
        "consolidated_at": a.approved_at.isoformat(),
        "layout": "CARDS",
        "headers": [
            gettext("Method / objective / record"),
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
