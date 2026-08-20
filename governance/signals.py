from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from governance.models import (
    SERVICE_NODE_KIND,
    ChangeAssessment,
    ChangeStatus,
    Contract,
    ContractInstrument,
    ContractPerformanceReview,
    ITProcess,
    MeasurementState,
    NodeKind,
    Service,
    Supplier,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.topology import add_edge_to_closure, rebuild_closure, validate_edge


@receiver(post_save, sender=Service)
def sync_service_node(sender, instance: Service, **kwargs) -> None:
    TopologyNode.objects.update_or_create(
        service=instance,
        defaults={
            "kind": SERVICE_NODE_KIND[instance.service_type],
            "label": instance.name,
            "unit": instance.unit,
            "active": instance.lifecycle != "RETIRED",
        },
    )


@receiver(post_save, sender=ITProcess)
def sync_process_node(sender, instance: ITProcess, **kwargs) -> None:
    TopologyNode.objects.update_or_create(
        process=instance,
        defaults={
            "kind": NodeKind.IT_PROCESS,
            "label": f"{instance.code} — {instance.name}",
            "unit": instance.unit,
            "active": instance.lifecycle != "RETIRED",
        },
    )


@receiver(post_save, sender=Contract)
def sync_contract_node(sender, instance: Contract, **kwargs) -> None:
    TopologyNode.objects.update_or_create(
        contract=instance,
        defaults={
            "kind": NodeKind.CONTRACT,
            "label": f"Contrato {instance.display_number}",
            "unit": instance.unit,
            "active": instance.active,
        },
    )


@receiver(post_save, sender=Supplier)
def sync_supplier_node(sender, instance: Supplier, **kwargs) -> None:
    TopologyNode.objects.update_or_create(
        supplier=instance,
        defaults={
            "kind": NodeKind.SUPPLIER,
            "label": instance.legal_name,
            "active": instance.status == "ACTIVE",
        },
    )


@receiver(post_save, sender=TopologyNode)
def ensure_self_reachability(sender, instance: TopologyNode, **kwargs) -> None:
    TopologyReachability.objects.get_or_create(ancestor=instance, descendant=instance, defaults={"depth": 0})


@receiver(pre_save, sender=TopologyEdge)
def enforce_edge_rules(sender, instance: TopologyEdge, raw=False, **kwargs) -> None:
    if not raw:
        validate_edge(instance)


@receiver(post_save, sender=TopologyEdge)
def extend_reachability(sender, instance: TopologyEdge, created: bool, **kwargs) -> None:
    if created:
        add_edge_to_closure(instance)
    else:
        rebuild_closure()


@receiver(post_delete, sender=TopologyEdge)
def shrink_reachability(sender, **kwargs) -> None:
    rebuild_closure()


@receiver([post_save, post_delete], sender=ContractInstrument)
def refresh_contract_values(sender, instance: ContractInstrument, **kwargs) -> None:
    if Contract.objects.filter(pk=instance.contract_id).exists():
        instance.contract.recalculate()


@receiver(m2m_changed, sender=ChangeAssessment.target_nodes.through)
def protect_assessed_change_scope(sender, instance: ChangeAssessment, action: str, **kwargs) -> None:
    if action.startswith("pre_") and instance.status != ChangeStatus.DRAFT:
        raise ValidationError("O escopo de uma mudança avaliada é imutável.")


@receiver(m2m_changed, sender=ContractPerformanceReview.measurements.through)
def protect_approved_review_measurements(
    sender, instance: ContractPerformanceReview, action: str, **kwargs
) -> None:
    if action.startswith("pre_") and instance.state == MeasurementState.APPROVED:
        raise ValidationError("As medições de uma fiscalização aprovada são imutáveis.")
