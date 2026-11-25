from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.holders import holder_field, holder_problem
from core.holders import register as register_held
from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.visibility import VisibilityFields
from governance.process_links import validate_workflow_keys


class ServiceType(models.TextChoices):
    BUSINESS = "BUSINESS", gettext_lazy("Business service")
    TECHNICAL = "TECHNICAL", gettext_lazy("Technical service")


class Criticality(models.TextChoices):
    LOW = "LOW", gettext_lazy("Low")
    MEDIUM = "MEDIUM", gettext_lazy("Medium")
    HIGH = "HIGH", gettext_lazy("High")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class Lifecycle(models.TextChoices):
    PLANNED = "PLANNED", pgettext_lazy("lifecycle", "Planned")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    SUSPENDED = "SUSPENDED", gettext_lazy("Suspended")
    RETIRING = "RETIRING", gettext_lazy("Retiring")
    RETIRED = "RETIRED", gettext_lazy("Retired")


class ReferenceValueKind(models.TextChoices):
    SERVICE_CATEGORY = "SERVICE_CATEGORY", gettext_lazy("Service category")
    PROCESS_CATEGORY = "PROCESS_CATEGORY", gettext_lazy("Process category")
    BUSINESS_CAPABILITY = "BUSINESS_CAPABILITY", gettext_lazy("Business capability")
    SUPPLIER_CATEGORY = "SUPPLIER_CATEGORY", gettext_lazy("Supplier category")
    RISK_CATEGORY = "RISK_CATEGORY", gettext_lazy("Risk category")
    RISK_FACTOR_TYPE = "RISK_FACTOR_TYPE", gettext_lazy("Risk factor type")
    CHANGE_TYPE = "CHANGE_TYPE", gettext_lazy("Type of change")
    INDICATOR_UNIT = "INDICATOR_UNIT", gettext_lazy("Unit of measurement")
    CONTINUITY_STRATEGY = "CONTINUITY_STRATEGY", gettext_lazy("Continuity strategy")
    EXERCISE_TYPE = "EXERCISE_TYPE", gettext_lazy("Type of exercise")
    OBLIGATION_FREQUENCY = "OBLIGATION_FREQUENCY", gettext_lazy("Periodicity of obligation")
    INITIATIVE_TYPE = "INITIATIVE_TYPE", gettext_lazy("Initiative type")
    EXPENDITURE_CLASS = "EXPENDITURE_CLASS", gettext_lazy("Economic expenditure class")
    TRAINING_TRACK = "TRAINING_TRACK", gettext_lazy("Training track")


class ReferenceValue(TimeStampedUUIDModel):
    kind = models.CharField(
        max_length=32, choices=ReferenceValueKind.choices, db_index=True, verbose_name=gettext_lazy("List")
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    label = models.CharField(max_length=180, verbose_name=gettext_lazy("Label"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    match_prefix = models.CharField(
        max_length=14,
        blank=True,
        verbose_name=gettext_lazy("Expense nature prefix"),
        help_text=gettext_lazy(
            "Economic classes only: expense natures starting with this code belong to the class "
            "(e.g. 3 for current expenses, 4 for capital expenses). The longest prefix wins."
        ),
    )

    class Meta:
        verbose_name = gettext_lazy("Reference value")
        verbose_name_plural = gettext_lazy("Reference values")
        ordering = ["kind", "sort_order", "label"]
        constraints = [models.UniqueConstraint(fields=["kind", "code"], name="uniq_reference_kind_code")]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        previous = ReferenceValue.objects.filter(pk=self.pk).only("kind", "code").first()
        if previous and (previous.kind != self.kind or previous.code != self.code):
            raise ValidationError(gettext("The list and code are stable identifiers; change only the label."))
        if self.kind == ReferenceValueKind.EXPENDITURE_CLASS:
            from governance.expense_nature import normalize_expense_nature

            self.match_prefix = normalize_expense_nature(self.match_prefix, "match_prefix")
            if not self.match_prefix:
                raise ValidationError(
                    {"match_prefix": gettext("Enter the expense nature prefix of the class.")}
                )
        elif self.match_prefix:
            raise ValidationError(
                {"match_prefix": gettext("Only economic classes use an expense nature prefix.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.display_label

    @property
    def display_label(self):
        from core.localization import reference_label

        return reference_label(self)


def validate_catalogue_unit_change(item) -> None:
    """Reject a unit change while records that must share the item's unit still point at it."""
    from governance.models import ChangePolicy, ContinuityPlan, PerformanceIndicator, TopologyNode

    if item._state.adding:
        return
    previous = type(item).objects.filter(pk=item.pk).values_list("unit_id", flat=True).first()
    if previous is None or previous == item.unit_id:
        return
    from governance.service_management_models import ManagedRecord

    labels = []
    for relation in item._meta.related_objects:
        model = relation.related_model
        if relation.one_to_many and (
            issubclass(model, ManagedRecord) or model in (PerformanceIndicator, ContinuityPlan)
        ):
            if model.objects.filter(**{relation.field.name: item}).exclude(unit_id=item.unit_id).exists():
                labels.append(str(model._meta.verbose_name_plural))
    node_field = next(f.name for f in TopologyNode._meta.fields if f.related_model is type(item))
    node = TopologyNode.objects.filter(**{node_field: item}).first()
    if (
        node
        and ChangePolicy.objects.filter(
            allowed_nodes=node, approved_at__isnull=False, revoked_at__isnull=True
        )
        .exclude(unit_id=item.unit_id)
        .exists()
    ):
        labels.append(str(ChangePolicy._meta.verbose_name_plural))
    if labels:
        raise ValidationError(
            {
                "unit": gettext(
                    "Move or close the linked records before changing the unit: {value0}."
                ).format(value0=", ".join(sorted(set(labels))))
            }
        )


class Service(TimeStampedUUIDModel):
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    slug = models.SlugField(max_length=200, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    service_type = models.CharField(
        max_length=16, choices=ServiceType.choices, verbose_name=gettext_lazy("Type of service")
    )
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit, on_delete=models.PROTECT, related_name="services", verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_services",
        verbose_name=gettext_lazy("Owner"),
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_services",
        limit_choices_to={"kind": ReferenceValueKind.SERVICE_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="capability_services",
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
        verbose_name=gettext_lazy("Business capability"),
    )
    criticality = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.MEDIUM,
        verbose_name=gettext_lazy("Criticality"),
    )
    lifecycle = models.CharField(
        max_length=12,
        choices=Lifecycle.choices,
        default=Lifecycle.ACTIVE,
        verbose_name=gettext_lazy("Lifecycle"),
    )
    audience = models.CharField(max_length=300, blank=True, verbose_name=gettext_lazy("Target audience"))
    request_instructions = models.TextField(blank=True, verbose_name=gettext_lazy("Request instructions"))
    request_url = models.URLField(blank=True, verbose_name=gettext_lazy("Address to request"))
    service_hours = models.CharField(max_length=180, blank=True, verbose_name=gettext_lazy("Opening hours"))
    availability_target = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=gettext_lazy("Disclosure percentage."),
        verbose_name=gettext_lazy("Availability target (%)"),
    )
    rto_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RTO (hours)"))
    rpo_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RPO (hours)"))
    support_contact = models.CharField(
        max_length=300, blank=True, verbose_name=gettext_lazy("Support contact")
    )

    def clean(self) -> None:
        if self.service_type not in ServiceType.values:
            raise ValidationError({"service_type": gettext("Select a business or technical service.")})
        if self.category_id and self.category.kind != ReferenceValueKind.SERVICE_CATEGORY:
            raise ValidationError({"category": gettext("Select a service category.")})
        if (
            self.business_capability_id
            and self.business_capability.kind != ReferenceValueKind.BUSINESS_CAPABILITY
        ):
            raise ValidationError({"business_capability": gettext("Select a business capability.")})
        if self.owner_id and not self.owner.is_active:
            previous_owner_id = (
                None
                if self._state.adding
                else Service.objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
            )
            if self._state.adding or self.owner_id != previous_owner_id:
                raise ValidationError({"owner": gettext("Select an active guardian.")})
        validate_catalogue_unit_change(self)
        self._validate_type_change()

    def _validate_type_change(self) -> None:
        from governance.models import SERVICE_NODE_KIND, TopologyEdge, TopologyNode

        if self._state.adding:
            return
        previous = Service.objects.filter(pk=self.pk).values_list("service_type", flat=True).first()
        node = TopologyNode.objects.filter(service=self).first()
        if previous in (None, self.service_type) or node is None:
            return
        from governance.services.topology import validate_edge

        node.kind = SERVICE_NODE_KIND[self.service_type]
        edges = TopologyEdge.objects.filter(models.Q(source=node) | models.Q(target=node)).select_related(
            "source", "target"
        )
        for edge in edges:
            if edge.source_id == node.pk:
                edge.source = node
            else:
                edge.target = node
            try:
                validate_edge(edge)
            except ValidationError as exc:
                raise ValidationError(
                    {
                        "service_type": gettext(
                            "Adjust the topology relationships that do not accept the new type first."
                        )
                    }
                ) from exc

    class Meta:
        verbose_name = gettext_lazy("Service")
        verbose_name_plural = gettext_lazy("Services")
        ordering = ["name"]
        indexes = [models.Index(fields=["unit", "lifecycle"], name="service_unit_life_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(service_type__in=["BUSINESS", "TECHNICAL"]),
                name="service_business_or_technical",
            )
        ]

    def _free_slug(self) -> str:
        base = slugify(self.name)[:180] or "service"
        candidate = base
        suffix = 1
        while Service.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
            suffix += 1
            candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
        return candidate

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        if self.slug:
            return super().save(*args, **kwargs)
        self.slug = self._free_slug()
        try:
            with transaction.atomic():
                super().save(*args, **kwargs)
        except IntegrityError:
            # A concurrent save took the same generated slug; pick the next free one once.
            if not Service.objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
                raise
            self.slug = self._free_slug()
            super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class TechnicalRecord(TimeStampedUUIDModel):
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    slug = models.SlugField(max_length=200, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="%(class)ss",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_%(class)ss",
        verbose_name=gettext_lazy("Owner"),
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_%(class)ss",
        limit_choices_to={"kind": ReferenceValueKind.SERVICE_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="capability_%(class)ss",
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
        verbose_name=gettext_lazy("Business capability"),
    )
    criticality = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.MEDIUM,
        verbose_name=gettext_lazy("Criticality"),
    )
    lifecycle = models.CharField(
        max_length=12,
        choices=Lifecycle.choices,
        default=Lifecycle.ACTIVE,
        verbose_name=gettext_lazy("Lifecycle"),
    )
    audience = models.CharField(max_length=300, blank=True, verbose_name=gettext_lazy("Target audience"))
    request_instructions = models.TextField(blank=True, verbose_name=gettext_lazy("Request instructions"))
    request_url = models.URLField(blank=True, verbose_name=gettext_lazy("Address to request"))
    service_hours = models.CharField(max_length=180, blank=True, verbose_name=gettext_lazy("Opening hours"))
    availability_target = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=gettext_lazy("Disclosure percentage."),
        verbose_name=gettext_lazy("Availability target (%)"),
    )
    rto_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RTO (hours)"))
    rpo_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RPO (hours)"))
    support_contact = models.CharField(
        max_length=300, blank=True, verbose_name=gettext_lazy("Support contact")
    )

    def clean(self) -> None:
        if self.category_id and self.category.kind != ReferenceValueKind.SERVICE_CATEGORY:
            raise ValidationError({"category": gettext("Select a service category.")})
        if (
            self.business_capability_id
            and self.business_capability.kind != ReferenceValueKind.BUSINESS_CAPABILITY
        ):
            raise ValidationError({"business_capability": gettext("Select a business capability.")})
        if self.owner_id and not self.owner.is_active:
            previous_owner_id = (
                None
                if self._state.adding
                else type(self).objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
            )
            if self._state.adding or self.owner_id != previous_owner_id:
                raise ValidationError({"owner": gettext("Select an active guardian.")})
        validate_catalogue_unit_change(self)

    class Meta:
        ordering = ["name"]
        abstract = True

    def _free_slug(self) -> str:
        base = slugify(self.name)[:180] or "component"
        candidate = base
        suffix = 1
        while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
            suffix += 1
            candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
        return candidate

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        if self.slug:
            return super().save(*args, **kwargs)
        self.slug = self._free_slug()
        try:
            with transaction.atomic():
                super().save(*args, **kwargs)
        except IntegrityError:
            if not type(self).objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
                raise
            self.slug = self._free_slug()
            super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Application(TechnicalRecord):
    class Meta(TechnicalRecord.Meta):
        abstract = False
        verbose_name = gettext_lazy("application")
        verbose_name_plural = gettext_lazy("applications")


class ConfigurationItem(TechnicalRecord):
    class Meta(TechnicalRecord.Meta):
        abstract = False
        verbose_name = gettext_lazy("configuration item")
        verbose_name_plural = gettext_lazy("config entries")


class Product(TimeStampedUUIDModel):
    name = models.CharField(gettext_lazy("Name"), max_length=180)
    description = models.TextField(gettext_lazy("Description"))
    purpose = models.TextField(gettext_lazy("Purpose"))
    audience = models.CharField(gettext_lazy("Public"), max_length=300, blank=True)
    unit = models.ForeignKey(
        OrganizationUnit, on_delete=models.PROTECT, related_name="products", verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_products",
        verbose_name=gettext_lazy("Owner"),
    )
    criticality = models.CharField(
        gettext_lazy("Criticality"), max_length=12, choices=Criticality.choices, default=Criticality.MEDIUM
    )
    lifecycle = models.CharField(
        gettext_lazy("Lifecycle"), max_length=12, choices=Lifecycle.choices, default=Lifecycle.PLANNED
    )
    expected_results = models.TextField(gettext_lazy("Expected results"))
    rto_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RTO (hours)"))
    rpo_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RPO (hours)"))

    class Meta:
        ordering = ["name"]
        verbose_name = gettext_lazy("Product")
        verbose_name_plural = gettext_lazy("Products")

    def clean(self):
        if self.owner_id and not self.owner.is_active:
            previous_owner_id = (
                None
                if self._state.adding
                else Product.objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
            )
            if self._state.adding or self.owner_id != previous_owner_id:
                raise ValidationError({"owner": gettext("Select an active guardian.")})
        validate_catalogue_unit_change(self)

    def __str__(self):
        return self.name


class ITProcess(VisibilityFields, TimeStampedUUIDModel):
    visibility_capability = (
        "portfolio.processes.manage"  # CapabilityCode.PROCESSES_MANAGE: who reads and manages processes
    )
    workflow_keys = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_workflow_keys],
        verbose_name=gettext_lazy("Supporting iGovManager workflows"),
    )
    reference_key = models.CharField(max_length=100, blank=True, default="", editable=False)
    reference_version = models.CharField(max_length=40, blank=True, default="", editable=False)
    reference_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    # Next number of the process model element codes (UT-0003…); numbers are never reused.
    next_element_seq = models.PositiveIntegerField(default=1, editable=False)

    class ClassificationLevel(models.TextChoices):
        CATEGORY = "CATEGORY", gettext_lazy("Category")
        PROCESS_GROUP = "PROCESS_GROUP", gettext_lazy("Process group")
        PROCESS = "PROCESS", gettext_lazy("Process")
        ACTIVITY = "ACTIVITY", gettext_lazy("Activity")
        TASK = "TASK", gettext_lazy("Task")

    classification_level = models.CharField(
        max_length=16,
        choices=ClassificationLevel.choices,
        blank=True,
        default="",
        verbose_name=gettext_lazy("Classification level"),
    )
    apqc_edition = models.CharField(
        max_length=120,
        blank=True,
        default="",
        verbose_name=gettext_lazy("APQC PCF edition"),
    )
    apqc_version = models.CharField(
        max_length=40,
        blank=True,
        default="",
        verbose_name=gettext_lazy("APQC PCF version"),
    )
    apqc_element_id = models.CharField(
        max_length=5,
        blank=True,
        default="",
        verbose_name=gettext_lazy("APQC element ID"),
        validators=[RegexValidator(r"\A[0-9]{5}\Z", gettext_lazy("Enter the five-digit APQC element ID."))],
    )
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    slug = models.SlugField(max_length=220, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    purpose = models.TextField(verbose_name=gettext_lazy("Purpose"))
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="it_processes",
        limit_choices_to={"kind": ReferenceValueKind.PROCESS_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="it_processes",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_it_processes",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="subprocesses",
        verbose_name=gettext_lazy("Parent process"),
    )
    criticality = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.MEDIUM,
        verbose_name=gettext_lazy("Criticality"),
    )
    lifecycle = models.CharField(
        max_length=12,
        choices=Lifecycle.choices,
        default=Lifecycle.ACTIVE,
        verbose_name=gettext_lazy("Lifecycle"),
    )
    inputs = models.TextField(verbose_name=gettext_lazy("Inputs"))
    outputs = models.TextField(verbose_name=gettext_lazy("Outputs"))
    document_url = models.URLField(blank=True, verbose_name=gettext_lazy("Document address"))
    last_review = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Last revision"))
    next_review = models.DateField(verbose_name=gettext_lazy("Next revision"))
    rto_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RTO (hours)"))
    rpo_hours = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("RPO (hours)"))
    # The kind of record (a ``work.flow_types`` code) the process runs for, and whether it is the one that runs
    # for that kind by default (``bpms_engine.start_in_context``).
    flow_type = models.CharField(max_length=40, blank=True, default="", verbose_name=gettext_lazy("Runs for"))
    default_for_flow_type = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Default process for this kind of record")
    )
    # Shipped by the platform for its kind of record (``builtin_processes``): it stays in the catalog, running
    # for that kind; the institution edits its steps and may make another process the default.
    builtin = models.BooleanField(default=False, editable=False, verbose_name=gettext_lazy("Built-in"))
    # Governance, not dependency: kept out of the topology so impact analysis ignores it.
    managed_services = models.ManyToManyField(
        "governance.Service",
        blank=True,
        related_name="managing_processes",
        verbose_name=gettext_lazy("Managed services"),
    )

    class Meta:
        verbose_name = gettext_lazy("IT process")
        verbose_name_plural = gettext_lazy("IT processes")
        ordering = ["code", "name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(owner__isnull=False) | models.Q(owner_holder__isnull=False),
                name="process_owner_or_holder",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    classification_level__in=["", "CATEGORY", "PROCESS_GROUP", "PROCESS", "ACTIVITY", "TASK"]
                ),
                name="process_classification_level_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(apqc_edition="", apqc_version="", apqc_element_id="")
                    | (
                        ~models.Q(apqc_edition="")
                        & ~models.Q(apqc_version="")
                        & ~models.Q(apqc_element_id="")
                        & ~models.Q(classification_level="")
                    )
                ),
                name="process_apqc_mapping_complete",
            ),
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_it_process_unit_code"),
            models.UniqueConstraint(
                fields=["unit", "reference_key"],
                condition=~models.Q(reference_key=""),
                name="uniq_process_unit_reference",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(reference_key="", reference_version="", reference_snapshot={})
                    | (
                        ~models.Q(reference_key="")
                        & ~models.Q(reference_version="")
                        & ~models.Q(reference_snapshot={})
                    )
                ),
                name="process_reference_complete",
            ),
            models.CheckConstraint(
                condition=models.Q(parent__isnull=True) | ~models.Q(parent=models.F("id")),
                name="it_process_not_own_parent",
            ),
            models.UniqueConstraint(
                fields=["flow_type"],
                condition=models.Q(default_for_flow_type=True) & ~models.Q(flow_type=""),
                name="uniq_process_default_flow_type",
                violation_error_message=gettext_lazy(
                    "Another process is already the default for this kind of record."
                ),
            ),
            models.CheckConstraint(
                condition=models.Q(last_review__isnull=True)
                | models.Q(next_review__gt=models.F("last_review")),
                name="it_process_review_order",
            ),
        ]
        indexes = [
            models.Index(fields=["unit", "lifecycle"], name="process_unit_life_idx"),
            models.Index(fields=["unit", "next_review"], name="process_unit_review_idx"),
        ]

    @staticmethod
    def search_q(query: str) -> models.Q:
        """The process list's search: code, name, description or purpose."""
        return (
            models.Q(code__icontains=query)
            | models.Q(name__icontains=query)
            | models.Q(description__icontains=query)
            | models.Q(purpose__icontains=query)
        )

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        self._validate_classification()
        if not self.owner_id and not self.owner_holder_id:
            raise ValidationError({"owner": gettext("Select a process owner.")})
        if self.owner_id and not self.owner.is_active:
            previous_owner_id = (
                None
                if self._state.adding
                else ITProcess.objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
            )
            if self._state.adding or self.owner_id != previous_owner_id:
                raise ValidationError({"owner": gettext("Select an active owner.")})
        if self.owner_holder_id and self.owner_holder.role_id:
            raise ValidationError(
                {"owner": gettext("The process owner must be a person or a position, not a role.")}
            )
        if holder_problem(self, "owner", CapabilityCode.PROCESSES_MANAGE, "update", self.unit_id):
            raise ValidationError({"owner": gettext("No one occupies this position or the seats above it.")})
        _validate_reference(
            self.category if self.category_id else None,
            ReferenceValueKind.PROCESS_CATEGORY,
            "category",
        )
        if self.parent_id:
            if self.parent_id == self.pk:
                raise ValidationError({"parent": gettext("A process cannot be the father of itself.")})
            if self.parent.unit_id != self.unit_id:
                raise ValidationError(
                    {"parent": gettext("The parent process and the subprocess must belong to the same unit.")}
                )
            ancestor = self.parent
            visited = {self.pk}
            while ancestor is not None:
                if ancestor.pk in visited:
                    raise ValidationError({"parent": gettext("The process hierarchy cannot contain cycles.")})
                visited.add(ancestor.pk)
                ancestor = ancestor.parent
        if self.builtin and self.pk:
            if ITProcess.objects.filter(pk=self.pk).exclude(flow_type=self.flow_type).exists():
                raise ValidationError(
                    {"flow_type": gettext("A built-in process always runs for its kind of record.")}
                )
            if self.lifecycle in {Lifecycle.RETIRING, Lifecycle.RETIRED}:
                raise ValidationError({"lifecycle": gettext("A built-in process is never retired.")})
        if self.flow_type:
            from work.flow_types import get_flow_type

            if get_flow_type(self.flow_type) is None:
                raise ValidationError({"flow_type": gettext("Select a valid kind of record.")})
        elif self.default_for_flow_type:
            raise ValidationError(
                {
                    "default_for_flow_type": gettext(
                        "Select the kind of record before setting the default process."
                    )
                }
            )
        if self.pk:
            previous_unit_id = ITProcess.objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            if previous_unit_id and previous_unit_id != self.unit_id:
                incompatible_relations = [
                    (gettext("Subprocesses"), self.subprocesses.exclude(unit_id=self.unit_id)),
                    (gettext("Indicators"), self.indicators.exclude(unit_id=self.unit_id)),
                    (
                        gettext("Continuity plans"),
                        self.continuity_plans.exclude(unit_id=self.unit_id),
                    ),
                    (
                        gettext("Improvement cycles"),
                        self.bpm_cycles.filter(
                            state__in=["ANALYZE", "DESIGN", "IMPLEMENT", "DEFERRED"]
                        ).exclude(unit_id=self.unit_id),
                    ),
                ]
                blockers = [label for label, queryset in incompatible_relations if queryset.exists()]
                if blockers:
                    raise ValidationError(
                        {
                            "unit": (
                                gettext(
                                    "The unit may not be changed as long as there are incompatible links:"
                                )
                                + ", ".join(blockers)
                                + "."
                            )
                        }
                    )
                validate_catalogue_unit_change(self)
        if self.last_review and self.next_review and self.next_review <= self.last_review:
            raise ValidationError({"next_review": gettext("The next revision should be after the last one.")})

    def _validate_classification(self) -> None:
        errors = {}
        mapping_fields = ("apqc_edition", "apqc_version", "apqc_element_id")
        for field in mapping_fields:
            value = getattr(self, field)
            if isinstance(value, str):
                setattr(self, field, value.strip())
        if any(getattr(self, field) for field in mapping_fields):
            for field in mapping_fields:
                if not getattr(self, field):
                    errors[field] = gettext("Provide the edition, version and element ID together.")
            if not self.classification_level:
                errors["classification_level"] = gettext(
                    "Select a classification level before mapping to APQC."
                )

        levels = self.ClassificationLevel.values
        if self.classification_level in levels:
            index = levels.index(self.classification_level)
            if self.parent_id and (index == 0 or self.parent.classification_level != levels[index - 1]):
                errors["parent"] = gettext(
                    "The parent must have the immediately preceding classification level."
                )
            next_level = levels[index + 1] if index + 1 < len(levels) else None
        else:
            next_level = None
        if not self._state.adding:
            children = self.subprocesses.exclude(classification_level="")
            if next_level:
                children = children.exclude(classification_level=next_level)
            if children.exists():
                errors["classification_level"] = gettext(
                    "This level is incompatible with existing classified children."
                )
            if self.classification_level == self.ClassificationLevel.TASK and self.subprocesses.exists():
                errors["classification_level"] = gettext("A task cannot have child processes.")
        if self.parent_id and self.parent.classification_level == self.ClassificationLevel.TASK:
            errors["parent"] = gettext("A task cannot have child processes.")
        if errors:
            raise ValidationError(errors)

    def _free_slug(self) -> str:
        base = slugify(f"{self.code}-{self.name}")[:200] or "process"
        candidate = base
        suffix = 1
        while ITProcess.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
            suffix += 1
            candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
        return candidate

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            fields = ("reference_key", "reference_version", "reference_snapshot")
            previous = type(self).objects.filter(pk=self.pk).values(*fields).first()
            if previous and any(previous[field] != getattr(self, field) for field in fields):
                raise ValidationError(gettext("The adopted process reference is immutable."))
        self.code = self.code.strip().upper()
        if not self._state.adding and kwargs.get("update_fields") is None and not kwargs.get("force_insert"):
            # A stale copy of the process must not wind the element code sequence back. Trade-off: a
            # full save becomes an UPDATE of the named fields (no insert fallback if the row is gone).
            kwargs["update_fields"] = [
                f.name
                for f in self._meta.concrete_fields
                if not f.primary_key and f.name != "next_element_seq"
            ]
        if self.slug:
            return super().save(*args, **kwargs)
        self.slug = self._free_slug()
        try:
            with transaction.atomic():
                super().save(*args, **kwargs)
        except IntegrityError:
            # A concurrent save took the same generated slug; pick the next free one once.
            if not ITProcess.objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
                raise
            self.slug = self._free_slug()
            super().save(*args, **kwargs)

    @property
    def review_overdue(self) -> bool:
        return self.lifecycle != Lifecycle.RETIRED and self.next_review < timezone.localdate()

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class InstitutionalPage(TimeStampedUUIDModel):
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    slug = models.SlugField(max_length=220, unique=True, verbose_name=gettext_lazy("URL ID"))
    summary = models.CharField(max_length=500, blank=True, verbose_name=gettext_lazy("Summary"))
    body = models.TextField(verbose_name=gettext_lazy("Content"))
    navigation_order = models.PositiveSmallIntegerField(
        default=100, verbose_name=gettext_lazy("Navigation order")
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Organizational page")
        verbose_name_plural = gettext_lazy("Organizational pages")
        ordering = ["navigation_order", "title"]

    def __str__(self) -> str:
        return self.title


def _validate_reference(value: ReferenceValue | None, kind: str, field: str) -> None:
    if value is not None and value.kind != kind:
        raise ValidationError(
            {
                field: gettext("Select a value of type {value0}.").format(
                    value0=f"{ReferenceValueKind(kind).label}"
                )
            }
        )


register_held(ITProcess, "owner", ~models.Q(lifecycle=Lifecycle.RETIRED), keep_last=True)
