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
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy
from weasyprint import HTML

from core.holders import holder_label
from core.localization import (
    freeze_text,
    localized_choice_label,
    localized_date,
    localized_money,
    localized_number,
    reference_label,
    render_text,
)
from core.models import AuditEvent, BackgroundJob, CapabilityCode, NotificationSeverity
from core.permissions import has_action_capability, read_capability_snapshot, unit_tree_scope
from core.review import notify, record_transition, settle_notifications
from core.spreadsheets import safe_csv_writer
from governance.models import (
    GovernanceRisk,
    GRCReport,
    GRCReportCorrespondence,
    GRCReportProfile,
    IndicatorMeasurement,
    PlanningMonitoringPeriod,
)
from governance.services.institutional_risks import central_manager, schedule_referral_followups
from governance.services.planning_access import visible_indicator_measurements

RISK_COLUMNS = {
    "event": gettext_lazy("Risk event"),
    "id": gettext_lazy("Risk ID"),
    "factors": gettext_lazy("Causes and risk factors"),
    "owner": gettext_lazy("Risk owner"),
    "due_date": gettext_lazy("Planned mitigating date"),
    "plan": gettext_lazy("Mitigation plan"),
    "status": gettext_lazy("Status"),
    "observations": gettext_lazy("Observation"),
    "unit": gettext_lazy("Responsible unit"),
    "origins": gettext_lazy("Units of origin"),
    "category": gettext_lazy("Category"),
    "response": gettext_lazy("Response strategy"),
    "controls": gettext_lazy("MCR controls"),
    "probability": gettext_lazy("Inherent probability"),
    "impact": gettext_lazy("Inherent impact"),
    "inherent": gettext_lazy("Inherited level"),
    "residual_probability": gettext_lazy("Residual probability"),
    "residual_impact": gettext_lazy("Residual impact"),
    "residual": gettext_lazy("Residual level"),
    "overdue": gettext_lazy("Deadline passed"),
    "next_review": gettext_lazy("Reassess risk by"),
    "accepted_until": gettext_lazy("Validity of acceptance"),
    "progress": gettext_lazy("Mitigation actions"),
    "external_status": gettext_lazy("External referral"),
    "decision": gettext_lazy("Decision reference"),
    "updated_at": gettext_lazy("Last updated"),
    "findings": gettext_lazy("Findings of origin"),
    "history": gettext_lazy("Historical availability"),
    "consequences": gettext_lazy("Potential consequences"),
    # Metodologia Terracap 2021 / COSO ERM: context, objectives, priority, posture, costs and monitoring.
    "context": gettext_lazy("Risk context"),
    "objectives": gettext_lazy("Organizational objectives affected"),
    "factors_structured": gettext_lazy("Classified causes and consequences"),
    "priority_weight": gettext_lazy("Priority weight"),
    "priority_score": gettext_lazy("Priority score"),
    "appetite_status": gettext_lazy("Appetite and capacity"),
    "tolerance": gettext_lazy("Category tolerance"),
    "tolerance_status": gettext_lazy("Within category tolerance"),
    "response_cost": gettext_lazy("Response cost (planned / actual)"),
    "contingency": gettext_lazy("Contingency resources (reserved / used)"),
    "action_reviews": gettext_lazy("Latest action reviews"),
}
PERFORMANCE_COLUMNS = {
    "type": gettext_lazy("Type"),
    "id": gettext_lazy("Identification"),
    "event": gettext_lazy("Description"),
    "owner": gettext_lazy("Owner"),
    "status": gettext_lazy("Status"),
    "due_date": gettext_lazy("Deadline/period"),
    "observations": gettext_lazy("Result / observation"),
}
DEFAULT_COLUMNS = list(RISK_COLUMNS)[:8]
NARRATIVE = {
    "consequences",
    "event",
    "factors",
    "plan",
    "observations",
    "findings",
    "origins",
    "context",
    "factors_structured",
}
FILTERS = {"unit", "status", "owner"}


def columns_for(kind):
    if kind not in {"RISKS", "PERFORMANCE"}:
        raise ValidationError(gettext("Type of report unknown."))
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


# Referral protocols are restricted to the risk managers; a report showing them stays with who prepares it.
RESTRICTED_COLUMNS = {"decision"}


def _reads_validated_scope(user, report):
    """The third line (assurance read) and the readers of the report scope."""
    unit_id = str(report.unit_id or "")
    if has_action_capability(user, CapabilityCode.COMPLIANCE_ASSURANCE_READ, "read", unit_id=unit_id):
        return True
    if report.kind == "RISKS":
        # The risk report covers the whole organization: only global governance readers see it.
        return has_action_capability(user, CapabilityCode.GOVERNANCE_MANAGE, "read", unit_id="")
    return bool(report.unit_id) and all(
        has_action_capability(user, capability, "read", unit_id=unit_id)
        for capability in (CapabilityCode.GOVERNANCE_MANAGE, CapabilityCode.COMPLIANCE_VIEW)
    )


def can_read_report(user, report):
    """Preparers and reviewers read every state; a validated report also reaches the third line and the readers of its scope."""
    if can_report(user, kind=report.kind, unit_id=report.unit_id):
        return True
    return (
        report.state == "VALIDATED"
        and not RESTRICTED_COLUMNS.intersection(report.columns)
        and _reads_validated_scope(user, report)
    )


def accessible_reports(user, queryset=None, *, read=True):
    """Filter permission metadata before loading/paginating frozen report bodies.

    Grant and unit-tree snapshots live only for this read, never across requests or mutations.
    """
    queryset = GRCReport.objects.all() if queryset is None else queryset
    allowed = []
    with read_capability_snapshot(user), unit_tree_scope():
        metadata = queryset.select_related(None).only("kind", "unit_id", "state", "columns").order_by()
        for report in metadata.iterator(chunk_size=200):
            permitted = (
                can_read_report(user, report)
                if read
                else can_report(user, kind=report.kind, unit_id=report.unit_id)
            )
            if permitted:
                allowed.append(report.pk)
    return queryset.filter(pk__in=allowed)


def ensure_report_read(user, report):
    if can_read_report(user, report):
        return
    if report.state == "VALIDATED" and _reads_validated_scope(user, report):
        raise PermissionDenied(
            gettext(
                "This report shows restricted decision references: only those who prepare or review it can "
                "open it. Ask whoever prepared it for a version without the decision reference column."
            )
        )
    ensure_report_access(user, report)


def ensure_report_access(user, report):
    if not can_report(user, kind=report.kind, unit_id=report.unit_id):
        raise PermissionDenied(gettext("Full access to the scope of this report is required."))


def validate_parameters(report):
    allowed = columns_for(report.kind)
    if (
        not isinstance(report.columns, list)
        or not report.columns
        or any(not isinstance(c, str) or c not in allowed for c in report.columns)
        or len(set(report.columns)) != len(report.columns)
    ):
        raise ValidationError(
            gettext("Select one or more valid columns without repetitions."), code="columns"
        )
    if not isinstance(report.filters, dict) or set(report.filters) - FILTERS:
        raise ValidationError(gettext("Unknown filters."))
    if any(not isinstance(value, (str, int)) or isinstance(value, bool) for value in report.filters.values()):
        raise ValidationError(gettext("Invalid filter values."))
    for key in ("unit", "owner"):
        value = report.filters.get(key)
        if value:
            try:
                UUID(str(value)) if key == "unit" else int(value)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationError(gettext("Invalid filter identifier.")) from exc
    if report.kind == "PERFORMANCE" and report.filters:
        raise ValidationError(gettext("Risk filters do not apply to the compliance and performance report."))
    if report.filters.get("status") and report.filters["status"] not in {
        "OPEN",
        "TREATING",
        "MONITORING",
        "CLOSED",
    }:
        raise ValidationError(gettext("Invalid risk status."))
    if not report.period_start or not report.period_end or not report.as_of:
        raise ValidationError(gettext("Invalid period or base date."))
    # The codes name the form field that holds the mistake.
    if report.period_end < report.period_start:
        raise ValidationError(gettext("The end of the period is before the start."), code="period_end")
    if report.as_of > timezone.localdate():
        raise ValidationError(gettext("The reference date cannot be in the future."), code="as_of")
    if report.layout not in {"AUTO", "TABLE", "CARDS"} or report.cadence not in {
        "MONTHLY",
        "QUARTERLY",
        "ANNUAL",
    }:
        raise ValidationError(gettext("Invalid presentation or periodicity."))
    if (report.kind == "RISKS" and (not report.program_id or report.unit_id)) or (
        report.kind == "PERFORMANCE" and (not report.unit_id or report.program_id)
    ):
        raise ValidationError(
            gettext("Select the organizational program for risks or the unit for performance.")
        )
    if report.kind == "PERFORMANCE" and report.cadence != "QUARTERLY":
        raise ValidationError(gettext("The conformity and performance report shall be quarterly."))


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
    for risk in risks.order_by("code", "institutional_id"):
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
        # Lazy texts, choices and dates freeze as recipes: the snapshot renders in each reader's language.
        missing = gettext_lazy("Not enough history")

        def historical_value(field, current, old=old, missing=missing):
            return old.get(field, missing) if historical else current

        row = {key: missing for key in RISK_COLUMNS}
        row.update(
            {
                "id": risk.code,
                "event": historical_value("title", risk.title),
                "factors": historical_value("risk_factors", risk.risk_factors),
                "consequences": historical_value("potential_consequences", risk.potential_consequences),
                "owner": historical_value("owner", holder_label(risk, "owner")),
                "unit": historical_value("unit", risk.unit.name),
                "category": historical_value("category", reference_label(risk.category, translatable=True)),
                "observations": historical_value("observations", risk.observations),
                "history": gettext_lazy("Incomplete history")
                if historical and not old
                else gettext_lazy("Baseline position"),
            }
        )
        if source:
            row.update(
                {
                    "due_date": localized_date(source.due_date)
                    if source.due_date
                    else gettext_lazy("Not provided"),
                    "plan": source.treatment_plan,
                    "status": localized_choice_label(source, "status"),
                    "response": localized_choice_label(source, "response"),
                    "probability": source.inherent_probability if historical else source.probability,
                    "impact": source.inherent_impact if historical else source.impact,
                    "residual_probability": source.residual_probability,
                    "residual_impact": source.residual_impact,
                    "next_review": localized_date(source.next_review),
                    "overdue": gettext_lazy("Yes")
                    if source.due_date and source.due_date < report.as_of and source.status != "CLOSED"
                    else gettext_lazy("No"),
                    "updated_at": localized_date(source.created_at if historical else source.updated_at),
                }
            )
            row["inherent"] = row["probability"] * row["impact"]
            row["residual"] = source.residual_probability * source.residual_impact
        row["accepted_until"] = localized_date(history.accepted_until) if history else "—"
        origins = risk.institutional_origins.filter(created_at__date__lte=report.as_of).select_related(
            "finding__program__unit",
            "finding__assessment__program_control__control",
            "finding__assessment__campaign",
        )
        units = sorted({o.finding.program.unit.name if o.finding.program.unit else "" for o in origins})
        row["origins"] = (
            format_lazy(
                "; ".join(["{}"] * len(units)), *(name or gettext_lazy("Organizational") for name in units)
            )
            if units
            else ""
        )
        row["findings"] = format_lazy(
            "; ".join(["{}"] * len(origins)), *(o.finding.display_title_lazy for o in origins)
        )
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
            tasks = risk.treatment_actions.active()
            row["progress"] = format_lazy(
                gettext_lazy("{completed}/{total} completed"),
                completed=tasks.filter(
                    Q(task__status="DONE") | Q(finding_action__status="COMPLETED")
                ).count(),
                total=tasks.count(),
            )
        referral = risk.referrals.filter(created_at__date__lte=report.as_of).first()
        if referral and (not historical or referral.updated_at.date() <= report.as_of):
            row["external_status"] = localized_choice_label(referral, "outcome")
            row["decision"] = referral.reference
            if not historical and referral.outcome == "APPROVED":
                from governance.services.institutional_risks import treatment_hash

                if referral.treatment_hash != treatment_hash(risk):
                    row["external_status"] = gettext_lazy(
                        "Approval of previous treatment; new referral required"
                    )
        else:
            row["external_status"] = gettext_lazy("No return recorded on the base date")
            row["decision"] = "—"
        row.update(_methodology_columns(risk, history, old, historical, missing, report.as_of))
        yield row


def _factor_lines(factors) -> str:
    from governance.models import RiskFactorRole, RiskFactorSource

    roles, sources = dict(RiskFactorRole.choices), dict(RiskFactorSource.choices)
    return "; ".join(
        " · ".join(
            str(part)
            for part in (
                roles.get(item["role"], item["role"]),
                sources.get(item["source"], "") if item["source"] else "",
                item["type"],
                item["description"],
            )
            if part
        )
        for item in factors
    )


def _methodology_columns(risk, history, old: dict, historical: bool, missing, as_of) -> dict:
    """Context, objectives, priority and posture as of the report date; costs and reviews as of today."""
    from governance.models import ActionReviewOutcome, Criticality
    from governance.services.institutional_risks import risk_costs
    from governance.services.risks import AppetiteStatus, risk_exposure_posture

    if historical:
        # Central management can change priority between owner assessments. Audited
        # risk saves retain the weight and both inherent factors as of that edit.
        edits = AuditEvent.objects.filter(
            object_type=risk._meta.label_lower,
            object_id=str(risk.pk),
            action__in=("CREATE", "UPDATE"),
            occurred_at__date__lte=as_of,
            after__has_key="priority_weight",
        )
        if history:
            edits = edits.filter(occurred_at__gt=history.created_at)
        priority = edits.order_by("-occurred_at", "-pk").values_list("after", flat=True).first()
        weight = old.get("priority_weight", missing)
        score = old.get("priority_score", missing)
        if priority is not None:
            weight = priority["priority_weight"]
            score = weight * priority["probability"] * priority["impact"] if weight else None
        posture = old.get("posture") or {}
        factors = old.get("factors")
        values = {
            "context": old.get("context", missing),
            "objectives": "; ".join(old["objectives"]) if "objectives" in old else missing,
            "factors_structured": _factor_lines(factors) if factors is not None else missing,
            "priority_weight": weight if weight is not None else "—",
            "priority_score": score if score is not None else "—",
        }
    else:
        posture = risk_exposure_posture(risk)
        values = {
            "context": risk.context,
            "objectives": "; ".join(risk.objectives.order_by("code").values_list("code", flat=True)),
            "factors_structured": _factor_lines(
                {
                    "role": factor.role,
                    "source": factor.source,
                    "type": str(factor.factor_type) if factor.factor_type_id else "",
                    "description": factor.description,
                }
                for factor in risk.factors.select_related("factor_type")
            ),
            "priority_weight": risk.priority_weight or "—",
            "priority_score": risk.priority_score or "—",
        }
    status = posture.get("appetite_status")
    tolerance = posture.get("tolerance_level")
    values.update(
        {
            "appetite_status": AppetiteStatus.LABELS[status] if status else missing if historical else "—",
            "tolerance": format_lazy(
                "{} · {}", Criticality(str(tolerance)).label, posture.get("tolerance_scope")
            )
            if tolerance
            else missing
            if historical
            else "—",
            "tolerance_status": (gettext_lazy("Yes") if posture["within_tolerance"] else gettext_lazy("No"))
            if posture.get("within_tolerance") is not None
            else missing
            if historical
            else "—",
        }
    )
    if historical:
        # Costs and reviews keep no history of their own: they are told only as of today.
        values.update({"response_cost": missing, "contingency": missing, "action_reviews": missing})
        return values
    costs = risk_costs(risk)

    def money(value):
        return localized_money(value) if value is not None else "—"

    latest = [
        reviews[0].outcome
        for reviews in (list(action.reviews.all()[:1]) for action in risk.treatment_actions.active())
        if reviews
    ]
    values.update(
        {
            "response_cost": f"{money(costs['response_planned'])} / {money(costs['response_actual'])}",
            "contingency": f"{money(costs['contingency_reserved'])} / {money(costs['contingency_used'])}",
            "action_reviews": format_lazy(
                gettext_lazy("{delivered}/{reviewed} delivered"),
                delivered=latest.count(ActionReviewOutcome.DELIVERED),
                reviewed=len(latest),
            )
            if latest
            else "—",
        }
    )
    return values


def performance_rows(report):
    from compliance.models import AssessmentState, ComplianceFinding, ControlAssessment
    from core.forms import person_label

    assessments = ControlAssessment.objects.filter(
        campaign__program__unit_id=report.unit_id,
        state=AssessmentState.APPROVED,
        approved_at__date__range=(report.period_start, min(report.period_end, report.as_of)),
    ).select_related("program_control__control", "executor")
    for a in assessments:
        yield {
            "type": gettext_lazy("Evaluation"),
            "id": a.program_control.control.code,
            "event": a.snapshot.get("control_title", ""),
            "owner": person_label(a.executor),
            "status": localized_choice_label(a, "result"),
            "due_date": localized_date(a.due_date),
            "observations": a.justification,
        }
    findings = (
        ComplianceFinding.objects.filter(program__unit_id=report.unit_id, created_at__date__lte=report.as_of)
        .filter(
            Q(assessment__in=assessments)
            | Q(external_report__issued_on__range=(report.period_start, min(report.period_end, report.as_of)))
        )
        .select_related("owner", "assessment__campaign", "assessment__program_control__control")
    )
    for finding in findings:
        historical_missing = finding.updated_at.date() > report.as_of
        yield {
            "type": gettext_lazy("Finding"),
            "id": str(finding.pk),
            "event": finding.display_title_lazy
            if not historical_missing
            else gettext_lazy("Not enough history"),
            "owner": gettext_lazy("Not enough history")
            if historical_missing
            else holder_label(finding, "owner") or "—",
            "status": gettext_lazy("Historical finding"),
            "due_date": localized_date(finding.remediation_due_date)
            if not historical_missing
            else gettext_lazy("Not enough history"),
            "observations": finding.description
            if not historical_missing
            else gettext_lazy("Not enough history"),
        }
        for action in finding.actions.filter(created_at__date__lte=report.as_of).select_related("owner"):
            missing = action.updated_at.date() > report.as_of
            yield {
                "type": gettext_lazy("Action"),
                "id": str(action.pk),
                "event": action.title if not missing else gettext_lazy("Not enough history"),
                "owner": holder_label(action, "owner") if not missing else gettext_lazy("Not enough history"),
                "status": localized_choice_label(action, "status")
                if not missing
                else gettext_lazy("Not enough history"),
                "due_date": localized_date(action.due_date)
                if not missing
                else gettext_lazy("Not enough history"),
                "observations": gettext_lazy("Position available at base date")
                if not missing
                else gettext_lazy("Not enough history"),
            }
    measurements = IndicatorMeasurement.objects.filter(
        indicator__unit_id=report.unit_id,
        state="APPROVED",
        period_start__lte=report.period_end,
        period_end__gte=report.period_start,
        approved_at__date__lte=report.as_of,
    )
    # Planning measurements restricted from the preparer stay out of the report; the others always
    # count, even for a preparer without indicator access.
    for m in measurements.filter(
        Q(source_monitoring_period__isnull=True)
        | Q(pk__in=visible_indicator_measurements(measurements, report.created_by).values("pk"))
    ).select_related("indicator"):
        yield {
            "type": gettext_lazy("Indicator"),
            "id": m.indicator.code,
            "event": m.indicator.name,
            "owner": "—",
            "status": gettext_lazy("Approved"),
            "due_date": localized_date(m.period_end),
            "observations": localized_number(m.actual_value),
        }
    for p in PlanningMonitoringPeriod.objects.filter(
        plan_revision__plan__cycle__covered_units=report.unit,
        state="APPROVED",
        updated_at__date__lte=report.as_of,
        period_start__lte=report.period_end,
        period_end__gte=report.period_start,
    ).distinct():
        yield {
            "type": gettext_lazy("Planning"),
            "id": str(p.pk),
            "event": p.plan_revision.plan.code,
            "owner": "—",
            "status": gettext_lazy("Approved"),
            "due_date": localized_date(p.period_end),
            "observations": gettext_lazy("Periodic monitoring available"),
        }
    risks = (
        GovernanceRisk.objects.filter(program__isnull=False, institutionalized_at__date__lte=report.as_of)
        .filter(Q(unit=report.unit) | Q(institutional_origins__finding__program__unit=report.unit))
        .distinct()
    )
    for risk in risks:
        yield {
            "type": gettext_lazy("Organizational risk"),
            "id": risk.code,
            "event": risk.title
            if risk.updated_at.date() <= report.as_of
            else gettext_lazy("Not enough history"),
            "owner": holder_label(risk, "owner")
            if risk.updated_at.date() <= report.as_of
            else gettext_lazy("Not enough history"),
            "status": localized_choice_label(risk, "status")
            if risk.updated_at.date() <= report.as_of
            else gettext_lazy("Not enough history"),
            "due_date": localized_date(risk.due_date)
            if risk.updated_at.date() <= report.as_of
            else gettext_lazy("Not enough history"),
            "observations": gettext_lazy("Reference to the organizational register"),
        }


def build_snapshot(report):
    """Schema 2: column keys and raw values (recipes for texts, ISO dates); `rendered` translates them."""
    validate_parameters(report)
    rows = list(risk_rows(report) if report.kind == "RISKS" else performance_rows(report))
    return json.loads(
        json.dumps(
            {
                "schema": 2,
                "title": str(report.program)
                if report.kind == "RISKS"
                else freeze_text(
                    format_lazy(
                        gettext_lazy("Conformity and performance — {value0}"), value0=f"{report.unit}"
                    )
                ),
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
                "semver": report.semver,
                "consolidated_at": timezone.now(),
                "columns": report.columns,
                "rows": [
                    [
                        freeze_text(r[c] if r.get(c) is not None else gettext_lazy("No information"))
                        for c in report.columns
                    ]
                    for r in rows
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
        raise ValidationError(gettext("Only the drafter may submit a report in preparation."))
    if not reviewer or not reviewer.is_active or reviewer.pk == actor.pk:
        raise ValidationError(gettext("Select another active user to review."))
    _ensure_reviewer_access(reviewer, report)
    report.reviewer = reviewer
    report.snapshot = build_snapshot(report)
    report.content_hash = digest(report.snapshot)
    report.state = "REVIEW"
    report.save()
    _assign_review(report, reviewer, key="grc-report-review", message=report.recipients)
    record_transition(report, actor, "REPORT_SUBMIT")
    return report


def _assign_review(report, reviewer, *, key, message):
    notify(
        reviewer,
        key=f"{key}:{report.pk}:{report.updated_at.isoformat()}",
        title=gettext_lazy("Report pending review"),
        message=message,
        link=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
        about=report,
    )
    from governance.services.grc_work import pending_task

    pending_task(
        report,
        assignee=reviewer,
        title=format_lazy(
            "{}: {}", gettext_lazy("Review periodic report"), localized_choice_label(report, "kind")
        ),
        url=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
        unit_id=report.unit_id,
        due_date=report.due_date,
        kind="REVIEW",
    )


def _ensure_reviewer_access(reviewer, report):
    # The actor picked an ineligible reviewer: a form error, not a denial of the actor.
    try:
        ensure_report_access(reviewer, report)
    except PermissionDenied as exc:
        raise ValidationError(gettext("Select another active user to review.")) from exc


REPORT_STEPS = (gettext_lazy("Draft"), gettext_lazy("Review"), gettext_lazy("Validated"))


def report_next_action(report, user) -> dict:
    """Who moves the report on: its preparer while drafting or answering a return, then the reviewer."""
    from core.forms import person_label
    from core.localization import format_date

    if report.state == "VALIDATED":
        return {
            "action": gettext("Report validated on {value0}").format(
                value0=format_date(timezone.localdate(report.validated_at))
            ),
            "responsible": "",
            "step": 4,
        }
    if report.state == "REVIEW":
        return {
            "action": gettext("Validate the report or return it for adjustments"),
            "responsible": person_label(report.reviewer),
            "step": 2,
            "can_act": user.pk == report.reviewer_id,
        }
    return {
        "action": gettext("Address the return and submit the report for review again")
        if report.state == "RETURNED"
        else gettext("Prepare the report and submit it for review"),
        "responsible": person_label(report.created_by),
        "step": 1,
        "can_act": user.pk == report.created_by_id,
    }


def can_reassign_report(user, report):
    return report.state == "REVIEW" and (
        user.pk == report.created_by_id
        or has_action_capability(
            user, CapabilityCode.GOVERNANCE_MANAGE, "reassign", unit_id=str(report.unit_id or "")
        )
    )


@transaction.atomic
def reassign_report(report, actor, reviewer, *, reason):
    """Hand a report in review to another reviewer, e.g. when the designated one lost access."""
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    ensure_report_access(actor, report)
    if report.state != "REVIEW":
        raise ValidationError(gettext("Only a report under review can be reassigned."))
    if not can_reassign_report(actor, report):
        raise PermissionDenied(gettext("Only the drafter or a scope administrator can reassign the review."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    if not reviewer or not reviewer.is_active or reviewer.pk == report.created_by_id:
        raise ValidationError(gettext("Select another active user to review."))
    if reviewer.pk == report.reviewer_id:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    _ensure_reviewer_access(reviewer, report)
    previous_id = report.reviewer_id
    report.reviewer = reviewer
    report.save()
    _assign_review(report, reviewer, key="grc-report-reassigned", message=reason)
    record_transition(
        report, actor, "REASSIGN", metadata={"from": previous_id, "to": reviewer.pk, "reason": reason}
    )
    return report


@transaction.atomic
def review_report(report, actor, *, approve, notes=""):
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    ensure_report_access(actor, report)
    if report.state != "REVIEW" or report.reviewer_id != actor.pk or report.created_by_id == actor.pk:
        raise PermissionDenied(gettext("Only the designated reviewer can decide."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Justify the return."))
    if digest(report.snapshot) != report.content_hash:
        raise ValidationError(gettext("The submitted content failed to check integrity."))
    report.state = "VALIDATED" if approve else "RETURNED"
    report.review_notes = notes
    if approve:
        report.validated_at = timezone.now()
    report.save()
    settle_notifications(f"grc-report-review:{report.pk}:")
    if approve:
        BackgroundJob.enqueue(
            "grc.report.generate", {"report_id": str(report.pk)}, unique_key=f"grc-report:{report.pk}"
        )
    notify(
        report.created_by,
        key=f"grc-report-result:{report.pk}:{report.updated_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Report validated: {value0}")
            if approve
            else gettext_lazy("Report returned: {value0}"),
            value0=localized_choice_label(report, "kind"),
        ),
        message=notes,
        link=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
        # A return asks the drafter to adjust; its task hand-over settles it on resubmission.
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
        about=None if approve else report,
    )
    from governance.services.grc_work import finish_task, pending_task

    if approve:
        finish_task(report)
    else:
        pending_task(
            report,
            assignee=report.created_by,
            title=format_lazy(
                "{}: {}", gettext_lazy("Adjust returned report"), localized_choice_label(report, "kind")
            ),
            url=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
            unit_id=report.unit_id,
            due_date=report.due_date,
        )
    record_transition(report, actor, "REPORT_VALIDATE" if approve else "REPORT_RETURN")
    return report


def rendered(snapshot):
    """The snapshot in the current language; one without a schema froze its preparer's and shows as stored."""
    if snapshot.get("schema") != 2:
        return snapshot

    def text(value):
        return render_text(value, "—") if isinstance(value, dict) else value

    labels = columns_for(snapshot["kind"])
    return {
        **snapshot,
        "title": text(snapshot["title"]),
        # A column removed from the code after validation keeps its key as the header.
        "headers": [str(labels.get(column, column)) for column in snapshot["columns"]],
        "rows": [[text(value) for value in row] for row in snapshot["rows"]],
    }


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
    data = rendered(snapshot)
    data = {
        **data,
        "table_rows": presentation_rows(data),
        "cards": [list(zip(data["headers"], row, strict=True)) for row in data["rows"]],
    }
    return HTML(string=render_to_string("exports/grc_report_pdf.html", data)).write_pdf(pdf_tags=True)


def generate_report(report):
    with transaction.atomic():
        report = GRCReport.objects.select_for_update().get(pk=report.pk)
        if report.state != "VALIDATED" or digest(report.snapshot) != report.content_hash:
            raise ValidationError(gettext("Only content validated and intact can be exported."))
        if report.generation_state == "READY":
            return report
        report.generation_state = "PROCESSING"
        report.save(update_fields=["generation_state"])
    try:
        from core.forms import picker_label

        # The job runs in the language recorded when it was queued (see BackgroundJob.enqueue).
        view = rendered(report.snapshot)
        output = io.StringIO()
        writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
        writer.writerow(view["headers"])
        writer.writerows(view["rows"])
        csv = b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")
        pdf = render_pdf(
            {
                **view,
                "emitted_on": timezone.localdate(report.validated_at).isoformat(),
                # The PDF is evidence: name and login, as the audit trail keeps.
                "prepared_by": picker_label(report.created_by),
                "validated_by": picker_label(report.reviewer),
            }
        )
        with transaction.atomic():
            report = GRCReport.objects.select_for_update().get(pk=report.pk)
            if report.generation_state == "READY":
                return report
            report.csv_file.save("report.csv", ContentFile(csv), save=False)
            report.pdf_file.save("report.pdf", ContentFile(pdf), save=False)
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
def revise_report(report, actor, *, semver=None):
    ensure_report_access(actor, report)
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    if report.state != "VALIDATED":
        raise ValidationError(gettext("Create new version only from validated report."))
    if GRCReport.objects.filter(predecessor=report).exists():
        raise ValidationError(gettext("There is already a review of this report."))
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
        semver=semver or "",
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
    from work.project_services import lock_graph

    lock_graph()
    today = timezone.localdate()
    created = 0
    for profile in (
        GRCReportProfile.objects.select_for_update(of=("self",))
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
                title=format_lazy(gettext_lazy("Prepare report: {value0}"), value0=f"{profile.name}"),
                url=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
                unit_id=report.unit_id,
                due_date=report.due_date,
            )
            created += 1
            notify(
                profile.owner,
                key=f"grc-report-due:{report.pk}",
                title=gettext_lazy("Prepare periodic report"),
                message=format_lazy(
                    gettext_lazy("{name} — due {date}"),
                    name=profile.name,
                    date=localized_date(report.due_date),
                ),
                link=reverse("management:grc-report-detail", kwargs={"pk": report.pk}),
                about=report,
            )

    return {"created": created, "referral_followups": schedule_referral_followups()}


@transaction.atomic
def homologate_report(report, actor, correspondence) -> GRCReport:
    """Record the governance body's deliberation on a validated risk report (Metodologia 6.4.8).

    The deliberation is a returned correspondence with its document; the report content stays as validated.
    """
    ensure_report_access(actor, report)
    if not central_manager(actor):
        raise PermissionDenied(gettext("Only organizational risk management records the homologation."))
    report = GRCReport.objects.select_for_update().get(pk=report.pk)
    if report.kind != "RISKS" or report.state != "VALIDATED":
        raise ValidationError(gettext("Only a validated risk report is homologated."))
    if report.homologation_id:
        raise ValidationError(gettext("This report is already homologated."))
    if (
        correspondence.report_id != report.pk
        or correspondence.direction != "RECEIVED"
        or not correspondence.document
    ):
        raise ValidationError(
            gettext("Choose a return of this report that carries the deliberation document.")
        )
    report.homologation = correspondence
    report.homologated_by = actor
    report.homologated_at = timezone.now()
    report.save(update_fields=["homologation", "homologated_by", "homologated_at", "updated_at"])
    AuditEvent.append(
        action="GRC_REPORT_HOMOLOGATED",
        object_type="governance.grcreport",
        object_id=str(report.pk),
        actor=actor,
        metadata={"correspondence": str(correspondence.pk), "reference": correspondence.reference},
    )
    return report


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
        raise ValidationError(
            gettext("Please provide valid data on the submission or return of validated report.")
        )
    if task:
        from work.permissions import can_view_task

        if not can_view_task(actor, task) or (report.unit_id and task.unit_id != report.unit_id):
            raise PermissionDenied(gettext("The task is out of scope."))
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
