from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db.models.signals import m2m_changed
from django.dispatch import receiver

from compliance.models import (
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    ProgramControl,
    SCFEvidenceRequest,
    SCFRiskReference,
    SCFThreatReference,
)


def _ensure_draft(instance) -> None:
    baseline_id = instance.baseline_id
    state = BaselineRevision.objects.select_for_update().values_list("state", flat=True).get(pk=baseline_id)
    if state != BaselineState.DRAFT:
        raise ValidationError("Os relacionamentos de um baseline ativo são imutáveis.")


@receiver(m2m_changed, sender=BaselineRequirementSnapshot.controls.through)
@receiver(m2m_changed, sender=ProgramControl.services.through)
@receiver(m2m_changed, sender=ProgramControl.processes.through)
@receiver(m2m_changed, sender=ProgramControl.contracts.through)
def protect_active_baseline_relations(sender, instance, action, **kwargs) -> None:
    if action in {"pre_add", "pre_remove", "pre_clear"}:
        _ensure_draft(instance)


@receiver(m2m_changed, sender=SCFEvidenceRequest.controls.through)
@receiver(m2m_changed, sender=SCFRiskReference.controls.through)
@receiver(m2m_changed, sender=SCFThreatReference.controls.through)
def protect_catalog_relations(sender, action, **kwargs) -> None:
    if action in {"pre_add", "pre_remove", "pre_clear"}:
        raise ValidationError("Os relacionamentos do catálogo SCF importado são imutáveis.")
