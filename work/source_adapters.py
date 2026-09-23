from __future__ import annotations

from django.apps import apps
from django.core.exceptions import ValidationError
from django.utils.module_loading import import_string
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import has_action_capability

from .adapters import register_adapter

DOMAIN_CAPABILITIES = {
    "estrategia": (CapabilityCode.GOVERNANCE_MANAGE,),
    "planejamento": (
        CapabilityCode.PLANNING_MANAGE,
        CapabilityCode.PLANNING_APPROVE,
        CapabilityCode.PLANNING_MONITOR,
    ),
    "decisoes": (CapabilityCode.GOVERNANCE_MANAGE,),
    "riscos": (CapabilityCode.GOVERNANCE_MANAGE,),
    "indicadores": (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW),
    "contratos": (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT),
    "obrigacoes": (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT),
    "processos": (CapabilityCode.PROCESSES_MANAGE,),
    "continuidade": (CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW),
    "documentos-direcionadores": (
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
    ),
    "mudancas": (CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    "fornecedores": (
        CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
        CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
    ),
    "publicacoes": (CapabilityCode.PUBLICATIONS_PREPARE, CapabilityCode.PUBLICATIONS_REVIEW),
    "conformidade": (CapabilityCode.COMPLIANCE_VIEW,),
}


def domain_label(code):
    from governance.services.attention import PERSONAL_TASK_DOMAIN_LABELS

    return str(PERSONAL_TASK_DOMAIN_LABELS.get(code, code))


# Source-owned responsibilities change only through the module's authorized
# reassignment service; anything not listed here is rejected.
REASSIGNMENT_SERVICES = {
    ("governance.indicatormeasurement", "reviewer"): "governance.services.oversight.reassign_measurement",
    ("governance.contractperformancereview", "reviewer"): (
        "governance.services.oversight.reassign_contract_review"
    ),
    ("governance.guidingdocumentrevision", "reviewer"): (
        "governance.services.guiding_documents.reassign_revision"
    ),
    ("governance.changeassessment", "decision_reviewer"): "governance.services.oversight.reassign_change",
    ("governance.continuityplan", "reviewer"): "governance.services.oversight.reassign_continuity_plan",
    ("governance.supplierevaluation", "reviewer"): (
        "governance.services.oversight.reassign_supplier_evaluation"
    ),
    ("governance.publication", "reviewer"): "governance.services.publication.reassign_publication",
    ("governance.planningfoundationrevision", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("governance.ictplanrevision", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("governance.planningmonitoringperiod", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("compliance.externalauditdiligence", "owner"): "compliance.services.diligences.reassign_diligence",
    ("compliance.compliancefinding", "owner"): "compliance.services.findings.reassign_finding",
    ("compliance.findingaction", "owner"): "compliance.services.findings.reassign_finding_action",
    ("compliance.controlassessment", "executor"): (
        "compliance.services.workflow.reassign_assessment_executor"
    ),
    ("compliance.controlassessment", "reviewer"): (
        "compliance.services.workflow.reassign_assessment_reviewer"
    ),
}


class ResponsibilitySourceAdapter:
    def __init__(self, source_type: str):
        self.source_type = source_type

    def can_view(self, *, user, task) -> bool:
        unit_scope = str(task.unit_id) if task.unit_id else ""
        domain = task.source_snapshot.get("domain_key", "")
        if not any(
            has_action_capability(user, capability, "read", unit_id=unit_scope)
            for capability in DOMAIN_CAPABILITIES.get(domain, ())
        ):
            return False
        if task.source_snapshot.get("model_label", "").casefold() == "governance.planningneed":
            from governance.models import PlanningNeed, PlanningVisibility
            from governance.services.planning import can_view_cycle

            need = (
                PlanningNeed.objects.select_related("campaign__foundation__cycle")
                .filter(pk=task.source_object_id)
                .first()
            )
            return need is not None and (
                need.visibility != PlanningVisibility.RESTRICTED
                or need.requester_id == user.pk
                or can_view_cycle(user, need.campaign.foundation.cycle, restricted=True)
            )
        if task.source_snapshot.get("model_label", "").casefold() == "governance.planningdemand":
            from governance.services.planning_value import visible_demands

            return visible_demands(user).filter(pk=task.source_object_id).exists()
        return True

    def apply_assignment(self, *, task, assignee, actor) -> None:
        if task.source_snapshot.get("functional"):
            return
        model_label = task.source_snapshot.get("model_label", "").casefold()
        field = task.source_snapshot.get("assignment_field", "")
        if (model_label, field) not in REASSIGNMENT_SERVICES:
            raise ValidationError(
                gettext("This responsibility has no executable field or reassurance reviewer.")
            )
        if assignee is None:
            raise ValidationError(gettext("The origin of this responsibility requires a responsible person."))
        source = apps.get_model(model_label).objects.get(pk=task.source_object_id)
        if getattr(source, f"{field}_id") == assignee.pk:
            raise ValidationError(gettext("The selected person is already responsible for this item."))
        service = import_string(REASSIGNMENT_SERVICES[(model_label, field)])
        service(source, actor, assignee, reason=gettext("Task assigned"))


class OperationSourceAdapter:
    source_type = "operation"

    def can_view(self, *, user, task) -> bool:
        capability = task.source_snapshot.get("access_capability", "")
        if not (
            capability
            and has_action_capability(
                user,
                capability,
                "read",
                unit_id=str(task.unit_id) if task.unit_id else "",
            )
        ):
            return False
        if task.source_key.endswith(":dead-job"):
            # The task copies the job error; it inherits the job detail restrictions.
            from core.models import BackgroundJob
            from governance.management_views.operations import _can_view_job

            job = BackgroundJob.objects.filter(pk=task.source_object_id).first()
            return job is not None and _can_view_job(user, job)
        return True

    def apply_assignment(self, *, task, assignee, actor) -> None:
        # Operational records do not have an executor field of their own.
        return None


register_adapter(ResponsibilitySourceAdapter("governance"))
register_adapter(ResponsibilitySourceAdapter("compliance"))
register_adapter(OperationSourceAdapter())
