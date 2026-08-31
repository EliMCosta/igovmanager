from __future__ import annotations

from django.apps import apps
from django.core.exceptions import ValidationError

from core.models import CapabilityCode
from core.permissions import has_capability

from .adapters import SourceTaskSpec, register_adapter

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

ASSIGNABLE_FIELDS = {
    "governance.indicatormeasurement": {"measured_by", "reviewer"},
    "governance.contractperformancereview": {"prepared_by", "reviewer"},
    "governance.guidingdocumentrevision": {"reviewer"},
    "governance.changeassessment": {"owner", "decision_reviewer"},
    "governance.continuityplan": {"owner", "reviewer"},
    "governance.supplierevaluation": {"evaluator", "reviewer"},
    "governance.planningfoundationrevision": {"decision_recorder"},
    "governance.ictplanrevision": {"decision_recorder"},
    "governance.planningmonitoringperiod": {"decision_recorder"},
    "governance.planningneed": {"requester"},
    "governance.publication": {"reviewer"},
    "governance.ictstrategicobjective": {"owner"},
    "governance.governancedecision": {"owner"},
    "governance.governancerisk": {"owner"},
    "governance.performanceindicator": {"owner"},
    "governance.contractobligation": {"owner"},
    "governance.itprocess": {"owner"},
    "governance.guidingdocument": {"owner"},
    "compliance.controlassessment": {"executor", "reviewer"},
    "compliance.compliancefinding": {"owner"},
    "compliance.findingaction": {"owner"},
    "compliance.externalauditdiligence": {"owner"},
}


class ResponsibilitySourceAdapter:
    def __init__(self, source_type: str):
        self.source_type = source_type

    def can_view(self, *, user, task) -> bool:
        participants = {
            int(value)
            for value in task.source_snapshot.get("participant_ids", [])
            if str(value).isdigit()
        }
        if task.assignee_id:
            participants.add(task.assignee_id)
        if user.pk in participants:
            return True
        unit_scope = str(task.unit_id) if task.unit_id else ""
        domain = task.source_snapshot.get("domain_key", "")
        return any(
            has_capability(user, capability, unit_id=unit_scope)
            for capability in DOMAIN_CAPABILITIES.get(domain, ())
        )

    def apply_assignment(self, *, task, assignee, actor) -> None:
        if task.source_snapshot.get("functional"):
            return
        model_label = task.source_snapshot.get("model_label", "").casefold()
        field = task.source_snapshot.get("assignment_field", "")
        if field not in ASSIGNABLE_FIELDS.get(model_label, set()):
            raise ValidationError(
                "Esta responsabilidade não possui campo de executor ou revisor reatribuível."
            )
        if assignee is None:
            raise ValidationError("A origem desta responsabilidade exige uma pessoa responsável.")
        model = apps.get_model(model_label)
        source = model.objects.select_for_update().get(pk=task.source_object_id)
        setattr(source, field, assignee)
        source.full_clean()
        source.save(update_fields=[field, "updated_at"])

    def synchronize(self, *, object_id: str | None = None) -> list[SourceTaskSpec]:
        # The legacy modules are collected together to preserve cross-domain deduplication.
        return []


class OperationSourceAdapter:
    source_type = "operation"

    def can_view(self, *, user, task) -> bool:
        capability = task.source_snapshot.get("access_capability", "")
        return bool(
            capability
            and has_capability(
                user,
                capability,
                unit_id=str(task.unit_id) if task.unit_id else "",
            )
        )

    def apply_assignment(self, *, task, assignee, actor) -> None:
        # Operational records do not have an executor field of their own.
        return None

    def synchronize(self, *, object_id: str | None = None) -> list[SourceTaskSpec]:
        return []


register_adapter(ResponsibilitySourceAdapter("governance"))
register_adapter(ResponsibilitySourceAdapter("compliance"))
register_adapter(OperationSourceAdapter())
