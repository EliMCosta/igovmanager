"""Institutional admission and documented risk treatment decisions."""

import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import CapabilityCode
from core.permissions import has_capability, scope_queryset
from governance.models import (
    GovernanceRisk,
    RiskInstitutionalOrigin,
    RiskManagementProgram,
    RiskTreatmentAction,
    RiskTreatmentReferral,
)
from governance.services.files import inspect_safe_pdf
from governance.services.review_support import notify, record_transition, reviewer_queryset


def central_manager(user):
    return has_capability(user, CapabilityCode.GOVERNANCE_MANAGE, unit_id="")


def visible_risks(user):
    base = scope_queryset(GovernanceRisk.objects.all(), user)
    from compliance.permissions import scoped_findings

    related = RiskInstitutionalOrigin.objects.filter(finding__in=scoped_findings(user)).values("risk_id")
    return GovernanceRisk.objects.filter(Q(pk__in=base.values("pk")) | Q(pk__in=related)).distinct()


def editable_risk(actor, risk):
    from governance.services.risks import can_manage_risk

    if not can_manage_risk(actor, risk) or (actor.pk != risk.owner_id and not actor.is_superuser):
        raise PermissionDenied("Somente o dono autorizado pode manter o tratamento do risco.")


def is_confirmed_mcr(finding):
    if not finding.assessment_id:
        return False
    a = finding.assessment
    return (
        a.state == "APROVADA"
        and a.snapshot.get("classification") == "MCR"
        and (a.result in {"PARCIAL", "NAO_CONFORME"} or a.test_runs.filter(result="FAIL").exists())
    )


@transaction.atomic
def institutionalize(risk, actor, *, finding=None):
    if finding is None and not central_manager(actor):
        raise PermissionDenied("Somente a gestão institucional pode incluir riscos manualmente.")
    if finding is not None and not is_confirmed_mcr(finding) and not risk.program_id:
        return risk
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    program = RiskManagementProgram.objects.get(code="RISCOS-TI")
    admitted = risk.program_id is None
    if admitted:
        risk.program = program
        risk.institutional_id = f"RTI-{risk.pk.hex}"
        risk.institutionalized_at = timezone.now()
        risk.save(update_fields=["program", "institutional_id", "institutionalized_at", "updated_at"])
    origin_created = False
    if finding:
        _, origin_created = RiskInstitutionalOrigin.objects.get_or_create(
            risk=risk,
            finding=finding,
            defaults={"confirmed_at": finding.assessment.approved_at if finding.assessment_id else None},
        )
    if admitted or origin_created:
        record_transition(
            risk,
            actor,
            "RISK_INSTITUTIONAL_ADMISSION" if admitted else "RISK_ORIGIN_LINKED",
            metadata={
                "finding": str(finding.pk) if finding else "",
                "institutional_id": risk.institutional_id,
            },
        )
    if admitted:
        recipients = {risk.owner_id: risk.owner}
        recipients.update({u.pk: u for u in reviewer_queryset(roles=[CapabilityCode.GOVERNANCE_MANAGE])})
        for user in recipients.values():
            notify(
                user,
                key=f"risk-institutional:{risk.pk}:{user.pk}",
                title=f"Risco no programa institucional: {risk.code}",
                message="Acompanhe o tratamento e a próxima mitigação.",
                link=f"/gestao/governanca/riscos/{risk.pk}/",
            )
    return risk


def treatment_payload(risk):
    return {
        "response": risk.response,
        "plan": risk.treatment_plan,
        "owner": str(risk.owner_id),
        "event": risk.title,
        "description": risk.description,
        "unit": str(risk.unit_id),
        "due_date": str(risk.due_date or ""),
        "resources": risk.requested_resources,
        "actions": list(
            risk.treatment_actions.order_by("pk").values(
                "task_id",
                "task__title",
                "task__description",
                "task__assignee_id",
                "task__unit_id",
                "task__project_id",
                "task__due_date",
            )
        ),
    }


def treatment_hash(risk):
    return hashlib.sha256(
        json.dumps(treatment_payload(risk), sort_keys=True, default=str).encode()
    ).hexdigest()


def treatment_issues(risk):
    from governance.services.risks import risk_exposure_posture

    posture = risk_exposure_posture(risk)
    required = risk.external_decision_required or posture["escalation_required"]
    if not required:
        return []
    latest = risk.referrals.first()
    if (
        not latest
        or latest.outcome != "APPROVED"
        or not latest.document
        or latest.treatment_hash != treatment_hash(risk)
    ):
        return [
            "O tratamento vigente exige decisão externa aprovada e anexada. Registre o envio e o retorno no risco."
        ]
    return []


def require_treatment(risk):
    issues = treatment_issues(risk)
    if issues:
        raise ValidationError(issues)


@transaction.atomic
def send_treatment(risk, actor, *, authority, reference, expected_on, sent_on=None, sent_document=None):
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    from governance.services.risks import _ensure_risk_manager

    _ensure_risk_manager(actor, risk)
    sent_on = sent_on or timezone.localdate()
    if (
        not authority.strip()
        or not reference.strip()
        or expected_on < sent_on
        or sent_on > timezone.localdate()
    ):
        raise ValidationError("Informe instância, protocolo e datas válidas de envio e retorno esperado.")
    if risk.referrals.filter(outcome="PENDING", treatment_hash=treatment_hash(risk)).exists():
        raise ValidationError("Este tratamento já aguarda retorno externo.")
    sent_name, sent_sha = "", ""
    if sent_document:
        sent_name, _, _, sent_sha = inspect_safe_pdf(sent_document)
    referral = RiskTreatmentReferral.objects.create(
        risk=risk,
        authority=authority.strip(),
        reference=reference.strip(),
        sent_on=sent_on,
        sent_document=sent_document or "",
        sent_document_name=sent_name,
        sent_sha256=sent_sha,
        expected_on=expected_on,
        recorded_by=actor,
        treatment_hash=treatment_hash(risk),
        treatment_snapshot=json.loads(json.dumps(treatment_payload(risk), default=str)),
    )
    record_transition(risk, actor, "TREATMENT_SENT", metadata={"referral": str(referral.pk)})
    return referral


@transaction.atomic
def return_treatment(referral, actor, *, outcome, decided_on, notes, document=None):
    referral = RiskTreatmentReferral.objects.select_for_update().select_related("risk").get(pk=referral.pk)
    from governance.services.risks import _ensure_risk_manager

    _ensure_risk_manager(actor, referral.risk)
    if referral.outcome != "PENDING" or outcome not in {"APPROVED", "RETURNED", "REJECTED"}:
        raise ValidationError("Retorno indisponível ou resultado inválido.")
    if not notes.strip() or decided_on is None or not referral.sent_on <= decided_on <= timezone.localdate():
        raise ValidationError("Informe orientação e data válida da decisão.")
    if outcome == "APPROVED" and not document:
        raise ValidationError("A aprovação exige documento PDF.")
    if document:
        name, _, _, digest = inspect_safe_pdf(document)
        referral.document = document
        referral.document_name = name
        referral.sha256 = digest
    referral.outcome, referral.decided_on, referral.notes, referral.returned_by = (
        outcome,
        decided_on,
        notes.strip(),
        actor,
    )
    referral.save()
    from governance.services.grc_work import finish_task

    finish_task(referral)
    record_transition(
        referral.risk,
        actor,
        "TREATMENT_RETURNED",
        metadata={"referral": str(referral.pk), "outcome": outcome},
    )
    notify(
        referral.risk.owner,
        key=f"risk-return:{referral.pk}",
        title=f"Retorno externo: {referral.risk.code}",
        message=notes,
        link=f"/gestao/governanca/riscos/{referral.risk_id}/",
    )
    return referral


@transaction.atomic
def add_treatment_task(risk, actor, *, title, description, assignee, due_date):
    from work.services import create_task

    editable_risk(actor, risk)
    if not assignee.is_active or not due_date:
        raise ValidationError("Informe responsável ativo e prazo.")
    task = create_task(
        actor=actor,
        title=title,
        description=description,
        assignee=assignee,
        unit=risk.unit,
        due_date=due_date,
    )
    RiskTreatmentAction.objects.create(risk=risk, task=task, created_by=actor)
    return task


def validate_risk_progress(risk, *, previous=None, rationale=""):
    previous = previous or risk.assessments.first()
    changed_state = previous is None or previous.status != risk.status
    if changed_state and risk.status in {"TREATING", "MONITORING", "CLOSED"}:
        require_treatment(risk)
    if risk.status == "CLOSED" and changed_state:
        if risk.treatment_actions.exclude(task__status="DONE").exists():
            raise ValidationError("Conclua todas as ações de mitigação antes de encerrar o risco.")
        if not rationale.strip():
            raise ValidationError("Justifique o encerramento e registre a avaliação residual atualizada.")


def schedule_referral_followups():
    from governance.services.grc_work import pending_task

    count = 0
    for referral in RiskTreatmentReferral.objects.filter(
        outcome="PENDING", expected_on__lte=timezone.localdate()
    ).select_related("risk__owner"):
        pending_task(
            referral,
            assignee=referral.risk.owner,
            title=f"Cobrar retorno externo: {referral.reference}",
            url=f"/gestao/governanca/riscos/{referral.risk_id}/tratamento/",
            unit_id=referral.risk.unit_id,
            due_date=referral.expected_on,
        )
        count += 1
    return count
