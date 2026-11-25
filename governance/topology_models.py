from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils.translation import gettext, gettext_lazy

from core.identity import ImmutableIdentityModel
from core.models import OrganizationUnit, TimeStampedUUIDModel
from integrations.identifiers import ExternalNumber

from .models import (
    Application,
    ConfigurationItem,
    Contract,
    ITProcess,
    Product,
    Service,
    ServiceType,
    Supplier,
)


class NodeKind(models.TextChoices):
    IT_PROCESS = "IT_PROCESS", gettext_lazy("IT process")
    BUSINESS_SERVICE = "BUSINESS_SERVICE", gettext_lazy("Business service")
    TECHNICAL_SERVICE = "TECHNICAL_SERVICE", gettext_lazy("Technical service")
    PRODUCT = "PRODUCT", gettext_lazy("Product")
    APPLICATION = "APPLICATION", gettext_lazy("Application")
    CI = "CI", gettext_lazy("Configuration item")
    CONTRACT = "CONTRACT", gettext_lazy("Contract")
    SUPPLIER = "SUPPLIER", gettext_lazy("Supplier")


class RelationKind(models.TextChoices):
    DEPENDS_ON = "DEPENDS_ON", gettext_lazy("Depends on")
    COMPOSED_OF = "COMPOSED_OF", gettext_lazy("Composed of")
    SUPPORTED_BY = "SUPPORTED_BY", gettext_lazy("Supported by")
    HOSTED_ON = "HOSTED_ON", gettext_lazy("Hosted on")
    PROVIDED_BY = "PROVIDED_BY", gettext_lazy("Provided by")


SERVICE_NODE_KIND = {
    ServiceType.BUSINESS: NodeKind.BUSINESS_SERVICE,
    ServiceType.TECHNICAL: NodeKind.TECHNICAL_SERVICE,
}


class TopologyNode(TimeStampedUUIDModel):
    product = models.OneToOneField(
        Product,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Product"),
    )
    application = models.OneToOneField(
        Application,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Application"),
    )
    configuration_item = models.OneToOneField(
        ConfigurationItem,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Configuration item"),
    )
    kind = models.CharField(
        max_length=24, choices=NodeKind.choices, db_index=True, verbose_name=gettext_lazy("Node type")
    )
    label = models.CharField(max_length=255, verbose_name=gettext_lazy("Label"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="topology_nodes",
        verbose_name=gettext_lazy("Unit"),
    )
    service = models.OneToOneField(
        Service,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Service"),
    )
    process = models.OneToOneField(
        ITProcess,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Process"),
    )
    contract = models.OneToOneField(
        Contract,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Contract"),
    )
    supplier = models.OneToOneField(
        Supplier,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name=gettext_lazy("Supplier"),
    )
    external_source = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("External source")
    )
    external_id = models.CharField(max_length=220, blank=True, verbose_name=gettext_lazy("External id"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    metadata = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Metadata"))

    class Meta:
        verbose_name = gettext_lazy("Topology node")
        verbose_name_plural = gettext_lazy("Topology nodes")
        ordering = ["kind", "label"]
        constraints = [
            models.UniqueConstraint(
                fields=["external_source", "external_id"],
                condition=~models.Q(external_source="") & ~models.Q(external_id=""),
                name="uniq_topology_external",
            )
        ]
        indexes = [
            models.Index(fields=["kind", "active"], name="node_kind_active_idx"),
            models.Index("external_source", ExternalNumber(after_type=True), name="glpi_node_number_idx"),
        ]

    def clean(self) -> None:
        self.external_source = (self.external_source or "").strip()
        self.external_id = (self.external_id or "").strip()
        linked = [
            bool(self.service_id),
            bool(self.product_id),
            bool(self.application_id),
            bool(self.configuration_item_id),
            bool(self.process_id),
            bool(self.contract_id),
            bool(self.supplier_id),
        ]
        if sum(linked) > 1:
            raise ValidationError(gettext("A node can only be linked to a domain object."))
        if not any(linked) and not (self.external_source and self.external_id):
            raise ValidationError(
                gettext("Node without local object must have external origin and identifier.")
            )
        expected = None
        if self.service_id:
            expected = SERVICE_NODE_KIND[self.service.service_type]
        elif self.product_id:
            expected = NodeKind.PRODUCT
        elif self.application_id:
            expected = NodeKind.APPLICATION
        elif self.configuration_item_id:
            expected = NodeKind.CI
        elif self.process_id:
            expected = NodeKind.IT_PROCESS
        elif self.contract_id:
            expected = NodeKind.CONTRACT
        elif self.supplier_id:
            expected = NodeKind.SUPPLIER
        for field in ("service", "product", "application", "configuration_item", "process", "contract"):
            local = getattr(self, field)
            if local and self.unit_id != local.unit_id:
                raise ValidationError(
                    {"unit": gettext("The unit of the node shall correspond to the linked record.")}
                )
        if expected and self.kind != expected:
            raise ValidationError({"kind": gettext("The node type does not match the linked object.")})
        if not self._state.adding and self.pk:
            previous_kind = TopologyNode.objects.filter(pk=self.pk).values_list("kind", flat=True).first()
            if previous_kind is not None and previous_kind != self.kind:
                from governance.services.topology import validate_edge

                for edge in TopologyEdge.objects.filter(
                    models.Q(source_id=self.pk) | models.Q(target_id=self.pk)
                ).select_related("source", "target"):
                    candidate = TopologyEdge(
                        pk=edge.pk,
                        source=self if edge.source_id == self.pk else edge.source,
                        target=self if edge.target_id == self.pk else edge.target,
                        relation=edge.relation,
                        notes=edge.notes,
                    )
                    try:
                        validate_edge(candidate)
                    except ValidationError as exc:
                        raise ValidationError(
                            {
                                "kind": gettext(
                                    "Cannot change the node type because an existing topology relation would become invalid."
                                )
                            }
                        ) from exc

    @property
    def is_canonical(self) -> bool:
        """Linked to a domain record, whose signals maintain it."""
        return any(
            getattr(self, f"{name}_id")
            for name in (
                "service",
                "product",
                "application",
                "configuration_item",
                "process",
                "contract",
                "supplier",
            )
        )

    def __str__(self) -> str:
        return self.label


class TopologyEdge(TimeStampedUUIDModel):
    source = models.ForeignKey(
        TopologyNode,
        on_delete=models.CASCADE,
        related_name="outgoing_edges",
        verbose_name=gettext_lazy("Origin"),
    )
    target = models.ForeignKey(
        TopologyNode,
        on_delete=models.CASCADE,
        related_name="incoming_edges",
        verbose_name=gettext_lazy("Destination"),
    )
    relation = models.CharField(
        max_length=20, choices=RelationKind.choices, verbose_name=gettext_lazy("Relationship")
    )
    notes = models.CharField(max_length=500, blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Topology edge")
        verbose_name_plural = gettext_lazy("Topology edges")
        ordering = ["source__label", "target__label"]
        constraints = [
            models.UniqueConstraint(fields=["source", "target", "relation"], name="uniq_topology_edge"),
            models.CheckConstraint(
                condition=~models.Q(source=models.F("target")), name="topology_no_self_edge"
            ),
        ]
        indexes = [
            models.Index(fields=["source", "relation"], name="edge_source_relation_idx"),
            models.Index(fields=["target", "relation"], name="edge_target_relation_idx"),
        ]

    def clean(self) -> None:
        from governance.services.topology import validate_edge

        validate_edge(self)

    @transaction.atomic
    def save(self, *args, **kwargs):
        from governance.services.topology import lock_closure

        # Lock before the cycle check (pre_save): two opposite edges saved together cannot both pass it.
        lock_closure()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.source} {self.get_relation_display().lower()} {self.target}"


class TopologyReachability(ImmutableIdentityModel):
    ancestor = models.ForeignKey(
        TopologyNode,
        on_delete=models.CASCADE,
        related_name="reachable_descendants",
        verbose_name=gettext_lazy("Ancestor"),
    )
    descendant = models.ForeignKey(
        TopologyNode,
        on_delete=models.CASCADE,
        related_name="reachable_ancestors",
        verbose_name=gettext_lazy("Descendant"),
    )
    depth = models.PositiveIntegerField(verbose_name=gettext_lazy("Depth"))

    class Meta:
        verbose_name = gettext_lazy("Topology reachability")
        verbose_name_plural = gettext_lazy("Topology reachabilities")
        constraints = [
            models.UniqueConstraint(fields=["ancestor", "descendant"], name="uniq_topology_reachability"),
            models.CheckConstraint(condition=models.Q(depth__gte=0), name="topology_depth_nonnegative"),
        ]
        indexes = [
            models.Index(fields=["ancestor", "depth"], name="reach_ancestor_depth_idx"),
            models.Index(fields=["descendant", "depth"], name="reach_desc_depth_idx"),
        ]
