from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ConformityResult,
    ProgramControl,
)
from compliance.services.dashboard import effective_control_rows
from core.models import AuditEvent, CapabilityCode
from core.permissions import has_any_capability, scope_queryset
from governance.models import (
    GovernanceRisk,
    GovernanceRiskAssessment,
    GovernanceRiskControl,
    RiskAssessmentDecision,
    RiskPolicy,
    RiskPolicyState,
    RiskResponse,
)

RISK_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)
RISK_TREATMENT_FIELDS = frozenset(
    {
        "residual_probability",
        "residual_impact",
        "response",
        "treatment_plan",
        "due_date",
        "next_review",
        "status",
    }
)


def can_manage_risk(user, risk: GovernanceRisk | None = None) -> bool:
    if not user or not user.is_authenticated:
        return False
    if risk is None:
        return has_any_capability(user, *RISK_WRITE_ROLES)
    return has_any_capability(user, *RISK_WRITE_ROLES, unit_id=str(risk.unit_id))


def _ensure_risk_manager(actor, risk: GovernanceRisk) -> None:
    if not can_manage_risk(actor, risk):
        raise PermissionDenied("Você não pode manter riscos neste escopo.")


def ensure_risk_treatment_owner(actor, risk: GovernanceRisk, changes: dict) -> None:
    if actor.is_superuser or actor.pk == risk.owner_id:
        return
    if changes.get("_acceptance_changed"):
        raise PermissionDenied("Somente o responsável pelo risco pode registrar tratamento ou aceitação.")
    if any(
        field in changes and getattr(risk, field) != value
        for field, value in changes.items()
        if field in RISK_TREATMENT_FIELDS
    ):
        raise PermissionDenied("Somente o responsável pelo risco pode registrar tratamento ou aceitação.")


def _current_policy() -> RiskPolicy:
    policy = RiskPolicy.current()
    if policy is None:
        raise ValidationError("Não há uma política de risco aprovada e vigente.")
    return policy


@transaction.atomic
def approve_risk_policy(policy: RiskPolicy, actor) -> RiskPolicy:
    if not has_any_capability(actor, CapabilityCode.GOVERNANCE_MANAGE, unit_id=""):
        raise PermissionDenied("Somente a governança institucional pode aprovar a política de risco.")
    policy = RiskPolicy.objects.select_for_update().get(pk=policy.pk)
    if policy.state != RiskPolicyState.DRAFT:
        raise ValidationError("Somente uma política em rascunho pode ser aprovada.")
    policy.state = RiskPolicyState.APPROVED
    policy.approved_by = actor
    policy.approved_at = timezone.now()
    policy.full_clean()
    RiskPolicy.objects.filter(state=RiskPolicyState.APPROVED).exclude(pk=policy.pk).update(
        state=RiskPolicyState.SUPERSEDED,
        updated_at=timezone.now(),
    )
    policy.save(
        update_fields=["state", "approved_by", "approved_at", "updated_at"],
    )
    AuditEvent.append(
        action="RISK_POLICY_APPROVED",
        object_type="governance.riskpolicy",
        object_id=str(policy.pk),
        actor=actor,
        source="WEB/API",
        metadata={"version": policy.version},
    )
    return policy


def _history_values(risk: GovernanceRisk, policy: RiskPolicy, actor, decision: str, rationale: str):
    return {
        "risk": risk,
        "policy": policy,
        "decision": decision,
        "assessed_by": actor,
        "inherent_probability": risk.probability,
        "inherent_impact": risk.impact,
        "residual_probability": risk.residual_probability,
        "residual_impact": risk.residual_impact,
        "response": risk.response,
        "treatment_plan": risk.treatment_plan,
        "due_date": risk.due_date,
        "next_review": risk.next_review,
        "status": risk.status,
        "rationale": rationale,
        "accepted_until": None,
    }


@transaction.atomic
def record_risk_snapshot(
    risk: GovernanceRisk,
    actor,
    *,
    decision: str = RiskAssessmentDecision.REASSESSMENT,
    rationale: str = "",
    accepted_until=None,
) -> GovernanceRiskAssessment:
    _ensure_risk_manager(actor, risk)
    if risk.response == RiskResponse.ACCEPT and not actor.is_superuser and actor.pk != risk.owner_id:
        raise PermissionDenied("Somente o responsável pelo risco pode registrar tratamento ou aceitação.")
    policy = _current_policy()
    if risk.response == RiskResponse.ACCEPT and not accepted_until:
        accepted_until = (
            GovernanceRiskAssessment.objects.filter(risk=risk, response=RiskResponse.ACCEPT)
            .values_list("accepted_until", flat=True)
            .first()
        )
    if risk.response == RiskResponse.ACCEPT and not rationale.strip():
        rationale = (
            GovernanceRiskAssessment.objects.filter(risk=risk, response=RiskResponse.ACCEPT)
            .values_list("rationale", flat=True)
            .first()
            or ""
        )
    if risk.response == RiskResponse.ACCEPT and not accepted_until:
        raise ValidationError({"accepted_until": "A aceitação deve possuir prazo de validade."})
    if risk.response == RiskResponse.ACCEPT and not rationale.strip():
        raise ValidationError({"rationale": "Justifique a aceitação do risco."})
    values = _history_values(risk, policy, actor, decision, rationale.strip())
    values["accepted_until"] = accepted_until
    history = GovernanceRiskAssessment.objects.create(**values)
    AuditEvent.append(
        action="RISK_ASSESSED",
        object_type="governance.governancerisk",
        object_id=str(risk.pk),
        actor=actor,
        source="WEB/API",
        metadata={
            "assessment_id": str(history.pk),
            "decision": decision,
            "policy_version": policy.version,
            "residual_score": risk.residual_score,
        },
    )
    return history


@transaction.atomic
def assess_risk(
    risk: GovernanceRisk,
    actor,
    *,
    decision: str,
    rationale: str = "",
    accepted_until=None,
    inherent_probability: int | None = None,
    inherent_impact: int | None = None,
    residual_probability: int | None = None,
    residual_impact: int | None = None,
    response: str | None = None,
    treatment_plan: str | None = None,
    due_date=None,
    next_review=None,
    status: str | None = None,
) -> GovernanceRiskAssessment:
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    if actor.pk != risk.owner_id and not actor.is_superuser:
        raise PermissionDenied("A avaliação deve ser registrada pelo responsável pelo risco.")
    for field, value in {
        "probability": inherent_probability,
        "impact": inherent_impact,
        "residual_probability": residual_probability,
        "residual_impact": residual_impact,
        "response": response,
        "treatment_plan": treatment_plan,
        "due_date": due_date,
        "next_review": next_review,
        "status": status,
    }.items():
        if value is not None:
            setattr(risk, field, value)
    risk.full_clean()
    risk.save()
    return record_risk_snapshot(
        risk,
        actor,
        decision=decision,
        rationale=rationale,
        accepted_until=accepted_until,
    )


@transaction.atomic
def set_risk_controls(risk: GovernanceRisk, actor, controls) -> GovernanceRisk:
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    controls = list(controls)
    allowed = scope_queryset(
        ProgramControl.objects.select_related("baseline__program"),
        actor,
        field="baseline__program__unit_id",
        capability=CapabilityCode.GOVERNANCE_MANAGE,
    ).filter(
        baseline__state="ACTIVE",
        baseline__program__unit_id=risk.unit_id,
    )
    allowed_ids = {item.pk for item in allowed}
    if any(control.pk not in allowed_ids for control in controls):
        raise PermissionDenied("Um controle relacionado está fora do escopo do risco.")
    current_ids = set(risk.program_controls.values_list("pk", flat=True))
    requested_ids = {control.pk for control in controls}
    for control in controls:
        if control.pk not in current_ids:
            GovernanceRiskControl.objects.create(risk=risk, program_control=control, linked_by=actor)
    GovernanceRiskControl.objects.filter(risk=risk).exclude(program_control_id__in=requested_ids).delete()
    AuditEvent.append(
        action="RISK_CONTROLS_LINKED",
        object_type="governance.governancerisk",
        object_id=str(risk.pk),
        actor=actor,
        source="WEB/API",
        metadata={"program_control_ids": sorted(str(value) for value in requested_ids)},
    )
    return risk


def _empty_result_counts() -> dict[str, int]:
    return {
        ConformityResult.CONFORMS: 0,
        ConformityResult.PARTIAL: 0,
        ConformityResult.NONCONFORMING: 0,
        ConformityResult.NOT_APPLICABLE: 0,
        "UNTESTED": 0,
        "EXCEPTION": 0,
    }


def risk_exposure_posture(risk: GovernanceRisk) -> dict:
    policy = RiskPolicy.current()
    if policy is None:
        return {
            "policy_version": None,
            "inherent_score": risk.inherent_score,
            "residual_score": risk.residual_score,
            "appetite_limit": None,
            "tolerance_limit": None,
            "escalation_threshold": None,
            "within_appetite": None,
            "within_tolerance": None,
            "escalation_required": None,
        }
    return {
        "policy_version": policy.version,
        "inherent_score": risk.inherent_score,
        "residual_score": risk.residual_score,
        "appetite_limit": policy.appetite_limit,
        "tolerance_limit": policy.tolerance_limit,
        "escalation_threshold": policy.escalation_threshold,
        "within_appetite": risk.residual_score <= policy.appetite_limit,
        "within_tolerance": risk.residual_score <= policy.tolerance_limit,
        "escalation_required": risk.residual_score >= policy.escalation_threshold,
    }


def risk_control_posture(risk: GovernanceRisk) -> dict:
    controls = list(
        risk.program_controls.select_related(
            "control", "baseline__program", "baseline__parent_revision"
        ).all()
    )
    if not controls:
        return {
            "exposure": risk_exposure_posture(risk),
            "control_count": 0,
            "evaluated_count": 0,
            "result_counts": _empty_result_counts(),
            "weighted_result_totals": _empty_result_counts(),
            "untested_count": 0,
            "overdue_count": 0,
            "exception_count": 0,
            "maturity": {"current": None, "target": None, "gap": None},
            "open_finding_count": 0,
        }

    from compliance.models import ComplianceProgram

    programs = ComplianceProgram.objects.filter(
        pk__in={control.baseline.program_id for control in controls}
    )
    rows = {
        row["program_control"].pk: row
        for row in effective_control_rows(programs)
        if row["program_control"].pk in {control.pk for control in controls}
    }
    result_counts = _empty_result_counts()
    weighted_result_totals = _empty_result_counts()
    current_maturity = []
    target_maturity = []
    maturity_gaps = []
    overdue_count = 0
    exception_count = 0
    evaluated_count = 0
    today = timezone.localdate()
    for control in controls:
        row = rows.get(control.pk)
        weight = control.control.weight
        if row and row["exception"]:
            result = "EXCEPTION"
            exception_count += 1
        elif row and row["assessment"]:
            assessment = row["assessment"]
            result = assessment.result
            evaluated_count += 1
            if assessment.actual_maturity is not None:
                current_maturity.append(assessment.actual_maturity)
            if row["target_maturity"] is not None:
                target_maturity.append(row["target_maturity"])
            if row["target_maturity"] is not None and assessment.actual_maturity is not None:
                maturity_gaps.append(max(row["target_maturity"] - assessment.actual_maturity, 0))
        else:
            result = "UNTESTED"
        result_counts[result] += 1
        weighted_result_totals[result] += weight
        if control.next_due and control.next_due < today:
            overdue_count += 1

    open_finding_count = (
        ComplianceFinding.objects.filter(risks=risk)
        .exclude(status__in=["INTERNALLY_COMPLETED", "CLOSED"])
        .count()
    )
    return {
        "exposure": risk_exposure_posture(risk),
        "control_count": len(controls),
        "evaluated_count": evaluated_count,
        "result_counts": result_counts,
        "weighted_result_totals": weighted_result_totals,
        "untested_count": result_counts["UNTESTED"],
        "overdue_count": overdue_count,
        "exception_count": exception_count,
        "maturity": {
            "current": sum(current_maturity) / len(current_maturity) if current_maturity else None,
            "target": sum(target_maturity) / len(target_maturity) if target_maturity else None,
            "gap": sum(maturity_gaps) / len(maturity_gaps) if maturity_gaps else None,
        },
        "open_finding_count": open_finding_count,
    }
