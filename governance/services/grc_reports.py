"""Frozen periodic reports, shared rendering and internal review."""

import hashlib
import io
import json
from datetime import date, timedelta
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone
from weasyprint import HTML

from core.models import BackgroundJob, CapabilityCode
from core.permissions import has_action_capability
from core.spreadsheets import safe_csv_writer
from governance.models import GovernanceRisk, GRCReport, GRCReportCorrespondence, GRCReportProfile
from governance.services.institutional_risks import central_manager
from governance.services.review_support import notify, record_transition

RISK_COLUMNS = {
    "event": "Evento de risco",
    "id": "ID do risco",
    "factors": "Fatores de risco",
    "owner": "Dono do risco",
    "due_date": "Data planejada de mitigação",
    "plan": "Plano de mitigação",
    "status": "Situação",
    "observations": "Observação",
    "unit": "Unidade responsável",
    "origins": "Unidades de origem",
    "category": "Categoria",
    "response": "Estratégia de resposta",
    "controls": "Controles MCR",
    "probability": "Probabilidade inerente",
    "impact": "Impacto inerente",
    "inherent": "Nível inerente",
    "residual_probability": "Probabilidade residual",
    "residual_impact": "Impacto residual",
    "residual": "Nível residual",
    "overdue": "Prazo vencido",
    "next_review": "Próxima revisão",
    "accepted_until": "Validade da aceitação",
    "progress": "Ações de mitigação",
    "external_status": "Encaminhamento externo",
    "decision": "Referência da decisão",
    "updated_at": "Última atualização",
    "findings": "Achados de origem",
    "history": "Disponibilidade histórica",
}
PERFORMANCE_COLUMNS = {
    "type": "Tipo",
    "id": "Identificação",
    "event": "Descrição",
    "owner": "Responsável",
    "status": "Situação",
    "due_date": "Prazo / período",
    "observations": "Resultado / observação",
}
DEFAULT_COLUMNS = list(RISK_COLUMNS)[:8]
NARRATIVE = {"event", "factors", "plan", "observations", "findings", "origins"}
FILTERS = {"unit", "status", "owner"}


def columns_for(kind):
    if kind not in {"RISKS", "PERFORMANCE"}:
        raise ValidationError("Tipo de relatório desconhecido.")
    return RISK_COLUMNS if kind == "RISKS" else PERFORMANCE_COLUMNS


def can_report(user, *, kind, unit_id=None):
    if kind == "RISKS":
        return central_manager(user) and has_action_capability(
            user,
            CapabilityCode.GOVERNANCE_MANAGE,
            "export",
            unit_id=str(unit_id or ""),
        )
    if not unit_id:
        return False
    return has_action_capability(
        user,
        CapabilityCode.GOVERNANCE_MANAGE,
        "export",
        unit_id=str(unit_id),
    ) and has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_VIEW,
        "read",
        unit_id=str(unit_id),
    )


def ensure_report_access(user, report):
    if not can_report(user, kind=report.kind, unit_id=report.unit_id):
        raise PermissionDenied("É necessário acesso integral ao escopo deste relatório.")


def validate_parameters(report):
    allowed = columns_for(report.kind)
    if (
        not isinstance(report.columns, list)
        or not report.columns
        or any(not isinstance(c, str) or c not in allowed for c in report.columns)
        or len(set(report.columns)) != len(report.columns)
    ):
        raise ValidationError("Selecione uma ou mais colunas válidas, sem repetições.")
    if not isinstance(report.filters, dict) or set(report.filters) - FILTERS:
        raise ValidationError("Filtros desconhecidos.")
    if any(not isinstance(value, (str, int)) or isinstance(value, bool) for value in report.filters.values()):
        raise ValidationError("Valores de filtro inválidos.")
    for key in ("unit", "owner"):
        value = report.filters.get(key)
        if value:
            try:
                UUID(str(value)) if key == "unit" else int(value)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationError("Identificador de filtro inválido.") from exc
    if report.kind == "PERFORMANCE" and report.filters:
        raise ValidationError("Filtros de risco não se aplicam ao relatório de conformidade e desempenho.")
    if report.filters.get("status") and report.filters["status"] not in {
        "OPEN",
        "TREATING",
        "MONITORING",
        "CLOSED",
    }:
        raise ValidationError("Situação de risco inválida.")
    if (
        not report.period_start
        or not report.period_end
        or not report.as_of
        or report.period_end < report.period_start
        or report.as_of > timezone.localdate()
    ):
        raise ValidationError("Período ou data-base inválidos.")
    if report.layout not in {"AUTO", "TABLE", "CARDS"} or report.cadence not in {
        "MONTHLY",
        "QUARTERLY",
        "ANNUAL",
    }:
        raise ValidationError("Apresentação ou periodicidade inválida.")
    if (report.kind == "RISKS" and (not report.program_id or report.unit_id)) or (
        report.kind == "PERFORMANCE" and (not report.unit_id or report.program_id)
    ):
        raise ValidationError("Selecione o programa institucional para riscos ou a unidade para desempenho.")
    if report.kind == "PERFORMANCE" and report.cadence != "QUARTERLY":
        raise ValidationError("O relatório de conformidade e desempenho é trimestral.")


def digest(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def risk_rows(report):
    risks = GovernanceRisk.objects.filter(
        program=report.program, institutionalized_at__date__lte=report.as_of
    ).select_related("owner", "unit", "category")
    if report.as_of == timezone.localdate():
        for key, value in report.filters.items():
            if value:
                risks = risks.filter(**{key: value})
    historical = report.as_of < timezone.localdate()
    for risk in risks.order_by("institutional_id"):
        history = risk.assessments.filter(created_at__date__lte=report.as_of).first()
        old = history.reporting_snapshot if history else {}
        if historical and any(
            value
            and str(old.get(f"{key}_id") if key in {"unit", "owner"} else getattr(history, key, None))
            != str(value)
            for key, value in report.filters.items()
        ):
            continue
        source = history if historical else risk
        missing = "Sem histórico suficiente"

        def historical_value(field, current, old=old, missing=missing):
            return old.get(field, missing) if historical else current

        row = {key: missing for key in RISK_COLUMNS}
        row.update(
            {
                "id": risk.institutional_id,
                "event": historical_value("title", risk.title),
                "factors": historical_value("risk_factors", risk.risk_factors),
                "owner": historical_value("owner", risk.owner.get_full_name() or risk.owner.username),
                "unit": historical_value("unit", risk.unit.name),
                "category": historical_value("category", str(risk.category)),
                "observations": historical_value("observations", risk.observations),
                "history": "Histórico incompleto" if historical and not old else "Posição na data-base",
            }
        )
        if source:
            row.update(
                {
                    "due_date": str(source.due_date or "Não informada"),
                    "plan": source.treatment_plan,
                    "status": source.get_status_display(),
                    "response": source.get_response_display(),
                    "probability": source.inherent_probability if historical else source.probability,
                    "impact": source.inherent_impact if historical else source.impact,
                    "residual_probability": source.residual_probability,
                    "residual_impact": source.residual_impact,
                    "next_review": str(source.next_review),
                    "overdue": "Sim"
                    if source.due_date and source.due_date < report.as_of and source.status != "CLOSED"
                    else "Não",
                    "updated_at": source.created_at.isoformat()
                    if historical
                    else source.updated_at.isoformat(),
                }
            )
            row["inherent"] = row["probability"] * row["impact"]
            row["residual"] = source.residual_probability * source.residual_impact
        row["accepted_until"] = str(history.accepted_until or "—") if history else "—"
        origins = risk.institutional_origins.filter(created_at__date__lte=report.as_of).select_related(
            "finding__program__unit", "finding__assessment__program_control__control"
        )
        row["origins"] = "; ".join(
            sorted(
                {o.finding.program.unit.name if o.finding.program.unit else "Institucional" for o in origins}
            )
        )
        row["findings"] = "; ".join(o.finding.title for o in origins)
        if historical and any(o.finding.updated_at.date() > report.as_of for o in origins):
            row["findings"] = missing
        if historical and any(
            o.finding.program.updated_at.date() > report.as_of
            or (o.finding.program.unit and o.finding.program.unit.updated_at.date() > report.as_of)
            for o in origins
        ):
            row["origins"] = missing
        row["controls"] = "; ".join(
            sorted(
                {
                    o.finding.assessment.program_control.control.code
                    for o in origins
                    if o.finding.assessment_id
                    and o.finding.assessment.snapshot.get("classification") == "MCR"
                }
            )
        )
        if not historical:
            tasks = risk.treatment_actions.all()
            row["progress"] = f"{tasks.filter(task__status='DONE').count()}/{tasks.count()} concluídas"
        referral = risk.referrals.filter(created_at__date__lte=report.as_of).first()
        if referral and (not historical or referral.updated_at.date() <= report.as_of):
            row["external_status"] = referral.get_outcome_display()
            row["decision"] = referral.reference
            if not historical and referral.outcome == "APPROVED":
                from governance.services.institutional_risks import treatment_hash

                if referral.treatment_hash != treatment_hash(risk):
                    row["external_status"] = (
                        "Aprovação de tratamento anterior; novo encaminhamento necessário"
                    )
        else:
            row["external_status"] = "Sem retorno registrado na data-base"
            row["decision"] = "—"
        yield row


def performance_rows(report):
    from compliance.models import ComplianceFinding, ControlAssessment
    from governance.models import IndicatorMeasurement, PlanningMonitoringPeriod

    assessments = ControlAssessment.objects.filter(
        campaign__program__unit_id=report.unit_id,
        state="APROVADA",
        approved_at__date__range=(report.period_start, min(report.period_end, report.as_of)),
    ).select_related("program_control__control", "executor")
    for a in assessments:
        yield {
            "type": "Avaliação",
            "id": a.program_control.control.code,
            "event": a.snapshot.get("control_title", ""),
            "owner": a.executor.get_username(),
            "status": a.get_result_display(),
            "due_date": str(a.due_date),
            "observations": a.justification,
        }
    findings = (
        ComplianceFinding.objects.filter(program__unit_id=report.unit_id, created_at__date__lte=report.as_of)
        .filter(
            Q(assessment__in=assessments)
            | Q(external_report__issued_on__range=(report.period_start, min(report.period_end, report.as_of)))
        )
        .select_related("owner")
    )
    for finding in findings:
        historical_missing = finding.updated_at.date() > report.as_of
        yield {
            "type": "Achado",
            "id": str(finding.pk),
            "event": finding.title if not historical_missing else "Sem histórico suficiente",
            "owner": str(finding.owner) if not historical_missing else "Sem histórico suficiente",
            "status": "Constatação histórica",
            "due_date": str(finding.remediation_due_date or "—")
            if not historical_missing
            else "Sem histórico suficiente",
            "observations": finding.description if not historical_missing else "Sem histórico suficiente",
        }
        for action in finding.actions.filter(created_at__date__lte=report.as_of).select_related("owner"):
            missing = action.updated_at.date() > report.as_of
            yield {
                "type": "Providência",
                "id": str(action.pk),
                "event": action.title if not missing else "Sem histórico suficiente",
                "owner": action.owner.get_username() if not missing else "Sem histórico suficiente",
                "status": action.get_status_display() if not missing else "Sem histórico suficiente",
                "due_date": str(action.due_date) if not missing else "Sem histórico suficiente",
                "observations": "Posição disponível na data-base"
                if not missing
                else "Sem histórico suficiente",
            }
    for m in IndicatorMeasurement.objects.filter(
        indicator__unit_id=report.unit_id,
        state="APPROVED",
        period_start__lte=report.period_end,
        period_end__gte=report.period_start,
        approved_at__date__lte=report.as_of,
    ).select_related("indicator"):
        yield {
            "type": "Indicador",
            "id": m.indicator.code,
            "event": m.indicator.name,
            "owner": "—",
            "status": "Aprovado",
            "due_date": str(m.period_end),
            "observations": str(m.actual_value),
        }
    for p in PlanningMonitoringPeriod.objects.filter(
        plan_revision__plan__cycle__covered_units=report.unit,
        state="APPROVED",
        updated_at__date__lte=report.as_of,
        period_start__lte=report.period_end,
        period_end__gte=report.period_start,
    ).distinct():
        yield {
            "type": "Planejamento",
            "id": str(p.pk),
            "event": p.plan_revision.plan.code,
            "owner": "—",
            "status": "Aprovado",
            "due_date": str(p.period_end),
            "observations": "Acompanhamento periódico disponível",
        }
    risks = (
        GovernanceRisk.objects.filter(program__isnull=False, institutionalized_at__date__lte=report.as_of)
        .filter(Q(unit=report.unit) | Q(institutional_origins__finding__program__unit=report.unit))
        .distinct()
    )
    for risk in risks:
        yield {
            "type": "Risco institucional",
            "id": risk.institutional_id,
            "event": risk.title if risk.updated_at.date() <= report.as_of else "Sem histórico suficiente",
            "owner": risk.owner.get_username()
            if risk.updated_at.date() <= report.as_of
            else "Sem histórico suficiente",
            "status": risk.get_status_display()
            if risk.updated_at.date() <= report.as_of
            else "Sem histórico suficiente",
            "due_date": str(risk.due_date or "—")
            if risk.updated_at.date() <= report.as_of
            else "Sem histórico suficiente",
            "observations": "Referência ao cadastro institucional",
        }


def build_snapshot(report):
    validate_parameters(report)
    labels = columns_for(report.kind)
    rows = list(risk_rows(report) if report.kind == "RISKS" else performance_rows(report))
    return json.loads(
        json.dumps(
            {
                "title": str(report.program)
                if report.kind == "RISKS"
                else f"Conformidade e desempenho — {report.unit}",
                "kind": report.kind,
                "program_id": report.program_id,
                "unit_id": report.unit_id,
                "cadence": report.cadence,
                "filters": report.filters,
                "period_start": report.period_start,
                "period_end": report.period_end,
                "as_of": report.as_of,
                "recipients": report.recipients,
                "version": report.version,
                "consolidated_at": timezone.now(),
                "columns": report.columns,
                "headers": [labels[c] for c in report.columns],
                "rows": [
                    [r[c] if r.get(c) is not None else "Sem informação" for c in report.columns] for r in rows
                ],
                "layout": (
                    "CARDS" if len(report.columns) > 6 or NARRATIVE.intersection(report.columns) else "TABLE"
                )
                if report.layout == "AUTO"
                else report.layout,
            },
            default=str,
        )
    )


@transaction.atomic
def submit_report(report, actor, reviewer):
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    ensure_report_access(actor, report)
    if report.state not in {"DRAFT", "RETURNED"} or actor.pk != report.created_by_id:
        raise ValidationError("Somente o elaborador pode submeter um relatório em elaboração.")
    if not reviewer or not reviewer.is_active or reviewer.pk == actor.pk:
        raise ValidationError("Selecione outro usuário ativo para revisar.")
    ensure_report_access(reviewer, report)
    report.reviewer = reviewer
    report.snapshot = build_snapshot(report)
    report.content_hash = digest(report.snapshot)
    report.state = "REVIEW"
    report.save()
    notify(
        reviewer,
        key=f"grc-report-review:{report.pk}:{report.updated_at.isoformat()}",
        title="Relatório aguardando revisão",
        message=report.recipients,
        link=f"/gestao/governanca/relatorios-grc/{report.pk}/",
    )
    from governance.services.grc_work import pending_task

    pending_task(
        report,
        assignee=reviewer,
        title="Revisar relatório periódico",
        url=f"/gestao/governanca/relatorios-grc/{report.pk}/",
        unit_id=report.unit_id,
        due_date=report.due_date,
        kind="REVIEW",
    )
    record_transition(report, actor, "REPORT_SUBMIT")
    return report


@transaction.atomic
def review_report(report, actor, *, approve, notes=""):
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    ensure_report_access(actor, report)
    if report.state != "REVIEW" or report.reviewer_id != actor.pk or report.created_by_id == actor.pk:
        raise PermissionDenied("Somente o revisor designado pode decidir.")
    if not approve and not notes.strip():
        raise ValidationError("Justifique a devolução.")
    if digest(report.snapshot) != report.content_hash:
        raise ValidationError("O conteúdo submetido falhou na verificação de integridade.")
    report.state = "VALIDATED" if approve else "RETURNED"
    report.review_notes = notes
    if approve:
        report.validated_at = timezone.now()
    report.save()
    if approve:
        BackgroundJob.enqueue(
            "grc.report.generate", {"report_id": str(report.pk)}, unique_key=f"grc-report:{report.pk}"
        )
    notify(
        report.created_by,
        key=f"grc-report-result:{report.pk}:{report.updated_at.isoformat()}",
        title="Relatório validado" if approve else "Relatório devolvido",
        message=notes,
        link=f"/gestao/governanca/relatorios-grc/{report.pk}/",
    )
    from governance.services.grc_work import finish_task, pending_task

    if approve:
        finish_task(report)
    else:
        pending_task(
            report,
            assignee=report.created_by,
            title="Ajustar relatório devolvido",
            url=f"/gestao/governanca/relatorios-grc/{report.pk}/",
            unit_id=report.unit_id,
            due_date=report.due_date,
        )
    record_transition(report, actor, "REPORT_VALIDATE" if approve else "REPORT_RETURN")
    return report


def presentation_rows(snapshot):
    # Bound wrapped lines as well as characters: short paragraphs must also fit a page.
    width = max(4, 120 // len(snapshot["headers"]))
    rows = []
    for row in snapshot["rows"]:
        chunks = []
        for value in row:
            fragments = [
                line[i : i + width]
                for line in str(value).splitlines(keepends=True)
                for i in range(0, len(line), width)
            ]
            chunks.append(["".join(fragments[i : i + 6]) for i in range(0, len(fragments), 6)] or [""])
        rows.extend(
            [[cells[i] if i < len(cells) else "" for cells in chunks] for i in range(max(map(len, chunks)))]
        )
    return rows


def render_pdf(snapshot):
    data = dict(snapshot)
    data["table_rows"] = presentation_rows(snapshot)
    data["cards"] = [list(zip(snapshot["headers"], row, strict=True)) for row in snapshot["rows"]]
    return HTML(string=render_to_string("exports/grc_report_pdf.html", data)).write_pdf()


def generate_report(report):
    with transaction.atomic():
        report = GRCReport.objects.select_for_update().get(pk=report.pk)
        if report.state != "VALIDATED" or digest(report.snapshot) != report.content_hash:
            raise ValidationError("Somente conteúdo validado e íntegro pode ser exportado.")
        if report.generation_state == "READY":
            return report
        report.generation_state = "PROCESSING"
        report.save(update_fields=["generation_state"])
    try:
        output = io.StringIO()
        writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
        writer.writerow(report.snapshot["headers"])
        writer.writerows(report.snapshot["rows"])
        csv = b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")
        pdf = render_pdf(
            {**report.snapshot, "emitted_on": timezone.localdate(report.validated_at).isoformat()}
        )
        with transaction.atomic():
            report = GRCReport.objects.select_for_update().get(pk=report.pk)
            if report.generation_state == "READY":
                return report
            report.csv_file.save("relatorio.csv", ContentFile(csv), save=False)
            report.pdf_file.save("relatorio.pdf", ContentFile(pdf), save=False)
            report.file_hashes = {
                "CSV": hashlib.sha256(csv).hexdigest(),
                "PDF": hashlib.sha256(pdf).hexdigest(),
            }
            report.generation_state = "READY"
            report.error = ""
            report.save()
    except Exception as exc:
        GRCReport.objects.filter(pk=report.pk).update(generation_state="FAILED", error=str(exc)[:2000])
        raise
    return report


@transaction.atomic
def revise_report(report, actor):
    ensure_report_access(actor, report)
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    if report.state != "VALIDATED":
        raise ValidationError("Crie nova versão somente a partir de relatório validado.")
    if GRCReport.objects.filter(predecessor=report).exists():
        raise ValidationError("Já existe uma revisão deste relatório.")
    values = {
        f: getattr(report, f)
        for f in (
            "program",
            "unit",
            "profile",
            "kind",
            "cadence",
            "period_start",
            "period_end",
            "as_of",
            "recipients",
            "columns",
            "filters",
            "layout",
        )
    }
    return GRCReport.objects.create(
        **values,
        created_by=actor,
        predecessor=report,
        version=report.version + 1,
        due_date=timezone.localdate() + timedelta(days=15),
    )


def previous_period(today, cadence):
    months = {"MONTHLY": 1, "QUARTERLY": 3, "ANNUAL": 12}[cadence]
    start_month = ((today.month - 1) // months) * months + 1
    end = date(today.year, start_month, 1) - timedelta(days=1)
    start = date(end.year, end.month - months + 1, 1)
    return start, end


@transaction.atomic
def schedule_reports():
    today = timezone.localdate()
    created = 0
    for profile in (
        GRCReportProfile.objects.select_for_update()
        .filter(active=True, owner__is_active=True)
        .select_related("owner")
    ):
        start, end = previous_period(today, profile.cadence)
        if end < timezone.localdate(profile.created_at) or not can_report(
            profile.owner, kind=profile.kind, unit_id=profile.unit_id
        ):
            continue
        report, new = GRCReport.objects.get_or_create(
            profile=profile,
            period_start=start,
            version=1,
            defaults={
                "program": profile.program,
                "unit": profile.unit,
                "kind": profile.kind,
                "cadence": profile.cadence,
                "period_end": end,
                "as_of": today,
                "due_date": end + timedelta(days=15),
                "recipients": profile.recipients,
                "columns": profile.columns,
                "filters": profile.filters,
                "created_by": profile.owner,
            },
        )
        if new:
            from governance.services.grc_work import pending_task

            pending_task(
                report,
                assignee=profile.owner,
                title=f"Preparar relatório: {profile.name}",
                url=f"/gestao/governanca/relatorios-grc/{report.pk}/",
                unit_id=report.unit_id,
                due_date=report.due_date,
            )
            created += 1
            notify(
                profile.owner,
                key=f"grc-report-due:{report.pk}",
                title="Preparar relatório periódico",
                message=f"{profile.name} — prazo {report.due_date:%d/%m/%Y}",
                link=f"/gestao/governanca/relatorios-grc/{report.pk}/",
            )
    from governance.services.institutional_risks import schedule_referral_followups

    return {"created": created, "referral_followups": schedule_referral_followups()}


@transaction.atomic
def record_correspondence(
    report, actor, *, direction, authority, reference, occurred_on, notes="", document=None, task=None
):
    from governance.services.files import inspect_safe_pdf

    ensure_report_access(actor, report)
    if (
        report.state != "VALIDATED"
        or direction not in {"SENT", "RECEIVED"}
        or not authority.strip()
        or not reference.strip()
        or occurred_on > timezone.localdate()
    ):
        raise ValidationError("Informe dados válidos de envio ou retorno de relatório validado.")
    if task:
        from work.permissions import can_view_task

        if not can_view_task(actor, task) or (report.unit_id and task.unit_id != report.unit_id):
            raise PermissionDenied("A tarefa está fora do escopo.")
    sha = inspect_safe_pdf(document)[3] if document else ""
    item = GRCReportCorrespondence.objects.create(
        report=report,
        direction=direction,
        authority=authority,
        reference=reference,
        occurred_on=occurred_on,
        notes=notes,
        document=document or "",
        sha256=sha,
        recorded_by=actor,
        task=task,
    )
    record_transition(report, actor, "REPORT_CORRESPONDENCE", metadata={"record": str(item.pk)})
    return item
