from __future__ import annotations

import csv
import hashlib
import io
from html import escape

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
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


def build_report_snapshot(report: ComplianceReport) -> dict:
    program = report.program
    baseline = report.campaign.baseline if report.campaign_id else program.current_baseline
    if baseline is None:
        raise ValidationError("O programa não possui baseline para o relatório.")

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
        ComplianceFinding.objects.filter(assessment__campaign__program=program)
        .select_related(
            "assessment__campaign",
            "assessment__program_control__baseline",
            "assessment__program_control__control",
            "owner",
            "verified_by",
        )
        .prefetch_related("risks")
    )
    if report.campaign_id:
        finding_queryset = finding_queryset.filter(assessment__campaign=report.campaign)
    findings = [
        {
            "id": str(finding.pk),
            "assessment_id": str(finding.assessment_id),
            "campaign": finding.assessment.campaign.name,
            "baseline_revision": finding.assessment.program_control.baseline.revision,
            "control": finding.assessment.program_control.control.code,
            "title": finding.title,
            "severity": finding.severity,
            "severity_label": finding.get_severity_display(),
            "status": finding.status,
            "status_label": finding.get_status_display(),
            "owner": finding.owner.get_username() if finding.owner else "",
            "due_date": finding.due_date.isoformat() if finding.due_date else "",
            "remediation_plan": finding.remediation_plan,
            "risks": [risk.code for risk in finding.risks.all()],
            "verified_by": finding.verified_by.get_username() if finding.verified_by else "",
            "verified_at": finding.verified_at.isoformat() if finding.verified_at else "",
            "verification_notes": finding.verification_notes,
        }
        for finding in finding_queryset
    ]
    return {
        "generated_at": timezone.now().isoformat(),
        "program": {"id": str(program.pk), "code": program.code, "name": program.name},
        "catalog_version": baseline.release.version if baseline else "",
        "baseline": {
            "id": str(baseline.pk) if baseline else "",
            "revision": baseline.revision if baseline else None,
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
    writer = csv.writer(output)
    writer.writerow(
        [
            "Programa",
            "Versão SCF",
            "Baseline",
            "Campanha",
            "Controle",
            "Título",
            "Classificação",
            "Execução",
            "Resultado",
            "Maturidade atual",
            "Maturidade alvo",
            "Executor",
            "Aprovador",
            "Aprovado em",
            "Justificativa",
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
                "Central herdado" if item["inherited"] else "Próprio",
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
            "Controle",
            "Campanha",
            "Baseline",
            "Título",
            "Severidade",
            "Situação",
            "Responsável",
            "Prazo",
            "Plano de remediação",
            "Riscos vinculados",
            "Verificado por",
            "Verificado em",
            "Conclusão da verificação",
        ]
    )
    for item in snapshot["findings"]:
        writer.writerow(
            [
                item["control"],
                item["campaign"],
                item["baseline_revision"],
                item["title"],
                item["severity_label"],
                item["status_label"],
                item["owner"],
                item["due_date"],
                item["remediation_plan"],
                ", ".join(item["risks"]),
                item["verified_by"],
                item["verified_at"],
                item["verification_notes"],
            ]
        )
    writer.writerow([])
    writer.writerow(["MANIFESTO DE EVIDÊNCIAS"])
    writer.writerow(
        [
            "Controle",
            "Título",
            "Tipo",
            "Nome original",
            "MIME",
            "Tamanho",
            "ERL",
            "Sucede evidência",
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
    rows = "".join(
        "<tr>"
        f"<td>{escape(item['control'])}</td>"
        f"<td>{escape(item['title'])}</td>"
        f"<td>{escape(item['classification'])}</td>"
        f"<td>{'Central herdado' if item['inherited'] else 'Próprio'}</td>"
        f"<td>{escape(item['result_label'])}</td>"
        f"<td>{item['maturity']} / {item['target_maturity']}</td>"
        f"<td>{escape(item['approver'])}</td>"
        "</tr>"
        for item in snapshot["results"]
    )
    evidence_rows = "".join(
        "<tr>"
        f"<td>{escape(item['control'])}</td>"
        f"<td>{escape(item['title'])}</td>"
        f"<td>{escape(item['original_name'] or item['url'])}</td>"
        f"<td>{escape(item['erl_code'])}</td>"
        f"<td>{escape(item['supersedes'])}</td>"
        f"<td class='hash'>{escape(item['sha256'])}</td>"
        "</tr>"
        for item in snapshot["evidence_manifest"]
    )
    finding_rows = "".join(
        "<tr>"
        f"<td>{escape(item['control'])}</td>"
        f"<td>{escape(item['campaign'])}</td>"
        f"<td>{item['baseline_revision']}</td>"
        f"<td>{escape(item['title'])}</td>"
        f"<td>{escape(item['severity_label'])}</td>"
        f"<td>{escape(item['status_label'])}</td>"
        f"<td>{escape(item['owner'])}</td>"
        f"<td>{escape(item['due_date'])}</td>"
        f"<td>{escape(item['remediation_plan'])}</td>"
        f"<td>{escape(', '.join(item['risks']))}</td>"
        f"<td>{escape(item['verified_by'])}</td>"
        "</tr>"
        for item in snapshot["findings"]
    )
    html = f"""
    <!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><style>
    @page {{ size: A4 landscape; margin: 16mm; }}
    body {{ font-family: sans-serif; font-size: 9pt; color: #172b2a; }}
    h1 {{ color: #0c5c54; font-size: 18pt; }} h2 {{ margin-top: 18px; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ border: 1px solid #ccd7d5; padding: 5px; vertical-align: top; }}
    th {{ background: #e9f3f1; text-align: left; }} .hash {{ font-family: monospace; font-size: 7pt; }}
    </style></head><body>
    <h1>Relatório de Conformidade — {escape(snapshot["program"]["name"])}</h1>
    <p>SCF {escape(snapshot["catalog_version"])} · baseline {snapshot["baseline"]["revision"]} ·
    hash {escape(snapshot["baseline"]["snapshot_hash"])}</p>
    <p>Conteúdo SCF atribuído ao Secure Controls Framework, sob licença CC BY-ND 4.0.</p>
    <h2>Resultados aprovados</h2><table><thead><tr><th>Controle</th><th>Título</th>
    <th>Classe</th><th>Execução</th><th>Resultado</th><th>Maturidade</th><th>Aprovador</th></tr></thead>
    <tbody>{rows}</tbody></table>
    <h2>Achados</h2><table><thead><tr><th>Controle</th><th>Campanha</th><th>Baseline</th>
    <th>Título</th><th>Severidade</th>
    <th>Situação</th><th>Responsável</th><th>Prazo</th><th>Plano</th><th>Riscos</th>
    <th>Verificado por</th></tr></thead><tbody>{finding_rows}</tbody></table>
    <h2>Manifesto de evidências</h2><p>Os arquivos não integram este relatório.</p>
    <table><thead><tr><th>Controle</th><th>Título</th><th>Referência</th><th>ERL</th>
    <th>Sucede</th><th>SHA-256</th></tr></thead>
    <tbody>{evidence_rows}</tbody></table></body></html>
    """
    return HTML(string=html).write_pdf()


def generate_report(report: ComplianceReport) -> ComplianceReport:
    with transaction.atomic():
        report = (
            ComplianceReport.objects.select_for_update()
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
            content = _pdf_content(snapshot)
            extension = "pdf"
        filename = f"conformidade-{report.program.code.casefold()}-{report.pk}.{extension}"
        with transaction.atomic():
            report = ComplianceReport.objects.select_for_update().get(pk=report.pk)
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
            failed_report = ComplianceReport.objects.select_for_update().get(pk=report.pk)
            if failed_report.status != ReportStatus.READY:
                failed_report.status = ReportStatus.FAILED
                failed_report.error = str(exc)[:8000]
                failed_report.save(update_fields=["status", "error", "updated_at"])
        raise
    return report
