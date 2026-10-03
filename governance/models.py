from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import reduce
from operator import or_
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.fields import MoneyField
from core.localization import format_date, format_money
from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.permissions import has_action_capability
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from governance import performance
from governance.performance import evaluate


class ServiceType(models.TextChoices):
    BUSINESS = "BUSINESS", gettext_lazy("Business service")
    TECHNICAL = "TECHNICAL", gettext_lazy("Technical service")


class Criticality(models.TextChoices):
    LOW = "LOW", gettext_lazy("Low")
    MEDIUM = "MEDIUM", gettext_lazy("Medium")
    HIGH = "HIGH", gettext_lazy("High")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class Lifecycle(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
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
        validate_catalogue_unit_change(self)
        self._validate_type_change()

    def _validate_type_change(self) -> None:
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
        validate_catalogue_unit_change(self)

    class Meta:
        ordering = ["name"]
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.slug:
            base = slugify(self.name)[:180] or "component"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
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

    class Meta:
        ordering = ["name"]
        verbose_name = gettext_lazy("Product")
        verbose_name_plural = gettext_lazy("Products")

    def clean(self):
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": gettext("Select an active guardian.")})
        validate_catalogue_unit_change(self)

    def __str__(self):
        return self.name


class ITProcess(TimeStampedUUIDModel):
    reference_key = models.CharField(max_length=100, blank=True, default="", editable=False)
    reference_version = models.CharField(max_length=40, blank=True, default="", editable=False)
    reference_snapshot = models.JSONField(default=dict, blank=True, editable=False)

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
        related_name="owned_it_processes",
        verbose_name=gettext_lazy("Owner"),
    )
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

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        self._validate_classification()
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

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            fields = ("reference_key", "reference_version", "reference_snapshot")
            previous = type(self).objects.filter(pk=self.pk).values(*fields).first()
            if previous and any(previous[field] != getattr(self, field) for field in fields):
                raise ValidationError(gettext("The adopted process reference is immutable."))
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.code}-{self.name}")[:200] or "process"
            candidate = base
            suffix = 1
            while ITProcess.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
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


class SupplierStatus(models.TextChoices):
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    INACTIVE = "INACTIVE", gettext_lazy("Inactive")
    BLOCKED = "BLOCKED", gettext_lazy("Blocked")


class SupplierSanction(models.TextChoices):
    """Administrative sanctions of Lei 14.133/2021, art. 156."""

    WARNING = "WARNING", gettext_lazy("Warning (art. 156, I)")
    FINE = "FINE", gettext_lazy("Fine (art. 156, II)")
    BARRED = "BARRED", gettext_lazy("Barred from bidding and contracting (art. 156, III)")
    UNFIT = "UNFIT", gettext_lazy("Declaration of unfitness (art. 156, IV)")
    OTHER = "OTHER", gettext_lazy("Other legal basis")


class SupplierQuerySet(models.QuerySet):
    def currently_blocked(self, on=None):
        today = on or timezone.localdate()
        return self.filter(status=SupplierStatus.BLOCKED).filter(
            models.Q(blocked_until__isnull=True) | models.Q(blocked_until__gte=today)
        )


class Supplier(TimeStampedUUIDModel):
    legal_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Legal name"))
    trade_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Trade name"))
    tax_id = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Tax identifier"))
    tax_country = models.CharField(max_length=2, blank=True, verbose_name=gettext_lazy("Issuing country"))
    status = models.CharField(
        max_length=12,
        choices=SupplierStatus.choices,
        default=SupplierStatus.ACTIVE,
        verbose_name=gettext_lazy("Status"),
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_suppliers",
        limit_choices_to={"kind": ReferenceValueKind.SUPPLIER_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    service_contact = models.TextField(blank=True, verbose_name=gettext_lazy("Contact service"))
    escalation_contact = models.TextField(blank=True, verbose_name=gettext_lazy("Scheduling contact"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    sanction = models.CharField(
        max_length=12,
        choices=SupplierSanction.choices,
        blank=True,
        verbose_name=gettext_lazy("Sanction"),
    )
    sanction_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Reason for the block"))
    sanction_reference = models.CharField(
        max_length=120, blank=True, verbose_name=gettext_lazy("Sanctioning process")
    )
    blocked_until = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Blocked until"))

    objects = SupplierQuerySet.as_manager()

    class Meta:
        verbose_name = gettext_lazy("Supplier")
        verbose_name_plural = gettext_lazy("Suppliers")
        ordering = ["legal_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["tax_country", "tax_id"],
                condition=~models.Q(tax_id=""),
                name="uniq_supplier_country_tax_id",
            )
        ]

    def clean(self) -> None:
        from core.localization import validate_tax_identity

        self.tax_id = self.tax_id.strip()
        self.tax_country = self.tax_country.strip().upper()
        validate_tax_identity(self.tax_id, self.tax_country)
        if self.category_id and self.category.kind != ReferenceValueKind.SUPPLIER_CATEGORY:
            raise ValidationError({"category": gettext("Select a supplier category.")})
        if self.status != SupplierStatus.BLOCKED:
            # Lifting the block clears it, so a later block starts from a fresh record.
            self.sanction = self.sanction_reason = self.sanction_reference = ""
            self.blocked_until = None
            return
        errors = {}
        if not self.sanction:
            errors["sanction"] = gettext("A block needs its legal basis.")
        if not self.sanction_reason.strip():
            errors["sanction_reason"] = gettext("Explain the reason for the block.")
        if errors:
            raise ValidationError(errors)

    def is_blocked(self, on=None) -> bool:
        """Blocked now: status BLOCKED and the sanction period, when set, not over."""
        if self.status != SupplierStatus.BLOCKED:
            return False
        return self.blocked_until is None or self.blocked_until >= (on or timezone.localdate())

    def ensure_can_contract(self) -> None:
        if self.is_blocked():
            until = (
                gettext(" until {value0}").format(value0=format_date(self.blocked_until))
                if self.blocked_until
                else ""
            )
            raise ValidationError(
                gettext("{value0} is blocked{value1} and cannot receive new contracts or awards.").format(
                    value0=self.legal_name, value1=until
                )
            )

    def save(self, *args: Any, **kwargs) -> None:
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.legal_name


class ContractStatus(models.TextChoices):
    # Lifecycle only; the renewal decision is a separate axis (ContractRenewalDecision).
    NORMAL = "NORMAL", gettext_lazy("Active")
    SUSPENDED = "SUSPENDED", gettext_lazy("Suspended")
    # Closed means formally closed with the final report, not merely past the end date.
    CLOSED = "CLOSED", pgettext_lazy("contract status", "Closed")


# Effective status, derived and never stored: an active contract past its end date is no longer
# active, but it stays open until it is formally closed with the final report. Extending the term
# brings it back to active; suspended contracts keep their status.
CONTRACT_EXPIRED_STATUS = "EXPIRED"
CONTRACT_EFFECTIVE_STATUSES = [
    (ContractStatus.NORMAL, ContractStatus.NORMAL.label),
    (CONTRACT_EXPIRED_STATUS, gettext_lazy("Expired, closure pending")),
    (ContractStatus.SUSPENDED, ContractStatus.SUSPENDED.label),
    (ContractStatus.CLOSED, ContractStatus.CLOSED.label),
]


def contract_expired_q(today) -> models.Q:
    return models.Q(status=ContractStatus.NORMAL, current_end_date__lt=today)


def contract_effective_status(today) -> models.Case:
    return models.Case(
        models.When(contract_expired_q(today), then=models.Value(CONTRACT_EXPIRED_STATUS)),
        default=models.F("status"),
        output_field=models.CharField(),
    )


class ContractRenewalDecision(models.TextChoices):
    UNDECIDED = "UNDECIDED", gettext_lazy("Not decided")
    RENEW = "RENEW", gettext_lazy("Renew")
    # Both "not renewing" kinds: replaced by a new procurement, or simply ending.
    NEW_PROCUREMENT = "NEW_PROCUREMENT", gettext_lazy("Will not renew – new procurement")
    WILL_NOT_RENEW = "WILL_NOT_RENEW", gettext_lazy("Will not renew – no new procurement")


class ContractPhase(models.TextChoices):
    PLANNING = "PLANNING", gettext_lazy("Planning")
    PROCUREMENT = "PROCUREMENT", gettext_lazy("Procurement")
    EXECUTION = "EXECUTION", gettext_lazy("Execution")
    CLOSED = "CLOSED", gettext_lazy("Completed")


class RenewalState(models.TextChoices):
    ON_TRACK = "ON_TRACK", gettext_lazy("Outside renewal window")
    START = "START", gettext_lazy("Renewal decision due")
    URGENT = "URGENT", gettext_lazy("Renewal decision overdue")
    RENEWING = "RENEWING", gettext_lazy("Renewal")
    NEW_PROCUREMENT = "NEW_PROCUREMENT", gettext_lazy("Will not renew – new procurement")
    EXPIRED = "EXPIRED", gettext_lazy("Expired")
    NO_DATE = "NO_DATE", gettext_lazy("No date")
    NO_RENEWAL = "NO_RENEWAL", gettext_lazy("No renewal")


class Contract(TimeStampedUUIDModel):
    number = models.CharField(max_length=60, blank=True, verbose_name=gettext_lazy("Number"))
    year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1900), MaxValueValidator(2200)],
        verbose_name=gettext_lazy("Year"),
    )
    object = models.TextField(verbose_name=gettext_lazy("Subject matter of the contract"))
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="contracts", verbose_name=gettext_lazy("Supplier")
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="contracts",
        verbose_name=gettext_lazy("Unit"),
    )
    status = models.CharField(
        max_length=20,
        choices=ContractStatus.choices,
        default=ContractStatus.NORMAL,
        verbose_name=gettext_lazy("Status"),
    )
    renewal_decision = models.CharField(
        max_length=20,
        choices=ContractRenewalDecision.choices,
        default=ContractRenewalDecision.UNDECIDED,
        verbose_name=gettext_lazy("Renewal decision"),
    )
    renewal_evaluation = models.ForeignKey(
        "SupplierEvaluation",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="renewal_decisions",
        verbose_name=gettext_lazy("Supporting performance evaluation"),
        help_text=gettext_lazy(
            "Approved performance evaluation of this contract on which the decision is based."
        ),
    )
    phase = models.CharField(
        max_length=20,
        choices=ContractPhase.choices,
        default=ContractPhase.EXECUTION,
        verbose_name=gettext_lazy("Phase"),
    )
    procurement_process = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("Procurement process")
    )
    payment_process = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("Payment procedure")
    )
    document_url = models.URLField(blank=True, verbose_name=gettext_lazy("Document address"))
    renewal_started_at = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Start of renewal")
    )
    current_value = MoneyField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Current value"),
    )
    current_end_date = models.DateField(
        null=True, blank=True, editable=False, db_index=True, verbose_name=gettext_lazy("Current end date")
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    # Final contract report, recorded by the close action.
    final_objectives = models.TextField(
        blank=True, editable=False, verbose_name=gettext_lazy("Achievement of objectives")
    )
    final_lessons_learned = models.TextField(
        blank=True, editable=False, verbose_name=gettext_lazy("Lessons learned")
    )
    final_report_url = models.URLField(
        blank=True, editable=False, verbose_name=gettext_lazy("Final report document")
    )

    class Meta:
        verbose_name = gettext_lazy("Contract")
        verbose_name_plural = gettext_lazy("Contracts")
        ordering = ["current_end_date", "number", "year"]
        constraints = [
            models.UniqueConstraint(
                fields=["number", "year"],
                condition=~models.Q(number=""),
                name="uniq_contract_number_year",
            ),
            models.UniqueConstraint(
                fields=["number"],
                condition=models.Q(year__isnull=True) & ~models.Q(number=""),
                name="uniq_contract_number_without_year",
            ),
        ]
        indexes = [
            models.Index(fields=["unit", "current_end_date"], name="contract_unit_end_idx"),
            models.Index(fields=["status", "current_end_date"], name="contract_status_end_idx"),
        ]

    @property
    def display_number(self) -> str:
        number = self.number or gettext("No number")
        return f"{number}/{self.year}" if self.year else number

    def effective_status_on(self, today) -> str:
        if self.status == ContractStatus.NORMAL and self.current_end_date and self.current_end_date < today:
            return CONTRACT_EXPIRED_STATUS
        return self.status

    @property
    def effective_status(self) -> str:
        return self.effective_status_on(timezone.localdate())

    @property
    def effective_status_label(self) -> str:
        return str(dict(CONTRACT_EFFECTIVE_STATUSES)[self.effective_status])

    @property
    def days_to_expiry(self) -> int | None:
        if not self.current_end_date:
            return None
        return (self.current_end_date - timezone.localdate()).days

    @property
    def renewal_state(self) -> RenewalState:
        from governance.services.contracts import contract_renewal_state

        return contract_renewal_state(self)

    @property
    def value_at_risk(self) -> Decimal:
        if self.renewal_state in {
            RenewalState.START,
            RenewalState.URGENT,
            RenewalState.EXPIRED,
            RenewalState.NO_DATE,
        }:
            return self.current_value or Decimal("0")
        return Decimal("0")

    @property
    def committed_amount(self) -> Decimal:
        return net_financial_amount(self.financial_entries.all(), FinancialEntryType.COMMITMENT)

    @property
    def settled_amount(self) -> Decimal:
        return net_financial_amount(self.financial_entries.all(), FinancialEntryType.SETTLEMENT)

    @property
    def paid_amount(self) -> Decimal:
        return net_financial_amount(self.financial_entries.all(), FinancialEntryType.PAYMENT)

    @property
    def available_balance(self) -> Decimal | None:
        if self.current_value is None:
            return None
        adjustments = sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.ADJUSTMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )
        return self.current_value + adjustments - self.committed_amount

    @property
    def active_indicator_weight_total(self) -> Decimal:
        return sum((item.weight for item in self.indicators.all() if item.active), Decimal("0"))

    @property
    def is_closed(self) -> bool:
        return self.status == ContractStatus.CLOSED

    def quality_issues(self, profile=None) -> list[str]:
        profile = profile or GovernanceSettings.load()
        issues: list[str] = []
        if not self.number:
            issues.append(gettext("Contract number"))
        if not self.supplier_id:
            issues.append(gettext("supplier"))
        elif profile.require_tax_id and not self.supplier.tax_id:
            issues.append(gettext("tax identifier"))
        if not self.unit_id:
            issues.append(gettext("unit"))
        if profile.require_procurement_reference and not self.procurement_process:
            issues.append(gettext("procurement process"))
        if not self.current_end_date:
            issues.append(gettext("duration"))
        if self.current_value is None:
            issues.append(gettext("amount"))
        prefetched_assignments = getattr(self, "_prefetched_objects_cache", {}).get("assignments")
        roles = (
            {assignment.role for assignment in prefetched_assignments if assignment.is_current()}
            if prefetched_assignments is not None
            else set(self.assignments.current().values_list("role", flat=True))
        )
        if ContractAssignmentRole.MANAGER not in roles:
            issues.append(gettext("manager"))
        if profile.require_technical_reviewer and ContractAssignmentRole.INSPECTOR not in roles:
            issues.append(gettext("technical reviewer"))
        if (
            profile.require_administrative_reviewer
            and ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR not in roles
        ):
            issues.append(gettext("Administrative reviewer"))
        return issues

    def has_supplier_history(self) -> bool:
        """Payments, evaluations or monitoring tie the contract to its supplier."""
        return (
            self.financial_entries.exists()
            or self.supplier_evaluations.exists()
            or self.performance_reviews.exists()
        )

    def clean(self) -> None:
        super().clean()
        if not self._state.adding and self.supplier_id:
            stored_supplier = (
                Contract.objects.filter(pk=self.pk).values_list("supplier_id", flat=True).first()
            )
            if stored_supplier and stored_supplier != self.supplier_id and self.has_supplier_history():
                raise ValidationError(
                    {
                        "supplier": gettext(
                            "The supplier cannot change once the contract has financial entries, "
                            "evaluations or execution monitoring."
                        )
                    }
                )
        if self.renewal_decision == ContractRenewalDecision.UNDECIDED:
            self.renewal_evaluation = None
            return
        stored = (
            None
            if self._state.adding
            else Contract.objects.filter(pk=self.pk)
            .values("renewal_decision", "renewal_evaluation_id")
            .first()
        )
        if stored == {
            "renewal_decision": self.renewal_decision,
            "renewal_evaluation_id": self.renewal_evaluation_id,
        }:
            return  # Unchanged decisions (including imported or migrated ones) are not re-validated.
        settings = GovernanceSettings.load()
        days = self.days_to_expiry
        if days is not None and days > settings.start_renewal_days:
            raise ValidationError(
                {
                    "renewal_decision": gettext(
                        "The renewal decision can only be recorded from {value0} days before the end of the term."
                    ).format(value0=settings.start_renewal_days)
                }
            )
        # An ended term cannot be extended; only "will not renew" still applies.
        if days is not None and days < 0 and self.renewal_decision == ContractRenewalDecision.RENEW:
            raise ValidationError(
                {"renewal_decision": gettext("The term has ended; an expired contract cannot be renewed.")}
            )
        evaluation = self.renewal_evaluation
        today = timezone.localdate()
        # ponytail: "recent" is a fixed one-year look-back (annual evaluation cycle); make it a setting if needed.
        if (
            evaluation is None
            or evaluation.contract_id != self.pk
            or evaluation.state != EvaluationState.APPROVED
            or evaluation.period_end < today - timedelta(days=365)
        ):
            raise ValidationError(
                {
                    "renewal_evaluation": gettext(
                        "Base the decision on an approved performance evaluation of this contract "
                        "covering the last 12 months."
                    )
                }
            )

    def save(self, *args: Any, **kwargs) -> None:
        # Status is the source of truth: active and a closed phase always follow it,
        # whichever caller (form, API, import, GLPI sync) sets the status.
        self.active = self.status != ContractStatus.CLOSED
        if self.status == ContractStatus.CLOSED:
            self.phase = ContractPhase.CLOSED
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields) | {"active"}
            if self.status == ContractStatus.CLOSED:
                update_fields.add("phase")
            kwargs["update_fields"] = update_fields
        super().save(*args, **kwargs)

    def recalculate(self) -> None:
        instruments = list(self.instruments.all())
        valued = [item for item in instruments if item.value is not None]
        dated = [
            item for item in instruments if item.end_date and item.instrument_type != InstrumentType.APOSTILLE
        ]
        latest_valued = max(
            valued,
            key=lambda item: (
                item.signed_at or item.start_date or date.min,
                item.created_at,
                item.sequence,
            ),
            default=None,
        )
        self.current_value = latest_valued.value if latest_valued else None
        latest_dated = max(
            dated,
            key=lambda item: (
                item.instrument_type == InstrumentType.ADDENDUM,
                item.sequence,
                item.signed_at or item.start_date or date.min,
                item.created_at,
            ),
            default=None,
        )
        previous_end_date = self.current_end_date
        self.current_end_date = latest_dated.end_date if latest_dated else None
        # An extended term opens a new renewal cycle: the previous decision no longer applies.
        extended = bool(
            previous_end_date and self.current_end_date and self.current_end_date > previous_end_date
        )
        if extended:
            self.renewal_decision = ContractRenewalDecision.UNDECIDED
            self.renewal_evaluation = None
            self.renewal_started_at = None
        # A contract resulting from procurement lots follows its signature: awaiting it, then executing.
        if self.phase != ContractPhase.CLOSED and self.procurement_lots.exists():
            signed = any(
                item.instrument_type == InstrumentType.ORIGINAL and item.signed_at for item in instruments
            )
            self.phase = ContractPhase.EXECUTION if signed else ContractPhase.PROCUREMENT
        self.save(
            update_fields=["current_value", "current_end_date", "phase", "updated_at"]
            + (["renewal_decision", "renewal_evaluation", "renewal_started_at"] if extended else [])
        )

    def __str__(self) -> str:
        return f"{self.display_number} — {self.supplier.legal_name}"


class ContractAssignmentRole(models.TextChoices):
    MANAGER = "MANAGER", gettext_lazy("Manager")
    INSPECTOR = "INSPECTOR", gettext_lazy("Technical reviewer")
    ADMINISTRATIVE_INSPECTOR = "ADMINISTRATIVE_INSPECTOR", gettext_lazy("Administrative reviewer")
    SUBSTITUTE_INSPECTOR = "SUBSTITUTE_INSPECTOR", gettext_lazy("Alternate reviewer")


class ContractAssignmentQuerySet(models.QuerySet):
    def current(self, on=None):
        today = on or timezone.localdate()
        return self.filter(active=True).filter(
            models.Q(starts_on__isnull=True) | models.Q(starts_on__lte=today),
            models.Q(ends_on__isnull=True) | models.Q(ends_on__gte=today),
        )


class ContractAssignment(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="assignments", verbose_name=gettext_lazy("Contract")
    )
    role = models.CharField(
        max_length=24, choices=ContractAssignmentRole.choices, verbose_name=gettext_lazy("Role")
    )
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    registration = models.CharField(max_length=80, blank=True, verbose_name=gettext_lazy("Registration"))
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_assignments",
        verbose_name=gettext_lazy("User"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    act_reference = models.CharField(max_length=80, blank=True, verbose_name=gettext_lazy("Designation act"))
    starts_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Starts on"))
    ends_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Ends on"))

    objects = ContractAssignmentQuerySet.as_manager()

    def is_current(self, on=None) -> bool:
        today = on or timezone.localdate()
        return (
            self.active
            and (not self.starts_on or self.starts_on <= today)
            and (not self.ends_on or self.ends_on >= today)
        )

    class Meta:
        verbose_name = gettext_lazy("Contract assignment")
        verbose_name_plural = gettext_lazy("Contract assignments")
        ordering = ["contract", "role", "name"]
        constraints = [
            models.UniqueConstraint(fields=["contract", "role", "name"], name="uniq_contract_role_person")
        ]

    def clean(self) -> None:
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": gettext("The end date cannot precede the start date.")})


class InstrumentType(models.TextChoices):
    ORIGINAL = "ORIGINAL", gettext_lazy("Original contract")
    ADDENDUM = "ADDENDUM", gettext_lazy("Addendum")
    APOSTILLE = "APOSTILLE", gettext_lazy("Administrative change")


class ContractInstrument(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="instruments", verbose_name=gettext_lazy("Contract")
    )
    instrument_type = models.CharField(
        max_length=12, choices=InstrumentType.choices, verbose_name=gettext_lazy("Instrument type")
    )
    sequence = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Sequence"))
    identifier = models.CharField(max_length=100, blank=True, verbose_name=gettext_lazy("Identifier"))
    start_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Start date"))
    end_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("End date"))
    value = MoneyField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Amount")
    )
    signed_at = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Date of signature"))
    document_url = models.URLField(blank=True, verbose_name=gettext_lazy("Document address"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Contract instrument")
        verbose_name_plural = gettext_lazy("Contract instruments")
        ordering = ["contract", "sequence", "signed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "instrument_type", "sequence"], name="uniq_contract_instrument_seq"
            )
        ]

    def clean(self) -> None:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": gettext("The end date cannot precede the initial date.")})
        if self.instrument_type == InstrumentType.ORIGINAL and self.sequence != 0:
            raise ValidationError({"sequence": gettext("The original contract must have a zero sequence.")})

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.get_instrument_type_display()} {self.sequence or ''}".strip()


class FinancialEntryType(models.TextChoices):
    COMMITMENT = "COMMITMENT", gettext_lazy("Commitment")
    SETTLEMENT = "SETTLEMENT", gettext_lazy("Recognized obligation")
    PAYMENT = "PAYMENT", gettext_lazy("Payment")
    ADJUSTMENT = "ADJUSTMENT", gettext_lazy("Adjustment")
    REVERSAL = "REVERSAL", gettext_lazy("Reversal")


def net_financial_amount(entries, entry_type) -> Decimal:
    """Total of ``entry_type`` entries minus their reversals."""
    gross = entries.filter(entry_type=entry_type).aggregate(total=models.Sum("amount"))
    reversed_total = entries.filter(
        entry_type=FinancialEntryType.REVERSAL, reversal_of__entry_type=entry_type
    ).aggregate(total=models.Sum("amount"))
    return (gross["total"] or Decimal("0")) - (reversed_total["total"] or Decimal("0"))


class FinancialEntry(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="financial_entries",
        verbose_name=gettext_lazy("Contract"),
    )
    # Direct expenses, without a contract, name their supplier and what was bought.
    supplier = models.ForeignKey(
        "Supplier",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="direct_financial_entries",
        verbose_name=gettext_lazy("Supplier"),
        help_text=gettext_lazy("Expenses without a contract only."),
    )
    description = models.CharField(max_length=220, blank=True, verbose_name=gettext_lazy("Description"))
    entry_type = models.CharField(
        max_length=12, choices=FinancialEntryType.choices, verbose_name=gettext_lazy("Entry type")
    )
    reference = models.CharField(max_length=100, verbose_name=gettext_lazy("Reference"))
    occurred_on = models.DateField(verbose_name=gettext_lazy("Date of occurrence"))
    amount = MoneyField(max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Amount"))
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Fiscal year"))
    process_reference = models.CharField(
        max_length=100, blank=True, verbose_name=gettext_lazy("Case reference")
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    reversal_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversals",
        verbose_name=gettext_lazy("Entry to reverse"),
        help_text=gettext_lazy("For a reversal, select the original entry and enter a positive amount."),
    )
    budget_item = models.ForeignKey(
        "PlanningBudgetItem",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="financial_entries",
        verbose_name=gettext_lazy("Plan budget item"),
        help_text=gettext_lazy(
            "Annual budget of the plan action that this entry charges. A reversal follows its original entry."
        ),
    )
    appropriation = models.ForeignKey(
        "BudgetAppropriation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="financial_entries",
        verbose_name=gettext_lazy("Appropriation"),
        help_text=gettext_lazy(
            "Authorized credit that this entry charges. It follows the plan budget item when the item has one."
        ),
    )
    accrual_period = models.DateField(
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Accrual month"),
        help_text=gettext_lazy(
            "Recognized obligations only: month in which the service or goods were delivered. "
            "Defaults to the monitored period or the date of occurrence."
        ),
    )
    performance_review = models.ForeignKey(
        "ContractPerformanceReview",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="financial_entries",
        verbose_name=gettext_lazy("Execution monitoring"),
        help_text=gettext_lazy(
            "Recognized obligations only: the approved monitoring that accepted the delivery."
        ),
    )

    class Meta:
        verbose_name = gettext_lazy("Financial entry")
        verbose_name_plural = gettext_lazy("Financial entries")
        ordering = ["-occurred_on", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "entry_type", "reference"], name="uniq_financial_reference"
            ),
            models.UniqueConstraint(
                fields=["supplier", "entry_type", "reference"],
                condition=models.Q(contract__isnull=True),
                name="uniq_direct_financial_reference",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(contract__isnull=False, supplier__isnull=True)
                    | models.Q(contract__isnull=True, supplier__isnull=False, appropriation__isnull=False)
                ),
                name="financial_entry_contract_or_direct",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(entry_type="REVERSAL", reversal_of__isnull=False)
                    | (~models.Q(entry_type="REVERSAL") & models.Q(reversal_of__isnull=True))
                ),
                name="financial_reversal_has_source",
            ),
        ]

    def _peers(self):
        """Other entries of the same payee: the contract, or the supplier and appropriation of a direct expense."""
        others = type(self).objects.exclude(pk=self.pk)
        if self.contract_id:
            return others.filter(contract_id=self.contract_id)
        return others.filter(
            contract__isnull=True, supplier_id=self.supplier_id, appropriation_id=self.appropriation_id
        )

    def _order_error(self, current=None):
        """Message if replacing this stored entry by ``current`` (None: deleting it) breaks the order.

        Commitments cover recognized obligations, which cover payments, on the payee and on the budget item.
        """
        following = {
            FinancialEntryType.COMMITMENT: FinancialEntryType.SETTLEMENT,
            FinancialEntryType.SETTLEMENT: FinancialEntryType.PAYMENT,
        }.get(self.entry_type)
        if following is None or (current is not None and current.amount is None):
            return None
        payee_fields = ("contract_id", "supplier_id", "appropriation_id")
        same_payee = current is not None and all(
            getattr(self, field) == getattr(current, field) for field in payee_fields
        )
        same_item = same_payee and self.budget_item_id == current.budget_item_id
        if same_item and current.entry_type == self.entry_type and current.amount >= self.amount:
            return None
        others = self._peers()
        scopes = [(others, same_payee)]
        if self.budget_item_id:
            item = current_budget_item(self.budget_item)
            scopes.append((others.filter(budget_item__in=budget_item_lineage(item)), same_item))
        for scope, counts in scopes:
            kept = current.amount if counts and current.entry_type == self.entry_type else Decimal("0")
            added = current.amount if counts and current.entry_type == following else Decimal("0")
            if (
                net_financial_amount(scope, self.entry_type) + kept
                < net_financial_amount(scope, following) + added
            ):
                return gettext(
                    "The change would leave less committed than recognized, or less recognized than paid. "
                    "Reverse the later entries first."
                )
        return None

    def _restored_error(self):
        """Message if this stored entry, now that less of it is reversed, breaks the ledger order or a limit.

        Runs on the ledger left after one of its reversals shrank, moved or was deleted, so the original
        passes the same checks as a new entry of its amount: order, credit, plan item and procurement
        limits, the accepted amount of its monitoring, a closed contract and a blocked supplier.
        """
        try:
            if self.entry_type == FinancialEntryType.COMMITMENT:
                if self.contract_id and self.contract.status == ContractStatus.CLOSED:
                    raise ValidationError(
                        gettext(
                            "A closed contract only takes recognized obligations, payments and reversals. "
                            "Reopen it to commit more."
                        )
                    )
                if not self.contract_id:
                    self.supplier.ensure_can_contract()
            if self.budget_item_id or not self.contract_id:
                self._clean_charges()
            elif (
                self.entry_type == FinancialEntryType.COMMITMENT
                and self.appropriation_id
                and self.appropriation.committed() > self.appropriation.authorized()
            ):
                raise ValidationError(
                    gettext(
                        "The commitment exceeds the available credit of the appropriation. Available: {value0}."
                    ).format(value0=format_money(Decimal("0")))
                )
            self._clean_accrual()
        except ValidationError as exc:
            return " ".join(exc.messages)
        preceding = {
            FinancialEntryType.SETTLEMENT: FinancialEntryType.COMMITMENT,
            FinancialEntryType.PAYMENT: FinancialEntryType.SETTLEMENT,
        }.get(self.entry_type)
        if preceding is None:
            return None
        payee = self._peers() | type(self).objects.filter(pk=self.pk)
        scopes = [payee]
        if self.budget_item_id:
            scopes.append(
                payee.filter(budget_item__in=budget_item_lineage(current_budget_item(self.budget_item)))
            )
        if any(
            net_financial_amount(scope, self.entry_type) > net_financial_amount(scope, preceding)
            for scope in scopes
        ):
            return gettext(
                "The change would leave less committed than recognized, or less recognized than paid. "
                "Reverse the later entries first."
            )
        return None

    def clean(self) -> None:
        super().clean()
        # Legacy adjustments retain their balance effect; reversals identify their original entry.
        if self.amount is not None and (
            self.amount == 0 if self.entry_type == FinancialEntryType.ADJUSTMENT else self.amount <= 0
        ):
            raise ValidationError(
                {
                    "amount": gettext(
                        "Enter a positive amount. To reverse an entry, choose Reversal and its original entry."
                    )
                    if self.entry_type != FinancialEntryType.ADJUSTMENT
                    else gettext("An adjustment cannot be zero.")
                }
            )
        if self.entry_type == FinancialEntryType.REVERSAL:
            original = (
                type(self).objects.filter(pk=self.reversal_of_id).first() if self.reversal_of_id else None
            )
            if (
                original is None
                or original.pk == self.pk
                or original.entry_type
                not in {
                    FinancialEntryType.COMMITMENT,
                    FinancialEntryType.SETTLEMENT,
                    FinancialEntryType.PAYMENT,
                }
            ):
                raise ValidationError(
                    {
                        "reversal_of": gettext(
                            "Select an original commitment, recognized obligation or payment."
                        )
                    }
                )
            if original.contract_id != self.contract_id:
                raise ValidationError(
                    {"reversal_of": gettext("The original entry must belong to this contract.")}
                )
            reversed_amount = original.reversals.exclude(pk=self.pk).aggregate(total=models.Sum("amount"))[
                "total"
            ] or Decimal("0")
            if self.amount is not None and self.amount > original.amount - reversed_amount:
                raise ValidationError(
                    {"amount": gettext("The reversal exceeds the remaining amount of the original entry.")}
                )
            # A reversal charges what its original entry charged, for the same payee and month.
            self.budget_item_id = original.budget_item_id
            self.appropriation_id = original.appropriation_id
            self.supplier_id = original.supplier_id
            self.accrual_period = original.accrual_period
            self.performance_review_id = original.performance_review_id
            # Cancelling an earlier year's commitment reduces that year, not the year of the cancellation.
            self.fiscal_year = original.fiscal_year
            self.description = self.description or original.description
            # Commitment covers recognized obligations, which cover payments: a reversal keeps that order.
            following = {
                FinancialEntryType.COMMITMENT: FinancialEntryType.SETTLEMENT,
                FinancialEntryType.SETTLEMENT: FinancialEntryType.PAYMENT,
            }.get(original.entry_type)
            if self.amount is not None and following:
                others = self._peers()
                # The order holds on the payee and on the budget item it charges, across plan revisions.
                scopes = (
                    [
                        others,
                        others.filter(
                            budget_item__in=budget_item_lineage(current_budget_item(original.budget_item))
                        ),
                    ]
                    if self.budget_item_id
                    else [others]
                )
                if any(
                    net_financial_amount(scope, original.entry_type) - self.amount
                    < net_financial_amount(scope, following)
                    for scope in scopes
                ):
                    raise ValidationError(
                        {
                            "amount": gettext(
                                "The reversal would leave less committed than recognized, "
                                "or less recognized than paid. Reverse the later entries first."
                            )
                        }
                    )
        elif self.reversal_of_id:
            raise ValidationError({"reversal_of": gettext("Only a reversal can refer to an original entry.")})
        if not self._state.adding and self.reversals.exists():
            previous = type(self).objects.get(pk=self.pk)
            if any(
                getattr(previous, field) != getattr(self, field)
                for field in (
                    "contract_id",
                    "entry_type",
                    "amount",
                    "budget_item_id",
                    "appropriation_id",
                    "supplier_id",
                    "fiscal_year",
                    "accrual_period",
                    "performance_review_id",
                )
            ):
                raise ValidationError(
                    gettext(
                        "An entry with reversals cannot change its contract, type, amount, budget item, "
                        "fiscal year or accrual month."
                    )
                )
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).first()
            message = previous and previous._order_error(self)
            if message:
                raise ValidationError({"amount": message})
        if self.entry_type != FinancialEntryType.REVERSAL:
            self._clean_charges()
            self._clean_accrual()

    def _clean_accrual(self) -> None:
        """A recognized obligation records its accrual month and, optionally, the monitoring that accepted it."""
        if self.entry_type != FinancialEntryType.SETTLEMENT:
            self.accrual_period = None
            self.performance_review_id = None
            return
        review = self.performance_review if self.performance_review_id else None
        if review is not None:
            if review.contract_id != self.contract_id:
                raise ValidationError(
                    {"performance_review": gettext("Select a monitoring of this contract.")}
                )
            if review.state != MeasurementState.APPROVED:
                raise ValidationError(
                    {
                        "performance_review": gettext(
                            "Only an approved monitoring supports a recognized obligation."
                        )
                    }
                )
        basis = self.accrual_period or (review.period_end if review else self.occurred_on)
        if basis:
            self.accrual_period = basis.replace(day=1)
        if review is not None and self.amount is not None:
            recognized = net_financial_amount(
                type(self).objects.filter(performance_review=review).exclude(pk=self.pk),
                FinancialEntryType.SETTLEMENT,
            )
            if recognized + self.amount > review.accepted_amount:
                raise ValidationError(
                    {
                        "amount": gettext(
                            "The amount exceeds what the monitoring accepted. Available: {value0}."
                        ).format(value0=format_money(max(review.accepted_amount - recognized, Decimal("0"))))
                    }
                )

    def _adds_commitment(self) -> bool:
        """New, moved onto this contract, supplier or type, or raised: anything but keeping or shrinking it."""
        before = (
            None
            if self._state.adding
            else type(self)
            .objects.filter(pk=self.pk)
            .values("contract_id", "supplier_id", "entry_type", "amount")
            .first()
        )
        return (
            before is None
            or before["contract_id"] != self.contract_id
            or before["supplier_id"] != self.supplier_id
            or before["entry_type"] != self.entry_type
            or self.amount is None
            or self.amount > before["amount"]
        )

    def _clean_charges(self) -> None:
        """Charge commitments, obligations and payments to the plan budget and the appropriation."""
        from governance.services.contracts import (
            contract_budget_items,
            procurement_projection,
            projected_amount,
            uncovered_committed,
        )

        if (
            self.contract_id
            and self.entry_type in {FinancialEntryType.COMMITMENT, FinancialEntryType.ADJUSTMENT}
            and self.contract.status == ContractStatus.CLOSED
            and self._adds_commitment()
        ):
            raise ValidationError(
                {
                    "entry_type": gettext(
                        "A closed contract only takes recognized obligations, payments and reversals. "
                        "Reopen it to commit more."
                    )
                }
            )
        if self.entry_type == FinancialEntryType.ADJUSTMENT:
            if not self.contract_id:
                raise ValidationError(
                    {"entry_type": gettext("An adjustment changes a contract balance; choose a contract.")}
                )
            if self.budget_item_id or self.appropriation_id:
                raise ValidationError(
                    {"budget_item": gettext("An adjustment changes the contract balance, not a plan budget.")}
                )
            return
        if not self.contract_id:
            errors = {}
            if not self.supplier_id:
                errors["supplier"] = gettext("Select the supplier of an expense without a contract.")
            if not self.description.strip():
                errors["description"] = gettext("Describe the expense.")
            if not self.appropriation_id and not self.budget_item_id:
                errors["appropriation"] = gettext("Select the appropriation that this expense charges.")
            if errors:
                raise ValidationError(errors)
            # A commitment without a contract is a purchase: a blocked supplier cannot receive a new or
            # larger one, nor one moved onto it.
            if self.entry_type == FinancialEntryType.COMMITMENT and self._adds_commitment():
                try:
                    self.supplier.ensure_can_contract()
                except ValidationError as exc:
                    raise ValidationError({"supplier": exc.messages}) from exc
        elif self.supplier_id:
            raise ValidationError(
                {"supplier": gettext("A contract entry takes its supplier from the contract.")}
            )
        if not self.fiscal_year:
            return
        previous = None if self._state.adding else type(self).objects.filter(pk=self.pk).first()
        unchanged = previous is not None and previous.budget_item_id == self.budget_item_id
        item = None
        if self.contract_id:
            eligible = contract_budget_items(self.contract, self.fiscal_year)
        else:
            eligible = PlanningBudgetItem.objects.filter(
                fiscal_year=self.fiscal_year, plan_revision__state="APPROVED", action__isnull=False
            ).exclude(plan_revision__plan__kind="STRATEGIC")
        if self.budget_item_id:
            if not unchanged and not eligible.filter(pk=self.budget_item_id).exists():
                raise ValidationError(
                    {
                        "budget_item": gettext(
                            "Select a budget item in force, for this fiscal year, of an action served by the contract."
                        )
                        if self.contract_id
                        else gettext("Select a budget item in force for this fiscal year.")
                    }
                )
            item = current_budget_item(self.budget_item)
            if item.fiscal_year != self.fiscal_year:
                raise ValidationError(
                    {"budget_item": gettext("Select a budget item of the entry's fiscal year.")}
                )
            # An edit that keeps the item and appropriation stays where it was charged, even when a later
            # revision of the item names another appropriation: its reversals remain on the original one.
            kept = unchanged and previous.appropriation_id == self.appropriation_id
            if item.appropriation_id and not kept:
                if (
                    self.appropriation_id
                    and self.appropriation_id != item.appropriation_id
                    and not (previous is not None and previous.appropriation_id == self.appropriation_id)
                ):
                    raise ValidationError(
                        {"appropriation": gettext("The plan budget item charges another appropriation.")}
                    )
                self.appropriation_id = item.appropriation_id
        elif self.contract_id and eligible.exists():
            # ponytail: contracts not linked to any plan action stay free; add a setting to require the link.
            raise ValidationError(
                {"budget_item": gettext("Select the plan budget item that this entry charges.")}
            )
        appropriation = (
            BudgetAppropriation.objects.filter(pk=self.appropriation_id).first()
            if self.appropriation_id
            else None
        )
        if appropriation is not None and appropriation.fiscal_year != self.fiscal_year:
            raise ValidationError(
                {"appropriation": gettext("Select an appropriation of the entry's fiscal year.")}
            )
        # A contract entry chooses among its unit's appropriations; a plan budget item may name another.
        if (
            appropriation is not None
            and self.contract_id
            and not (item is not None and item.appropriation_id)
            and appropriation.unit_id != self.contract.unit_id
            and not (previous is not None and previous.appropriation_id == appropriation.pk)
        ):
            raise ValidationError(
                {"appropriation": gettext("Select an appropriation of the contract's unit.")}
            )
        if not self.contract_id and appropriation is None:
            raise ValidationError(
                {"appropriation": gettext("Select the appropriation that this expense charges.")}
            )
        if self.amount is None:
            return
        if self.entry_type == FinancialEntryType.COMMITMENT:
            if appropriation is not None:
                committed = appropriation.committed(exclude=self.pk)
                authorized = appropriation.authorized()
                if committed + self.amount > authorized:
                    raise ValidationError(
                        {
                            "amount": gettext(
                                "The commitment exceeds the available credit of the appropriation. Available: {value0}."
                            ).format(value0=format_money(max(authorized - committed, Decimal("0"))))
                        }
                    )
            if item is None:
                return
            others = type(self).objects.filter(budget_item__in=budget_item_lineage(item)).exclude(pk=self.pk)
            committed = net_financial_amount(others, FinancialEntryType.COMMITMENT)
            if committed + self.amount > item.planned_amount:
                raise ValidationError(
                    {
                        "amount": gettext(
                            "The commitment exceeds the annual limit of the plan budget item. Available: {value0}."
                        ).format(value0=format_money(max(item.planned_amount - committed, Decimal("0"))))
                    }
                )
            # A contract awarded by a procurement commits within the disbursement it projected on the item.
            projection = procurement_projection(self.contract, item) if self.contract_id else None
            if projection is None:
                # Other commitments share what procurements past supplier selection have not projected.
                reserved = projected_amount(item) + uncovered_committed(item, exclude=self.pk)
                if reserved + self.amount > item.planned_amount:
                    raise ValidationError(
                        {
                            "amount": gettext(
                                "The commitment exceeds what the plan budget item has left after procurements "
                                "in supplier selection or contracted. Available: {value0}."
                            ).format(value0=format_money(max(item.planned_amount - reserved, Decimal("0"))))
                        }
                    )
            else:
                projected, contracts = projection
                shared = net_financial_amount(
                    others.filter(contract_id__in=contracts), FinancialEntryType.COMMITMENT
                )
                if shared + self.amount > projected:
                    raise ValidationError(
                        {
                            "amount": gettext(
                                "The commitment exceeds what the contract's procurement projected on this budget "
                                "item. Available: {value0}."
                            ).format(value0=format_money(max(projected - shared, Decimal("0"))))
                        }
                    )
            return
        # Contract entries without a plan budget item keep the legacy freedom; the rest follow the order.
        if item is None and self.contract_id:
            return
        # A recognized obligation needs a commitment, and a payment an obligation, on the same item and payee.
        preceding = {
            FinancialEntryType.SETTLEMENT: FinancialEntryType.COMMITMENT,
            FinancialEntryType.PAYMENT: FinancialEntryType.SETTLEMENT,
        }[self.entry_type]
        own = self._peers()
        if item is not None:
            own = own.filter(budget_item__in=budget_item_lineage(item))
        if net_financial_amount(own, self.entry_type) + self.amount > net_financial_amount(own, preceding):
            raise ValidationError(
                {
                    "amount": gettext(
                        "The amount exceeds what this contract has committed on the budget item."
                    )
                    if preceding == FinancialEntryType.COMMITMENT and self.contract_id
                    else gettext("The payment exceeds what this contract has recognized on the budget item.")
                    if self.contract_id
                    else gettext("The amount exceeds what this expense has committed.")
                    if preceding == FinancialEntryType.COMMITMENT
                    else gettext("The payment exceeds what this expense has recognized.")
                }
            )

    @transaction.atomic
    def save(self, *args, **kwargs):
        previous = None if self._state.adding else type(self).objects.filter(pk=self.pk).first()
        # A reversal charges its original's contract, appropriation and item (copied in clean()): lock those.
        original = type(self).objects.filter(pk=self.reversal_of_id).first() if self.reversal_of_id else None
        contract_ids = {
            self.contract_id,
            previous and previous.contract_id,
            original and original.contract_id,
        }
        # Serialize entries and reversals on the contract, including edits to their source amounts.
        list(Contract.objects.select_for_update().filter(pk__in=contract_ids - {None}).order_by("pk"))
        appropriation_ids = {
            self.appropriation_id,
            previous and previous.appropriation_id,
            original and original.appropriation_id,
        }
        budget_item_id = original.budget_item_id if original else self.budget_item_id
        if budget_item_id:
            # Contracts sharing a plan budget item commit against its limit one at a time.
            item = current_budget_item(PlanningBudgetItem.objects.get(pk=budget_item_id))
            list(budget_item_lineage(item).select_for_update().order_by("pk"))
            appropriation_ids.add(item.appropriation_id)
        # Commitments and credit movements on an appropriation wait for each other.
        list(
            BudgetAppropriation.objects.select_for_update()
            .filter(pk__in=appropriation_ids - {None})
            .order_by("pk")
        )
        self.full_clean()
        super().save(*args, **kwargs)
        # A reversal that shrinks or moves gives part of its original back: check that on the saved ledger
        # (the atomic block undoes the save when it fails).
        if (
            previous is not None
            and previous.entry_type == FinancialEntryType.REVERSAL
            and (
                self.entry_type != FinancialEntryType.REVERSAL
                or self.reversal_of_id != previous.reversal_of_id
                or self.amount < previous.amount
            )
        ):
            message = type(self).objects.get(pk=previous.reversal_of_id)._restored_error()
            if message:
                raise ValidationError({"amount": message})

    @transaction.atomic
    def delete(self, *args, **kwargs):
        if self.contract_id:
            list(Contract.objects.select_for_update().filter(pk=self.contract_id))
        if self.appropriation_id:
            list(BudgetAppropriation.objects.select_for_update().filter(pk=self.appropriation_id))
        stored = type(self).objects.filter(pk=self.pk).first()
        if stored is not None and stored.entry_type == FinancialEntryType.REVERSAL:
            original, pk = stored.reversal_of, self.pk
            result = super().delete(*args, **kwargs)
            if original._restored_error():
                self.pk = pk  # the atomic block restores the row; keep the instance usable
                raise ValidationError(
                    gettext(
                        "Deleting this reversal would exceed the ledger order, the available credit or the plan "
                        "budget limit. Record a new entry instead."
                    )
                )
            return result
        message = stored and stored._order_error()
        if message:
            raise ValidationError(message)
        return super().delete(*args, **kwargs)

    @property
    def payee(self):
        return self.contract.supplier if self.contract_id else self.supplier

    def __str__(self):
        return f"{self.get_entry_type_display()} — {self.reference}"


class GovernanceBody(TimeStampedUUIDModel):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="governance_bodies",
        verbose_name=gettext_lazy("Unit"),
    )
    mandate = models.TextField(verbose_name=gettext_lazy("Mandate and authority"))
    chair = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="chaired_governance_bodies",
        verbose_name=gettext_lazy("Chair"),
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="governance_bodies",
        verbose_name=gettext_lazy("Members"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Governance body")
        verbose_name_plural = gettext_lazy("Governance bodies")
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_governance_body_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_governance_body_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding and self.unit_id is not None:
            previous_unit_id = type(self).objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            if previous_unit_id != self.unit_id:
                if self.governance_decisions.exclude(unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {
                            "unit": gettext(
                                "The unit cannot change as long as there are decisions of another scope."
                            )
                        }
                    )
                if self.approved_guiding_document_revisions.exclude(document__unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {
                            "unit": (
                                gettext(
                                    "The unit cannot change as long as there are revisions of documents from another scope."
                                )
                            )
                        }
                    )
        if self.chair_id and not self.chair.is_active:
            raise ValidationError({"chair": gettext("The presidency shall be assigned to an active person.")})
        if self.chair_id and not has_action_capability(
            self.chair,
            CapabilityCode.GOVERNANCE_MANAGE,
            "create" if self._state.adding else "update",
            unit_id=str(self.unit_id or ""),
        ):
            raise ValidationError(
                {"chair": gettext("The presidency must act within the scope of the instance.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


def _validate_reference(value: ReferenceValue | None, kind: str, field: str) -> None:
    if value is not None and value.kind != kind:
        raise ValidationError(
            {
                field: gettext("Select a value of type {value0}.").format(
                    value0=f"{ReferenceValueKind(kind).label}"
                )
            }
        )


class ObjectiveStatus(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    ACHIEVED = "ACHIEVED", gettext_lazy("Achieved")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class ICTStrategicObjective(TimeStampedUUIDModel):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ict_strategic_objectives",
        verbose_name=gettext_lazy("Unit"),
    )
    status = models.CharField(
        max_length=12,
        choices=ObjectiveStatus.choices,
        default=ObjectiveStatus.PLANNED,
        verbose_name=gettext_lazy("Status"),
    )
    progress_percent = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name=gettext_lazy("Progress (%)"),
    )
    last_monitoring_period = models.ForeignKey(
        "PlanningMonitoringPeriod",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="consolidated_objectives",
        editable=False,
        verbose_name=gettext_lazy("Last monitoring period"),
    )

    class Meta:
        verbose_name = gettext_lazy("IT strategic objective")
        verbose_name_plural = gettext_lazy("IT strategic objectives")
        ordering = ["status", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_ict_objective_unit_code",
            ),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_ict_objective_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A goal achieved must be at 100%.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.only("code", "unit_id").get(pk=self.pk)
            if previous.code != self.code or previous.unit_id != self.unit_id:
                raise ValidationError(gettext("The code and scope of the objective are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def _resolved_definition(self):
        if getattr(self, "_definition_resolved", False):
            return getattr(self, "resolved_definition", None)
        today = timezone.localdate()
        definitions = self.versions.select_related("owner", "plan_revision__plan__cycle").prefetch_related(
            "services", "processes"
        )
        active = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                start_date__lte=today,
                target_date__gte=today,
            )
            .order_by("-start_date", "-plan_revision__approved_at")
            .first()
        )
        if active:
            return active
        ended = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                target_date__lt=today,
            )
            .order_by("-target_date", "-plan_revision__approved_at")
            .first()
        )
        if ended:
            return ended
        return (
            definitions.filter(
                plan_revision__state="APPROVED",
                start_date__gt=today,
            )
            .order_by("start_date", "plan_revision__approved_at")
            .first()
        )

    @property
    def title(self) -> str:
        definition = self._resolved_definition()
        return definition.title if definition else self.code

    @property
    def description(self) -> str:
        definition = self._resolved_definition()
        return definition.description if definition else ""

    @property
    def target_description(self) -> str:
        definition = self._resolved_definition()
        return definition.target_description if definition else ""

    @property
    def start_date(self):
        definition = self._resolved_definition()
        return definition.start_date if definition else None

    @property
    def target_date(self):
        definition = self._resolved_definition()
        return definition.target_date if definition else None

    @property
    def owner(self):
        definition = self._resolved_definition()
        return definition.owner if definition else None

    @property
    def owner_id(self):
        definition = self._resolved_definition()
        return definition.owner_id if definition else None

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.target_date
            and self.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
            and self.target_date < timezone.localdate()
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class DecisionStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Pending")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In implementation")
    IMPLEMENTED = "IMPLEMENTED", gettext_lazy("Implemented")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class GovernanceDecision(TimeStampedUUIDModel):
    reference = models.CharField(max_length=60, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="decisions",
        verbose_name=gettext_lazy("Unit"),
    )
    decision_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="governance_decisions",
        verbose_name=gettext_lazy("Decision-making body"),
    )
    decided_on = models.DateField(verbose_name=gettext_lazy("Date of decision"))
    decision = models.TextField(verbose_name=gettext_lazy("Decision"))
    rationale = models.TextField(verbose_name=gettext_lazy("Reason"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_governance_decisions",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit"))
    status = models.CharField(
        max_length=16,
        choices=DecisionStatus.choices,
        default=DecisionStatus.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="governance_decisions",
        verbose_name=gettext_lazy("Objective"),
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    status_note = models.TextField(blank=True, verbose_name=gettext_lazy("Status note"))

    class Meta:
        verbose_name = gettext_lazy("Governance decision")
        verbose_name_plural = gettext_lazy("Governance decisions")
        ordering = ["-decided_on", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "reference"], name="uniq_decision_unit_reference")
        ]

    def clean(self) -> None:
        self.reference = self.reference.strip().upper()
        if not self._state.adding:
            previous_status = type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if (
                previous_status in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
                and self.status != previous_status
            ):
                raise ValidationError(
                    {"status": gettext("Implemented or cancelled decisions are closed records.")}
                )
        if self.decision_body_id:
            if not self.decision_body.active:
                previous_body_id = (
                    type(self).objects.filter(pk=self.pk).values_list("decision_body_id", flat=True).first()
                    if not self._state.adding
                    else None
                )
                if previous_body_id != self.decision_body_id:
                    raise ValidationError({"decision_body": gettext("Select an active decision instance.")})
            if self.decision_body.unit_id not in {None, self.unit_id}:
                raise ValidationError(
                    {
                        "decision_body": (
                            gettext("The decision-making body shall be organizational or of the same unit.")
                        )
                    }
                )
        if self.objective_id and self.objective.unit_id not in {None, self.unit_id}:
            raise ValidationError(
                {
                    "objective": gettext(
                        "The decision and objective must belong to the same unit or organizational scope."
                    )
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.reference = self.reference.strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date
            and self.due_date < timezone.localdate()
            and self.status not in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
        )

    def __str__(self) -> str:
        return f"{self.reference} — {self.title}"


class PlanningMode(models.TextChoices):
    SEPARATE = "SEPARATE", gettext_lazy("IT strategic plan and separate IT tactical plan")
    CONSOLIDATED = "CONSOLIDATED", gettext_lazy("consolidated strategic/tactical IT plan")


class PlanningScope(models.TextChoices):
    INSTITUTIONAL = "INSTITUTIONAL", gettext_lazy("Organizational")
    SELECTED_UNITS = "SELECTED_UNITS", gettext_lazy("Selected units")


class MonitoringCadence(models.TextChoices):
    MONTHLY = "MONTHLY", gettext_lazy("Monthly")
    BIMONTHLY = "BIMONTHLY", gettext_lazy("Bimonthly")
    QUARTERLY = "QUARTERLY", gettext_lazy("Quarterly")
    SEMIANNUAL = "SEMIANNUAL", gettext_lazy("Semiannual")
    ANNUAL = "ANNUAL", gettext_lazy("Annual")


class PlanningVisibility(models.TextChoices):
    PUBLIC = "PUBLIC", gettext_lazy("Public")
    INTERNAL = "INTERNAL", gettext_lazy("Internal")
    RESTRICTED = "RESTRICTED", gettext_lazy("Restricted")


class KeyResultAmbition(models.TextChoices):
    COMMITTED = "COMMITTED", gettext_lazy("Committed (100%)")
    ASPIRATIONAL = "ASPIRATIONAL", gettext_lazy("Aspirational (70%)")


class ICTPlanKind(models.TextChoices):
    STRATEGIC = "STRATEGIC", gettext_lazy("IT strategic plan")
    TACTICAL = "TACTICAL", gettext_lazy("IT tactical plan")
    CONSOLIDATED = "CONSOLIDATED", gettext_lazy("consolidated strategic/tactical IT plan")


class PlanningTemplate(TimeStampedUUIDModel):
    require_solution_appraisal = models.BooleanField(
        gettext_lazy("Require a documented solution choice"), default=True, editable=False
    )
    require_resource_envelopes = models.BooleanField(
        gettext_lazy("Require annual budget and capacity limits"), default=False
    )
    code = models.CharField(max_length=40, unique=True, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    is_default = models.BooleanField(default=False, verbose_name=gettext_lazy("Is default"))
    minimum_tactical_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Minimum tactical plan months")
    )
    minimum_strategic_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Minimum strategic plan months")
    )
    maximum_strategic_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Maximum strategic plan months")
    )
    maximum_review_interval_months = models.PositiveSmallIntegerField(
        default=12, verbose_name=gettext_lazy("Maximum review interval months")
    )

    class Meta:
        verbose_name = gettext_lazy("Planning template")
        verbose_name_plural = gettext_lazy("Planning templates")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="uniq_default_planning_template",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.minimum_tactical_months is not None and not self.minimum_tactical_months:
            raise ValidationError(
                {"minimum_tactical_months": gettext("The minimum duration shall be positive.")}
            )
        if self.minimum_strategic_months is not None and not self.minimum_strategic_months:
            raise ValidationError(
                {"minimum_strategic_months": gettext("The minimum duration shall be positive.")}
            )
        if (
            self.minimum_strategic_months
            and self.maximum_strategic_months is not None
            and self.maximum_strategic_months < self.minimum_strategic_months
        ):
            raise ValidationError(
                {
                    "maximum_strategic_months": gettext(
                        "The maximum duration cannot be shorter than the minimum."
                    )
                }
            )
        if not self.maximum_review_interval_months:
            raise ValidationError(
                {"maximum_review_interval_months": gettext("The review interval should be positive.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class PlanningTemplateSection(TimeStampedUUIDModel):
    template = models.ForeignKey(
        PlanningTemplate,
        on_delete=models.CASCADE,
        related_name="optional_sections",
        verbose_name=gettext_lazy("Template"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    applies_to = models.CharField(
        max_length=16,
        choices=ICTPlanKind.choices,
        null=True,
        blank=True,
        help_text=gettext_lazy("Empty applies the section to the common base of the cycle."),
        verbose_name=gettext_lazy("Applies to"),
    )
    phase = models.CharField(
        max_length=16,
        choices=[
            ("PREPARATION", gettext_lazy("Preparation")),
            ("DIAGNOSIS", gettext_lazy("Diagnosis")),
            ("STRATEGY", gettext_lazy("Strategy")),
            ("PLANNING", gettext_lazy("Planning")),
        ],
        verbose_name=gettext_lazy("Phase"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Planning template section")
        verbose_name_plural = gettext_lazy("Planning template sections")
        ordering = ["sort_order", "title"]
        constraints = [
            models.UniqueConstraint(fields=["template", "code"], name="uniq_planning_template_section_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.title


class PlanningTeamRole(models.TextChoices):
    COORDINATOR = "COORDINATOR", gettext_lazy("Coordination")
    MEMBER = "MEMBER", gettext_lazy("Member")
    COLLABORATOR = "COLLABORATOR", gettext_lazy("Collaborator")


class PlanningCycle(TimeStampedUUIDModel):
    appraisal_body = models.ForeignKey(
        "GovernanceBody",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="appraised_planning_cycles",
        verbose_name=gettext_lazy("Committee appraising the draft"),
    )
    external_decisions = models.BooleanField(
        gettext_lazy("External deliberations documented by IT"), default=True
    )
    code = models.CharField(max_length=40, unique=True, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    slug = models.SlugField(max_length=220, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    mode = models.CharField(
        max_length=16,
        choices=PlanningMode.choices,
        default=PlanningMode.SEPARATE,
        verbose_name=gettext_lazy("Modality"),
    )
    scope = models.CharField(
        max_length=20, choices=PlanningScope.choices, verbose_name=gettext_lazy("Coverage")
    )
    template = models.ForeignKey(
        PlanningTemplate,
        on_delete=models.PROTECT,
        related_name="planning_cycles",
        verbose_name=gettext_lazy("Template"),
    )
    covered_units = models.ManyToManyField(
        OrganizationUnit,
        blank=True,
        related_name="planning_cycles",
        verbose_name=gettext_lazy("Units concerned"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_cycles",
        verbose_name=gettext_lazy("Owner"),
    )
    team = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="PlanningTeamMember",
        related_name="planning_cycles",
        verbose_name=gettext_lazy("Team"),
    )
    preparation_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_preparation_cycles",
        verbose_name=gettext_lazy("Body of the work plan"),
    )
    inventory_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_inventory_cycles",
        verbose_name=gettext_lazy("Inventory body"),
    )
    final_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_final_cycles",
        verbose_name=gettext_lazy("Body of the final draft"),
    )
    monitoring_cadence = models.CharField(
        max_length=12,
        choices=MonitoringCadence.choices,
        default=MonitoringCadence.QUARTERLY,
        verbose_name=gettext_lazy("Monitoring frequency"),
    )
    monitoring_due_days = models.PositiveSmallIntegerField(
        default=15,
        validators=[MaxValueValidator(120)],
        verbose_name=gettext_lazy("Days to report after each period"),
        help_text=gettext_lazy("The monitoring report of each period is due this many days after it ends."),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_cycles",
        verbose_name=gettext_lazy("Created by"),
    )
    current_foundation = models.ForeignKey(
        "PlanningFoundationRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_cycles",
        verbose_name=gettext_lazy("Current foundation"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning cycle")
        verbose_name_plural = gettext_lazy("Planning cycles")
        ordering = ["-active", "code"]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if (
                previous
                and self.plans.exists()
                and (
                    previous.mode != self.mode
                    or previous.scope != self.scope
                    or previous.template_id != self.template_id
                )
            ):
                raise ValidationError(
                    gettext("Modality, coverage and template are immutable after initializing the plans.")
                )
        if self.current_foundation_id and self.current_foundation.cycle_id != self.pk:
            raise ValidationError(
                {"current_foundation": gettext("The current base must belong to the same cycle.")}
            )
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": gettext("The cycle manager shall be active.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.code}-{self.title}")[:200] or "planning"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningTeamMember(TimeStampedUUIDModel):
    cycle = models.ForeignKey(
        PlanningCycle,
        on_delete=models.CASCADE,
        related_name="team_memberships",
        verbose_name=gettext_lazy("Cycle"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_team_memberships",
        verbose_name=gettext_lazy("User"),
    )
    role = models.CharField(
        max_length=16, choices=PlanningTeamRole.choices, verbose_name=gettext_lazy("Role")
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_team_memberships",
        verbose_name=gettext_lazy("Unit"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning team member")
        verbose_name_plural = gettext_lazy("Planning team members")
        ordering = ["cycle", "role", "user__username"]
        constraints = [
            models.UniqueConstraint(fields=["cycle", "user"], name="uniq_planning_cycle_team_user")
        ]

    def clean(self) -> None:
        if self.user_id and not self.user.is_active:
            raise ValidationError({"user": gettext("The member shall be active.")})
        if self.unit_id and self.cycle.scope == PlanningScope.SELECTED_UNITS:
            if not self.cycle.covered_units.filter(pk=self.unit_id).exists():
                raise ValidationError({"unit": gettext("The unit must be covered by the cycle.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        foundation = (
            self.cycle.foundation_revisions.exclude(state=PlanningFoundationState.READY)
            .order_by("-revision")
            .first()
        )
        if foundation is None:
            foundation = self.cycle.current_foundation
        if foundation and foundation.state not in {
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_RETURNED,
        }:
            previous = type(self).objects.filter(pk=self.pk).first() if self.pk else None
            document_fields = ("user_id", "role", "unit_id", "active", "visibility")
            if previous is None or any(
                getattr(previous, field) != getattr(self, field) for field in document_fields
            ):
                raise ValidationError(gettext("The team can only change during the preparation of a review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · {self.user} · {self.get_role_display()}"


class PlanningFoundationState(models.TextChoices):
    PREPARATION_DRAFT = "PREPARATION_DRAFT", gettext_lazy("Preparation draft")
    PREPARATION_REVIEW = "PREPARATION_REVIEW", gettext_lazy("Work plan in deliberation")
    PREPARATION_RETURNED = "PREPARATION_RETURNED", gettext_lazy("Returned Work Plan")
    DIAGNOSIS_DRAFT = "DIAGNOSIS_DRAFT", gettext_lazy("Diagnosis in preparation")
    INVENTORY_REVIEW = "INVENTORY_REVIEW", gettext_lazy("Inventory in deliberation")
    INVENTORY_RETURNED = "INVENTORY_RETURNED", gettext_lazy("Returned Inventory")
    READY = "READY", gettext_lazy("Approved basis")


class PlanningFoundationRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("cycle_id",)
    semver_origin = "predecessor"

    PREPARATION_FIELDS = (
        "ict_mission",
        "ict_vision",
        "value_chain",
        "methodology",
        "organizational_strategies",
        "work_plan",
        "preparation_visibility",
        "work_start",
        "work_end",
    )
    DIAGNOSIS_FIELDS = (
        "previous_plan_results",
        "ict_organization",
        "execution_capacity",
        "diagnosis_visibility",
    )
    cycle = models.ForeignKey(
        PlanningCycle,
        on_delete=models.PROTECT,
        related_name="foundation_revisions",
        verbose_name=gettext_lazy("Cycle"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    predecessor = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
        verbose_name=gettext_lazy("Predecessor"),
    )
    state = models.CharField(
        max_length=24,
        choices=PlanningFoundationState.choices,
        default=PlanningFoundationState.PREPARATION_DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    ict_mission = models.TextField(blank=True, verbose_name=gettext_lazy("IT mission"))
    ict_vision = models.TextField(blank=True, verbose_name=gettext_lazy("IT vision"))
    value_chain = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational value chain and how IT services support each link."),
        verbose_name=gettext_lazy("Value chain"),
    )
    methodology = models.TextField(verbose_name=gettext_lazy("Methodology"))
    organizational_strategies = models.TextField(verbose_name=gettext_lazy("Organizational strategies"))
    work_plan = models.TextField(verbose_name=gettext_lazy("Work plan"))
    preparation_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility of the preparation"),
    )
    work_start = models.DateField(verbose_name=gettext_lazy("Start of work plan"))
    work_end = models.DateField(verbose_name=gettext_lazy("End of work plan"))
    previous_plan_results = models.TextField(
        blank=True, verbose_name=gettext_lazy("Results of the previous plan")
    )
    ict_organization = models.TextField(
        blank=True, verbose_name=gettext_lazy("Organization and capacity of ICT")
    )
    execution_capacity = models.TextField(blank=True, verbose_name=gettext_lazy("Execution capacity"))
    diagnosis_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility of diagnosis"),
    )
    preparation_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Preparation hash")
    )
    diagnosis_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Diagnosis hash")
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_planning_foundations",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_foundation_decisions",
        verbose_name=gettext_lazy("Decision recorder"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_foundations",
        verbose_name=gettext_lazy("Created by"),
    )
    preparation_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_preparation_foundations",
        verbose_name=gettext_lazy("Preparation carried from"),
    )
    inventory_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_inventory_foundations",
        verbose_name=gettext_lazy("Inventory carried from"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning foundation revision")
        verbose_name_plural = gettext_lazy("Planning foundation revisions")
        ordering = ["cycle", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["cycle", "revision"], name="uniq_planning_foundation_revision"),
            models.UniqueConstraint(
                fields=["cycle"],
                condition=models.Q(
                    state__in=[
                        PlanningFoundationState.PREPARATION_DRAFT,
                        PlanningFoundationState.PREPARATION_REVIEW,
                        PlanningFoundationState.PREPARATION_RETURNED,
                        PlanningFoundationState.DIAGNOSIS_DRAFT,
                        PlanningFoundationState.INVENTORY_REVIEW,
                        PlanningFoundationState.INVENTORY_RETURNED,
                    ]
                ),
                name="uniq_open_planning_foundation",
            ),
        ] + semver_constraints("foundation", ["cycle"])

    def clean(self) -> None:
        if self.work_end and self.work_start and self.work_end < self.work_start:
            raise ValidationError({"work_end": gettext("The task finish cannot precede its start.")})
        if self.predecessor_id:
            if self.predecessor.cycle_id != self.cycle_id:
                raise ValidationError(
                    {"predecessor": gettext("The previous version must belong to the cycle.")}
                )
            if self.predecessor.revision >= self.revision:
                raise ValidationError(
                    {"predecessor": gettext("The previous version should have a smaller number.")}
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state == PlanningFoundationState.READY:
                raise ValidationError(gettext("Passed bases are immutable."))
            if previous and previous.state in {
                PlanningFoundationState.PREPARATION_REVIEW,
                PlanningFoundationState.INVENTORY_REVIEW,
            }:
                frozen = self.PREPARATION_FIELDS + self.DIAGNOSIS_FIELDS
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(
                        gettext("The content submitted is unchangeable during deliberation.")
                    )
            if (
                previous
                and previous.state
                in {
                    PlanningFoundationState.DIAGNOSIS_DRAFT,
                    PlanningFoundationState.INVENTORY_RETURNED,
                }
                and any(getattr(previous, field) != getattr(self, field) for field in self.PREPARATION_FIELDS)
            ):
                raise ValidationError(gettext("The approved preparation is unchangeable."))
        self.full_clean(exclude=["preparation_carried_from", "inventory_carried_from"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == PlanningFoundationState.READY:
            raise ValidationError(gettext("Approved bases cannot be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · base {self.semver}"


class FoundationItemPhase(models.TextChoices):
    PREPARATION = "PREPARATION", gettext_lazy("Preparation")
    DIAGNOSIS = "DIAGNOSIS", gettext_lazy("Diagnosis")


class PlanningFoundationContent(TimeStampedUUIDModel):
    content_phase = FoundationItemPhase.PREPARATION

    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        verbose_name=gettext_lazy("Foundation"),
    )
    phase = models.CharField(
        max_length=12, choices=FoundationItemPhase.choices, editable=False, verbose_name=gettext_lazy("Phase")
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))

    class Meta:
        abstract = True
        ordering = ["sort_order", "created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.phase = self.content_phase
        foundation_state = PlanningFoundationRevision.objects.values_list("state", flat=True).get(
            pk=self.foundation_id
        )
        blocked = {
            PlanningFoundationState.PREPARATION_REVIEW,
            PlanningFoundationState.INVENTORY_REVIEW,
            PlanningFoundationState.READY,
        }
        if foundation_state in blocked:
            raise ValidationError(gettext("Content cannot change during or after deliberation."))
        if self.content_phase == FoundationItemPhase.PREPARATION and foundation_state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError(gettext("The preparation has already been approved and cannot be changed."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        foundation_state = PlanningFoundationRevision.objects.values_list("state", flat=True).get(
            pk=self.foundation_id
        )
        if foundation_state not in {
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_RETURNED,
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError(gettext("Content cannot be deleted in this state."))
        phase = self.phase or self.content_phase
        if phase == FoundationItemPhase.PREPARATION and foundation_state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError(gettext("The preparation has already been approved and cannot be deleted."))
        return super().delete(*args, **kwargs)


class PlanningReferenceDocument(PlanningFoundationContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning reference document")
        verbose_name_plural = gettext_lazy("Planning reference documents")
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_reference_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningGuidingDocument(PlanningFoundationContent):
    """Exact approved institutional-plan revision selected as planning context."""

    document_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        related_name="planning_sources",
        verbose_name=gettext_lazy("Review of the organizational document"),
    )

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning guiding document")
        verbose_name_plural = gettext_lazy("Planning guiding documents")
        constraints = [
            models.UniqueConstraint(
                fields=["foundation", "document_revision"],
                name="uniq_planning_guiding_document",
            )
        ]

    def clean(self) -> None:
        revision = self.document_revision
        if revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError({"document_revision": gettext("Select an organizational plan review.")})
        if revision.state != GuidingDocumentRevisionState.APPROVED:
            raise ValidationError({"document_revision": gettext("The organizational plan must be approved.")})
        if not GuidingDocument.objects.filter(
            pk=revision.document_id,
            current_revision_id=revision.pk,
        ).exists():
            raise ValidationError({"document_revision": gettext("Select the current organizational review.")})
        today = timezone.localdate()
        if (
            not revision.effective_from
            or revision.effective_from > today
            or (revision.effective_to and revision.effective_to < today)
        ):
            raise ValidationError({"document_revision": gettext("The organizational plan must be in place.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return str(self.document_revision)


class PlanningPrinciple(PlanningFoundationContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    source = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Origin"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning principle")
        verbose_name_plural = gettext_lazy("Planning principles")
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_principle_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class PlanningSWOTKind(models.TextChoices):
    STRENGTH = "STRENGTH", gettext_lazy("Strength")
    WEAKNESS = "WEAKNESS", gettext_lazy("Weakness")
    OPPORTUNITY = "OPPORTUNITY", gettext_lazy("Opportunity")
    THREAT = "THREAT", gettext_lazy("Threat")


class PlanningSWOTItem(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    kind = models.CharField(
        max_length=12, choices=PlanningSWOTKind.choices, verbose_name=gettext_lazy("List")
    )
    description = models.TextField(verbose_name=gettext_lazy("Description"))

    class Meta:
        verbose_name = gettext_lazy("Planning swot item")
        verbose_name_plural = gettext_lazy("Planning swot items")


class PlanningFoundationSection(PlanningFoundationContent):
    template_section = models.ForeignKey(
        PlanningTemplateSection,
        on_delete=models.PROTECT,
        related_name="foundation_contents",
        verbose_name=gettext_lazy("Model section"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    body = models.TextField(verbose_name=gettext_lazy("Content"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning foundation section")
        verbose_name_plural = gettext_lazy("Planning foundation sections")
        constraints = [
            models.UniqueConstraint(
                fields=["foundation", "template_section"],
                name="uniq_planning_foundation_section",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.content_phase = (
            FoundationItemPhase.DIAGNOSIS
            if self.template_section.phase == "DIAGNOSIS"
            else FoundationItemPhase.PREPARATION
        )
        super().save(*args, **kwargs)


class PlanningStakeholderCategory(models.TextChoices):
    GOVERNANCE = "GOVERNANCE", gettext_lazy("Senior management and governance bodies")
    BUSINESS = "BUSINESS", gettext_lazy("Business areas")
    IT = "IT", gettext_lazy("IT teams")
    CITIZEN = "CITIZEN", gettext_lazy("Citizens and service users")
    OVERSIGHT = "OVERSIGHT", gettext_lazy("Oversight and control bodies")
    PARTNER = "PARTNER", gettext_lazy("Suppliers and partners")
    OTHER = "OTHER", gettext_lazy("Other")


class PlanningStakeholderLevel(models.TextChoices):
    LOW = "LOW", gettext_lazy("Low")
    MEDIUM = "MEDIUM", gettext_lazy("Medium")
    HIGH = "HIGH", gettext_lazy("High")


class PlanningStakeholder(PlanningFoundationContent):
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    category = models.CharField(
        max_length=12, choices=PlanningStakeholderCategory.choices, verbose_name=gettext_lazy("Category")
    )
    influence = models.CharField(
        max_length=8,
        choices=PlanningStakeholderLevel.choices,
        default=PlanningStakeholderLevel.MEDIUM,
        verbose_name=gettext_lazy("Influence"),
    )
    interest = models.CharField(
        max_length=8,
        choices=PlanningStakeholderLevel.choices,
        default=PlanningStakeholderLevel.MEDIUM,
        verbose_name=gettext_lazy("Interest"),
    )
    expectations = models.TextField(verbose_name=gettext_lazy("Expectations and needs"))
    engagement = models.TextField(blank=True, verbose_name=gettext_lazy("Engagement strategy"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning stakeholder")
        verbose_name_plural = gettext_lazy("Planning stakeholders")

    def __str__(self) -> str:
        return self.name


def _maturity_field(label):
    return models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("5"))],
        verbose_name=label,
    )


class PlanningMaturityAssessment(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    dimension = models.CharField(max_length=220, verbose_name=gettext_lazy("Dimension"))
    framework = models.CharField(
        max_length=160,
        blank=True,
        help_text=gettext_lazy("Market framework or regulatory reference used in the assessment."),
        verbose_name=gettext_lazy("Reference framework"),
    )
    compliance_program = models.ForeignKey(
        "compliance.ComplianceProgram",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_maturity_assessments",
        help_text=gettext_lazy(
            "Empty levels are filled with the average maturity of the program's controls."
        ),
        verbose_name=gettext_lazy("Compliance program"),
    )
    current_level = _maturity_field(gettext_lazy("Current maturity"))
    target_level = _maturity_field(gettext_lazy("Target maturity"))
    assessed_on = models.DateField(verbose_name=gettext_lazy("Assessed on"))
    evidence = models.TextField(blank=True, verbose_name=gettext_lazy("Findings and evidence"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning maturity assessment")
        verbose_name_plural = gettext_lazy("Planning maturity assessments")

    @staticmethod
    def program_levels(program) -> dict[str, Decimal]:
        """Average control maturity of a compliance program, keyed by level field."""
        if program is None:
            return {}
        from compliance.services.dashboard import compliance_posture

        maturity = compliance_posture([program])["maturity"]
        return {
            field: Decimal(str(maturity[key])).quantize(Decimal("0.1"), ROUND_HALF_UP)
            for field, key in (("current_level", "current"), ("target_level", "target"))
            if maturity[key] is not None
        }

    def clean(self) -> None:
        # Filled on entry (forms here, the API serializer), not in save(): clones and later saves keep
        # deliberate blanks, so a cloned diagnosis hashes like its predecessor.
        program = self.compliance_program if self.compliance_program_id else None
        for field, value in self.program_levels(program).items():
            if getattr(self, field) is None:
                setattr(self, field, value)
        if self.current_level is None:
            raise ValidationError({"current_level": gettext("Record the current maturity level.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.current_level is None:
            raise ValidationError({"current_level": gettext("Record the current maturity level.")})
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.dimension


class PlanningCapabilityCondition(models.TextChoices):
    ADEQUATE = "ADEQUATE", gettext_lazy("Adequate")
    IMPROVEMENT = "IMPROVEMENT", gettext_lazy("Needs improvement")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class PlanningCapabilityCategory(models.TextChoices):
    DIGITAL_SERVICES = "DIGITAL_SERVICES", gettext_lazy("Digital services and business solutions")
    SECURITY = "SECURITY", gettext_lazy("Information security, privacy and continuity")
    INFRASTRUCTURE = "INFRASTRUCTURE", gettext_lazy("Infrastructure, platforms and operations")
    DATA = "DATA", gettext_lazy("Data governance")
    PEOPLE = "PEOPLE", gettext_lazy("People and culture")
    GOVERNANCE = "GOVERNANCE", gettext_lazy("IT governance and management")


class PlanningCapabilityAssessment(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Capability"))
    category = models.CharField(
        max_length=20, choices=PlanningCapabilityCategory.choices, verbose_name=gettext_lazy("Category")
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
        related_name="planning_capability_assessments",
        verbose_name=gettext_lazy("Business capability"),
    )
    value_streams = models.ManyToManyField(
        "governance.ValueStream",
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Supported value streams"),
    )
    condition = models.CharField(
        max_length=12, choices=PlanningCapabilityCondition.choices, verbose_name=gettext_lazy("Condition")
    )
    assessment = models.TextField(verbose_name=gettext_lazy("Current situation"))
    constraints = models.TextField(
        blank=True,
        help_text=gettext_lazy("Staff, budget, contractual or technical constraints."),
        verbose_name=gettext_lazy("Gaps and constraints"),
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="planning_capabilities", verbose_name=gettext_lazy("Services")
    )
    products = models.ManyToManyField(
        Product, blank=True, related_name="planning_capabilities", verbose_name=gettext_lazy("Products")
    )
    applications = models.ManyToManyField(
        Application,
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Applications"),
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Configuration Items"),
    )
    governance_risks = models.ManyToManyField(
        "GovernanceRisk",
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Critical corporate risks"),
    )

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning capability assessment")
        verbose_name_plural = gettext_lazy("Planning capability assessments")

    def __str__(self) -> str:
        return self.title


class PlanningNeedCampaignState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    OPEN = "OPEN", gettext_lazy("Open")
    CLOSED = "CLOSED", gettext_lazy("Closed")
    CONSOLIDATED = "CONSOLIDATED", gettext_lazy("Consolidated")


class PlanningNeedCampaign(TimeStampedUUIDModel):
    foundation = models.OneToOneField(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="need_campaign",
        verbose_name=gettext_lazy("Foundation"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    instructions = models.TextField(verbose_name=gettext_lazy("Instructions"))
    starts_on = models.DateField(verbose_name=gettext_lazy("Start of campaign"))
    ends_on = models.DateField(verbose_name=gettext_lazy("End of campaign"))
    state = models.CharField(
        max_length=12,
        choices=PlanningNeedCampaignState.choices,
        default=PlanningNeedCampaignState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    opened_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Opened at"))
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Closing date"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_need_campaigns",
        verbose_name=gettext_lazy("Created by"),
    )

    def clean(self) -> None:
        if self.ends_on and self.starts_on and self.ends_on < self.starts_on:
            raise ValidationError(
                {"ends_on": gettext("The end of the collection cannot precede the beginning.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state != PlanningNeedCampaignState.DRAFT:
                frozen = ["foundation_id", "title", "instructions", "starts_on", "ends_on"]
                # extend_need_campaign may push the deadline of an open campaign (recorded with a reason).
                if (
                    self.__dict__.pop("_extension_allowed", False)
                    and previous.state == PlanningNeedCampaignState.OPEN
                    and self.ends_on > previous.ends_on
                ):
                    frozen.remove("ends_on")
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(gettext("The configuration of an open campaign is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def invalidate_consolidation(self) -> None:
        """Scores, criteria, triage or a manual rank changed: consolidate again before submitting."""
        if self.state == PlanningNeedCampaignState.CONSOLIDATED:
            self.state = PlanningNeedCampaignState.CLOSED
            self.save(update_fields=["state", "updated_at"])

    def __str__(self) -> str:
        return self.title

    class Meta:
        verbose_name = gettext_lazy("Planning need campaign")
        verbose_name_plural = gettext_lazy("Planning need campaigns")


class PlanningNeedCategory(models.TextChoices):
    INFORMATION = "INFORMATION", gettext_lazy("Information")
    SERVICE = "SERVICE", gettext_lazy("ICT service")
    INFRASTRUCTURE = "INFRASTRUCTURE", gettext_lazy("ICT infrastructure")
    CONTRACTING = "CONTRACTING", gettext_lazy("ICT hiring")
    PERSONNEL = "PERSONNEL", gettext_lazy("ICT staff")
    OTHER = "OTHER", gettext_lazy("Other")


class PlanningNeedState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    SUBMITTED = "SUBMITTED", gettext_lazy("Submitted")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    ACCEPTED = "ACCEPTED", gettext_lazy("Accept")
    MERGED = "MERGED", gettext_lazy("Merged")
    REJECTED = "REJECTED", gettext_lazy("Rejected")


class PlanningNeed(TimeStampedUUIDModel):
    inventory_item = models.ForeignKey(
        "governance.PlanningDemand",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="plan_entries",
    )
    solution_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    products = models.ManyToManyField(
        Product, blank=True, related_name="planningneeds", verbose_name=gettext_lazy("Products")
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="planningneeds", verbose_name=gettext_lazy("Applications")
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="planningneeds",
        verbose_name=gettext_lazy("Configuration Items"),
    )
    campaign = models.ForeignKey(
        PlanningNeedCampaign,
        on_delete=models.CASCADE,
        related_name="needs",
        verbose_name=gettext_lazy("Campaign"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="planning_needs",
        verbose_name=gettext_lazy("Unit"),
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_planning_needs",
        verbose_name=gettext_lazy("Requester"),
    )
    category = models.CharField(
        max_length=16, choices=PlanningNeedCategory.choices, verbose_name=gettext_lazy("Category")
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    justification = models.TextField(verbose_name=gettext_lazy("Reason"))
    expected_outcome = models.TextField(verbose_name=gettext_lazy("Expected result"))
    alignment_rationale = models.TextField(
        blank=True, verbose_name=gettext_lazy("General justification of alignment")
    )
    state = models.CharField(
        max_length=12,
        choices=PlanningNeedState.choices,
        default=PlanningNeedState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="planning_needs", verbose_name=gettext_lazy("Services")
    )
    processes = models.ManyToManyField(
        ITProcess, blank=True, related_name="planning_needs", verbose_name=gettext_lazy("Processes")
    )
    contracts = models.ManyToManyField(
        Contract, blank=True, related_name="planning_needs", verbose_name=gettext_lazy("Contracts")
    )
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="merged_needs",
        verbose_name=gettext_lazy("Merged into"),
    )
    decision_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Decision reason"))
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_planning_needs",
        verbose_name=gettext_lazy("Decided by"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decided at"))
    manual_rank = models.PositiveIntegerField(null=True, blank=True, verbose_name=gettext_lazy("Manual rank"))
    rank_override_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Rank override reason"))

    class Meta:
        verbose_name = gettext_lazy("Planning need")
        verbose_name_plural = gettext_lazy("Planning needs")
        ordering = ["manual_rank", "code"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "unit", "code"], name="uniq_planning_need_code")
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.merged_into_id:
            if self.merged_into_id == self.pk:
                raise ValidationError({"merged_into": gettext("A need cannot be fused into itself.")})
            if self.merged_into.campaign_id != self.campaign_id:
                raise ValidationError(
                    {"merged_into": gettext("The need for fate must be from the campaign.")}
                )
        if self.state in {PlanningNeedState.MERGED, PlanningNeedState.REJECTED} and not self.decision_reason:
            raise ValidationError({"decision_reason": gettext("Please state the reasons for the decision.")})
        if self.manual_rank and not self.rank_override_reason:
            raise ValidationError(
                {"rank_override_reason": gettext("Justify the manual change of classification.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state not in {
                PlanningNeedState.DRAFT,
                PlanningNeedState.RETURNED,
            }:
                frozen = (
                    "campaign_id",
                    "inventory_item_id",
                    "solution_snapshot",
                    "code",
                    "unit_id",
                    "requester_id",
                    "category",
                    "title",
                    "description",
                    "justification",
                    "expected_outcome",
                    "alignment_rationale",
                    "visibility",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(gettext("The content of a submitted need is unchangeable."))
            if (
                previous
                and self.campaign.foundation.state
                in {
                    PlanningFoundationState.INVENTORY_REVIEW,
                    PlanningFoundationState.READY,
                }
                and (
                    previous.manual_rank != self.manual_rank
                    or previous.rank_override_reason != self.rank_override_reason
                )
            ):
                raise ValidationError(
                    gettext("The classification of the approved inventory is unchangeable.")
                )
        self.full_clean(exclude=["services", "processes", "contracts"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise ValidationError(gettext("Needs with a history of decision cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def weighted_score(self) -> Decimal:
        prefetched = "scores" in getattr(self, "_prefetched_objects_cache", {})
        scores = list(self.scores.all() if prefetched else self.scores.select_related("criterion"))
        total_weight = sum((item.criterion.weight for item in scores), Decimal("0"))
        if not total_weight:
            return Decimal("0")
        value = sum((Decimal(item.value) * item.criterion.weight for item in scores), Decimal("0"))
        return (value / total_weight).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningNeedAlignment(TimeStampedUUIDModel):
    need = models.ForeignKey(
        PlanningNeed,
        on_delete=models.CASCADE,
        related_name="institutional_alignments",
        verbose_name=gettext_lazy("Need"),
    )
    institutional_objective_version = models.ForeignKey(
        "InstitutionalObjectiveVersion",
        on_delete=models.PROTECT,
        related_name="need_alignments",
        verbose_name=gettext_lazy("Institutional objective version"),
    )
    rationale = models.TextField(verbose_name=gettext_lazy("Reason"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning need alignment")
        verbose_name_plural = gettext_lazy("Planning need alignments")
        ordering = ["institutional_objective_version__sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["need", "institutional_objective_version"],
                name="uniq_planning_need_oei_alignment",
            )
        ]

    def clean(self) -> None:
        if not self.need_id or not self.institutional_objective_version_id:
            return
        if not self.rationale.strip():
            raise ValidationError({"rationale": gettext("Please state the justification for the alignment.")})
        if (
            self.need.campaign.state == PlanningNeedCampaignState.CONSOLIDATED
            or self.need.campaign.foundation.state
            in {PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.READY}
        ):
            raise ValidationError(gettext("The alignment of the consolidated inventory is unchangeable."))
        need_state = PlanningNeed.objects.filter(pk=self.need_id).values_list("state", flat=True).first()
        if need_state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
            PlanningNeedState.SUBMITTED,
        }:
            raise ValidationError(gettext("The alignment of a submitted need is unchangeable."))
        foundation = self.need.campaign.foundation
        if not PlanningGuidingDocument.objects.filter(
            foundation=foundation,
            document_revision_id=self.institutional_objective_version.document_revision_id,
        ).exists():
            raise ValidationError(
                {
                    "institutional_objective_version": (
                        gettext(
                            "The organizational objective shall belong to a document selected for the cycle."
                        )
                    )
                }
            )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        PlanningNeedCampaign.objects.select_for_update().get(pk=self.need.campaign_id)
        self.need = PlanningNeed.objects.select_for_update().get(pk=self.need_id)
        self.rationale = self.rationale.strip()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.need_id != self.need_id:
                raise ValidationError(gettext("The need for alignment is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        PlanningNeedCampaign.objects.select_for_update().get(pk=self.need.campaign_id)
        self.need = PlanningNeed.objects.select_for_update().get(pk=self.need_id)
        if (
            self.need.campaign.state == PlanningNeedCampaignState.CONSOLIDATED
            or self.need.campaign.foundation.state
            in {PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.READY}
        ):
            raise ValidationError(gettext("The alignment of the consolidated inventory is unchangeable."))
        need_state = PlanningNeed.objects.values_list("state", flat=True).get(pk=self.need_id)
        if need_state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
            PlanningNeedState.SUBMITTED,
        }:
            raise ValidationError(gettext("The alignment of a submitted need is unchangeable."))
        return super().delete(*args, **kwargs)


class PlanningPriorityCriterion(TimeStampedUUIDModel):
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="priority_criteria",
        verbose_name=gettext_lazy("Foundation"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100"))],
        verbose_name=gettext_lazy("Weight (%)"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning priority criterion")
        verbose_name_plural = gettext_lazy("Planning priority criterions")
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_priority_criterion")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        editable_diagnosis = self.foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            self.foundation.predecessor_id
            and self.foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError(gettext("Criteria can only change during diagnosis."))
        self.full_clean()
        super().save(*args, **kwargs)
        self._invalidate_ranking()

    def _invalidate_ranking(self) -> None:
        campaign = PlanningNeedCampaign.objects.filter(foundation_id=self.foundation_id).first()
        if campaign is not None:
            campaign.invalidate_consolidation()

    def delete(self, *args: Any, **kwargs: Any):
        editable_diagnosis = self.foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            self.foundation.predecessor_id
            and self.foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError(gettext("Criteria can only be removed during diagnosis."))
        result = super().delete(*args, **kwargs)
        self._invalidate_ranking()
        return result


class PlanningNeedScore(TimeStampedUUIDModel):
    need = models.ForeignKey(
        PlanningNeed, on_delete=models.CASCADE, related_name="scores", verbose_name=gettext_lazy("Need")
    )
    criterion = models.ForeignKey(
        PlanningPriorityCriterion,
        on_delete=models.CASCADE,
        related_name="scores",
        verbose_name=gettext_lazy("Criterion"),
    )
    value = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(5)], verbose_name=gettext_lazy("Score")
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    scored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_need_scores",
        verbose_name=gettext_lazy("Scored by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning need score")
        verbose_name_plural = gettext_lazy("Planning need scores")
        constraints = [
            models.UniqueConstraint(fields=["need", "criterion"], name="uniq_planning_need_criterion_score")
        ]

    def clean(self) -> None:
        if self.need.campaign.foundation_id != self.criterion.foundation_id:
            raise ValidationError(gettext("The need and criterion must belong to the same basis."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        foundation = self.need.campaign.foundation
        editable_diagnosis = foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            foundation.predecessor_id and foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError(gettext("The approved inventory notes are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        foundation = self.need.campaign.foundation
        editable_diagnosis = foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            foundation.predecessor_id and foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError(gettext("The approved inventory notes are immutable."))
        return super().delete(*args, **kwargs)


class ICTPlan(TimeStampedUUIDModel):
    approval_body = models.ForeignKey(
        "GovernanceBody",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="authorized_plans",
        verbose_name=gettext_lazy("Authority approving this plan"),
    )
    cycle = models.ForeignKey(
        PlanningCycle, on_delete=models.PROTECT, related_name="plans", verbose_name=gettext_lazy("Cycle")
    )
    kind = models.CharField(max_length=16, choices=ICTPlanKind.choices, verbose_name=gettext_lazy("List"))
    # Required on tactical plans (enforced in clean()); strategic and consolidated plans have none.
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tactical_plans",
        verbose_name=gettext_lazy("Unit"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    slug = models.SlugField(max_length=220, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    current_revision = models.ForeignKey(
        "ICTPlanRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_plans",
        verbose_name=gettext_lazy("Current revision"),
    )

    class Meta:
        verbose_name = gettext_lazy("IT plan")
        verbose_name_plural = gettext_lazy("IT plans")
        ordering = ["cycle", "kind"]
        constraints = [
            models.UniqueConstraint(
                fields=["cycle", "kind"],
                condition=~models.Q(kind=ICTPlanKind.TACTICAL),
                name="uniq_cycle_plan_kind",
            ),
            models.UniqueConstraint(fields=["cycle", "code"], name="uniq_cycle_plan_code"),
            models.CheckConstraint(
                condition=models.Q(kind=ICTPlanKind.TACTICAL) | models.Q(unit__isnull=True),
                name="ict_plan_unit_only_tactical",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.kind != ICTPlanKind.TACTICAL and self.unit_id:
            raise ValidationError({"unit": gettext("Only IT tactical plans belong to a unit.")})
        if self.kind == ICTPlanKind.TACTICAL:
            if not self.unit_id:
                raise ValidationError({"unit": gettext("Select the unit of the IT tactical plan.")})
            # Checked only when the unit is set, so later unit changes do not block existing plans.
            if self._state.adding or not type(self).objects.filter(pk=self.pk, unit_id=self.unit_id).exists():
                if not self.unit.active:
                    raise ValidationError({"unit": gettext("Select an active unit.")})
                if (
                    self.cycle.scope == PlanningScope.SELECTED_UNITS
                    and not self.cycle.covered_units.filter(pk=self.unit_id).exists()
                ):
                    raise ValidationError({"unit": gettext("Select a unit covered by the cycle.")})
        if self.cycle.mode == PlanningMode.CONSOLIDATED and self.kind != ICTPlanKind.CONSOLIDATED:
            raise ValidationError(
                {"kind": gettext("A consolidated cycle only accepts the consolidated plan.")}
            )
        if self.cycle.mode == PlanningMode.SEPARATE and self.kind == ICTPlanKind.CONSOLIDATED:
            raise ValidationError(
                {"kind": gettext("A separate cycle only accepts IT strategic plan and IT tactical plan.")}
            )
        if self.current_revision_id and self.current_revision.plan_id != self.pk:
            raise ValidationError(
                {"current_revision": gettext("The current review must belong to the plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.cycle.code}-{self.code}")[:200] or "ict-plan"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ICTPlanRevisionState(models.TextChoices):
    APPRAISAL = "APPRAISAL", gettext_lazy("Committee appraisal")
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("Awaiting final approval")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    SUPERSEDED = "SUPERSEDED", gettext_lazy("Replaced")


class ICTPlanOrigin(models.TextChoices):
    NATIVE = "NATIVE", gettext_lazy("Elaborated on GovTIC")
    LEGACY = "LEGACY", gettext_lazy("Imported History")


def _add_months(value: date, months: int) -> date:
    from calendar import monthrange

    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def planning_period_end(start, months):
    anniversary = _add_months(start, months)
    # A missing anniversary (e.g. 29 February) includes the last day of that month.
    return anniversary if anniversary.day < start.day else anniversary - timedelta(days=1)


class ICTPlanRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("plan_id",)
    semver_origin = "predecessor"

    DOCUMENT_FIELDS = (
        "plan_id",
        "foundation_id",
        "revision",
        "origin",
        "predecessor_id",
        "strategic_plan_revision_id",
        "start_date",
        "end_date",
        "next_review",
        "presentation",
        "introduction",
        "terms_and_abbreviations",
        "narrative_visibility",
        "no_personnel_reason",
        "no_budget_reason",
    )
    plan = models.ForeignKey(
        ICTPlan, on_delete=models.PROTECT, related_name="revisions", verbose_name=gettext_lazy("Plan")
    )
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="plan_revisions",
        verbose_name=gettext_lazy("Foundation"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    origin = models.CharField(
        max_length=8,
        choices=ICTPlanOrigin.choices,
        default=ICTPlanOrigin.NATIVE,
        verbose_name=gettext_lazy("Origin"),
    )
    predecessor = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
        verbose_name=gettext_lazy("Predecessor"),
    )
    strategic_plan_revision = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tactical_revisions",
        verbose_name=gettext_lazy("Approved revision of the IT strategic plan"),
    )
    start_date = models.DateField(verbose_name=gettext_lazy("Start date"))
    end_date = models.DateField(verbose_name=gettext_lazy("End date"))
    next_review = models.DateField(verbose_name=gettext_lazy("Next revision"))
    state = models.CharField(
        max_length=12,
        choices=ICTPlanRevisionState.choices,
        default=ICTPlanRevisionState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    presentation = models.TextField(verbose_name=gettext_lazy("Presentation"))
    introduction = models.TextField(verbose_name=gettext_lazy("Introduction"))
    terms_and_abbreviations = models.TextField(
        blank=True, verbose_name=gettext_lazy("Terms and abbreviations")
    )
    narrative_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility of narrative content"),
    )
    no_personnel_reason = models.TextField(
        blank=True, verbose_name=gettext_lazy("No additional staff forecast — justification")
    )
    no_budget_reason = models.TextField(
        blank=True, verbose_name=gettext_lazy("No additional budget forecast — justification")
    )
    content_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Content hash")
    )
    snapshot_sha256 = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Snapshot sha256")
    )
    snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Snapshot")
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_ict_plan_revisions",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ict_plan_revision_decisions",
        verbose_name=gettext_lazy("Decision recorder"),
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_ict_plan_revisions",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_ict_plan_revisions",
        verbose_name=gettext_lazy("Created by"),
    )
    approval_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_plan_revisions",
        verbose_name=gettext_lazy("Approval carried from"),
    )

    class Meta:
        verbose_name = gettext_lazy("IT plan revision")
        verbose_name_plural = gettext_lazy("IT plan revisions")
        ordering = ["plan", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "revision"], name="uniq_ict_plan_revision"),
            models.UniqueConstraint(
                fields=["plan"],
                condition=models.Q(
                    state__in=[
                        ICTPlanRevisionState.DRAFT,
                        ICTPlanRevisionState.APPRAISAL,
                        ICTPlanRevisionState.REVIEW,
                        ICTPlanRevisionState.RETURNED,
                    ]
                ),
                name="uniq_open_ict_plan_revision",
            ),
            models.UniqueConstraint(
                fields=["plan"],
                condition=models.Q(state=ICTPlanRevisionState.APPROVED),
                name="uniq_approved_ict_plan_revision",
            ),
        ] + semver_constraints("ictplan", ["plan"])

    def clean(self) -> None:
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError(
                {"end_date": gettext("The end of the term of validity shall not precede the beginning.")}
            )
        if self.next_review and self.start_date:
            if self.next_review < self.start_date:
                raise ValidationError(
                    {"next_review": gettext("The review cannot take place before the plan starts.")}
                )
            review_base = self.predecessor.next_review if self.predecessor_id else self.start_date
            maximum_review = _add_months(review_base, self.plan.cycle.template.maximum_review_interval_months)
            if self.next_review > maximum_review:
                raise ValidationError(
                    {
                        "next_review": gettext(
                            "The revision exceeds the maximum interval defined by the template."
                        )
                    }
                )
            if self.end_date and self.next_review > self.end_date:
                raise ValidationError({"next_review": gettext("The review cannot take place after expiry.")})
        if self.plan.kind == ICTPlanKind.STRATEGIC and self.start_date and self.end_date:
            template = self.plan.cycle.template
            minimum, maximum = template.minimum_strategic_months, template.maximum_strategic_months
            if minimum and self.end_date < planning_period_end(self.start_date, minimum):
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The duration of the IT strategic plan is less than the minimum defined by the template."
                        )
                    }
                )
            if maximum and self.end_date > planning_period_end(self.start_date, maximum):
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The duration of the IT strategic plan exceeds the maximum defined by the template."
                        )
                    }
                )
        if self.plan.kind == ICTPlanKind.TACTICAL and self.start_date and self.end_date:
            minimum = self.plan.cycle.template.minimum_tactical_months
            minimum_end = planning_period_end(self.start_date, minimum) if minimum else None
            if minimum_end and self.end_date < minimum_end:
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The duration of the IT tactical plan is less than the minimum defined by the template."
                        )
                    }
                )
            if not self.strategic_plan_revision_id:
                raise ValidationError(
                    {"strategic_plan_revision": gettext("Link an approved review of the IT strategic plan.")}
                )
            if (
                ICTPlanRevision.objects.filter(
                    plan__cycle_id=self.plan.cycle_id,
                    plan__kind=ICTPlanKind.TACTICAL,
                    plan__unit_id=self.plan.unit_id,
                    start_date__lte=self.end_date,
                    end_date__gte=self.start_date,
                )
                .exclude(plan_id=self.plan_id)
                .exclude(state=ICTPlanRevisionState.SUPERSEDED)
                .exists()
            ):
                raise ValidationError(
                    {"end_date": gettext("Another IT tactical plan of this unit already covers this period.")}
                )
        if self.strategic_plan_revision_id:
            strategic = self.strategic_plan_revision
            if strategic.plan.cycle_id != self.plan.cycle_id or strategic.plan.kind != ICTPlanKind.STRATEGIC:
                raise ValidationError(
                    {
                        "strategic_plan_revision": gettext(
                            "The IT strategic plan must belong to the same cycle."
                        )
                    }
                )
            if strategic.state != ICTPlanRevisionState.APPROVED:
                raise ValidationError(
                    {"strategic_plan_revision": gettext("The linked IT strategic plan shall be approved.")}
                )
            if (
                self.start_date
                and self.end_date
                and (self.start_date < strategic.start_date or self.end_date > strategic.end_date)
            ):
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The IT tactical plan must fall within the validity period of the IT strategic plan."
                        )
                    }
                )
        if self.origin == ICTPlanOrigin.NATIVE and not self.foundation_id:
            raise ValidationError({"foundation": gettext("A native review requires a planning basis.")})
        if self.origin == ICTPlanOrigin.LEGACY and self.foundation_id:
            raise ValidationError({"foundation": gettext("A historical plan has no structured basis.")})
        if self.foundation_id and self.foundation.cycle_id != self.plan.cycle_id:
            raise ValidationError({"foundation": gettext("The base must belong to the same cycle.")})
        if self.predecessor_id and self.predecessor.plan_id != self.plan_id:
            raise ValidationError(
                {"predecessor": gettext("The previous revision should belong to the plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state in {
                ICTPlanRevisionState.APPROVED,
                ICTPlanRevisionState.SUPERSEDED,
            }:
                raise ValidationError(gettext("Approved reviews are immutable."))
            if (
                previous
                and previous.state in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}
                and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in (
                        *self.DOCUMENT_FIELDS,
                        "content_hash",
                        *(("snapshot", "snapshot_sha256") if previous.snapshot else ()),
                    )
                )
            ):
                raise ValidationError(gettext("The submitted draft shall be immutable during deliberation."))
        self.full_clean(exclude=["approval_carried_from"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
            raise ValidationError(gettext("Only editable revisions can be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1}").format(
            value0=f"{self.plan.code}", value1=f"{self.semver}"
        )

    @property
    def uses_legacy_alignment(self) -> bool:
        if self.state not in {
            ICTPlanRevisionState.APPROVED,
            ICTPlanRevisionState.SUPERSEDED,
        }:
            return False
        objective_revision = self.strategic_plan_revision if self.plan.kind == ICTPlanKind.TACTICAL else self
        if objective_revision is None:
            return True
        objectives = ICTStrategicObjectiveVersion.objects.filter(plan_revision=objective_revision)
        return (
            objectives.exists()
            and not ICTObjectiveAlignment.objects.filter(ict_objective_version__in=objectives).exists()
        )

    @property
    def requires_strategic_realignment(self) -> bool:
        if not self.foundation_id:
            return False
        return (
            PlanningGuidingDocument.objects.filter(foundation_id=self.foundation_id)
            .exclude(document_revision_id=models.F("document_revision__document__current_revision_id"))
            .exists()
        )


def _single_parent(*names: str) -> models.Q:
    """Exactly one of the given foreign keys is set."""
    return reduce(or_, (models.Q(**{f"{name}__isnull": name != keep for name in names}) for keep in names))


def _commitment_progress(commitments, period):
    """Average commitment progress at the period end; unmeasured commitments count as zero."""
    linked = {
        row.commitment_id: row.measurement
        for row in period.indicator_measurements.select_related("measurement")
    }
    values = [
        commitment.key_result(
            linked.get(commitment.pk) or commitment.latest_measurement(period.period_end),
            today=period.period_end,
        )["progress"]
        for commitment in commitments.filter(plan_revision_id=period.plan_revision_id)
    ]
    if all(value is None for value in values):
        return None
    return round(sum(value or 0 for value in values) / len(values))


class ICTPlanRevisionContent(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        verbose_name=gettext_lazy("Plan revision"),
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))

    class Meta:
        abstract = True
        ordering = ["sort_order", "created_at"]

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.plan_revision = ICTPlanRevision.objects.select_for_update().get(pk=self.plan_revision_id)
        if getattr(self, "annex_id", None) and self.annex.plan_revision_id != self.plan_revision_id:
            raise ValidationError(gettext("The Annex shall be part of the same revision of the plan."))
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("The contents of the plan cannot be changed in this state."))
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        self.plan_revision = ICTPlanRevision.objects.select_for_update().get(pk=self.plan_revision_id)
        if getattr(self, "annex_id", None) and self.annex.plan_revision_id != self.plan_revision_id:
            raise ValidationError(gettext("The Annex shall be part of the same revision of the plan."))
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("The contents of the plan cannot be deleted in this state."))
        return super().delete(*args, **kwargs)


class PlanningNeedDispositionState(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    INCLUDED = "INCLUDED", gettext_lazy("Included")
    DEFERRED = "DEFERRED", gettext_lazy("Postponed")


class PlanningNeedDisposition(ICTPlanRevisionContent):
    need = models.ForeignKey(
        PlanningNeed, on_delete=models.PROTECT, related_name="dispositions", verbose_name=gettext_lazy("Need")
    )
    state = models.CharField(
        max_length=12,
        choices=PlanningNeedDispositionState.choices,
        default=PlanningNeedDispositionState.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    reason = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning need disposition")
        verbose_name_plural = gettext_lazy("Planning need dispositions")
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "need"], name="uniq_plan_need_disposition")
        ]

    def clean(self):
        if not self.plan_revision_id or not self.need_id:
            return
        if self.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
            raise ValidationError(
                gettext("The destination of needs belongs to the IT tactical plan or consolidated plan.")
            )
        if (
            self.need.campaign.foundation_id != self.plan_revision.foundation_id
            or self.need.state != PlanningNeedState.ACCEPTED
        ):
            raise ValidationError(gettext("Select an accepted need from the basis of this review."))
        if self.state == PlanningNeedDispositionState.DEFERRED and not self.reason.strip():
            raise ValidationError({"reason": gettext("Justify the delay of necessity.")})
        self.visibility = self.need.visibility

    def save(self, *args, **kwargs):
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.plan_revision_id != self.plan_revision_id or previous.need_id != self.need_id:
                raise ValidationError(gettext("The review and the need for a decision are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningStrategicTheme(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning strategic theme")
        verbose_name_plural = gettext_lazy("Planning strategic themes")
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_theme_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ICTStrategicObjectiveVersion(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        Product,
        blank=True,
        related_name="ictstrategicobjectiveversions",
        verbose_name=gettext_lazy("Products"),
    )
    applications = models.ManyToManyField(
        Application,
        blank=True,
        related_name="ictstrategicobjectiveversions",
        verbose_name=gettext_lazy("Applications"),
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="ictstrategicobjectiveversions",
        verbose_name=gettext_lazy("Configuration Items"),
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.PROTECT,
        related_name="versions",
        verbose_name=gettext_lazy("Objective"),
    )
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.CASCADE,
        related_name="ict_objective_versions",
        verbose_name=gettext_lazy("Plan revision"),
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    theme = models.ForeignKey(
        PlanningStrategicTheme,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="objectives",
        verbose_name=gettext_lazy("Strategic theme"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    target_description = models.TextField(
        help_text=gettext_lazy("A measurable result that characterizes the range."),
        verbose_name=gettext_lazy("Expected result"),
    )
    start_date = models.DateField(verbose_name=gettext_lazy("Start date"))
    target_date = models.DateField(verbose_name=gettext_lazy("Target date"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_ict_objective_versions",
        verbose_name=gettext_lazy("Owner"),
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="ict_objective_versions", verbose_name=gettext_lazy("Services")
    )
    processes = models.ManyToManyField(
        ITProcess, blank=True, related_name="ict_objective_versions", verbose_name=gettext_lazy("Processes")
    )

    class Meta:
        verbose_name = gettext_lazy("IT strategic objective version")
        verbose_name_plural = gettext_lazy("IT strategic objective versions")
        ordering = ["sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "objective"],
                name="uniq_planning_objective_identity",
            ),
        ]

    def clean(self) -> None:
        if self.target_date and self.start_date and self.target_date < self.start_date:
            raise ValidationError({"target_date": gettext("The target date cannot precede the start.")})
        if not self.plan_revision_id:
            raise ValidationError({"plan_revision": gettext("Link the definition to a plan review.")})
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(
                gettext("The definition can only be created or changed in an editable revision.")
            )
        if self.theme_id and self.theme.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"theme": gettext("The theme should be the same.")})
        if self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}:
            raise ValidationError(
                {
                    "plan_revision": (
                        gettext(
                            "Strategic ICT objectives (strategic IT objectives) belong to the IT strategic plan or to the consolidated plan."
                        )
                    )
                }
            )
        if (
            self.start_date
            and self.target_date
            and not (
                self.plan_revision.start_date
                <= self.start_date
                <= self.target_date
                <= self.plan_revision.end_date
            )
        ):
            raise ValidationError(
                {
                    "target_date": gettext(
                        "The period of the objective shall be contained in the duration of the plan."
                    )
                }
            )
        cycle = self.plan_revision.plan.cycle
        if (
            self.objective_id
            and self.objective.unit_id
            and cycle.scope == PlanningScope.SELECTED_UNITS
            and not cycle.covered_units.filter(pk=self.objective.unit_id).exists()
        ):
            raise ValidationError({"objective": gettext("The unit of the goal is not covered by the cycle.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.select_related("plan_revision").get(pk=self.pk)
            if previous.plan_revision.state not in {
                ICTPlanRevisionState.DRAFT,
                ICTPlanRevisionState.RETURNED,
            }:
                raise ValidationError(gettext("The contents of the plan cannot be changed in this state."))
            if previous.objective_id != self.objective_id:
                raise ValidationError(gettext("The identity of the objective cannot be altered."))
            if previous.plan_revision_id != self.plan_revision_id:
                raise ValidationError(gettext("The revision of the definition cannot be altered."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        plan_state = ICTPlanRevision.objects.values_list("state", flat=True).get(pk=self.plan_revision_id)
        if plan_state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("The contents of the plan cannot be deleted in this state."))
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if (
            not objective.versions.exists()
            and not objective.governance_decisions.exists()
            and not objective.indicators.exists()
        ):
            objective.delete()
        return result

    @property
    def code(self) -> str:
        return self.objective.code

    @property
    def unit(self):
        return self.objective.unit

    @property
    def status(self) -> str:
        return self.objective.status

    @property
    def progress_percent(self) -> int:
        return self.objective.progress_percent

    @property
    def is_overdue(self) -> bool:
        return (
            self.objective.status
            not in {
                ObjectiveStatus.ACHIEVED,
                ObjectiveStatus.CANCELLED,
            }
            and self.target_date < timezone.localdate()
        )

    def key_result_progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

    def __str__(self) -> str:
        return f"{self.objective.code} — {self.title}"


class ICTObjectiveAlignment(TimeStampedUUIDModel):
    ict_objective_version = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.CASCADE,
        related_name="institutional_alignments",
        verbose_name=gettext_lazy("Ict objective version"),
    )
    institutional_objective_version = models.ForeignKey(
        "InstitutionalObjectiveVersion",
        on_delete=models.PROTECT,
        related_name="ict_alignments",
        verbose_name=gettext_lazy("Institutional objective version"),
    )
    contribution = models.TextField(verbose_name=gettext_lazy("Contribution"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))

    class Meta:
        verbose_name = gettext_lazy("IT objective alignment")
        verbose_name_plural = gettext_lazy("IT objective alignments")
        ordering = ["sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["ict_objective_version", "institutional_objective_version"],
                name="uniq_ict_objective_oei_alignment",
            )
        ]

    def clean(self) -> None:
        if not self.contribution.strip():
            raise ValidationError(
                {"contribution": gettext("Describe the contribution to the organizational objective.")}
            )
        ict_version = ICTStrategicObjectiveVersion.objects.select_related("plan_revision").get(
            pk=self.ict_objective_version_id
        )
        if ict_version.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(
                gettext("The alignment of a strategic objective of submitted IT is unchangeable.")
            )
        foundation_id = ict_version.plan_revision.foundation_id
        if (
            not foundation_id
            or not PlanningGuidingDocument.objects.filter(
                foundation_id=foundation_id,
                document_revision_id=self.institutional_objective_version.document_revision_id,
            ).exists()
        ):
            raise ValidationError(
                {
                    "institutional_objective_version": (
                        gettext(
                            "The organizational objective shall belong to a document selected for the cycle."
                        )
                    )
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.contribution = self.contribution.strip()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.ict_objective_version_id != self.ict_objective_version_id:
                raise ValidationError(gettext("The strategic IT objective of alignment is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        plan_state = (
            ICTStrategicObjectiveVersion.objects.filter(pk=self.ict_objective_version_id)
            .values_list("plan_revision__state", flat=True)
            .get()
        )
        if plan_state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(
                gettext("The alignment of a strategic objective of submitted IT is unchangeable.")
            )
        return super().delete(*args, **kwargs)


class PlanningTacticalObjective(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_tactical_objectives",
        verbose_name=gettext_lazy("Owner"),
    )
    strategic_objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="tactical_objectives",
        verbose_name=gettext_lazy("IT strategic objective"),
    )
    programs = models.ManyToManyField(
        "work.Program",
        blank=True,
        related_name="tactical_objectives",
        verbose_name=gettext_lazy("Programs and initiatives"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Tactical objective")
        verbose_name_plural = gettext_lazy("Tactical objectives")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_tactical_objective_code"
            )
        ]

    def clean(self) -> None:
        if not self.plan_revision_id:
            return
        revision = self.plan_revision
        if revision.plan.kind not in {ICTPlanKind.TACTICAL, ICTPlanKind.CONSOLIDATED}:
            raise ValidationError(
                {
                    "plan_revision": gettext(
                        "Tactical objectives belong to an IT tactical plan or to the consolidated plan."
                    )
                }
            )
        if self.strategic_objective_id and self.strategic_objective.plan_revision_id != (
            revision.strategic_plan_revision_id or revision.pk
        ):
            raise ValidationError(
                {"strategic_objective": gettext("The objective must belong to the linked IT strategic plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningOperationalObjective(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_operational_objectives",
        verbose_name=gettext_lazy("Owner"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        related_name="operational_objectives",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    program = models.ForeignKey(
        "work.Program",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="operational_objectives",
        verbose_name=gettext_lazy("Program"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Operational objective")
        verbose_name_plural = gettext_lazy("Operational objectives")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_operational_objective_code"
            )
        ]

    def clean(self) -> None:
        if not self.tactical_objective_id:
            return
        if self.tactical_objective.plan_revision_id != self.plan_revision_id:
            raise ValidationError(
                {"tactical_objective": gettext("The tactical objective must belong to the same revision.")}
            )
        if self.program_id and not self.tactical_objective.programs.filter(pk=self.program_id).exists():
            raise ValidationError(
                {"program": gettext("Select one of the programs of the tactical objective.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningIndicatorCommitment(ICTPlanRevisionContent):
    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Objective"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Operational objective"),
    )
    indicator = models.ForeignKey(
        "PerformanceIndicator",
        on_delete=models.PROTECT,
        related_name="planning_commitments",
        verbose_name=gettext_lazy("Plan indicator"),
    )
    baseline_value = models.DecimalField(
        max_digits=18, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Reference value")
    )
    target_value = models.DecimalField(
        max_digits=18, decimal_places=4, verbose_name=gettext_lazy("Target value")
    )
    target_date = models.DateField(verbose_name=gettext_lazy("Target date"))
    ambition = models.CharField(
        max_length=12,
        choices=KeyResultAmbition.choices,
        default=KeyResultAmbition.COMMITTED,
        verbose_name=gettext_lazy("Ambition"),
        help_text=gettext_lazy(
            "Committed key results are expected in full; aspirational ones succeed at 70%."
        ),
    )
    definition_snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Definition snapshot")
    )
    definition_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Definition hash")
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning indicator commitment")
        verbose_name_plural = gettext_lazy("Planning indicator commitments")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "indicator"],
                name="uniq_planning_indicator_commitment",
            ),
            models.CheckConstraint(
                condition=_single_parent("objective", "tactical_objective", "operational_objective"),
                name="planning_commitment_single_level",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
        ]

    @property
    def level(self) -> str:
        if self.tactical_objective_id:
            return IndicatorManagementLevel.TACTICAL
        if self.operational_objective_id:
            return IndicatorManagementLevel.OPERATIONAL
        return IndicatorManagementLevel.STRATEGIC

    @property
    def parent(self):
        return self.objective or self.tactical_objective or self.operational_objective

    def clean(self) -> None:
        if self.objective_id and (
            self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
            or self.objective.plan_revision_id != self.plan_revision_id
        ):
            raise ValidationError(
                {"objective": gettext("Key results belong to IT strategic objectives of the same revision.")}
            )
        for field in ("tactical_objective", "operational_objective"):
            if (
                getattr(self, f"{field}_id")
                and getattr(self, field).plan_revision_id != self.plan_revision_id
            ):
                raise ValidationError({field: gettext("The objective must belong to the same revision.")})
        if self.ambition != KeyResultAmbition.COMMITTED and not self.objective_id:
            raise ValidationError(
                {"ambition": gettext("Only key results of IT strategic objectives can be aspirational.")}
            )
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError(
                {"target_date": gettext("The target must be within the duration of the plan.")}
            )
        if self.indicator_id and self.plan_revision_id:
            previous_indicator_id = (
                type(self).objects.filter(pk=self.pk).values_list("indicator_id", flat=True).first()
                if self.pk
                else None
            )
            if not self.indicator.active and (
                self._state.adding or previous_indicator_id != self.indicator_id
            ):
                raise ValidationError({"indicator": gettext("Select an active indicator.")})
            if self.parent is not None and self.indicator.management_level != self.level:
                raise ValidationError(
                    {"indicator": gettext("The indicator management level must match the objective level.")}
                )
            # Annual indices (iGG, iGovTI) fit a quarterly plan: the periodicity must be the plan's
            # cadence or a multiple of it, and a measurement is required only when it falls due.
            months = {"MONTHLY": 1, "BIMONTHLY": 2, "QUARTERLY": 3, "SEMIANNUAL": 6, "ANNUAL": 12}
            indicator_months = months.get(self.indicator.periodicity)
            cadence = months[self.plan_revision.plan.cycle.monitoring_cadence]
            if not indicator_months or indicator_months % cadence:
                raise ValidationError(
                    {
                        "indicator": gettext(
                            "The periodicity of the indicator must be the plan's monitoring cadence or a "
                            "multiple of it."
                        )
                    }
                )
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and self.indicator.unit_id
                and not cycle.covered_units.filter(pk=self.indicator.unit_id).exists()
            ):
                raise ValidationError(
                    {"indicator": gettext("The indicator is outside the organizational scope of the cycle.")}
                )

    def sync_definition(self) -> None:
        self.definition_snapshot = self.indicator.definition_snapshot()
        self.definition_hash = self.indicator.definition_hash

    @property
    def definition_stale(self) -> bool:
        return bool(self.definition_hash and self.definition_hash != self.indicator.definition_hash)

    def latest_measurement(self, on=None, *, user=None):
        from governance.services.planning import reusable_indicator_measurements
        from governance.services.planning_access import visible_indicator_measurements

        measurements = reusable_indicator_measurements(self.indicator.measurements.all(), self)
        if user is not None:
            measurements = visible_indicator_measurements(measurements, user)
        return (
            measurements.filter(state=MeasurementState.APPROVED, period_end__lte=on or timezone.localdate())
            .order_by("-period_end", "-approved_at", "-pk")
            .first()
        )

    def key_result(self, measurement=None, today=None, *, user=None):
        today = today or timezone.localdate()
        if measurement is None:
            measurement = self.latest_measurement(today, user=user)
        return performance.key_result(
            direction=self.definition_snapshot["direction"]["code"],
            baseline=self.baseline_value,
            target=self.target_value,
            value=measurement.actual_value if measurement else None,
            ambition=self.ambition,
            start=self.plan_revision.start_date,
            end=self.target_date,
            today=today,
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.indicator_id and (
            not self.definition_hash or self.definition_snapshot.get("id") != str(self.indicator_id)
        ):
            self.sync_definition()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.indicator.code} — {self.indicator.name}"


class PlanningGoal(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    target_description = models.TextField(verbose_name=gettext_lazy("Expected result"))
    target_date = models.DateField(verbose_name=gettext_lazy("Target date"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_goals",
        verbose_name=gettext_lazy("Owner"),
    )
    strategic_objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Strategic ICT target"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Operational objective"),
    )
    indicator_commitments = models.ManyToManyField(
        PlanningIndicatorCommitment,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Indicator targets"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning goal")
        verbose_name_plural = gettext_lazy("Planning goals")
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_goal_code"),
            models.CheckConstraint(
                condition=_single_parent(
                    "strategic_objective", "tactical_objective", "operational_objective"
                ),
                name="planning_goal_single_level",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
        ]

    @property
    def level(self) -> str:
        if self.tactical_objective_id:
            return IndicatorManagementLevel.TACTICAL
        if self.operational_objective_id:
            return IndicatorManagementLevel.OPERATIONAL
        return IndicatorManagementLevel.STRATEGIC

    @property
    def parent(self):
        return self.strategic_objective or self.tactical_objective or self.operational_objective

    @property
    def commitment_parent(self) -> dict:
        """Lookup selecting the indicator commitments of this goal's own objective."""
        return {
            "objective_id": self.strategic_objective_id,
            "tactical_objective_id": self.tactical_objective_id,
            "operational_objective_id": self.operational_objective_id,
        }

    def clean(self) -> None:
        if self.strategic_objective_id and (
            self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
            or self.strategic_objective.plan_revision_id != self.plan_revision_id
        ):
            raise ValidationError(
                {
                    "strategic_objective": gettext(
                        "Strategic goals belong to IT strategic objectives of the same revision."
                    )
                }
            )
        for field in ("tactical_objective", "operational_objective"):
            if (
                getattr(self, f"{field}_id")
                and getattr(self, field).plan_revision_id != self.plan_revision_id
            ):
                raise ValidationError({field: gettext("The objective must belong to the same revision.")})
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError(
                {"target_date": gettext("The target must be within the duration of the plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean(exclude=["indicator_commitments"])
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningActionStatus(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class PlanningAction(ICTPlanRevisionContent):
    solution = models.ForeignKey(
        "governance.PlanningSolution",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Chosen solution"),
    )
    contributing_goals = models.ManyToManyField(
        "governance.PlanningGoal",
        blank=True,
        related_name="contributing_actions",
        verbose_name=gettext_lazy("Additional goals"),
    )
    execution_scope = models.TextField(gettext_lazy("Authorized execution scope"), blank=True)
    execution_mode = models.CharField(
        gettext_lazy("Execution mode"),
        max_length=12,
        default="DELIVERY",
        choices=[("DELIVERY", gettext_lazy("Delivery")), ("SUSTAIN", gettext_lazy("Service operation"))],
    )

    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="direct_actions",
        verbose_name=gettext_lazy("IT strategic objective"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    strategic_action = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tactical_actions",
        verbose_name=gettext_lazy("Strategic action authorizing this detail"),
    )
    preliminary_analysis = models.TextField(
        gettext_lazy("Preliminary reuse and feasibility analysis"), blank=True
    )
    monitoring_method = models.TextField(
        gettext_lazy("Monitoring sources and evaluation schedule"), blank=True
    )
    handover_requirements = models.TextField(
        gettext_lazy("Operational ownership, support and recovery requirements"), blank=True
    )
    initiative_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"kind": ReferenceValueKind.INITIATIVE_TYPE},
        verbose_name=gettext_lazy("Initiative type"),
    )
    estimated_person_days = models.DecimalField(
        gettext_lazy("Estimated person-days"),
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    execution_unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="executed_planning_actions",
        verbose_name=gettext_lazy("Executing unit"),
    )
    products = models.ManyToManyField(
        Product, blank=True, related_name="planningactions", verbose_name=gettext_lazy("Products")
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="planningactions", verbose_name=gettext_lazy("Applications")
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="planningactions",
        verbose_name=gettext_lazy("Configuration Items"),
    )
    annex = models.ForeignKey(
        "governance.PlanningAnnex",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Thematic Annex"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Operational objective"),
    )
    goal = models.ForeignKey(
        PlanningGoal,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Target"),
    )
    predecessor_action = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successor_actions",
        verbose_name=gettext_lazy("Predecessor action"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_actions",
        verbose_name=gettext_lazy("Owner"),
    )
    planned_start = models.DateField(verbose_name=gettext_lazy("Planned Start"))
    planned_end = models.DateField(verbose_name=gettext_lazy("Planned End"))
    baseline_status = models.CharField(
        max_length=12,
        choices=PlanningActionStatus.choices,
        default=PlanningActionStatus.PLANNED,
        verbose_name=gettext_lazy("Initial situation"),
    )
    baseline_progress_percent = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name=gettext_lazy("Initial progress (%)"),
    )
    estimated_cost = MoneyField(
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Estimated cost"),
    )
    needs = models.ManyToManyField(
        PlanningNeed, related_name="planning_actions", verbose_name=gettext_lazy("Needs met")
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="planning_actions", verbose_name=gettext_lazy("Services")
    )
    processes = models.ManyToManyField(
        ITProcess, blank=True, related_name="planning_actions", verbose_name=gettext_lazy("Processes")
    )
    contracts = models.ManyToManyField(
        Contract, blank=True, related_name="planning_actions", verbose_name=gettext_lazy("Contracts")
    )
    governance_risks = models.ManyToManyField(
        "GovernanceRisk",
        blank=True,
        related_name="planning_actions",
        verbose_name=gettext_lazy("Related corporate risks"),
    )
    linked_indicators = models.ManyToManyField(
        "PerformanceIndicator",
        blank=True,
        related_name="planning_actions",
        verbose_name=gettext_lazy("Monitoring indicators (KPI)"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning action")
        verbose_name_plural = gettext_lazy("Planning actions")
        constraints = [
            models.CheckConstraint(
                condition=_single_parent("objective", "tactical_objective", "operational_objective"),
                name="planning_action_single_objective",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_action_code"),
            models.CheckConstraint(
                condition=models.Q(estimated_cost__gte=0), name="planning_action_estimated_cost_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.solution_id and self.plan_revision_id != self.solution.plan_revision_id:
            raise ValidationError(gettext("The solution must belong to the action's revision."))
        from governance.services.action_alignment import validate_action_alignment

        validate_action_alignment(self)
        _validate_reference(
            self.initiative_type if self.initiative_type_id else None,
            ReferenceValueKind.INITIATIVE_TYPE,
            "initiative_type",
        )
        if self.strategic_action_id and (
            self.plan_revision.plan.kind != ICTPlanKind.TACTICAL
            or self.strategic_action.plan_revision_id != self.plan_revision.strategic_plan_revision_id
        ):
            raise ValidationError(
                {
                    "strategic_action": gettext(
                        "Select a macro action from the authorizing strategic revision."
                    )
                }
            )
        if self.execution_unit_id:
            cycle = self.plan_revision.plan.cycle
            if not self.execution_unit.active or (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.execution_unit_id).exists()
            ):
                raise ValidationError(
                    {"execution_unit": gettext("Select an active executing unit within the cycle scope.")}
                )
        if self.annex_id:
            visibility_levels = {"PUBLIC": 0, "INTERNAL": 1, "RESTRICTED": 2}
            if self.annex.plan_revision_id != self.plan_revision_id:
                raise ValidationError({"annex": gettext("The Annex shall be part of the same revision.")})
            if visibility_levels[self.visibility] < visibility_levels[self.annex.visibility]:
                raise ValidationError(
                    {"visibility": gettext("The action shall preserve the visibility of the Annex.")}
                )
        if self.planned_end and self.planned_start and self.planned_end < self.planned_start:
            raise ValidationError({"planned_end": gettext("The end cannot precede the beginning.")})
        if self.planned_start and self.planned_start < self.plan_revision.start_date:
            raise ValidationError({"planned_start": gettext("The action begins before the plan expires.")})
        if self.planned_end and self.planned_end > self.plan_revision.end_date:
            raise ValidationError(
                {"planned_end": gettext("The action shall end after the plan has been implemented.")}
            )
        if (
            self.predecessor_action_id
            and self.predecessor_action.plan_revision.plan_id != self.plan_revision.plan_id
        ):
            raise ValidationError(
                {"predecessor_action": gettext("The previous action must belong to the same plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Keep legacy clients that supplied only a strategic goal compatible.
        if (
            not any((self.objective_id, self.tactical_objective_id, self.operational_objective_id))
            and self.goal_id
        ):
            self.objective_id = self.goal.strategic_objective_id
        self.code = self.code.strip().upper()
        self.full_clean(
            exclude=[
                "needs",
                "services",
                "processes",
                "contracts",
                "governance_risks",
                "linked_indicators",
            ]
        )
        super().save(*args, **kwargs)

    @property
    def strategic_objective(self):
        if self.objective_id:
            return self.objective
        if self.tactical_objective_id:
            return self.tactical_objective.strategic_objective
        if self.operational_objective_id:
            return self.operational_objective.tactical_objective.strategic_objective
        return self.goal.strategic_objective if self.goal_id else None

    def served_key_results(self):
        """Key results of the IT strategic objective the action ultimately serves."""
        objective = self.strategic_objective
        return (
            objective.indicator_commitments.all() if objective else PlanningIndicatorCommitment.objects.none()
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningMilestone(ICTPlanRevisionContent):
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        related_name="milestones",
        verbose_name=gettext_lazy("Plan action"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    due_date = models.DateField(verbose_name=gettext_lazy("Time limit"))
    acceptance_criteria = models.TextField(verbose_name=gettext_lazy("Acceptance criteria"))

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same review.")})
        if (
            self.due_date
            and self.action_id
            and not (self.action.planned_start <= self.due_date <= self.action.planned_end)
        ):
            raise ValidationError(
                {"due_date": gettext("The milestone should be within the period of action.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Planning milestone")
        verbose_name_plural = gettext_lazy("Planning milestones")


class PlanningPersonnelActionKind(models.TextChoices):
    TRAINING = "TRAINING", gettext_lazy("Training")
    HIRING = "HIRING", gettext_lazy("Hiring or replacement")
    REALLOCATION = "REALLOCATION", gettext_lazy("Reallocation")


class PlanningPersonnelAction(ICTPlanRevisionContent):
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="personnel_details",
        verbose_name=gettext_lazy("Plan action"),
    )

    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    competency_gap = models.TextField(verbose_name=gettext_lazy("Need for training or personnel"))
    planned_response = models.TextField(verbose_name=gettext_lazy("Planned response"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_personnel_actions",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(verbose_name=gettext_lazy("Time limit"))
    estimated_people = models.PositiveIntegerField(
        default=1, verbose_name=gettext_lazy("Estimated number of people")
    )
    kind = models.CharField(
        max_length=12,
        choices=PlanningPersonnelActionKind.choices,
        blank=True,
        verbose_name=gettext_lazy("Kind of personnel action"),
    )
    training_track = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"kind": ReferenceValueKind.TRAINING_TRACK},
        verbose_name=gettext_lazy("Training track"),
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Unit"),
    )
    capability = models.ForeignKey(
        PlanningCapabilityAssessment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="personnel_actions",
        verbose_name=gettext_lazy("Diagnosed capability"),
        help_text=gettext_lazy("Capability gap from the diagnosis that this action addresses."),
    )
    needs = models.ManyToManyField(
        PlanningNeed,
        blank=True,
        related_name="planning_personnel_actions",
        verbose_name=gettext_lazy("Needs met"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning personnel action")
        verbose_name_plural = gettext_lazy("Planning personnel actions")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_personnel_action_code"
            )
        ]

    def clean(self) -> None:
        track = self.training_track if self.training_track_id else None
        _validate_reference(track, ReferenceValueKind.TRAINING_TRACK, "training_track")
        if track and self.kind != PlanningPersonnelActionKind.TRAINING:
            raise ValidationError({"training_track": gettext("Only training actions have a training track.")})
        if not self.plan_revision_id:
            return
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same review.")})
        cycle = self.plan_revision.plan.cycle
        if (
            self.unit_id
            and cycle.scope != PlanningScope.INSTITUTIONAL
            and not cycle.covered_units.filter(pk=self.unit_id).exists()
        ):
            raise ValidationError({"unit": gettext("Select a unit within the cycle scope.")})
        if self.capability_id and self.capability.foundation_id != self.plan_revision.foundation_id:
            raise ValidationError(
                {"capability": gettext("Select a capability from the diagnosis that grounds this plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class PlanningBudgetItem(ICTPlanRevisionContent):
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="budget_items",
        verbose_name=gettext_lazy("Plan action"),
    )
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Fiscal year"))
    category = models.CharField(max_length=120, verbose_name=gettext_lazy("Category"))
    funding_source = models.CharField(
        max_length=120, blank=True, verbose_name=gettext_lazy("Source of resources")
    )
    expense_nature = models.CharField(
        max_length=14,
        blank=True,
        verbose_name=gettext_lazy("Expense nature"),
        help_text=gettext_lazy(
            "Budget code such as 3.3.90.40; its prefix sets the economic class (CAPEX/OPEX)."
        ),
    )
    planned_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Estimated value"),
    )
    appropriation = models.ForeignKey(
        "BudgetAppropriation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="budget_items",
        verbose_name=gettext_lazy("Appropriation"),
        help_text=gettext_lazy(
            "Authorized credit that funds this item; the planned amounts it funds cannot exceed it."
        ),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning budget item")
        verbose_name_plural = gettext_lazy("Planning budget items")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "action", "fiscal_year", "category"],
                name="uniq_planning_budget_item",
            ),
            models.CheckConstraint(
                condition=models.Q(planned_amount__gte=0), name="planning_budget_item_amount_nonnegative"
            ),
        ]

    def clean(self) -> None:
        from governance.expense_nature import normalize_expense_nature

        self.expense_nature = normalize_expense_nature(self.expense_nature)
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same review.")})
        if self.plan_revision_id and not (
            self.plan_revision.start_date.year <= self.fiscal_year <= self.plan_revision.end_date.year
        ):
            raise ValidationError(
                {"fiscal_year": gettext("The financial year shall be in force of the plan.")}
            )
        if self.appropriation_id:
            if self.appropriation.fiscal_year != self.fiscal_year:
                raise ValidationError(
                    {"appropriation": gettext("Select an appropriation of the item's fiscal year.")}
                )
            # Tactical items detail strategic ones: only one layer may claim the credit.
            if self.plan_revision_id and self.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
                raise ValidationError(
                    {
                        "appropriation": gettext(
                            "Link appropriations in the tactical plan, not the strategic one."
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


def successor_action_ids(action_ids) -> set:
    """The actions and every later revision of them."""
    seen = frontier = set(action_ids)
    while frontier:
        frontier = (
            set(
                PlanningAction.objects.filter(predecessor_action_id__in=frontier).values_list("pk", flat=True)
            )
            - seen
        )
        seen = seen | frontier
    return seen


def action_lineage(action) -> set:
    """The action and every earlier revision of it."""
    ids = {action.pk}
    cursor = action
    while cursor.predecessor_action_id:
        if cursor.predecessor_action_id in ids:
            raise ValidationError(gettext("The action history contains a cycle."))
        ids.add(cursor.predecessor_action_id)
        cursor = cursor.predecessor_action
    return ids


def current_budget_item(item):
    """The budget item in force that continues ``item`` across plan revisions (itself if none)."""
    if not item.action_id or item.plan_revision.state == "APPROVED":
        return item
    return (
        PlanningBudgetItem.objects.filter(
            action_id__in=successor_action_ids({item.action_id}),
            plan_revision__state="APPROVED",
            fiscal_year=item.fiscal_year,
            category=item.category,
        ).first()
        or item
    )


def budget_item_lineage(item):
    """``item`` and its earlier revisions: the same action history, fiscal year and category."""
    if not item.action_id:
        return PlanningBudgetItem.objects.filter(pk=item.pk)
    return PlanningBudgetItem.objects.filter(
        action_id__in=action_lineage(item.action), fiscal_year=item.fiscal_year, category=item.category
    )


class PlanningCriticalSuccessFactor(ICTPlanRevisionContent):
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))

    class Meta:
        verbose_name = gettext_lazy("Planning critical success factor")
        verbose_name_plural = gettext_lazy("Planning critical success factors")


class PlanningRiskStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Open")
    TREATING = "TREATING", gettext_lazy("Under treatment")
    MONITORING = "MONITORING", gettext_lazy("In monitoring")
    CLOSED = "CLOSED", gettext_lazy("Closed")


class PlanningRiskResponse(models.TextChoices):
    AVOID = "AVOID", gettext_lazy("Avoid")
    MITIGATE = "MITIGATE", gettext_lazy("Mitigate")
    TRANSFER = "TRANSFER", gettext_lazy("Transfer / share")
    ACCEPT = "ACCEPT", gettext_lazy("Accept")


class PlanningRisk(ICTPlanRevisionContent):
    risk_register_justification = models.TextField(
        gettext_lazy("Justification of non-binding to the central registry"), blank=True
    )
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="plan_risks",
        verbose_name=gettext_lazy("Plan action"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent probability (1–5)"),
    )
    impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent impact (1–5)"),
    )
    response = models.CharField(
        max_length=16, choices=PlanningRiskResponse.choices, verbose_name=gettext_lazy("Risk response")
    )
    treatment = models.TextField(verbose_name=gettext_lazy("Risk treatment"))
    trigger = models.TextField(blank=True, verbose_name=gettext_lazy("Risk trigger"))
    contingency = models.TextField(blank=True, verbose_name=gettext_lazy("Contingency action"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_risks",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(verbose_name=gettext_lazy("Time limit"))
    baseline_status = models.CharField(
        max_length=12,
        choices=PlanningRiskStatus.choices,
        default=PlanningRiskStatus.OPEN,
        verbose_name=gettext_lazy("Initial situation"),
    )
    linked_risk = models.ForeignKey(
        "GovernanceRisk",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="planning_risk_definitions",
        verbose_name=gettext_lazy("Related corporate risk"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning risk")
        verbose_name_plural = gettext_lazy("Planning risks")
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_risk_code")
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same review.")})
        if self.linked_risk_id and self.plan_revision_id:
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.linked_risk.unit_id).exists()
            ):
                raise ValidationError(
                    {"linked_risk": gettext("The risk must be within the scope of the cycle.")}
                )

    def validate_risk_register(self) -> None:
        self.clean()
        if self.linked_risk_id:
            return
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError(gettext("Triage requires current risk policy."))
        if self.score >= policy.escalation_threshold or self.score > policy.tolerance_limit:
            raise ValidationError(
                gettext("The material risk {value0} requires a link with the central record.").format(
                    value0=f"{self.code}"
                )
            )
        if not self.risk_register_justification.strip():
            raise ValidationError(
                gettext("Link the risk {value0} to the central registry or justify non-binding.").format(
                    value0=f"{self.code}"
                )
            )

    @property
    def score(self) -> int:
        return self.probability * self.impact

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningPlanSection(ICTPlanRevisionContent):
    template_section = models.ForeignKey(
        PlanningTemplateSection,
        on_delete=models.PROTECT,
        related_name="plan_contents",
        verbose_name=gettext_lazy("Model section"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    body = models.TextField(verbose_name=gettext_lazy("Content"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning plan section")
        verbose_name_plural = gettext_lazy("Planning plan sections")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "template_section"], name="uniq_planning_plan_section"
            )
        ]

    def clean(self) -> None:
        if self.template_section.applies_to not in {None, "", self.plan_revision.plan.kind}:
            raise ValidationError(
                {"template_section": gettext("The section does not apply to this type of plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningGate(models.TextChoices):
    COMMITTEE_APPRAISAL = "COMMITTEE_APPRAISAL", gettext_lazy("Committee appraisal")
    WORK_PLAN = "WORK_PLAN", gettext_lazy("Work plan")
    NEEDS_INVENTORY = "NEEDS_INVENTORY", gettext_lazy("Inventory of needs")
    FINAL_DRAFT = "FINAL_DRAFT", gettext_lazy("Final draft")
    MONITORING_REPORT = "MONITORING_REPORT", gettext_lazy("Monitoring report")


class PlanningDecisionOutcome(models.TextChoices):
    APPROVED = "APPROVED", gettext_lazy("Approved")
    RETURNED = "RETURNED", gettext_lazy("Returned")


def planning_decision_upload_path(instance: PlanningDecision, filename: str) -> str:
    return f"governance/planning/decisions/{uuid.uuid4()}{Path(filename).suffix.lower()}"


class PlanningDecision(TimeStampedUUIDModel):
    external = models.BooleanField(default=False, editable=False, verbose_name=gettext_lazy("External"))
    gate = models.CharField(max_length=20, choices=PlanningGate.choices, verbose_name=gettext_lazy("Gate"))
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
        verbose_name=gettext_lazy("Foundation"),
    )
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
        verbose_name=gettext_lazy("Plan revision"),
    )
    monitoring_period = models.ForeignKey(
        "PlanningMonitoringPeriod",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
        verbose_name=gettext_lazy("Monitoring period"),
    )
    body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_decisions",
        verbose_name=gettext_lazy("Content"),
    )
    outcome = models.CharField(
        max_length=12, choices=PlanningDecisionOutcome.choices, verbose_name=gettext_lazy("Result")
    )
    reference = models.CharField(max_length=100, verbose_name=gettext_lazy("Reference"))
    decided_on = models.DateField(verbose_name=gettext_lazy("Date of decision"))
    opinion = models.TextField(verbose_name=gettext_lazy("Opinion"))
    evidence = models.FileField(
        upload_to=planning_decision_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("Evidence"),
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    evidence_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Evidence name"))
    evidence_sha256 = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Evidence sha256")
    )
    snapshot_hash = models.CharField(max_length=64, verbose_name=gettext_lazy("Snapshot hash"))
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="submitted_planning_decisions",
        verbose_name=gettext_lazy("Submitted by"),
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_planning_decisions",
        verbose_name=gettext_lazy("Recorded by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning decision")
        verbose_name_plural = gettext_lazy("Planning decisions")
        ordering = ["-decided_on", "-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        foundation__isnull=False, plan_revision__isnull=True, monitoring_period__isnull=True
                    )
                    | models.Q(
                        foundation__isnull=True, plan_revision__isnull=False, monitoring_period__isnull=True
                    )
                    | models.Q(
                        foundation__isnull=True, plan_revision__isnull=True, monitoring_period__isnull=False
                    )
                ),
                name="planning_decision_exactly_one_target",
            )
        ]

    def clean(self) -> None:
        if not self.external and self.recorded_by_id and self.recorded_by_id == self.submitted_by_id:
            raise ValidationError(
                {"recorded_by": gettext("The register must be different from the subject.")}
            )
        if bool(self.evidence) == bool(self.evidence_url):
            raise ValidationError(gettext("Please provide exactly one piece of evidence: PDF or URL."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("Recorded deliberations are immutable."))
        self.reference = self.reference.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Registered deliberations cannot be deleted."))


class PlanningArtifactKind(models.TextChoices):
    GENERATED_INTERNAL = "GENERATED_INTERNAL", gettext_lazy("Internal PDF generated")
    GENERATED_PUBLIC = "GENERATED_PUBLIC", gettext_lazy("Public PDF generated")
    SIGNED_INTERNAL = "SIGNED_INTERNAL", gettext_lazy("Signed internal PDF")
    SIGNED_PUBLIC = "SIGNED_PUBLIC", gettext_lazy("Public PDF signed")


class PlanningArtifactState(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    READY = "READY", gettext_lazy("Ready")
    FAILED = "FAILED", gettext_lazy("Failed")
    WITHDRAWN = "WITHDRAWN", gettext_lazy("Withdrawn")


def planning_artifact_upload_path(instance: PlanningArtifact, filename: str) -> str:
    return (
        f"governance/planning/artifacts/{instance.plan_revision_id}/"
        f"{uuid.uuid4()}{Path(filename).suffix.lower()}"
    )


class PlanningArtifact(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.PROTECT,
        related_name="artifacts",
        verbose_name=gettext_lazy("Plan revision"),
    )
    kind = models.CharField(
        max_length=20, choices=PlanningArtifactKind.choices, verbose_name=gettext_lazy("List")
    )
    state = models.CharField(
        max_length=12,
        choices=PlanningArtifactState.choices,
        default=PlanningArtifactState.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    file = models.FileField(
        upload_to=planning_artifact_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("CSV File"),
    )
    filename = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Filename"))
    size = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Size"))
    sha256 = models.CharField(max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Sha256"))
    generated_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Generated at"))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="uploaded_planning_artifacts",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="withdrawn_planning_artifacts",
        verbose_name=gettext_lazy("Withdrawn by"),
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Withdrawn at"))
    withdraw_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Withdraw reason"))

    class Meta:
        verbose_name = gettext_lazy("Planning artifact")
        verbose_name_plural = gettext_lazy("Planning artifacts")
        ordering = ["plan_revision", "kind", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "kind"],
                condition=models.Q(state=PlanningArtifactState.READY),
                name="uniq_ready_planning_artifact_kind",
            )
        ]

    @property
    def is_public(self) -> bool:
        return self.kind in {
            PlanningArtifactKind.GENERATED_PUBLIC,
            PlanningArtifactKind.SIGNED_PUBLIC,
        }

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.state == PlanningArtifactState.WITHDRAWN:
                raise ValidationError(gettext("Artifacts removed are immutable."))
            immutable = ("plan_revision_id", "kind", "file", "filename", "size", "sha256")
            if previous.file and any(getattr(previous, field) != getattr(self, field) for field in immutable):
                raise ValidationError(gettext("The contents of an artifact are immutable."))
            if self.state == PlanningArtifactState.WITHDRAWN and not (
                self.withdrawn_by_id and self.withdrawn_at and self.withdraw_reason.strip()
            ):
                raise ValidationError(gettext("Withdrawal requires responsible, date and justification."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Planning artifacts cannot be deleted."))


class PlanningMonitoringState(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Open")
    REVIEW = "REVIEW", gettext_lazy("In deliberation")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class PlanningMonitoringPeriod(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.PROTECT,
        related_name="monitoring_periods",
        verbose_name=gettext_lazy("Plan revision"),
    )
    period_start = models.DateField(verbose_name=gettext_lazy("Start of period"))
    period_end = models.DateField(verbose_name=gettext_lazy("End of period"))
    due_date = models.DateField(verbose_name=gettext_lazy("Time limit"))
    state = models.CharField(
        max_length=12,
        choices=PlanningMonitoringState.choices,
        default=PlanningMonitoringState.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    lessons_learned = models.TextField(blank=True, verbose_name=gettext_lazy("Lessons learned"))
    snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Snapshot")
    )
    content_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Content hash")
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_planning_monitoring_periods",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_monitoring_decisions",
        verbose_name=gettext_lazy("Decision recorder"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning monitoring period")
        verbose_name_plural = gettext_lazy("Planning monitoring periods")
        ordering = ["-period_end"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "period_start", "period_end"],
                name="uniq_planning_monitoring_period",
            )
        ]

    @property
    def is_final(self) -> bool:
        """The period that closes the plan validity: its report is the plan's results report."""
        return self.period_end == self.plan_revision.end_date

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date
            and self.due_date < timezone.localdate()
            and self.state
            in {
                PlanningMonitoringState.OPEN,
                PlanningMonitoringState.REVIEW,
                PlanningMonitoringState.RETURNED,
            }
        )

    def clean(self) -> None:
        if (
            self.plan_revision_id
            and self.plan_revision.state != ICTPlanRevisionState.APPROVED
            and self.state != PlanningMonitoringState.CANCELLED
        ):
            raise ValidationError({"plan_revision": gettext("Only approved plans can be monitored.")})
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError(
                {"period_end": gettext("The end of the period shall not precede the beginning.")}
            )
        if self.period_start and self.plan_revision_id and self.period_start < self.plan_revision.start_date:
            raise ValidationError(
                {"period_start": gettext("The period shall begin before the plan expires.")}
            )
        if self.period_end and self.plan_revision_id and self.period_end > self.plan_revision.end_date:
            raise ValidationError({"period_end": gettext("The period of validity of the plan shall end.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state == PlanningMonitoringState.APPROVED:
                raise ValidationError(gettext("Approved follow-up reports are immutable."))
            if previous and previous.state == PlanningMonitoringState.CANCELLED:
                raise ValidationError(gettext("Cancelled follow-up reports are immutable."))
            if previous and previous.state == PlanningMonitoringState.REVIEW:
                frozen = (
                    "plan_revision_id",
                    "period_start",
                    "period_end",
                    "due_date",
                    "lessons_learned",
                    "snapshot",
                    "content_hash",
                    "submitted_by_id",
                    "submitted_at",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(
                        gettext("The report submitted shall be unchanged during the decision.")
                    )
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningObjectiveUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="objective_updates",
        verbose_name=gettext_lazy("Period"),
    )
    objective_version = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="monitoring_updates",
        verbose_name=gettext_lazy("Objective version"),
    )
    status = models.CharField(
        max_length=12, choices=ObjectiveStatus.choices, verbose_name=gettext_lazy("Status")
    )
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=gettext_lazy("Progress (%)")
    )
    computed_progress_percent = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Progress calculated from key results (%)"),
    )
    deviation_reason = models.TextField(
        blank=True,
        verbose_name=gettext_lazy("Reason for differing from the calculated progress"),
    )
    narrative = models.TextField(verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_objective_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning objective update")
        verbose_name_plural = gettext_lazy("Planning objective updates")
        ordering = ["objective_version__objective__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["period", "objective_version"],
                name="uniq_planning_period_objective_update",
            )
        ]

    def clean(self) -> None:
        if (
            self.objective_version_id
            and self.objective_version.plan_revision_id != self.period.plan_revision_id
        ):
            raise ValidationError(
                {"objective_version": gettext("The objective does not belong to the monitored plan.")}
            )
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A goal achieved must be at 100%.")})
        if self.objective_version_id and self.period_id:
            self.computed_progress_percent = self.objective_version.key_result_progress(self.period)
        computed = self.computed_progress_percent
        if (
            computed is not None
            and self.progress_percent is not None
            and abs(self.progress_percent - computed) > 5
            and not self.deviation_reason.strip()
        ):
            raise ValidationError(
                {
                    "deviation_reason": gettext(
                        "Explain why the reported progress differs from the %(value)s%% calculated from key results."
                    )
                    % {"value": computed}
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


class PlanningActionUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="action_updates",
        verbose_name=gettext_lazy("Period"),
    )
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        related_name="progress_updates",
        verbose_name=gettext_lazy("Plan action"),
    )
    status = models.CharField(
        max_length=12, choices=PlanningActionStatus.choices, verbose_name=gettext_lazy("Status")
    )
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=gettext_lazy("Progress (%)")
    )
    narrative = models.TextField(verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_action_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning action update")
        verbose_name_plural = gettext_lazy("Planning action updates")
        ordering = ["action__code"]
        constraints = [
            models.UniqueConstraint(fields=["period", "action"], name="uniq_planning_period_action_update")
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the monitored plan.")})
        if self.status == PlanningActionStatus.COMPLETED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A completed action must be 100%.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


class PlanningPersonnelUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="personnel_updates",
        verbose_name=gettext_lazy("Period"),
    )
    personnel_action = models.ForeignKey(
        PlanningPersonnelAction,
        on_delete=models.PROTECT,
        related_name="progress_updates",
        verbose_name=gettext_lazy("Staff action"),
    )
    status = models.CharField(
        max_length=12, choices=PlanningActionStatus.choices, verbose_name=gettext_lazy("Status")
    )
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=gettext_lazy("Progress (%)")
    )
    people_reached = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("People reached"))
    narrative = models.TextField(verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_personnel_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning staff action update")
        verbose_name_plural = gettext_lazy("Planning staff action updates")
        ordering = ["personnel_action__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["period", "personnel_action"], name="uniq_planning_period_personnel_update"
            )
        ]

    def clean(self) -> None:
        if (
            self.personnel_action_id
            and self.personnel_action.plan_revision_id != self.period.plan_revision_id
        ):
            raise ValidationError(
                {"personnel_action": gettext("The action must belong to the monitored plan.")}
            )
        if self.status == PlanningActionStatus.COMPLETED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A completed action must be 100%.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


class PlanningIndicatorMeasurement(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="indicator_measurements",
        verbose_name=gettext_lazy("Period"),
    )
    commitment = models.ForeignKey(
        PlanningIndicatorCommitment,
        on_delete=models.PROTECT,
        related_name="monitoring_measurements",
        verbose_name=gettext_lazy("Commitment"),
    )
    measurement = models.ForeignKey(
        "IndicatorMeasurement",
        on_delete=models.PROTECT,
        related_name="planning_links",
        verbose_name=gettext_lazy("Measurement"),
    )
    narrative = models.TextField(blank=True, verbose_name=gettext_lazy("Period report"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_indicator_measurements",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning indicator measurement")
        verbose_name_plural = gettext_lazy("Planning indicator measurements")
        constraints = [
            models.UniqueConstraint(
                fields=["period", "commitment"],
                name="uniq_planning_period_indicator_measurement",
            )
        ]

    def clean(self) -> None:
        revision_ids = {self.period.plan_revision_id}
        if self.period.plan_revision.strategic_plan_revision_id:
            revision_ids.add(self.period.plan_revision.strategic_plan_revision_id)
        if self.commitment_id and self.commitment.plan_revision_id not in revision_ids:
            raise ValidationError(
                {"commitment": gettext("The commitment doesn't belong to the monitored plan.")}
            )
        if self.measurement_id and self.commitment_id:
            if self.measurement.indicator_id != self.commitment.indicator_id:
                raise ValidationError(
                    {"measurement": gettext("The measurement belongs to another indicator.")}
                )
            if (
                self.measurement.period_start != self.period.period_start
                or self.measurement.period_end != self.period.period_end
            ):
                raise ValidationError(
                    {"measurement": gettext("The measurement shall cover exactly the period monitored.")}
                )
            if (
                self.measurement.state != MeasurementState.APPROVED
                and self.measurement.source_monitoring_period_id != self.period_id
            ):
                raise ValidationError(
                    {
                        "measurement": gettext(
                            "Only a measurement approved or created in this period can be used."
                        )
                    }
                )
            source_period_id = self.measurement.source_monitoring_period_id
            if source_period_id and source_period_id != self.period_id:
                source_link = (
                    type(self)
                    .objects.filter(
                        period_id=source_period_id,
                        measurement_id=self.measurement_id,
                    )
                    .select_related(
                        "commitment",
                        "period__plan_revision__plan",
                    )
                    .first()
                )
                if source_link is None or source_link.period.state != PlanningMonitoringState.APPROVED:
                    raise ValidationError(
                        {"measurement": gettext("The source of measurement planning is not approved.")}
                    )
                source_cycle_id = source_link.period.plan_revision.plan.cycle_id
                target_cycle_id = self.period.plan_revision.plan.cycle_id
                if (
                    source_cycle_id != target_cycle_id
                    and source_link.commitment.visibility != PlanningVisibility.PUBLIC
                ):
                    raise ValidationError(
                        {"measurement": (gettext("Only public measurements can be reused in another cycle."))}
                    )
                visibility_rank = {
                    PlanningVisibility.PUBLIC: 0,
                    PlanningVisibility.INTERNAL: 1,
                    PlanningVisibility.RESTRICTED: 2,
                }
                if (
                    source_cycle_id == target_cycle_id
                    and visibility_rank[self.commitment.visibility]
                    < visibility_rank[source_link.commitment.visibility]
                ):
                    raise ValidationError(
                        {"measurement": (gettext("Reuse cannot increase the visibility of the measurement."))}
                    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        direction = self.commitment.definition_snapshot["direction"]["code"]
        return evaluate(direction, self.measurement.actual_value, self.commitment.target_value)

    @property
    def result_label(self) -> str:
        return MeasurementResult(self.result).label


class PlanningBudgetExecution(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="budget_updates",
        verbose_name=gettext_lazy("Period"),
    )
    budget_item = models.ForeignKey(
        PlanningBudgetItem,
        on_delete=models.PROTECT,
        related_name="execution_updates",
        verbose_name=gettext_lazy("Budget item"),
    )
    committed_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Compromised value"),
    )
    executed_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Executed value"),
    )
    narrative = models.TextField(blank=True, verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_budget_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning budget execution")
        verbose_name_plural = gettext_lazy("Planning budget executions")
        constraints = [
            models.UniqueConstraint(
                fields=["period", "budget_item"], name="uniq_planning_period_budget_update"
            ),
            models.CheckConstraint(
                condition=models.Q(committed_amount__gte=0),
                name="planning_budget_execution_committed_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(executed_amount__gte=0),
                name="planning_budget_execution_executed_nonnegative",
            ),
        ]

    def clean(self) -> None:
        if self.budget_item_id and self.budget_item.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError(
                {"budget_item": gettext("The budget doesn't belong to the monitored plan.")}
            )
        if self.executed_amount > self.committed_amount:
            raise ValidationError(
                {"executed_amount": gettext("The executed amount cannot exceed the committed amount.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


class PlanningRiskUpdate(TimeStampedUUIDModel):
    linked_risk = models.ForeignKey(
        "GovernanceRisk",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_monitoring_updates",
        verbose_name=gettext_lazy("Risk of the central registry"),
    )
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="risk_updates",
        verbose_name=gettext_lazy("Period"),
    )
    risk = models.ForeignKey(
        PlanningRisk,
        on_delete=models.PROTECT,
        related_name="updates",
        verbose_name=gettext_lazy("Risk of the plan"),
    )
    status = models.CharField(
        max_length=12, choices=PlanningRiskStatus.choices, verbose_name=gettext_lazy("Status")
    )
    probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent probability (1–5)"),
    )
    impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent impact (1–5)"),
    )
    narrative = models.TextField(verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_risk_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning risk update")
        verbose_name_plural = gettext_lazy("Planning risk updates")
        constraints = [
            models.UniqueConstraint(fields=["period", "risk"], name="uniq_planning_period_risk_update")
        ]

    def clean(self) -> None:
        if self.risk_id and self.risk.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError({"risk": gettext("The risk doesn't belong to the monitored plan.")})
        if self.linked_risk_id and self.period_id:
            cycle = self.period.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.linked_risk.unit_id).exists()
            ):
                raise ValidationError(
                    {"linked_risk": gettext("The risk must be within the scope of the cycle.")}
                )

    def validate_risk_register(self) -> None:
        self.clean()
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError(gettext("Monitoring requires current risk policy."))
        score = self.probability * self.impact
        if (score >= policy.escalation_threshold or score > policy.tolerance_limit) and not (
            self.linked_risk_id or self.risk.linked_risk_id
        ):
            raise ValidationError(
                gettext("Link the material risk {value0} to the central record in the follow-up.").format(
                    value0=f"{self.risk.code}"
                )
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


class GuidingDocumentKind(models.TextChoices):
    INSTITUTIONAL_PLAN = "INSTITUTIONAL_PLAN", gettext_lazy("Organizational plan")
    POLICY = "POLICY", gettext_lazy("Policy")
    STANDARD = "STANDARD", gettext_lazy("Standard")
    PROCEDURE = "PROCEDURE", gettext_lazy("Procedure")
    GUIDELINE = "GUIDELINE", gettext_lazy("Guideline")
    LAW = "LAW", gettext_lazy("Law")
    REGULATION = "REGULATION", gettext_lazy("Regulation")
    FRAMEWORK = "FRAMEWORK", gettext_lazy("Framework")
    CONTRACTUAL = "CONTRACTUAL", gettext_lazy("Contractual obligation")


class GuidingDocumentVisibility(models.TextChoices):
    INTERNAL = "INTERNAL", gettext_lazy("Internal")
    PUBLISHABLE = "PUBLISHABLE", gettext_lazy("Publishable")


class GuidingDocumentRevisionState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    SUPERSEDED = "SUPERSEDED", gettext_lazy("Replaced")
    REVOKED = "REVOKED", gettext_lazy("Repealed")


class GuidingDocumentSourceKind(models.TextChoices):
    FILE = "FILE", gettext_lazy("PDF File")
    LINK = "LINK", gettext_lazy("Official link")


class GuidingDocument(TimeStampedUUIDModel):
    code = models.CharField(max_length=80, verbose_name=gettext_lazy("Code"))
    kind = models.CharField(
        max_length=24, choices=GuidingDocumentKind.choices, verbose_name=gettext_lazy("List")
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_documents",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_guiding_documents",
        verbose_name=gettext_lazy("Owner"),
    )
    slug = models.SlugField(max_length=220, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    visibility = models.CharField(
        max_length=12,
        choices=GuidingDocumentVisibility.choices,
        default=GuidingDocumentVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    current_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_documents",
        verbose_name=gettext_lazy("Current revision"),
    )

    class Meta:
        verbose_name = gettext_lazy("Guiding document")
        verbose_name_plural = gettext_lazy("Guiding documents")
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_guiding_document_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_guiding_document_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN and self.unit_id:
            raise ValidationError({"unit": gettext("Organizational plans should have organizational scope.")})
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values("unit_id", "kind").first()
            if (
                previous
                and (previous["unit_id"] != self.unit_id or previous["kind"] != self.kind)
                and self.revisions.exists()
            ):
                raise ValidationError(
                    gettext("The type and scope of the document cannot change after creating a revision.")
                )
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError(
                    {"owner": gettext("The person responsible for the document shall be active.")}
                )
            if not has_action_capability(
                self.owner,
                CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError(
                    {"owner": gettext("The person responsible shall act within the scope of the document.")}
                )
        if self.current_revision_id and self.current_revision.document_id != self.pk:
            raise ValidationError(
                {"current_revision": gettext("The current revision must belong to the document.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(self.code)[:180] or "guiding-document"
            if self.unit_id:
                base = f"{base}-{str(self.unit_id)[:8]}"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.current_revision_id:
            return f"{self.code} — {self.current_revision.title}"
        return self.code


def guiding_document_upload_path(instance: GuidingDocumentRevision, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"governance/guiding-documents/{instance.document_id}/{uuid.uuid4()}{suffix}"


class GuidingDocumentRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("document_id",)

    _FROZEN_AFTER_SUBMISSION = (
        "document_id",
        "revision",
        "title",
        "summary",
        "issuer",
        "reference",
        "jurisdiction",
        "approval_body_id",
        "published_on",
        "effective_from",
        "effective_to",
        "next_review",
        "catalog_release_id",
        "source_kind",
        "url",
        "original_name",
        "mime_type",
        "size",
        "source_sha256",
        "content_hash",
        "created_by_id",
        "submitted_by_id",
        "submitted_at",
        "mission",
        "vision",
        "values",
    )

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="revisions",
        verbose_name=gettext_lazy("Document"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    state = models.CharField(
        max_length=12,
        choices=GuidingDocumentRevisionState.choices,
        default=GuidingDocumentRevisionState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    summary = models.TextField(verbose_name=gettext_lazy("Summary"))
    mission = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational plan mission."),
        verbose_name=gettext_lazy("Mission"),
    )
    vision = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational plan vision."),
        verbose_name=gettext_lazy("Vision"),
    )
    values = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational values, one per line."),
        verbose_name=gettext_lazy("Values"),
    )
    issuer = models.CharField(max_length=255, verbose_name=gettext_lazy("Issuer"))
    reference = models.CharField(max_length=180, verbose_name=gettext_lazy("Reference"))
    jurisdiction = models.CharField(max_length=180, blank=True, verbose_name=gettext_lazy("Jurisdiction"))
    approval_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
        verbose_name=gettext_lazy("Approving body"),
    )
    published_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Published on"))
    effective_from = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Start of validity"))
    effective_to = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("End of term"))
    next_review = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Next revision"))
    catalog_release = models.ForeignKey(
        "compliance.SCFCatalogRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_document_revisions",
        verbose_name=gettext_lazy("SCF catalog version"),
    )
    controls = models.ManyToManyField(
        "compliance.SCFControl",
        blank=True,
        related_name="guiding_document_revisions",
        verbose_name=gettext_lazy("Controls"),
    )
    source_kind = models.CharField(
        max_length=8, choices=GuidingDocumentSourceKind.choices, verbose_name=gettext_lazy("Official source")
    )
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))
    file = models.FileField(
        upload_to=guiding_document_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("CSV File"),
    )
    original_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Original name"))
    mime_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Mime type"))
    size = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Size"))
    source_sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Source sha256"))
    content_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Content hash")
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_guiding_document_revisions",
        verbose_name=gettext_lazy("Created by"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_guiding_document_revisions",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_guiding_document_revisions",
        verbose_name=gettext_lazy("Reviewer"),
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_guiding_document_revisions",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="revoked_guiding_document_revisions",
        verbose_name=gettext_lazy("Revoked by"),
    )
    revoked_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Revoked at"))
    revoke_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Revoke reason"))

    class Meta:
        verbose_name = gettext_lazy("Guiding document revision")
        verbose_name_plural = gettext_lazy("Guiding document revisions")
        ordering = ["document", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "revision"],
                name="uniq_guiding_document_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(
                    state__in=[
                        GuidingDocumentRevisionState.DRAFT,
                        GuidingDocumentRevisionState.REVIEW,
                        GuidingDocumentRevisionState.RETURNED,
                    ]
                ),
                name="uniq_guiding_document_open_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(state=GuidingDocumentRevisionState.APPROVED),
                name="uniq_guiding_document_approved_revision",
            ),
        ] + semver_constraints("guiding", ["document"])
        indexes = [
            models.Index(fields=["state", "next_review"], name="guiding_doc_review_idx"),
            models.Index(fields=["state", "effective_to"], name="guiding_doc_expiry_idx"),
        ]

    def clean(self) -> None:
        if self.source_kind == GuidingDocumentSourceKind.FILE:
            if not self.file:
                raise ValidationError({"file": gettext("Select the PDF file.")})
            if self.url:
                raise ValidationError({"url": gettext("A file revision cannot have a link.")})
        elif self.source_kind == GuidingDocumentSourceKind.LINK:
            if not self.url:
                raise ValidationError({"url": gettext("Report the official link.")})
            if self.file:
                raise ValidationError({"file": gettext("A link revision cannot have a file.")})
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError(
                {"effective_to": gettext("The end of the term cannot precede the beginning.")}
            )
        if self.next_review and self.effective_from and self.next_review < self.effective_from:
            raise ValidationError(
                {"next_review": gettext("The review shall not precede the beginning of the period.")}
            )
        # An existing revision keeps a body deactivated after selection, so returning it
        # for correction still saves; submission rechecks the body is active.
        if (
            self.approval_body_id
            and not self.approval_body.active
            and not type(self).objects.filter(pk=self.pk, approval_body_id=self.approval_body_id).exists()
        ):
            raise ValidationError({"approval_body": gettext("Select an active approving instance.")})
        if self.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
            if self.catalog_release_id:
                raise ValidationError(
                    {"catalog_release": gettext("Organizational plans do not use SCF catalog.")}
                )
            if not self.effective_from or not self.effective_to:
                raise ValidationError(
                    {"effective_from": gettext("Please inform the full duration of the organizational plan.")}
                )
            if not self.approval_body_id:
                raise ValidationError(
                    {"approval_body": gettext("Inform the approval body of the organizational plan.")}
                )
        elif not self.catalog_release_id:
            raise ValidationError(
                {"catalog_release": gettext("Select the SCF catalog applicable to the document.")}
            )
        if self.approval_body_id and self.approval_body.unit_id not in {
            None,
            self.document.unit_id,
        }:
            raise ValidationError(
                {"approval_body": gettext("The approving body shall be organizational or of the same unit.")}
            )

    @property
    def effective_status(self) -> str:
        if self.state == GuidingDocumentRevisionState.REVOKED:
            return "REVOKED"
        if (
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.effective_to
            and self.effective_to < timezone.localdate()
        ):
            return "EXPIRED"
        return self.state

    @property
    def review_due(self) -> bool:
        return bool(
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.next_review
            and self.next_review <= timezone.localdate()
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            if self.state != GuidingDocumentRevisionState.DRAFT:
                raise ValidationError(gettext("A revision should be created as a draft."))
        else:
            previous = type(self).objects.get(pk=self.pk)
            allowed_transitions = {
                GuidingDocumentRevisionState.DRAFT: {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.REVIEW,
                },
                GuidingDocumentRevisionState.REVIEW: {
                    GuidingDocumentRevisionState.REVIEW,
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.APPROVED,
                },
                GuidingDocumentRevisionState.RETURNED: {
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.REVIEW,
                },
            }
            if self.state not in allowed_transitions.get(previous.state, set()):
                if previous.state == GuidingDocumentRevisionState.REVIEW:
                    raise ValidationError(gettext("Submission reviews are immutable."))
                raise ValidationError(gettext("Approved reviews are immutable."))
            if (
                previous.state == GuidingDocumentRevisionState.REVIEW
                and self.state != GuidingDocumentRevisionState.RETURNED
            ):
                changed = any(
                    getattr(previous, field) != getattr(self, field)
                    for field in self._FROZEN_AFTER_SUBMISSION
                )
                if previous.file.name != self.file.name:
                    changed = True
                if changed:
                    raise ValidationError(gettext("Submission reviews are immutable."))
        self.clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}:
            raise ValidationError(gettext("Only editable revisions can be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1} — {value2}").format(
            value0=f"{self.document.code}", value1=f"{self.semver}", value2=f"{self.title}"
        )


class InstitutionalTheme(TimeStampedUUIDModel):
    """Strategic theme grouping institutional objectives within an institutional plan revision."""

    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_themes",
        verbose_name=gettext_lazy("Review of the organizational document"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational theme")
        verbose_name_plural = gettext_lazy("Organizational themes")
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "code"],
                name="uniq_institutional_theme_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self.document_revision_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {"document_revision": gettext("Themes can only integrate organizational plans.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError(gettext("The review of the theme is immutable."))
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Themes can only change in an editable review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Themes can only be deleted from an editable review."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class InstitutionalObjective(TimeStampedUUIDModel):
    """Stable identity for an OEI throughout revisions of one institutional plan."""

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="institutional_objectives",
        verbose_name=gettext_lazy("Document"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))

    class Meta:
        verbose_name = gettext_lazy("Organizational objective")
        verbose_name_plural = gettext_lazy("Organizational objectives")
        ordering = ["document", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "code"],
                name="uniq_institutional_objective_document_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {"document": gettext("organizational objectives can only belong to organizational plans.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_id != self.document_id or previous.code != self.code:
                raise ValidationError(
                    gettext("The document and code of the organizational objective are immutable.")
                )
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.versions.exists():
            raise ValidationError(gettext("An organizational goal with version history cannot be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return self.code


class InstitutionalObjectiveVersion(TimeStampedUUIDModel):
    objective = models.ForeignKey(
        InstitutionalObjective,
        on_delete=models.PROTECT,
        related_name="versions",
        verbose_name=gettext_lazy("Objective"),
    )
    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_objective_versions",
        verbose_name=gettext_lazy("Review of the organizational document"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    expected_outcome = models.TextField(verbose_name=gettext_lazy("Expected result"))
    theme = models.ForeignKey(
        InstitutionalTheme,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="objectives",
        verbose_name=gettext_lazy("Strategic theme"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational objective version")
        verbose_name_plural = gettext_lazy("Organizational objective versions")
        ordering = ["sort_order", "objective__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "objective"],
                name="uniq_institutional_objective_revision",
            )
        ]

    def clean(self) -> None:
        if not self.document_revision_id or not self.objective_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {
                    "document_revision": gettext(
                        "organizational objectives can only integrate organizational plans."
                    )
                }
            )
        if self.objective.document_id != self.document_revision.document_id:
            raise ValidationError(
                {
                    "objective": gettext(
                        "The organizational objective must belong to the same organizational plan."
                    )
                }
            )
        if self.theme_id and self.theme.document_revision_id != self.document_revision_id:
            raise ValidationError({"theme": gettext("The theme should be the same.")})
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("organizational objectives can only change in an editable review."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError(gettext("The review of the organizational objective is unchangeable."))
            if previous.objective_id != self.objective_id:
                raise ValidationError(gettext("The identity of the organizational goal is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(
                gettext("organizational objectives can only be deleted from an editable review.")
            )
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if not objective.versions.exists():
            objective.delete()
        return result

    @property
    def code(self) -> str:
        return self.objective.code

    def __str__(self) -> str:
        return f"{self.objective.code} — {self.title}"


class InstitutionalIndicatorTarget(TimeStampedUUIDModel):
    """Annual quantitative target for an institutional objective indicator."""

    institutional_objective_version = models.ForeignKey(
        InstitutionalObjectiveVersion,
        on_delete=models.CASCADE,
        related_name="indicator_targets",
        verbose_name=gettext_lazy("Institutional objective version"),
    )
    indicator = models.ForeignKey(
        "PerformanceIndicator",
        on_delete=models.PROTECT,
        related_name="institutional_targets",
        verbose_name=gettext_lazy("Plan indicator"),
    )
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Fiscal year"))
    baseline_value = models.DecimalField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Reference value")
    )
    target_value = models.DecimalField(
        max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Target value")
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational indicator target")
        verbose_name_plural = gettext_lazy("Organizational indicator targets")
        ordering = ["institutional_objective_version", "indicator__code", "fiscal_year"]
        constraints = [
            models.UniqueConstraint(
                fields=["institutional_objective_version", "indicator", "fiscal_year"],
                name="uniq_institutional_indicator_target",
            )
        ]

    def clean(self) -> None:
        if not self.institutional_objective_version_id or not self.indicator_id:
            return
        if self.indicator.institutional_objective_id != self.institutional_objective_version.objective_id:
            raise ValidationError(
                {"indicator": gettext("The indicator shall be linked to this organizational objective.")}
            )
        revision = self.institutional_objective_version.document_revision
        if revision.effective_from and self.fiscal_year < revision.effective_from.year:
            raise ValidationError(
                {"fiscal_year": gettext("The exercise shall not precede the beginning of the plan.")}
            )
        if revision.effective_to and self.fiscal_year > revision.effective_to.year:
            raise ValidationError({"fiscal_year": gettext("The exercise cannot exceed the end of the plan.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.institutional_objective_version_id != self.institutional_objective_version_id:
                raise ValidationError(
                    gettext("The version of the organizational goal of the goal is unchangeable.")
                )
        revision_state = (
            GuidingDocumentRevision.objects.filter(
                pk=self.institutional_objective_version.document_revision_id
            )
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Goals can only change in an editable review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.institutional_objective_version.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Targets can only be deleted from an editable review."))
        return super().delete(*args, **kwargs)

    def progress(self, measurement, today=None):
        return performance.key_result(
            direction=self.indicator.direction,
            baseline=self.baseline_value,
            target=self.target_value,
            value=measurement.actual_value if measurement else None,
            start=date(self.fiscal_year, 1, 1),
            end=date(self.fiscal_year, 12, 31),
            today=today or timezone.localdate(),
        )

    def __str__(self) -> str:
        return f"{self.indicator.code} {self.fiscal_year} — {self.target_value}"


class RiskResponse(models.TextChoices):
    AVOID = "AVOID", gettext_lazy("Avoid")
    MITIGATE = "MITIGATE", gettext_lazy("Mitigate")
    TRANSFER = "TRANSFER", gettext_lazy("Transfer / share")
    ACCEPT = "ACCEPT", gettext_lazy("Accept")


class RiskStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Open")
    TREATING = "TREATING", gettext_lazy("Under treatment")
    MONITORING = "MONITORING", gettext_lazy("In monitoring")
    CLOSED = "CLOSED", gettext_lazy("Closed")


class RiskPolicyState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    SUPERSEDED = "SUPERSEDED", gettext_lazy("Replaced")


def default_risk_policy_review_date() -> date:
    return timezone.localdate() + timedelta(days=365)


class RiskPolicy(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ()

    """The institution-wide risk scale and decision boundaries."""

    version = models.PositiveIntegerField(unique=True, verbose_name=gettext_lazy("Version"))
    state = models.CharField(
        max_length=12,
        choices=RiskPolicyState.choices,
        default=RiskPolicyState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    medium_threshold = models.PositiveSmallIntegerField(
        default=6,
        validators=[MinValueValidator(2), MaxValueValidator(25)],
        verbose_name=gettext_lazy("Medium threshold"),
    )
    high_threshold = models.PositiveSmallIntegerField(
        default=12,
        validators=[MinValueValidator(3), MaxValueValidator(25)],
        verbose_name=gettext_lazy("High threshold"),
    )
    critical_threshold = models.PositiveSmallIntegerField(
        default=20,
        validators=[MinValueValidator(4), MaxValueValidator(25)],
        verbose_name=gettext_lazy("Critical threshold"),
    )
    appetite_limit = models.PositiveSmallIntegerField(
        default=6,
        validators=[MinValueValidator(1), MaxValueValidator(25)],
        verbose_name=gettext_lazy("Appetite limit"),
    )
    tolerance_limit = models.PositiveSmallIntegerField(
        default=12,
        validators=[MinValueValidator(1), MaxValueValidator(25)],
        verbose_name=gettext_lazy("Tolerance limit"),
    )
    escalation_threshold = models.PositiveSmallIntegerField(
        default=12,
        validators=[MinValueValidator(1), MaxValueValidator(25)],
        verbose_name=gettext_lazy("Escalation threshold"),
    )
    effective_from = models.DateField(
        default=timezone.localdate, verbose_name=gettext_lazy("Start of validity")
    )
    next_review = models.DateField(
        default=default_risk_policy_review_date, verbose_name=gettext_lazy("Next revision")
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_risk_policies",
        verbose_name=gettext_lazy("Created by"),
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_risk_policies",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))

    class Meta:
        constraints = semver_constraints("riskpolicy", [])
        verbose_name = gettext_lazy("Risk policy")
        verbose_name_plural = gettext_lazy("Risk policies")
        ordering = ["-version"]

    def clean(self) -> None:
        if not self.version:
            raise ValidationError({"version": gettext("Inform the policy version.")})
        if not self.medium_threshold < self.high_threshold < self.critical_threshold:
            raise ValidationError(gettext("The thresholds should follow the mean order < high < critical."))
        if self.appetite_limit > self.tolerance_limit:
            raise ValidationError({"tolerance_limit": gettext("Tolerance cannot be less than appetite.")})
        if self.escalation_threshold < self.tolerance_limit:
            raise ValidationError(
                {"escalation_threshold": gettext("Escalation cannot occur below tolerance.")}
            )
        if self.next_review < self.effective_from:
            raise ValidationError({"next_review": gettext("The review should take place after expiry.")})
        if self.state == RiskPolicyState.APPROVED and not self.approved_by_id and self.version != 1:
            raise ValidationError(
                {"approved_by": gettext("An approved policy shall record the approval authority.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        from django.db import router

        from core.semver import lock_scope

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with lock_scope(type(self), {}, using):
            if self._state.adding and getattr(self, "_automatic_policy_number", False):
                self.version = (
                    type(self)
                    .objects.using(using)
                    .order_by("-version")
                    .values_list("version", flat=True)
                    .first()
                    or 0
                ) + 1
            if self.pk:
                previous = type(self).objects.filter(pk=self.pk).first()
                if previous and previous.state in {
                    RiskPolicyState.APPROVED,
                    RiskPolicyState.SUPERSEDED,
                }:
                    tracked_fields = (
                        "version",
                        "state",
                        "medium_threshold",
                        "high_threshold",
                        "critical_threshold",
                        "appetite_limit",
                        "tolerance_limit",
                        "escalation_threshold",
                        "effective_from",
                        "next_review",
                        "notes",
                        "created_by_id",
                        "approved_by_id",
                        "approved_at",
                    )
                    if any(getattr(previous, field) != getattr(self, field) for field in tracked_fields):
                        raise ValidationError(gettext("Approved or replaced policies are immutable."))
            self.full_clean()
            super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        return (
            cls.objects.filter(
                state=RiskPolicyState.APPROVED,
                effective_from__lte=timezone.localdate(),
            )
            .order_by("-effective_from", "-version")
            .first()
        )

    def level_for_score(self, score: int) -> Criticality:
        if score >= self.critical_threshold:
            return Criticality.CRITICAL
        if score >= self.high_threshold:
            return Criticality.HIGH
        if score >= self.medium_threshold:
            return Criticality.MEDIUM
        return Criticality.LOW


def risk_level_code(score: int, policy: RiskPolicy | None = None) -> Criticality:
    policy = policy or RiskPolicy.current()
    if policy:
        return policy.level_for_score(score)
    if score >= 20:
        return Criticality.CRITICAL
    if score >= 12:
        return Criticality.HIGH
    if score >= 6:
        return Criticality.MEDIUM
    return Criticality.LOW


def risk_level(score: int, policy: RiskPolicy | None = None) -> str:
    return str(risk_level_code(score, policy).label)


class GovernanceRisk(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        Product, blank=True, related_name="governancerisks", verbose_name=gettext_lazy("Products")
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="governancerisks", verbose_name=gettext_lazy("Applications")
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="governancerisks",
        verbose_name=gettext_lazy("Configuration Items"),
    )
    program = models.ForeignKey(
        "governance.RiskManagementProgram",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risks",
        verbose_name=gettext_lazy("Program"),
    )
    institutional_id = models.CharField(
        max_length=40,
        unique=True,
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Institutional id"),
    )
    institutionalized_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Institutionalized at")
    )
    risk_factors = models.TextField(gettext_lazy("Risk factors"), blank=True)
    observations = models.TextField(gettext_lazy("Observation"), blank=True)
    external_decision_required = models.BooleanField(
        gettext_lazy("Depends on external decision"), default=False
    )
    requested_resources = models.TextField(gettext_lazy("Resources requested"), blank=True)
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="risks",
        limit_choices_to={"kind": ReferenceValueKind.RISK_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    unit = models.ForeignKey(
        OrganizationUnit, on_delete=models.PROTECT, related_name="risks", verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_risks",
        verbose_name=gettext_lazy("Owner"),
    )
    probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent probability (1–5)"),
    )
    impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent impact (1–5)"),
    )
    residual_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Residual probability (1–5)"),
    )
    residual_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Residual impact (1–5)"),
    )
    response = models.CharField(
        max_length=12, choices=RiskResponse.choices, verbose_name=gettext_lazy("Risk response")
    )
    treatment_plan = models.TextField(verbose_name=gettext_lazy("Treatment plan"))
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit"))
    next_review = models.DateField(verbose_name=gettext_lazy("Next revision"))
    status = models.CharField(
        max_length=12,
        choices=RiskStatus.choices,
        default=RiskStatus.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="risks", verbose_name=gettext_lazy("Services")
    )
    processes = models.ManyToManyField(
        ITProcess, blank=True, related_name="risks", verbose_name=gettext_lazy("Processes")
    )
    contracts = models.ManyToManyField(
        Contract, blank=True, related_name="risks", verbose_name=gettext_lazy("Contracts")
    )
    program_controls = models.ManyToManyField(
        "compliance.ProgramControl",
        through="GovernanceRiskControl",
        blank=True,
        related_name="governance_risks",
        verbose_name=gettext_lazy("Program controls"),
    )

    class Meta:
        verbose_name = gettext_lazy("Governance risk")
        verbose_name_plural = gettext_lazy("Governance risks")
        ordering = ["status", "-impact", "-probability", "code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="uniq_risk_unit_code")]

    def clean(self) -> None:
        from governance.services.risks import validate_risk_owner

        validate_risk_owner(self.owner if self.owner_id else None, self.unit_id)
        self.code = self.code.strip().upper()
        _validate_reference(
            self.category if self.category_id else None, ReferenceValueKind.RISK_CATEGORY, "category"
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        from governance.services.risks import validate_risk_owner

        validate_risk_owner(self.owner if self.owner_id else None, self.unit_id)
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.program_id and any(
                getattr(previous, f) != getattr(self, f)
                for f in ("program_id", "institutional_id", "institutionalized_at")
            ):
                raise ValidationError(gettext("Entrance and organizational risk ID are immutable."))
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def inherent_score(self) -> int:
        return self.probability * self.impact

    @property
    def residual_score(self) -> int:
        return self.residual_probability * self.residual_impact

    @property
    def inherent_level(self) -> str:
        return risk_level(self.inherent_score)

    @property
    def residual_level(self) -> str:
        return risk_level(self.residual_score)

    @property
    def residual_level_code(self) -> Criticality:
        return risk_level_code(self.residual_score)

    @property
    def review_overdue(self) -> bool:
        return self.status != RiskStatus.CLOSED and (
            self.next_review < timezone.localdate()
            or (self.response == RiskResponse.ACCEPT and not self.acceptance_valid)
        )

    @property
    def acceptance_valid(self) -> bool:
        if self.response != RiskResponse.ACCEPT:
            return False
        latest = self.assessments.first()
        policy = RiskPolicy.current()
        return bool(
            latest
            and latest.response == RiskResponse.ACCEPT
            and latest.accepted_until
            and latest.accepted_until >= timezone.localdate()
            and policy
            and self.residual_score <= policy.tolerance_limit
            and self.residual_score < policy.escalation_threshold
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class GovernanceRiskControl(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        GovernanceRisk,
        on_delete=models.CASCADE,
        related_name="control_links",
        verbose_name=gettext_lazy("Risk of the plan"),
    )
    program_control = models.ForeignKey(
        "compliance.ProgramControl",
        on_delete=models.PROTECT,
        related_name="risk_links",
        verbose_name=gettext_lazy("Program control"),
    )
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="linked_risk_controls",
        verbose_name=gettext_lazy("Linked by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Governance risk control")
        verbose_name_plural = gettext_lazy("Governance risk controls")
        ordering = ["risk", "program_control"]
        constraints = [
            models.UniqueConstraint(
                fields=["risk", "program_control"], name="uniq_governance_risk_program_control"
            )
        ]

    def clean(self) -> None:
        if self.risk_id and self.program_control_id:
            program_unit_id = self.program_control.baseline.program.unit_id
            if program_unit_id != self.risk.unit_id and not self.risk.program_id:
                raise ValidationError({"program_control": gettext("Control must belong to the risk unit.")})
            if self.program_control.baseline.state != "ACTIVE":
                raise ValidationError(
                    {"program_control": gettext("The control must belong to an active baseline.")}
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class RiskAssessmentDecision(models.TextChoices):
    MIGRATION = "MIGRATION", gettext_lazy("Migration")
    INITIAL = "INITIAL", gettext_lazy("Initial assessment")
    REASSESSMENT = "REASSESSMENT", gettext_lazy("Re-evaluation")
    TREATMENT = "TREATMENT", gettext_lazy("Treatment")
    ACCEPTANCE = "ACCEPTANCE", gettext_lazy("Acceptance")
    CLOSURE = "CLOSURE", gettext_lazy("Closure")


class GovernanceRiskAssessment(TimeStampedUUIDModel):
    reporting_snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Reporting snapshot")
    )
    """Immutable record of a management risk assessment or treatment decision."""

    risk = models.ForeignKey(
        GovernanceRisk,
        on_delete=models.PROTECT,
        related_name="assessments",
        verbose_name=gettext_lazy("Risk of the plan"),
    )
    policy = models.ForeignKey(
        RiskPolicy,
        on_delete=models.PROTECT,
        related_name="risk_assessments",
        verbose_name=gettext_lazy("Policy"),
    )
    decision = models.CharField(
        max_length=16, choices=RiskAssessmentDecision.choices, verbose_name=gettext_lazy("Decision")
    )
    assessed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="risk_assessments",
        verbose_name=gettext_lazy("Assessed by"),
    )
    inherent_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Inherent probability"),
    )
    inherent_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)], verbose_name=gettext_lazy("Inherent impact")
    )
    residual_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Residual probability (1–5)"),
    )
    residual_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Residual impact (1–5)"),
    )
    response = models.CharField(
        max_length=12, choices=RiskResponse.choices, verbose_name=gettext_lazy("Risk response")
    )
    treatment_plan = models.TextField(verbose_name=gettext_lazy("Treatment plan"))
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit"))
    next_review = models.DateField(verbose_name=gettext_lazy("Next revision"))
    status = models.CharField(max_length=12, choices=RiskStatus.choices, verbose_name=gettext_lazy("Status"))
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    accepted_until = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Accepted until"))

    class Meta:
        verbose_name = gettext_lazy("Governance risk assessment")
        verbose_name_plural = gettext_lazy("Governance risk assessments")
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.policy_id and self.policy.state != RiskPolicyState.APPROVED:
            raise ValidationError({"policy": gettext("The evaluation should use an approved policy.")})
        if self.response == RiskResponse.ACCEPT and not self.accepted_until:
            raise ValidationError({"accepted_until": gettext("Acceptance shall be valid.")})
        if self.response == RiskResponse.ACCEPT:
            if self.accepted_until <= timezone.localdate():
                raise ValidationError(
                    {"accepted_until": gettext("The validity of acceptance must be future.")}
                )
            score = self.residual_probability * self.residual_impact
            if score > self.policy.tolerance_limit or score >= self.policy.escalation_threshold:
                raise ValidationError(
                    gettext(
                        "The risk exposure requires escalation to organizational governance and cannot be accepted under the current policy. Register treatment or formally review the policy."
                    )
                )
            if self.next_review > self.accepted_until:
                raise ValidationError(
                    {"next_review": gettext("The review shall take place until the acceptance is due.")}
                )
        if self.decision == RiskAssessmentDecision.ACCEPTANCE and not self.rationale.strip():
            raise ValidationError({"rationale": gettext("Justify acceptance of the risk.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("Risk history is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Risk history cannot be deleted."))


class IndicatorSystemSource(models.TextChoices):
    PROCUREMENT_CYCLE_DAYS = "PROCUREMENT_CYCLE_DAYS", gettext_lazy("Average procurement cycle time (days)")
    BUDGET_EXECUTION_PERCENT = "BUDGET_EXECUTION_PERCENT", gettext_lazy("Budget execution of the plan (%)")
    SERVICE_AVAILABILITY = "SERVICE_AVAILABILITY", gettext_lazy("Availability of the plan services (%)")


class IndicatorDirection(models.TextChoices):
    AT_LEAST = "AT_LEAST", gettext_lazy("The bigger, the better")
    AT_MOST = "AT_MOST", gettext_lazy("The smaller, the better")
    EXACT = "EXACT", gettext_lazy("Exact value")


class IndicatorPeriodicity(models.TextChoices):
    MONTHLY = "MONTHLY", gettext_lazy("Monthly")
    BIMONTHLY = "BIMONTHLY", gettext_lazy("Bimonthly")
    QUARTERLY = "QUARTERLY", gettext_lazy("Quarterly")
    SEMIANNUAL = "SEMIANNUAL", gettext_lazy("Semiannual")
    ANNUAL = "ANNUAL", gettext_lazy("Annual")
    ON_DEMAND = "ON_DEMAND", gettext_lazy("On demand")


class IndicatorManagementLevel(models.TextChoices):
    STRATEGIC = "STRATEGIC", gettext_lazy("Strategic")
    TACTICAL = "TACTICAL", gettext_lazy("Tactical")
    OPERATIONAL = "OPERATIONAL", gettext_lazy("Operational")


class IndicatorNature(models.TextChoices):
    INPUT = "INPUT", gettext_lazy("Input")
    PROCESS = "PROCESS", gettext_lazy("Process")
    OUTPUT = "OUTPUT", gettext_lazy("Product")
    OUTCOME = "OUTCOME", gettext_lazy("Result")
    IMPACT = "IMPACT", gettext_lazy("Impact")
    RISK = "RISK", gettext_lazy("Risk (KRI)")


class PerformanceIndicator(TimeStampedUUIDModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Product"),
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Application"),
    )
    configuration_item = models.ForeignKey(
        ConfigurationItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Configuration Item"),
    )
    DEFINITION_FIELDS = (
        "code",
        "name",
        "description",
        "unit_id",
        "owner_id",
        "service_id",
        "product_id",
        "application_id",
        "configuration_item_id",
        "process_id",
        "contract_id",
        "objective_id",
        "institutional_objective_id",
        "unit_of_measure_id",
        "direction",
        "periodicity",
        "calculation_method",
        "management_level",
        "nature",
    )

    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_indicators",
        verbose_name=gettext_lazy("Owner"),
    )
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Service"),
    )
    process = models.ForeignKey(
        ITProcess,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Process"),
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Contract"),
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name=gettext_lazy("Objective"),
    )
    institutional_objective = models.ForeignKey(
        InstitutionalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        help_text=gettext_lazy("Organizational objective for which this indicator measures a key result."),
        verbose_name=gettext_lazy("Organizational objective"),
    )
    unit_of_measure = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="indicators",
        limit_choices_to={"kind": ReferenceValueKind.INDICATOR_UNIT},
        verbose_name=gettext_lazy("Unit of measurement"),
    )
    management_level = models.CharField(
        max_length=12, choices=IndicatorManagementLevel.choices, verbose_name=gettext_lazy("Management level")
    )
    nature = models.CharField(
        max_length=12, choices=IndicatorNature.choices, verbose_name=gettext_lazy("Nature")
    )
    direction = models.CharField(
        max_length=12, choices=IndicatorDirection.choices, verbose_name=gettext_lazy("Target direction")
    )
    target_value = models.DecimalField(
        max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Target value")
    )
    warning_value = models.DecimalField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Attention Limit")
    )
    periodicity = models.CharField(
        max_length=12, choices=IndicatorPeriodicity.choices, verbose_name=gettext_lazy("Frequency")
    )
    calculation_method = models.TextField(verbose_name=gettext_lazy("Method of calculation"))
    system_source = models.CharField(
        max_length=30,
        choices=IndicatorSystemSource.choices,
        blank=True,
        verbose_name=gettext_lazy("Suggested calculation"),
        help_text=gettext_lazy(
            "When measured in plan monitoring, the system pre-fills the value calculated for the period; "
            "the owner confirms or adjusts it."
        ),
    )
    deduction_rule = models.TextField(
        blank=True,
        help_text=gettext_lazy("Contractual rule of deduction, where applicable."),
        verbose_name=gettext_lazy("Rule of Deduction"),
    )
    warning_deduction_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        verbose_name=gettext_lazy("Deduction in the attention range (%)"),
        help_text=gettext_lazy(
            "Share of the review's gross value deducted when a measurement falls in the attention range."
        ),
    )
    missed_deduction_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        verbose_name=gettext_lazy("Deduction when the target is missed (%)"),
        help_text=gettext_lazy(
            "Share of the review's gross value deducted when a measurement misses the target."
        ),
    )
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("100.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        verbose_name=gettext_lazy("Weight in IMR (%)"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    definition_hash = models.CharField(
        max_length=64, editable=False, verbose_name=gettext_lazy("Definition hash")
    )

    class Meta:
        verbose_name = gettext_lazy("Performance indicator")
        verbose_name_plural = gettext_lazy("Performance indicators")
        ordering = ["code", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_indicator_unit_code",
            ),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_indicator_code",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        service__isnull=False,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=False,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=False,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=False,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=False,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=False,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=False,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=False,
                    )
                ),
                name="indicator_exactly_one_scope",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.unit_of_measure if self.unit_of_measure_id else None,
            ReferenceValueKind.INDICATOR_UNIT,
            "unit_of_measure",
        )
        if (
            sum(
                bool(value)
                for value in [
                    self.service_id,
                    self.product_id,
                    self.application_id,
                    self.configuration_item_id,
                    self.process_id,
                    self.contract_id,
                    self.objective_id,
                    self.institutional_objective_id,
                ]
            )
            != 1
        ):
            raise ValidationError(
                gettext(
                    "Link the indicator to exactly one service, product, application, CI, process, contract, objective or organizational goal."
                )
            )
        linked_units = {
            value
            for value in [
                self.service.unit_id if self.service_id else None,
                self.product.unit_id if self.product_id else None,
                self.application.unit_id if self.application_id else None,
                self.configuration_item.unit_id if self.configuration_item_id else None,
                self.process.unit_id if self.process_id else None,
                self.contract.unit_id if self.contract_id else None,
                self.objective.unit_id if self.objective_id else None,
            ]
            if value is not None
        }
        if linked_units and linked_units != {self.unit_id}:
            raise ValidationError(gettext("Indicator and linked objects shall belong to the same unit."))
        if self.unit_id is None and any(
            [
                self.service_id,
                self.product_id,
                self.application_id,
                self.configuration_item_id,
                self.process_id,
                self.contract_id,
            ]
        ):
            raise ValidationError(
                gettext("Organizational indicators should be linked to a global objective.")
            )
        if self.institutional_objective_id:
            if self.unit_id:
                raise ValidationError(
                    gettext(
                        "Indicators of organizational objective are organizational and do not belong to a unit."
                    )
                )
            if self.management_level != IndicatorManagementLevel.STRATEGIC:
                raise ValidationError(
                    gettext("Organizational target indicators should have a strategic management level.")
                )
        if self.direction == IndicatorDirection.EXACT and self.warning_value is not None:
            raise ValidationError(
                {"warning_value": gettext("Accurate value indicators do not use a range of attention.")}
            )
        if self.warning_value is not None:
            if self.direction == IndicatorDirection.AT_LEAST and self.warning_value > self.target_value:
                raise ValidationError(
                    {"warning_value": gettext("The alert must be less than or equal to the target.")}
                )
            if self.direction == IndicatorDirection.AT_MOST and self.warning_value < self.target_value:
                raise ValidationError(
                    {"warning_value": gettext("The alert must be greater than or equal to the target.")}
                )

    def definition_snapshot(self) -> dict[str, Any]:
        if self.service_id:
            scope = {"type": "SERVICE", "id": str(self.service_id), "label": self.service.name}
        elif self.product_id:
            scope = {"type": "PRODUCT", "id": str(self.product_id), "label": str(self.product)}
        elif self.application_id:
            scope = {"type": "APPLICATION", "id": str(self.application_id), "label": str(self.application)}
        elif self.configuration_item_id:
            scope = {
                "type": "CI",
                "id": str(self.configuration_item_id),
                "label": str(self.configuration_item),
            }
        elif self.process_id:
            scope = {"type": "PROCESS", "id": str(self.process_id), "label": str(self.process)}
        elif self.contract_id:
            scope = {
                "type": "CONTRACT",
                "id": str(self.contract_id),
                "label": self.contract.display_number,
            }
        elif self.institutional_objective_id:
            scope = {
                "type": "INSTITUTIONAL_OBJECTIVE",
                "id": str(self.institutional_objective_id),
                "label": str(self.institutional_objective),
            }
        else:
            scope = {"type": "OBJECTIVE", "id": str(self.objective_id), "label": str(self.objective)}
        return {
            "id": str(self.pk),
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "unit_id": str(self.unit_id) if self.unit_id else "",
            "unit": self.unit.code if self.unit_id else "",
            "owner_id": str(self.owner_id),
            "owner": self.owner.get_full_name() or self.owner.get_username(),
            "scope": scope,
            "unit_of_measure": {
                "id": str(self.unit_of_measure_id),
                "label": self.unit_of_measure.display_label,
            },
            "management_level": {
                "code": self.management_level,
                "label": self.get_management_level_display(),
            },
            "nature": {"code": self.nature, "label": self.get_nature_display()},
            "direction": {"code": self.direction, "label": self.get_direction_display()},
            "periodicity": {
                "code": self.periodicity,
                "label": self.get_periodicity_display(),
            },
            "calculation_method": self.calculation_method,
        }

    def _definition_digest(
        self,
        values: dict[str, Any] | None = None,
    ) -> str:
        values = values or {field: getattr(self, field) for field in self.DEFINITION_FIELDS}
        payload = {
            field: (str(value) if field.endswith("_id") and value is not None else value)
            for field, value in values.items()
            if value is not None
        }
        return hashlib.sha256(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        update_fields = kwargs.get("update_fields")
        requested_attnames: set[str] | None = None
        if update_fields is not None:
            attname_by_field = {
                alias: field.attname
                for field in self._meta.concrete_fields
                for alias in (field.name, field.attname)
            }
            requested_attnames = {attname_by_field.get(field, field) for field in update_fields}
        previous = (
            PerformanceIndicator.objects.filter(pk=self.pk)
            .values(
                "unit_id",
                "service_id",
                "product_id",
                "application_id",
                "configuration_item_id",
                "process_id",
                "contract_id",
                "objective_id",
                "institutional_objective_id",
                "target_value",
                "warning_value",
                "unit_of_measure_id",
                "direction",
                "periodicity",
                "calculation_method",
            )
            .first()
            if self.pk
            else None
        )
        if previous and self.measurements.filter(state=MeasurementState.APPROVED).exists():
            current = {
                "unit_id": self.unit_id,
                "product_id": self.product_id,
                "application_id": self.application_id,
                "configuration_item_id": self.configuration_item_id,
                "service_id": self.service_id,
                "process_id": self.process_id,
                "contract_id": self.contract_id,
                "objective_id": self.objective_id,
                "institutional_objective_id": self.institutional_objective_id,
                "target_value": self.target_value,
                "warning_value": self.warning_value,
                "unit_of_measure_id": self.unit_of_measure_id,
                "direction": self.direction,
                "periodicity": self.periodicity,
                "calculation_method": self.calculation_method,
            }
            if previous != current:
                raise ValidationError(
                    gettext(
                        "The definition of an indicator with approved measurements is immutable; create a new version."
                    )
                )
        self.full_clean(exclude=["definition_hash"])
        definition_fields = set(self.DEFINITION_FIELDS)
        definition_changed = (
            requested_attnames is None or self._state.adding or bool(requested_attnames & definition_fields)
        )
        if definition_changed:
            definition_values = None
            if self.pk and requested_attnames is not None:
                definition_values = PerformanceIndicator.objects.values(*self.DEFINITION_FIELDS).get(
                    pk=self.pk
                )
                for field in requested_attnames & definition_fields:
                    definition_values[field] = getattr(self, field)
            self.definition_hash = self._definition_digest(definition_values)
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"definition_hash"}
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class MeasurementState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class MeasurementResult(models.TextChoices):
    MET = "MET", gettext_lazy("Target met")
    WARNING = "WARNING", gettext_lazy("Attention Range")
    MISSED = "MISSED", gettext_lazy("Target not met")


class IndicatorMeasurement(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Legacy unplanned")
    )
    indicator = models.ForeignKey(
        PerformanceIndicator,
        on_delete=models.CASCADE,
        related_name="measurements",
        verbose_name=gettext_lazy("Plan indicator"),
    )
    period_start = models.DateField(verbose_name=gettext_lazy("Start of period"))
    period_end = models.DateField(verbose_name=gettext_lazy("End of period"))
    actual_value = models.DecimalField(
        max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Value determined")
    )
    deduction_amount = MoneyField(
        max_digits=20, decimal_places=4, default=Decimal("0"), verbose_name=gettext_lazy("Deduction value")
    )
    source_reference = models.CharField(
        max_length=180, blank=True, verbose_name=gettext_lazy("Source reference")
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    source_monitoring_period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_indicator_measurements",
        verbose_name=gettext_lazy("Source monitoring period"),
    )
    measured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="indicator_measurements",
        verbose_name=gettext_lazy("Measured by"),
    )
    state = models.CharField(
        max_length=12,
        choices=MeasurementState.choices,
        default=MeasurementState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_indicator_measurements",
        verbose_name=gettext_lazy("Reviewer"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_indicator_measurements",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_indicator_measurements",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_indicator_measurements",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))

    class Meta:
        verbose_name = gettext_lazy("Indicator measurement")
        verbose_name_plural = gettext_lazy("Indicator measurements")
        ordering = ["-period_end", "indicator__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["indicator", "period_start", "period_end"], name="uniq_indicator_period"
            ),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="measurement_deduction_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError(
                {"period_end": gettext("The end of the period shall not precede the beginning.")}
            )
        if self._meets_target_with_new_deduction():
            raise ValidationError(
                {"deduction_amount": gettext("A measurement that meets the target cannot carry a deduction.")}
            )
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved measurement shall record the approval holder.")}
            )
        if self.state == MeasurementState.CANCELLED and not self.source_monitoring_period_id:
            raise ValidationError(gettext("Only measurements originated in the planning can be cancelled."))
        if self.source_monitoring_period_id and (
            self.period_start != self.source_monitoring_period.period_start
            or self.period_end != self.source_monitoring_period.period_end
        ):
            raise ValidationError(gettext("The measurement shall cover exactly its period of origin."))

    def _meets_target_with_new_deduction(self) -> bool:
        # Only a deduction being entered is refused; legacy drafts keep moving through the workflow.
        if not self.deduction_amount or not self.indicator_id or not isinstance(self.actual_value, Decimal):
            return False
        if self.pk:
            stored = IndicatorMeasurement.objects.filter(pk=self.pk).values_list(
                "deduction_amount", flat=True
            )
            if stored.first() == self.deduction_amount:
                return False
        try:
            return self.result == MeasurementResult.MET
        except (TypeError, ArithmeticError):
            return False

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = IndicatorMeasurement.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        if previous and previous.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError(gettext("Approved or cancelled measurements are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError(gettext("Approved or cancelled measurements cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        indicator = self.indicator
        return evaluate(
            indicator.direction, self.actual_value, indicator.target_value, indicator.warning_value
        )

    @property
    def result_label(self) -> str:
        return MeasurementResult(self.result).label

    @property
    def approval_source(self) -> str:
        return "PLANNING" if self.source_monitoring_period_id else "INDIVIDUAL"

    def __str__(self) -> str:
        return f"{self.indicator.code}: {format_date(self.period_start)}–{format_date(self.period_end)}"


class AcceptanceRecommendation(models.TextChoices):
    ACCEPT = "ACCEPT", gettext_lazy("Accept fully")
    ACCEPT_WITH_DEDUCTION = "ACCEPT_WITH_DEDUCTION", gettext_lazy("Accept with deduction")
    REJECT = "REJECT", gettext_lazy("Do not accept")


class MonitoringKind(models.TextChoices):
    PERIODIC = "PERIODIC", gettext_lazy("Periodic (e.g. monthly)")
    ONE_OFF = "ONE_OFF", gettext_lazy("One-off delivery")
    ON_DEMAND = "ON_DEMAND", gettext_lazy("On demand")


class ContractPerformanceReview(TimeStampedUUIDModel):
    """Contract execution monitoring: acceptance of what was delivered in a period."""

    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="performance_reviews",
        verbose_name=gettext_lazy("Contract"),
    )
    kind = models.CharField(
        max_length=12,
        choices=MonitoringKind.choices,
        default=MonitoringKind.PERIODIC,
        verbose_name=gettext_lazy("Monitoring type"),
    )
    period_start = models.DateField(verbose_name=gettext_lazy("Start of period"))
    period_end = models.DateField(verbose_name=gettext_lazy("End of period"))
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_contract_reviews",
        verbose_name=gettext_lazy("Prepared by"),
    )
    measurements = models.ManyToManyField(
        IndicatorMeasurement,
        blank=True,
        related_name="contract_reviews",
        verbose_name=gettext_lazy("Measurements approved"),
    )
    summary = models.TextField(verbose_name=gettext_lazy("Summary"))
    gross_amount = MoneyField(
        max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Gross value of the period")
    )
    deduction_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        default=Decimal("0"),
        editable=False,
        verbose_name=gettext_lazy("Deduction value"),
    )
    recommendation = models.CharField(
        max_length=24,
        choices=AcceptanceRecommendation.choices,
        verbose_name=gettext_lazy("Recommendation for acceptance"),
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    deduction_override_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=gettext_lazy("Total deduction decided"),
        help_text=gettext_lazy(
            "Leave blank to use the deductions computed per measurement. Fill in to replace their total, "
            "for example to waive or cap them; the justification is then required."
        ),
    )
    deduction_override_reason = models.TextField(
        blank=True,
        verbose_name=gettext_lazy("Justification for deductions that differ from the indicator bands"),
    )
    state = models.CharField(
        max_length=12,
        choices=MeasurementState.choices,
        default=MeasurementState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_contract_performance_reviews",
        verbose_name=gettext_lazy("Reviewer"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_contract_performance_reviews",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_contract_performance_reviews",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    evidence_snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Evidence snapshot")
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_contract_reviews",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))

    class Meta:
        verbose_name = gettext_lazy("Execution monitoring record")
        verbose_name_plural = gettext_lazy("Execution monitoring records")
        ordering = ["-period_end", "contract__number"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(period_end__gte=models.F("period_start")), name="review_period_order"
            ),
            models.CheckConstraint(condition=models.Q(gross_amount__gte=0), name="review_gross_nonnegative"),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="review_deduction_nonnegative"
            ),
        ]

    @property
    def period_label(self) -> str:
        return f"{format_date(self.period_start)}–{format_date(self.period_end)}"

    def clean(self) -> None:
        if self.period_start and self.period_end and self.period_end < self.period_start:
            raise ValidationError({"period_end": gettext("The end of the period cannot precede its start.")})
        self._check_periodic_overlap()
        if self.deduction_amount > self.gross_amount:
            raise ValidationError(
                {"deduction_amount": gettext("The deduction cannot exceed the gross value.")}
            )
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved monitoring record shall identify the approver.")}
            )

    def _check_periodic_overlap(self) -> None:
        # Periodic monitoring covers each stretch of the term once; one-off and on-demand
        # deliveries may share dates (measurements still cannot be reused across records).
        if (
            self.kind == MonitoringKind.PERIODIC
            and self.state != MeasurementState.CANCELLED
            and self.contract_id
            and self.period_start
            and self.period_end
            and ContractPerformanceReview.objects.filter(
                contract_id=self.contract_id,
                kind=MonitoringKind.PERIODIC,
                period_start__lte=self.period_end,
                period_end__gte=self.period_start,
            )
            .exclude(pk=self.pk)
            .exclude(state=MeasurementState.CANCELLED)
            .exists()
        ):
            raise ValidationError(
                {
                    "period_start": gettext(
                        "Another periodic monitoring record of this contract covers these dates."
                    )
                }
            )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = (
            ContractPerformanceReview.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        )
        if previous and previous.state == MeasurementState.APPROVED:
            raise ValidationError(gettext("Approved monitoring records are immutable."))
        if self.kind == MonitoringKind.PERIODIC:
            # Without a DB constraint for overlapping dates, records of one contract are checked one at a time.
            list(Contract.objects.select_for_update().filter(pk=self.contract_id))
            self._check_periodic_overlap()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == MeasurementState.APPROVED:
            raise ValidationError(gettext("Approved monitoring records cannot be deleted."))
        return super().delete(*args, **kwargs)

    def deduction_rows(self, measurements=None) -> list[dict]:
        """Deduction applied to each measurement of the review.

        When the indicator defines a band for the measurement's result, the deduction is
        that share of the review's gross value. A different amount typed on the
        measurement overrides the band and must be justified on the review. Without a
        band, the typed amount applies as before.
        """
        from core.localization import money_quantum

        # Bands are frozen when the review is submitted, so the reviewer approves what was submitted.
        frozen = self.evidence_snapshot.get("bands") if self.state == MeasurementState.REVIEW else None
        quantum = money_quantum()
        rows = []
        for measurement in self.measurements.all() if measurements is None else measurements:
            result = measurement.result
            indicator = measurement.indicator
            if frozen is not None and str(measurement.pk) in frozen:
                stored = frozen[str(measurement.pk)]
                percent = Decimal(stored) if stored is not None else None
            else:
                percent = {
                    MeasurementResult.WARNING: indicator.warning_deduction_percent,
                    MeasurementResult.MISSED: indicator.missed_deduction_percent,
                }.get(result)
            computed = (
                (self.gross_amount * percent / 100).quantize(quantum)
                if percent is not None and self.gross_amount is not None
                else None
            )
            typed = measurement.deduction_amount or Decimal("0")
            override = computed is not None and bool(typed) and typed != computed
            rows.append(
                {
                    "measurement": measurement,
                    "result": result,
                    "percent": percent,
                    "computed": computed,
                    "typed": typed,
                    "override": override,
                    "applied": typed if computed is None or override else computed,
                }
            )
        return rows

    def total_deduction(self, rows) -> Decimal:
        if self.deduction_override_amount is not None:
            return self.deduction_override_amount
        return sum((row["applied"] for row in rows), Decimal("0"))

    @property
    def calculated_deduction_amount(self) -> Decimal:
        if self.state == MeasurementState.APPROVED:
            return self.deduction_amount
        return self.total_deduction(self.deduction_rows())

    @property
    def accepted_amount(self) -> Decimal:
        if self.recommendation == AcceptanceRecommendation.REJECT:
            return Decimal("0")
        return max(self.gross_amount - self.calculated_deduction_amount, Decimal("0"))

    @property
    def weighted_attainment(self) -> Decimal | None:
        """Share of active IMR weight whose measurements this period are all MET.

        Frozen into ``evidence_snapshot['weighted_attainment']`` on approval, like
        ``calculated_deduction_amount`` freezes into ``deduction_amount``: once
        approved, indicator weight/active edits shouldn't move the historical figure.
        """
        if self.state == MeasurementState.APPROVED and "weighted_attainment" in self.evidence_snapshot:
            frozen = self.evidence_snapshot["weighted_attainment"]
            return Decimal(frozen) if frozen is not None else None
        active_indicators = [item for item in self.contract.indicators.all() if item.active]
        total_weight = sum((item.weight for item in active_indicators), Decimal("0"))
        if not total_weight:
            return None
        met_by_indicator: dict[Any, list[bool]] = {}
        for measurement in self.measurements.all():
            met_by_indicator.setdefault(measurement.indicator_id, []).append(
                measurement.result == MeasurementResult.MET
            )
        met_weight = sum(
            (
                item.weight
                for item in active_indicators
                if met_by_indicator.get(item.pk) and all(met_by_indicator[item.pk])
            ),
            Decimal("0"),
        )
        return (met_weight / total_weight * 100).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.period_label}"


class ObligationStatus(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    COMPLIANT = "COMPLIANT", gettext_lazy("Fulfilled")
    NONCOMPLIANT = "NONCOMPLIANT", gettext_lazy("Noncompliant")
    WAIVED = "WAIVED", gettext_lazy("Dismissed")


class ContractObligation(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="obligations", verbose_name=gettext_lazy("Contract")
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_obligations",
        verbose_name=gettext_lazy("Owner"),
    )
    frequency = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contract_obligations",
        limit_choices_to={"kind": ReferenceValueKind.OBLIGATION_FREQUENCY},
        verbose_name=gettext_lazy("Frequency"),
    )
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit"))
    status = models.CharField(
        max_length=16,
        choices=ObligationStatus.choices,
        default=ObligationStatus.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    penalty_terms = models.TextField(blank=True, verbose_name=gettext_lazy("Penalties"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    previous_occurrence = models.OneToOneField(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="next_occurrence",
        verbose_name=gettext_lazy("Previous occurrence"),
    )

    # Months between occurrences, by OBLIGATION_FREQUENCY reference code.
    RECURRENCE_MONTHS = {"MONTHLY": 1, "QUARTERLY": 3, "SEMIANNUAL": 6, "ANNUAL": 12}

    class Meta:
        verbose_name = gettext_lazy("Contract obligation")
        verbose_name_plural = gettext_lazy("Contract obligations")
        ordering = ["status", "due_date", "title"]

    def clean(self) -> None:
        _validate_reference(
            self.frequency if self.frequency_id else None,
            ReferenceValueKind.OBLIGATION_FREQUENCY,
            "frequency",
        )
        previous_status = (
            type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if self.pk
            else None
        )
        # Only a status change is checked, so records closed before this rule stay editable.
        if self.status != previous_status:
            if self.status == ObligationStatus.COMPLIANT and not self.evidence_url:
                raise ValidationError(
                    {"evidence_url": gettext("Link the evidence that the obligation was fulfilled.")}
                )
            if self.status == ObligationStatus.WAIVED and not self.notes.strip():
                raise ValidationError(
                    {"notes": gettext("Explain in the notes why the obligation was waived.")}
                )

    @property
    def recurrence_months(self) -> int | None:
        return self.RECURRENCE_MONTHS.get(self.frequency.code) if self.frequency_id else None

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        status_saved = update_fields is None or "status" in update_fields
        with transaction.atomic():
            previous_status = (
                type(self)
                .objects.select_for_update()
                .filter(pk=self.pk)
                .values_list("status", flat=True)
                .first()
                if self.pk
                else None
            )
            super().save(*args, **kwargs)
            if not status_saved or self.status == previous_status:
                return
            if self.status == ObligationStatus.COMPLIANT:
                self.schedule_next_occurrence()
            elif previous_status == ObligationStatus.COMPLIANT:
                # Undoing a fulfilment withdraws the occurrence it generated, if nobody acted on it yet.
                type(self).objects.filter(
                    previous_occurrence=self, status=ObligationStatus.PENDING, evidence_url="", notes=""
                ).delete()

    def next_due_date(self):
        from dateutil.relativedelta import relativedelta

        months = self.recurrence_months
        if not months or not self.due_date:
            return None
        next_due = self.due_date + relativedelta(months=months)
        # A duty due at month end stays at month end (31 Mar → 30 Jun → 30 Sep → 31 Dec).
        if (self.due_date + timedelta(days=1)).month != self.due_date.month:
            next_due += relativedelta(day=31)
        return next_due

    def schedule_next_occurrence(self):
        """A fulfilled recurring duty (guarantee, clearance certificate) comes back as the next pending one."""
        next_due = self.next_due_date()
        if not next_due or not self.contract.active:
            return None
        if self.contract.current_end_date and next_due > self.contract.current_end_date:
            return None
        existing = type(self).objects.filter(previous_occurrence=self).first()
        if existing:
            if existing.status == ObligationStatus.PENDING and existing.due_date != next_due:
                existing.due_date = next_due
                existing.save(update_fields=["due_date", "updated_at"])
            return existing
        return type(self).objects.create(
            contract=self.contract,
            title=self.title,
            description=self.description,
            owner=self.owner,
            frequency=self.frequency,
            due_date=next_due,
            penalty_terms=self.penalty_terms,
            previous_occurrence=self,
        )

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date and self.due_date < timezone.localdate() and self.status == ObligationStatus.PENDING
        )

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.title}"


class ChangeStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    ASSESSED = "ASSESSED", gettext_lazy("Evaluated")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Rejected")
    IMPLEMENTED = "IMPLEMENTED", gettext_lazy("Implemented")
    FAILED = "FAILED", gettext_lazy("Failed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class ChangeAssessment(TimeStampedUUIDModel):
    operational_class = models.CharField(
        max_length=12,
        choices=[
            ("NORMAL", gettext_lazy("Normal")),
            ("STANDARD", gettext_lazy("Standard")),
            ("EMERGENCY", gettext_lazy("Emergency")),
        ],
        default="NORMAL",
        verbose_name=gettext_lazy("Operational classification"),
    )
    policy = models.ForeignKey(
        "governance.ChangePolicy",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Change policy"),
    )
    authorization_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    precondition_evidence = models.TextField(blank=True, verbose_name=gettext_lazy("Precondition evidence"))
    test_evidence = models.TextField(blank=True, verbose_name=gettext_lazy("Test evidence"))
    emergency_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Emergency justification"))
    review_due = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Post-change review deadline")
    )
    external_reference = models.CharField(
        max_length=80,
        blank=True,
        help_text=gettext_lazy("Internal reference or identifier of change in GLPI. Generated when omitted."),
        verbose_name=gettext_lazy("Change reference"),
    )
    glpi_url = models.URLField(blank=True, verbose_name=gettext_lazy("Address in GLPI"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="change_assessments",
        verbose_name=gettext_lazy("Unit"),
    )
    change_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="change_assessments",
        limit_choices_to={"kind": ReferenceValueKind.CHANGE_TYPE},
        verbose_name=gettext_lazy("Type of change"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_change_assessments",
        verbose_name=gettext_lazy("Owner"),
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_change_assessments",
        verbose_name=gettext_lazy("Requester"),
    )
    planned_start = models.DateTimeField(verbose_name=gettext_lazy("Planned Start"))
    planned_end = models.DateTimeField(verbose_name=gettext_lazy("Planned End"))
    likelihood = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Probability (1–5)"),
    )
    target_nodes = models.ManyToManyField(
        "TopologyNode",
        related_name="change_assessments",
        verbose_name=gettext_lazy("Processes, services, products, applications, CIs or contracts affected"),
    )
    status = models.CharField(
        max_length=12,
        choices=ChangeStatus.choices,
        default=ChangeStatus.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    impact_score = models.PositiveSmallIntegerField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Impact score")
    )
    impact_snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Impact snapshot")
    )
    assessed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assessed_changes",
        verbose_name=gettext_lazy("Assessed by"),
    )
    assessed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Assessed at"))
    decision_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_changes",
        verbose_name=gettext_lazy("Decision by"),
    )
    decision_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decision at"))
    decision_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_change_assessments",
        verbose_name=gettext_lazy("Decision reviewer"),
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_change_assessments",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    decision_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Decision notes"))
    implementation_notes = models.TextField(
        blank=True, verbose_name=gettext_lazy("Post-implementation review")
    )

    class Meta:
        verbose_name = gettext_lazy("Change assessment")
        verbose_name_plural = gettext_lazy("Change assessments")
        ordering = ["-planned_start", "external_reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "external_reference"], name="uniq_change_unit_reference")
        ]

    def clean(self) -> None:
        self.external_reference = self.external_reference.strip().upper()
        if self.policy_id and self.policy.unit_id != self.unit_id:
            raise ValidationError({"policy": gettext("The policy belongs to another unit.")})
        if self.operational_class == "STANDARD" and not self.policy_id:
            raise ValidationError({"policy": gettext("Select a standard change and its policy.")})
        if self.operational_class == "EMERGENCY":
            errors = {}
            if not self.emergency_reason.strip():
                errors["emergency_reason"] = gettext("Emergency changes require a justification.")
            if not self.review_due:
                errors["review_due"] = gettext("Emergency changes require a post-change review deadline.")
            if errors:
                raise ValidationError(errors)
        _validate_reference(
            self.change_type if self.change_type_id else None, ReferenceValueKind.CHANGE_TYPE, "change_type"
        )
        if self.planned_end and self.planned_start and self.planned_end <= self.planned_start:
            raise ValidationError({"planned_end": gettext("The planned end must be after the beginning.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.external_reference = (
            self.external_reference.strip().upper() or f"MUD-{str(self.pk)[:18].upper()}"
        )
        super().save(*args, **kwargs)

    @property
    def risk_score(self) -> int | None:
        return self.likelihood * self.impact_score if self.impact_score is not None else None

    @property
    def risk_level(self) -> str:
        return risk_level(self.risk_score) if self.risk_score is not None else gettext("Not evaluated")

    @property
    def risk_level_code(self) -> str:
        return risk_level_code(self.risk_score) if self.risk_score is not None else ""

    def __str__(self) -> str:
        return f"{self.external_reference} — {self.title}"


class ContinuityPlanStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REVIEW_REQUIRED = "REVIEW_REQUIRED", gettext_lazy("Review required")
    RETIRED = "RETIRED", gettext_lazy("Withdrawn")


class ContinuityPlan(TimeStampedUUIDModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Product"),
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Application"),
    )
    configuration_item = models.ForeignKey(
        ConfigurationItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Configuration Item"),
    )
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Service"),
    )
    process = models.ForeignKey(
        ITProcess,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Process"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="continuity_plans",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_continuity_plans",
        verbose_name=gettext_lazy("Owner"),
    )
    strategy = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="continuity_plans",
        limit_choices_to={"kind": ReferenceValueKind.CONTINUITY_STRATEGY},
        verbose_name=gettext_lazy("Strategy"),
    )
    activation_criteria = models.TextField(verbose_name=gettext_lazy("Activation criteria"))
    recovery_procedure = models.TextField(verbose_name=gettext_lazy("Recovery procedure"))
    dependencies = models.TextField(blank=True, verbose_name=gettext_lazy("Critical dependencies"))
    communication_plan = models.TextField(verbose_name=gettext_lazy("Communication plan"))
    document_url = models.URLField(blank=True, verbose_name=gettext_lazy("Document address"))
    status = models.CharField(
        max_length=20,
        choices=ContinuityPlanStatus.choices,
        default=ContinuityPlanStatus.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    last_review = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Last revision"))
    next_review = models.DateField(verbose_name=gettext_lazy("Next revision"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_continuity_plans",
        verbose_name=gettext_lazy("Reviewer"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_continuity_plans",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_continuity_plans",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_continuity_plans",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    retired_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="retired_continuity_plans",
        verbose_name=gettext_lazy("Retired by"),
    )
    retired_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Retired at"))
    retire_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Retire reason"))

    class Meta:
        verbose_name = gettext_lazy("Continuity plan")
        verbose_name_plural = gettext_lazy("Continuity plans")
        ordering = ["status", "next_review", "code"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_continuity_unit_code"),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        service__isnull=False,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=False,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=False,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=False,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=False,
                    )
                ),
                name="continuity_exactly_one_target",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.strategy if self.strategy_id else None, ReferenceValueKind.CONTINUITY_STRATEGY, "strategy"
        )
        if (
            sum(
                bool(value)
                for value in [
                    self.service_id,
                    self.product_id,
                    self.application_id,
                    self.configuration_item_id,
                    self.process_id,
                ]
            )
            != 1
        ):
            raise ValidationError(
                gettext("Link the plan to exactly one service, product, application, CI or process.")
            )
        for field in ("product", "application", "configuration_item"):
            target = getattr(self, field)
            if target and target.unit_id != self.unit_id:
                raise ValidationError(
                    {field: gettext("The target and the plan must belong to the same unit.")}
                )
        if self.service_id and self.service.unit_id != self.unit_id:
            raise ValidationError({"service": gettext("The service and plan must belong to the same unit.")})
        if self.process_id and self.process.unit_id != self.unit_id:
            raise ValidationError({"process": gettext("The process and plan must belong to the same unit.")})
        if self.last_review and self.next_review <= self.last_review:
            raise ValidationError({"next_review": gettext("The next revision should be after the last one.")})
        if self.status == ContinuityPlanStatus.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved plan shall record the approval authority.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        previous = (
            ContinuityPlan.objects.filter(pk=self.pk)
            .values(
                "status",
                "service_id",
                "product_id",
                "application_id",
                "configuration_item_id",
                "process_id",
                "strategy_id",
                "activation_criteria",
                "recovery_procedure",
                "dependencies",
                "communication_plan",
                "document_url",
                "next_review",
            )
            .first()
            if self.pk
            else None
        )
        if previous and previous["status"] == ContinuityPlanStatus.APPROVED:
            protected = {key: value for key, value in previous.items() if key != "status"}
            current = {
                "product_id": self.product_id,
                "application_id": self.application_id,
                "configuration_item_id": self.configuration_item_id,
                "service_id": self.service_id,
                "process_id": self.process_id,
                "strategy_id": self.strategy_id,
                "activation_criteria": self.activation_criteria,
                "recovery_procedure": self.recovery_procedure,
                "dependencies": self.dependencies,
                "communication_plan": self.communication_plan,
                "document_url": self.document_url,
                "next_review": self.next_review,
            }
            if self.status == ContinuityPlanStatus.APPROVED and protected != current:
                self.status = ContinuityPlanStatus.REVIEW_REQUIRED
                self.approved_by = None
                self.approved_at = None
        super().save(*args, **kwargs)

    @property
    def review_overdue(self) -> bool:
        return self.status != ContinuityPlanStatus.RETIRED and self.next_review < timezone.localdate()

    @property
    def target(self) -> Service | Product | Application | ConfigurationItem | ITProcess:
        return self.process or self.service or self.product or self.application or self.configuration_item

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ExerciseOutcome(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    SUCCESS = "SUCCESS", gettext_lazy("Successful")
    PARTIAL = "PARTIAL", gettext_lazy("Partial")
    FAILED = "FAILED", gettext_lazy("Failed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class ContinuityExercise(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Legacy unplanned")
    )
    plan = models.ForeignKey(
        ContinuityPlan, on_delete=models.CASCADE, related_name="exercises", verbose_name=gettext_lazy("Plan")
    )
    exercise_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="continuity_exercises",
        limit_choices_to={"kind": ReferenceValueKind.EXERCISE_TYPE},
        verbose_name=gettext_lazy("Type of exercise"),
    )
    scheduled_for = models.DateField(verbose_name=gettext_lazy("Planned date"))
    occurred_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Date of occurrence"))
    led_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="led_continuity_exercises",
        verbose_name=gettext_lazy("Exercise lead"),
    )
    outcome = models.CharField(
        max_length=12,
        choices=ExerciseOutcome.choices,
        default=ExerciseOutcome.PLANNED,
        verbose_name=gettext_lazy("Result"),
    )
    achieved_rto_hours = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=gettext_lazy("RTO achieved (hours)"),
    )
    achieved_rpo_hours = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=gettext_lazy("RPO achieved (hours)"),
    )
    findings = models.TextField(blank=True, verbose_name=gettext_lazy("Findings"))
    corrective_actions = models.TextField(blank=True, verbose_name=gettext_lazy("Remedial actions"))
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit for actions"))
    closed_at = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Closing date"))
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cancelled_continuity_exercises",
        verbose_name=gettext_lazy("Cancelled by"),
    )
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Cancelled at"))
    cancellation_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Cancellation reason"))

    class Meta:
        verbose_name = gettext_lazy("Continuity exercise")
        verbose_name_plural = gettext_lazy("Continuity exercises")
        ordering = ["-scheduled_for"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(achieved_rto_hours__isnull=True) | models.Q(achieved_rto_hours__gte=0),
                name="exercise_achieved_rto_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(achieved_rpo_hours__isnull=True) | models.Q(achieved_rpo_hours__gte=0),
                name="exercise_achieved_rpo_nonnegative",
            ),
        ]

    def clean(self) -> None:
        _validate_reference(
            self.exercise_type if self.exercise_type_id else None,
            ReferenceValueKind.EXERCISE_TYPE,
            "exercise_type",
        )
        if self.occurred_on and self.occurred_on < self.scheduled_for:
            raise ValidationError({"occurred_on": gettext("The execution cannot precede the planned date.")})
        if self.occurred_on and self.occurred_on > timezone.localdate():
            raise ValidationError({"occurred_on": gettext("Execution cannot be on a future date.")})
        if self.action_due and self.occurred_on and self.action_due < self.occurred_on:
            raise ValidationError(
                {
                    "action_due": gettext(
                        "The time limit for corrective actions shall not precede implementation."
                    )
                }
            )
        if self.outcome not in {ExerciseOutcome.PLANNED, ExerciseOutcome.CANCELLED} and not self.occurred_on:
            raise ValidationError({"occurred_on": gettext("Report the date the exercise was carried out.")})
        if self.outcome == ExerciseOutcome.CANCELLED and not self.cancellation_reason:
            raise ValidationError({"cancellation_reason": gettext("Inform the reason for the cancellation.")})
        if self.outcome == ExerciseOutcome.PLANNED and self.closed_at:
            raise ValidationError({"closed_at": gettext("A planned exercise can't be closed yet.")})
        if self.outcome == ExerciseOutcome.SUCCESS and self.plan_id:
            if self.met_rto is False or self.met_rpo is False:
                raise ValidationError(
                    {"outcome": gettext("RTO/RPO unfulfilled requires partial result or failed.")}
                )

    @property
    def met_rto(self) -> bool | None:
        if self.plan.product_id or self.achieved_rto_hours is None or self.plan.target.rto_hours is None:
            return None
        return self.achieved_rto_hours <= self.plan.target.rto_hours

    @property
    def met_rpo(self) -> bool | None:
        if self.plan.product_id or self.achieved_rpo_hours is None or self.plan.target.rpo_hours is None:
            return None
        return self.achieved_rpo_hours <= self.plan.target.rpo_hours

    def __str__(self) -> str:
        return f"{self.plan.code} — {format_date(self.scheduled_for)}"


class EvaluationState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")


class SupplierEvaluation(TimeStampedUUIDModel):
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="evaluations", verbose_name=gettext_lazy("Supplier")
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="supplier_evaluations",
        verbose_name=gettext_lazy("Unit"),
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="supplier_evaluations",
        verbose_name=gettext_lazy("Contract"),
        help_text=gettext_lazy("Optional: evaluate the supplier on one contract."),
    )
    period_start = models.DateField(verbose_name=gettext_lazy("Start of period"))
    period_end = models.DateField(verbose_name=gettext_lazy("End of period"))
    evaluator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="supplier_evaluations",
        verbose_name=gettext_lazy("Evaluator"),
    )
    quality_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)], verbose_name=gettext_lazy("Quality (1–5)")
    )
    timeliness_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Compliance with deadlines (1–5)"),
    )
    support_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)], verbose_name=gettext_lazy("Support (1–5)")
    )
    compliance_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Compliance (1–5)"),
    )
    findings = models.TextField(verbose_name=gettext_lazy("Findings"))
    action_plan = models.TextField(blank=True, verbose_name=gettext_lazy("Improvement plan"))
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit for actions"))
    state = models.CharField(
        max_length=12,
        choices=EvaluationState.choices,
        default=EvaluationState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_supplier_evaluations",
        verbose_name=gettext_lazy("Reviewer"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_supplier_evaluations",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_supplier_evaluations",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_supplier_evaluations",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    action_responsible = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="responsible_supplier_actions",
        verbose_name=gettext_lazy("Responsible for the conclusion"),
    )
    action_completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="completed_supplier_actions",
        verbose_name=gettext_lazy("Action completed by"),
    )
    action_completed_at = models.DateTimeField(
        null=True, blank=True, verbose_name=gettext_lazy("Action completed at")
    )
    action_completion_notes = models.TextField(
        blank=True, verbose_name=gettext_lazy("Observation of conclusion")
    )
    action_evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))

    class Meta:
        verbose_name = gettext_lazy("Supplier evaluation")
        verbose_name_plural = gettext_lazy("Supplier evaluations")
        ordering = ["-period_end", "supplier__legal_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["supplier", "unit", "period_start", "period_end"],
                name="uniq_supplier_evaluation_period",
                condition=models.Q(contract__isnull=True),
            ),
            models.UniqueConstraint(
                fields=["supplier", "unit", "contract", "period_start", "period_end"],
                name="uniq_supplier_contract_evaluation_period",
                condition=models.Q(contract__isnull=False),
            ),
        ]

    def clean(self) -> None:
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError(
                {"period_end": gettext("The end of the period shall not precede the beginning.")}
            )
        if self.contract_id and self.supplier_id and self.contract.supplier_id != self.supplier_id:
            raise ValidationError({"contract": gettext("Select a contract of this supplier.")})
        validate_evaluator = bool(self.evaluator_id)
        if validate_evaluator and self.pk and self.state == EvaluationState.APPROVED:
            previous = type(self).objects.filter(pk=self.pk).only("state", "evaluator_id", "unit_id").first()
            validate_evaluator = not (
                previous
                and previous.state == EvaluationState.APPROVED
                and previous.evaluator_id == self.evaluator_id
                and previous.unit_id == self.unit_id
            )
        if validate_evaluator:
            if not self.evaluator.is_active:
                raise ValidationError({"evaluator": gettext("The selected appraiser is not active.")})
            if not has_action_capability(
                self.evaluator,
                CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError(
                    {"evaluator": gettext("The evaluator has no management role in the scope of this unit.")}
                )
        if self.state == EvaluationState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved assessment shall record the approval authority.")}
            )
        completion_values = [
            self.action_responsible_id,
            self.action_completed_by_id,
            self.action_completed_at,
            self.action_completion_notes,
            self.action_evidence_url,
        ]
        if any(completion_values) and not all(completion_values):
            raise ValidationError(
                gettext(
                    "The conclusion of the action plan requires responsibility, date, observation and evidence."
                )
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = SupplierEvaluation.objects.filter(pk=self.pk).first() if self.pk else None
        if previous and previous.state == EvaluationState.APPROVED:
            completion_fields = {
                "action_responsible",
                "action_completed_by",
                "action_completed_at",
                "action_completion_notes",
                "action_evidence_url",
            }
            changed_fields = {
                field.name
                for field in self._meta.concrete_fields
                if field.name not in {"created_at", "updated_at"}
                and getattr(previous, field.attname) != getattr(self, field.attname)
            }
            if changed_fields - completion_fields:
                raise ValidationError(gettext("The content of approved evaluations is unchangeable."))
            if previous.action_completed_at and changed_fields:
                raise ValidationError(gettext("The conclusion of the action plan is unchangeable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == EvaluationState.APPROVED:
            raise ValidationError(gettext("Approved assessments cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def overall_score(self) -> Decimal:
        return (
            Decimal(self.quality_score + self.timeliness_score + self.support_score + self.compliance_score)
            / Decimal("4")
        ).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.supplier.legal_name} — {format_date(self.period_start)}–{format_date(self.period_end)}"


from governance.grc_models import (  # noqa: E402, F401
    GRCReport,
    GRCReportCorrespondence,
    GRCReportProfile,
    RiskInstitutionalOrigin,
    RiskManagementProgram,
    RiskTreatmentAction,
    RiskTreatmentReferral,
)
from governance.pdca_models import (  # noqa: E402, F401
    PlanningAnnex,
    PlanningExecutionAuthorization,
    PlanningImprovement,
    PlanningImprovementProposal,
    PlanningManagementCommitment,
    PlanningManagementReview,
)

from .acquisition_models import (  # noqa: E402, F401
    AcquisitionAcceptance,
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionImportProfile,
    AcquisitionItem,
    AcquisitionItemSource,
    AcquisitionOperation,
    AcquisitionSupplyTerms,
)
from .architecture_models import (  # noqa: E402, F401
    ArchitectureElement,
    ArchitectureRelation,
    ArchitectureScenario,
    ArchitectureSnapshot,
    ArchitectureTransition,
    PlanningOperationalHandover,
    PlanningProcurementAllocation,
    PlanningSolutionAssessment,
)
from .bpm_models import (  # noqa: E402, F401
    ProcessBaselineAdoption,
    ProcessCycle,
    ProcessDelivery,
    ProcessElementReference,
    ProcessModelRevision,
)
from .execution_models import (  # noqa: E402, F401
    ActivityOccurrence,
    EventIngestion,
    ExecutionCoverage,
    ExecutionState,
    IndicatorOperationalSource,
    MeasurementComputation,
    OperationalMeasure,
    ProcessDefinition,
    ProcessEvent,
    ProcessExecution,
)
from .finance_models import (  # noqa: E402, F401
    BudgetAppropriation,
    BudgetMovement,
    FinancialForecast,
    MovementKind,
)
from .planning_value_models import (  # noqa: E402, F401
    PlanningDemand,
    PlanningProcurement,
    PlanningResourceEnvelope,
    PlanningResultReview,
    PlanningSolutionOption,
    PlanningStrategicReference,
    ProcurementLot,
    ValueStream,
)
from .publication_models import (  # noqa: E402, F401
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
)
from .release_models import (  # noqa: E402, F401
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseEvent,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from .service_management_models import (  # noqa: E402, F401
    CapacityMetric,
    CapacityObservation,
    ChangeAuthorization,
    ChangePolicy,
    ChangeReview,
    CollectedExecutionEvidence,
    ConfigurationObservation,
    ExecutionEvidenceCollection,
    ProcessCapabilityAssessment,
    ProcessPractice,
    ServiceAgreement,
    ServiceBenefit,
    ServiceImprovement,
    ServiceObservation,
)
from .solution_models import PlanningSolution  # noqa: E402,F401
from .topology_models import (  # noqa: E402, F401
    SERVICE_NODE_KIND,
    NodeKind,
    RelationKind,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from .transfer_models import (  # noqa: E402, F401
    ExportFormat,
    ExportRequest,
    ExportStatus,
    ImportBatch,
    ImportRow,
    ImportRowStatus,
    ImportStatus,
)
