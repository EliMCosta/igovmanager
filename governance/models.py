from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.identity import ImmutableIdentityModel
from core.localization import default_time_zone, format_date
from core.models import CapabilityCode, OrganizationUnit, TimeStampedUUIDModel
from core.permissions import has_action_capability


def default_alert_days() -> list[int]:
    return [180, 120, 90, 60, 30]


def normalize_cnpj(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def validate_cnpj(value: str) -> None:
    digits = normalize_cnpj(value)
    if len(digits) != 14 or len(set(digits)) == 1:
        raise ValidationError(gettext_lazy("Enter a valid 14-digit CNPJ."))

    def check_digit(base: str, weights: list[int]) -> str:
        total = sum(int(number) * weight for number, weight in zip(base, weights, strict=True))
        remainder = total % 11
        return "0" if remainder < 2 else str(11 - remainder)

    first = check_digit(digits[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    second = check_digit(digits[:12] + first, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    if digits[-2:] != first + second:
        raise ValidationError(gettext_lazy("The CNPJ check digit is invalid."))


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
    RETIRING = "RETIRING", gettext_lazy("Withdrawal")
    RETIRED = "RETIRED", gettext_lazy("Withdrawn")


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


class ReferenceValue(TimeStampedUUIDModel):
    kind = models.CharField(
        max_length=32, choices=ReferenceValueKind.choices, db_index=True, verbose_name=gettext_lazy("List")
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    label = models.CharField(max_length=180, verbose_name=gettext_lazy("Label"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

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
            raise ValidationError({"business_capability": gettext("Select a business capacity.")})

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

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        if not self.slug:
            base = slugify(self.name)[:180] or "service"
            candidate = base
            suffix = 1
            while Service.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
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
            raise ValidationError({"business_capability": gettext("Select a business capacity.")})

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

    def __str__(self):
        return self.name


class ITProcess(TimeStampedUUIDModel):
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

    def save(self, *args: Any, **kwargs) -> None:
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.legal_name


class ContractStatus(models.TextChoices):
    NORMAL = "NORMAL", gettext_lazy("Active")
    RENEWING = "RENEWING", gettext_lazy("Renewal")
    NEW_PROCUREMENT = "NEW_PROCUREMENT", gettext_lazy("New procurement")
    WILL_NOT_RENEW = "WILL_NOT_RENEW", gettext_lazy("Will not renew")
    CLOSED = "CLOSED", gettext_lazy("Closed")
    SUSPENDED = "SUSPENDED", gettext_lazy("Suspended")


class ContractPhase(models.TextChoices):
    PLANNING = "PLANNING", gettext_lazy("Planning")
    PROCUREMENT = "PROCUREMENT", gettext_lazy("Procurement")
    EXECUTION = "EXECUTION", gettext_lazy("Execution")
    CLOSED = "CLOSED", gettext_lazy("Completed")


class RenewalState(models.TextChoices):
    ON_TRACK = "ON_TRACK", gettext_lazy("On track")
    START = "START", gettext_lazy("Start renewal")
    URGENT = "URGENT", gettext_lazy("Urgent renewal")
    RENEWING = "RENEWING", gettext_lazy("Renewal")
    EXPIRED = "EXPIRED", gettext_lazy("Expired")
    NO_DATE = "NO_DATE", gettext_lazy("No date")
    NO_RENEWAL = "NO_RENEWAL", gettext_lazy("No renewal")


class Contract(TimeStampedUUIDModel):
    number = models.CharField(max_length=60, verbose_name=gettext_lazy("Number"))
    year = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1900), MaxValueValidator(2200)], verbose_name=gettext_lazy("Year")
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
    phase = models.CharField(
        max_length=20,
        choices=ContractPhase.choices,
        default=ContractPhase.EXECUTION,
        verbose_name=gettext_lazy("Phase"),
    )
    procurement_process = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("Contraction procedure")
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

    class Meta:
        verbose_name = gettext_lazy("Contract")
        verbose_name_plural = gettext_lazy("Contracts")
        ordering = ["current_end_date", "number", "year"]
        constraints = [
            models.UniqueConstraint(
                fields=["number", "year"],
                condition=~models.Q(number__iexact="SEM"),
                name="uniq_contract_number_year",
            )
        ]
        indexes = [
            models.Index(fields=["unit", "current_end_date"], name="contract_unit_end_idx"),
            models.Index(fields=["status", "current_end_date"], name="contract_status_end_idx"),
        ]

    @property
    def display_number(self) -> str:
        return f"{self.number}/{self.year}"

    @property
    def days_to_expiry(self) -> int | None:
        if not self.current_end_date:
            return None
        return (self.current_end_date - timezone.localdate()).days

    @property
    def renewal_state(self) -> RenewalState:
        if self.status in {ContractStatus.WILL_NOT_RENEW, ContractStatus.CLOSED}:
            return RenewalState.NO_RENEWAL
        if not self.current_end_date:
            return RenewalState.NO_DATE
        if self.current_end_date < timezone.localdate():
            return RenewalState.EXPIRED
        if self.status == ContractStatus.RENEWING or self.renewal_started_at:
            return RenewalState.RENEWING
        days = self.days_to_expiry
        if days is not None and days <= GovernanceSettings.load().urgent_renewal_days:
            return RenewalState.URGENT
        if days is not None and days <= GovernanceSettings.load().start_renewal_days:
            return RenewalState.START
        return RenewalState.ON_TRACK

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
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.COMMITMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

    @property
    def settled_amount(self) -> Decimal:
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.SETTLEMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

    @property
    def paid_amount(self) -> Decimal:
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.PAYMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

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

    def quality_issues(self) -> list[str]:
        profile = GovernanceSettings.load()
        issues: list[str] = []
        if not self.number or self.number.upper() in {"SEM", "S/N", "SEM NÚMERO"}:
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
            {assignment.role for assignment in prefetched_assignments}
            if prefetched_assignments is not None
            else set(self.assignments.values_list("role", flat=True))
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
        self.current_end_date = latest_dated.end_date if latest_dated else None
        self.save(update_fields=["current_value", "current_end_date", "updated_at"])

    def __str__(self) -> str:
        return f"{self.display_number} — {self.supplier.legal_name}"


class ContractAssignmentRole(models.TextChoices):
    MANAGER = "MANAGER", gettext_lazy("Manager")
    INSPECTOR = "INSPECTOR", gettext_lazy("Technical reviewer")
    ADMINISTRATIVE_INSPECTOR = "ADMINISTRATIVE_INSPECTOR", gettext_lazy("Administrative reviewer")
    SUBSTITUTE_INSPECTOR = "SUBSTITUTE_INSPECTOR", gettext_lazy("Alternate reviewer")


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

    class Meta:
        verbose_name = gettext_lazy("Contract assignment")
        verbose_name_plural = gettext_lazy("Contract assignments")
        ordering = ["contract", "role", "name"]
        constraints = [
            models.UniqueConstraint(fields=["contract", "role", "name"], name="uniq_contract_role_person")
        ]


class InstrumentType(models.TextChoices):
    ORIGINAL = "ORIGINAL", gettext_lazy("Original contract")
    ADDENDUM = "ADDENDUM", gettext_lazy("Addendum")
    APOSTILLE = "APOSTILLE", gettext_lazy("Amendment")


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


class FinancialEntry(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="financial_entries",
        verbose_name=gettext_lazy("Contract"),
    )
    entry_type = models.CharField(
        max_length=12, choices=FinancialEntryType.choices, verbose_name=gettext_lazy("Launch type")
    )
    reference = models.CharField(max_length=100, verbose_name=gettext_lazy("Reference"))
    occurred_on = models.DateField(verbose_name=gettext_lazy("Date of occurrence"))
    amount = MoneyField(max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Amount"))
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Financial year"))
    process_reference = models.CharField(
        max_length=100, blank=True, verbose_name=gettext_lazy("Case reference")
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Financial entry")
        verbose_name_plural = gettext_lazy("Financial entries")
        ordering = ["-occurred_on", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "entry_type", "reference"], name="uniq_financial_reference"
            )
        ]


class GovernanceSettings(ImmutableIdentityModel):
    singleton = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False, verbose_name=gettext_lazy("Singleton")
    )
    organization_name = models.CharField(
        max_length=255, default=gettext_lazy("Organization"), verbose_name=gettext_lazy("Organization name")
    )
    institutional_description = models.TextField(
        blank=True, verbose_name=gettext_lazy("Institutional description")
    )
    default_language = models.CharField(
        max_length=5, choices=settings.LANGUAGES, default="en", verbose_name=gettext_lazy("Default language")
    )
    time_zone = models.CharField(
        max_length=64, default=default_time_zone, verbose_name=gettext_lazy("Time zone")
    )
    currency = models.CharField(max_length=3, default="BRL", verbose_name=gettext_lazy("Currency"))
    require_tax_id = models.BooleanField(default=False, verbose_name=gettext_lazy("Require tax id"))
    require_procurement_reference = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require procurement reference")
    )
    require_technical_reviewer = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require technical reviewer")
    )
    require_administrative_reviewer = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require administrative reviewer")
    )
    start_renewal_days = models.PositiveSmallIntegerField(
        default=180, verbose_name=gettext_lazy("Start renewal days")
    )
    urgent_renewal_days = models.PositiveSmallIntegerField(
        default=120, verbose_name=gettext_lazy("Urgent renewal days")
    )
    alert_days = models.JSONField(default=default_alert_days, verbose_name=gettext_lazy("Alert days"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))

    def clean(self) -> None:
        from core.localization import validate_organization_settings

        validate_organization_settings(self)
        if self.urgent_renewal_days > self.start_renewal_days:
            raise ValidationError(
                gettext("The urgent time limit shall be less than or equal to the recommended start.")
            )
        if not isinstance(self.alert_days, list) or not all(
            isinstance(value, int) and value > 0 for value in self.alert_days
        ):
            raise ValidationError({"alert_days": gettext("Please provide a list of whole positive days.")})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self._state.adding:
                type(self).objects.select_for_update().get(pk=self.pk)
            self.full_clean()
            return super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> GovernanceSettings:
        instance, _ = cls.objects.get_or_create(singleton=1)
        return instance

    class Meta:
        verbose_name = gettext_lazy("Organization settings")
        verbose_name_plural = gettext_lazy("Organization settings")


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
    ACTIVE = "ACTIVE", gettext_lazy("Running")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    ACHIEVED = "ACHIEVED", gettext_lazy("Reached")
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

    class Meta:
        verbose_name = gettext_lazy("Governance decision")
        verbose_name_plural = gettext_lazy("Governance decisions")
        ordering = ["-decided_on", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "reference"], name="uniq_decision_unit_reference")
        ]

    def clean(self) -> None:
        self.reference = self.reference.strip().upper()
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
                            gettext("The decision-making body shall be organisational or of the same unit.")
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


class ICTPlanKind(models.TextChoices):
    PETI = "PETI", gettext_lazy("IT strategic plan")
    PDTI = "PDTI", gettext_lazy("IT tactical plan")
    CONSOLIDATED = "CONSOLIDATED", gettext_lazy("consolidated strategic/tactical IT plan")


class PlanningTemplate(TimeStampedUUIDModel):
    require_solution_appraisal = models.BooleanField(
        gettext_lazy("Require a documented solution choice"), default=False
    )
    require_resource_envelopes = models.BooleanField(
        gettext_lazy("Require annual budget and capacity limits"), default=False
    )
    code = models.CharField(max_length=40, unique=True, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    is_default = models.BooleanField(default=False, verbose_name=gettext_lazy("Is default"))
    minimum_pdti_months = models.PositiveSmallIntegerField(
        default=24, verbose_name=gettext_lazy("Minimum pdti months")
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
        if not self.minimum_pdti_months:
            raise ValidationError({"minimum_pdti_months": gettext("The minimum duration shall be positive.")})
        if not self.maximum_review_interval_months:
            raise ValidationError(
                {"maximum_review_interval_months": gettext("The review interval should be positive.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.code == "SISP" and self.name == "SISP — PETI/PDTI":
            return str(gettext("Standard IT planning"))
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
        default=PlanningMode.CONSOLIDATED,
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


class PlanningFoundationRevision(TimeStampedUUIDModel):
    PREPARATION_FIELDS = (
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
    methodology = models.TextField(verbose_name=gettext_lazy("Methodology"))
    organizational_strategies = models.TextField(verbose_name=gettext_lazy("Organisational strategies"))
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
        blank=True, verbose_name=gettext_lazy("Organisation and capacity of ICT")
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
        ]

    def clean(self) -> None:
        if self.work_end and self.work_start and self.work_end < self.work_start:
            raise ValidationError({"work_end": gettext("The end of the job cannot precede the beginning.")})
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
            raise ValidationError(gettext("Approved bases cannot be excluded."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · base {self.revision}"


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
            raise ValidationError(
                gettext("The preparation has already been approved and cannot be excluded.")
            )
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
        verbose_name=gettext_lazy("Review of the organisational document"),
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
                frozen = ("foundation_id", "title", "instructions", "starts_on", "ends_on")
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(gettext("The configuration of an open campaign is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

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
            raise ValidationError(gettext("Needs with a history of decision cannot be excluded."))
        return super().delete(*args, **kwargs)

    @property
    def weighted_score(self) -> Decimal:
        scores = list(self.scores.select_related("criterion"))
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
                            "The organisational objective shall belong to a document selected for the cycle."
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
        verbose_name=gettext_lazy("Weight in IMR (%)"),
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
        return super().delete(*args, **kwargs)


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
        validators=[MinValueValidator(0), MaxValueValidator(5)], verbose_name=gettext_lazy("Amount")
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
                condition=~models.Q(kind=ICTPlanKind.PDTI),
                name="uniq_cycle_plan_kind",
            ),
            models.UniqueConstraint(fields=["cycle", "code"], name="uniq_cycle_plan_code"),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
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


class ICTPlanRevision(TimeStampedUUIDModel):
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
        related_name="derived_pdti_revisions",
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
        ]

    def clean(self) -> None:
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError(
                {"end_date": gettext("The end of the term of validity shall not precede the beginning.")}
            )
        if self.next_review and self.start_date:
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
            if self.next_review > self.end_date:
                raise ValidationError({"next_review": gettext("The review cannot take place after expiry.")})
        if self.plan.kind == ICTPlanKind.PDTI and self.start_date and self.end_date:
            minimum_end = _add_months(self.start_date, self.plan.cycle.template.minimum_pdti_months)
            if self.end_date < minimum_end:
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
        if self.strategic_plan_revision_id:
            strategic = self.strategic_plan_revision
            if strategic.plan.cycle_id != self.plan.cycle_id or strategic.plan.kind != ICTPlanKind.PETI:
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
            if self.start_date < strategic.start_date or self.end_date > strategic.end_date:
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
            raise ValidationError(gettext("Only editable revisions can be excluded."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1}").format(
            value0=f"{self.plan.code}", value1=f"{self.revision}"
        )

    @property
    def uses_legacy_alignment(self) -> bool:
        if self.state not in {
            ICTPlanRevisionState.APPROVED,
            ICTPlanRevisionState.SUPERSEDED,
        }:
            return False
        objective_revision = self.strategic_plan_revision if self.plan.kind == ICTPlanKind.PDTI else self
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
            raise ValidationError(gettext("The contents of the plan cannot be excluded in this state."))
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
        if self.plan_revision.plan.kind == ICTPlanKind.PETI:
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
        if self.plan_revision.plan.kind not in {ICTPlanKind.PETI, ICTPlanKind.CONSOLIDATED}:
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
            raise ValidationError(gettext("The contents of the plan cannot be excluded in this state."))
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
                            "The organisational objective shall belong to a document selected for the cycle."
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


class PlanningIndicatorCommitment(ICTPlanRevisionContent):
    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Objective"),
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
            )
        ]

    def clean(self) -> None:
        if self.objective_id and self.plan_revision_id:
            revision = self.plan_revision
            expected_revision_id = (
                revision.strategic_plan_revision_id if revision.plan.kind == ICTPlanKind.PDTI else revision.pk
            )
            if self.objective.plan_revision_id != expected_revision_id:
                raise ValidationError(
                    {"objective": gettext("The objective shall be the applicable strategic review.")}
                )
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError(
                {"target_date": gettext("The target must be within the duration of the plan.")}
            )
        if self.indicator_id and self.plan_revision_id:
            kind = self.plan_revision.plan.kind
            level = self.indicator.management_level
            previous_indicator_id = (
                type(self).objects.filter(pk=self.pk).values_list("indicator_id", flat=True).first()
                if self.pk
                else None
            )
            if not self.indicator.active and (
                self._state.adding or previous_indicator_id != self.indicator_id
            ):
                raise ValidationError({"indicator": gettext("Select an active indicator.")})
            if kind == ICTPlanKind.PETI and level != IndicatorManagementLevel.STRATEGIC:
                raise ValidationError(
                    {"indicator": gettext("The IT strategic plan only accepts strategic indicators.")}
                )
            if kind == ICTPlanKind.PDTI and level not in {
                IndicatorManagementLevel.TACTICAL,
                IndicatorManagementLevel.OPERATIONAL,
            }:
                raise ValidationError(
                    {
                        "indicator": gettext(
                            "Specific commitments of the IT Tactical Plan shall be tactical or operational."
                        )
                    }
                )
            if self.indicator.periodicity != self.plan_revision.plan.cycle.monitoring_cadence:
                raise ValidationError(
                    {
                        "indicator": gettext(
                            "The periodicity of the indicator shall coincide with the cadence of the plan."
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
        related_name="goals",
        verbose_name=gettext_lazy("Strategic ICT target"),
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
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_goal_code")
        ]

    def clean(self) -> None:
        if self.strategic_objective_id:
            strategic_revision = self.plan_revision.strategic_plan_revision or self.plan_revision
            if self.strategic_objective.plan_revision_id != strategic_revision.pk:
                raise ValidationError(
                    {
                        "strategic_objective": gettext(
                            "The objective must belong to the linked IT strategic plan."
                        )
                    }
                )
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
    ACTIVE = "ACTIVE", gettext_lazy("Running")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class PlanningAction(ICTPlanRevisionContent):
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
    goal = models.ForeignKey(
        PlanningGoal, on_delete=models.PROTECT, related_name="actions", verbose_name=gettext_lazy("Target")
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
        max_digits=20, decimal_places=4, default=0, verbose_name=gettext_lazy("Estimated cost")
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
        verbose_name=gettext_lazy("Related indicators"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning action")
        verbose_name_plural = gettext_lazy("Planning actions")
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_action_code")
        ]

    def clean(self) -> None:
        if self.strategic_action_id and (
            self.plan_revision.plan.kind != ICTPlanKind.PDTI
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
        if self.goal_id and self.goal.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"goal": gettext("The goal must belong to the same revision.")})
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
        self.code = self.code.strip().upper()
        self.full_clean(
            exclude=["needs", "services", "processes", "contracts", "governance_risks", "linked_indicators"]
        )
        super().save(*args, **kwargs)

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


class PlanningPersonnelAction(ICTPlanRevisionContent):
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

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning personnel action")
        verbose_name_plural = gettext_lazy("Planning personnel actions")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_personnel_action_code"
            )
        ]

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
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Financial year"))
    category = models.CharField(max_length=120, verbose_name=gettext_lazy("Category"))
    funding_source = models.CharField(
        max_length=120, blank=True, verbose_name=gettext_lazy("Source of resources")
    )
    planned_amount = MoneyField(max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Estimated value"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning budget item")
        verbose_name_plural = gettext_lazy("Planning budget items")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "action", "fiscal_year", "category"],
                name="uniq_planning_budget_item",
            )
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same review.")})
        if self.plan_revision_id and not (
            self.plan_revision.start_date.year <= self.fiscal_year <= self.plan_revision.end_date.year
        ):
            raise ValidationError(
                {"fiscal_year": gettext("The financial year shall be in force of the plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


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
        raise ValidationError(gettext("Registered deliberations cannot be excluded."))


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
        raise ValidationError(gettext("Planning artifacts cannot be excluded."))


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
            raise ValidationError(gettext("The period does not accept exclusions."))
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
            raise ValidationError(gettext("The period does not accept exclusions."))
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
            raise ValidationError(gettext("The period does not accept exclusions."))
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        actual = self.measurement.actual_value
        target = self.commitment.target_value
        direction = self.commitment.definition_snapshot["direction"]["code"]
        if direction == IndicatorDirection.AT_LEAST:
            return MeasurementResult.MET if actual >= target else MeasurementResult.MISSED
        if direction == IndicatorDirection.AT_MOST:
            return MeasurementResult.MET if actual <= target else MeasurementResult.MISSED
        return MeasurementResult.MET if actual == target else MeasurementResult.MISSED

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
        max_digits=20, decimal_places=4, default=0, verbose_name=gettext_lazy("Compromised value")
    )
    executed_amount = MoneyField(
        max_digits=20, decimal_places=4, default=0, verbose_name=gettext_lazy("Executed value")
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
            )
        ]

    def clean(self) -> None:
        if self.budget_item_id and self.budget_item.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError(
                {"budget_item": gettext("The budget doesn't belong to the monitored plan.")}
            )
        if self.executed_amount > self.committed_amount:
            raise ValidationError({"executed_amount": gettext("The executed cannot overcome the committed.")})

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
            raise ValidationError(gettext("The period does not accept exclusions."))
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
            raise ValidationError(gettext("The period does not accept exclusions."))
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
    REVIEW = "REVIEW", gettext_lazy("In revision")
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


class GuidingDocumentRevision(TimeStampedUUIDModel):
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
        help_text=gettext_lazy("Organizational values, one per line (PIS)."),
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
        verbose_name=gettext_lazy("SCF catalogue version"),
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
        ]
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
        if self.approval_body_id and not self.approval_body.active:
            raise ValidationError({"approval_body": gettext("Select an active approving instance.")})
        if self.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
            if self.catalog_release_id:
                raise ValidationError(
                    {"catalog_release": gettext("Organizational plans do not use SCF catalogue.")}
                )
            if not self.effective_from or not self.effective_to:
                raise ValidationError(
                    {"effective_from": gettext("Please inform the full duration of the organisational plan.")}
                )
            if not self.approval_body_id:
                raise ValidationError(
                    {"approval_body": gettext("Inform the approval body of the organisational plan.")}
                )
        elif not self.catalog_release_id:
            raise ValidationError(
                {"catalog_release": gettext("Select the SCF catalogue applicable to the document.")}
            )
        if self.approval_body_id and self.approval_body.unit_id not in {
            None,
            self.document.unit_id,
        }:
            raise ValidationError(
                {"approval_body": gettext("The approving body shall be organisational or of the same unit.")}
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
            raise ValidationError(gettext("Only editable revisions can be excluded."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1} — {value2}").format(
            value0=f"{self.document.code}", value1=f"{self.revision}", value2=f"{self.title}"
        )


class InstitutionalTheme(TimeStampedUUIDModel):
    """Strategic theme grouping institutional objectives within an institutional plan revision."""

    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_themes",
        verbose_name=gettext_lazy("Review of the organisational document"),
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
            raise ValidationError(gettext("Themes can only be excluded from an editable review."))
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
        verbose_name=gettext_lazy("Review of the organisational document"),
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
                gettext("organizational objectives can only be excluded from an editable review.")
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
    """Annual institutional objective indicator target: a quantitative, time-bound key result (OKR)."""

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
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Financial year"))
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
            raise ValidationError(gettext("Targets can only be excluded from an editable review."))
        return super().delete(*args, **kwargs)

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


class RiskPolicy(TimeStampedUUIDModel):
    """The institution-wide risk scale and decision boundaries."""

    version = models.PositiveIntegerField(unique=True, verbose_name=gettext_lazy("GLPI Version"))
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
            raise ValidationError({"escalation_threshold": gettext("Climbing cannot occur below tolerance.")})
        if self.next_review < self.effective_from:
            raise ValidationError({"next_review": gettext("The review should take place after expiry.")})
        if self.state == RiskPolicyState.APPROVED and not self.approved_by_id and self.version != 1:
            raise ValidationError(
                {"approved_by": gettext("An approved policy shall record the approval authority.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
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

    def level_for_score(self, score: int) -> str:
        if score >= self.critical_threshold:
            return gettext("Critical")
        if score >= self.high_threshold:
            return gettext("High")
        if score >= self.medium_threshold:
            return gettext("Medium")
        return gettext("Low")


def risk_level(score: int, policy: RiskPolicy | None = None) -> str:
    policy = policy or RiskPolicy.current()
    if policy:
        return policy.level_for_score(score)
    if score >= 20:
        return gettext("Critical")
    if score >= 12:
        return gettext("High")
    if score >= 6:
        return gettext("Medium")
    return gettext("Low")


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
                        "The exhibition requires escalation to organizational governance and cannot be accepted under the current policy. Register treatment or formally review the policy."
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
        raise ValidationError(gettext("Risk history cannot be excluded."))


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
    deduction_rule = models.TextField(
        blank=True,
        help_text=gettext_lazy("Contractual rule of deduction, where applicable."),
        verbose_name=gettext_lazy("Rule of Deduction"),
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
                    "Link the indicator to exactly one service, product, application, IC, process, contract, objective or organizational goal."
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
                    gettext("Organisational target indicators should have a strategic management level.")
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
    REVIEW = "REVIEW", gettext_lazy("In revision")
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

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = IndicatorMeasurement.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        if previous and previous.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError(gettext("Approved or cancelled measurements are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError(gettext("Approved or cancelled measurements cannot be excluded."))
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        target = self.indicator.target_value
        warning = self.indicator.warning_value
        if self.indicator.direction == IndicatorDirection.AT_LEAST:
            if self.actual_value >= target:
                return MeasurementResult.MET
            if warning is not None and self.actual_value >= warning:
                return MeasurementResult.WARNING
            return MeasurementResult.MISSED
        if self.indicator.direction == IndicatorDirection.AT_MOST and self.actual_value <= target:
            return MeasurementResult.MET
        if (
            self.indicator.direction == IndicatorDirection.AT_MOST
            and warning is not None
            and self.actual_value <= warning
        ):
            return MeasurementResult.WARNING
        if self.indicator.direction == IndicatorDirection.EXACT and self.actual_value == target:
            return MeasurementResult.MET
        return MeasurementResult.MISSED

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


class ContractPerformanceReview(TimeStampedUUIDModel):
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="performance_reviews",
        verbose_name=gettext_lazy("Contract"),
    )
    reference_month = models.DateField(
        help_text=gettext_lazy("Please inform the first day of the reference month."),
        verbose_name=gettext_lazy("Reference month"),
    )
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
        verbose_name = gettext_lazy("Contract performance review")
        verbose_name_plural = gettext_lazy("Contract performance reviews")
        ordering = ["-reference_month", "contract__number"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "reference_month"], name="uniq_contract_review_month"
            ),
            models.CheckConstraint(condition=models.Q(gross_amount__gte=0), name="review_gross_nonnegative"),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="review_deduction_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.reference_month and self.reference_month.day != 1:
            raise ValidationError({"reference_month": gettext("Use the first day of the reference month.")})
        if self.deduction_amount > self.gross_amount:
            raise ValidationError({"deduction_amount": gettext("The glosa cannot exceed the gross value.")})
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved contractual review shall record the approval holder.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = (
            ContractPerformanceReview.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        )
        if previous and previous.state == MeasurementState.APPROVED:
            raise ValidationError(gettext("Approved contractual revisions are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == MeasurementState.APPROVED:
            raise ValidationError(gettext("Approved contractual reviews cannot be excluded."))
        return super().delete(*args, **kwargs)

    @property
    def calculated_deduction_amount(self) -> Decimal:
        if self.state == MeasurementState.APPROVED:
            return self.deduction_amount
        return sum((item.deduction_amount for item in self.measurements.all()), Decimal("0"))

    @property
    def accepted_amount(self) -> Decimal:
        if self.recommendation == AcceptanceRecommendation.REJECT:
            return Decimal("0")
        return max(self.gross_amount - self.calculated_deduction_amount, Decimal("0"))

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.reference_month:%m/%Y}"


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

    def __str__(self) -> str:
        return f"{self.external_reference} — {self.title}"


class ContinuityPlanStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In revision")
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
        verbose_name=gettext_lazy("Responsible for the financial year"),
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
        verbose_name=gettext_lazy("RTO achieved (hours)"),
    )
    achieved_rpo_hours = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("RPO achieved (hours)"),
    )
    findings = models.TextField(blank=True, verbose_name=gettext_lazy("Found"))
    corrective_actions = models.TextField(blank=True, verbose_name=gettext_lazy("Remedial actions"))
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit for shares"))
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
            raise ValidationError(
                {"occurred_on": gettext("Report the date of execution of the financial year.")}
            )
        if self.outcome == ExerciseOutcome.CANCELLED and not self.cancellation_reason:
            raise ValidationError({"cancellation_reason": gettext("Inform the reason for the cancellation.")})
        if self.outcome == ExerciseOutcome.PLANNED and self.closed_at:
            raise ValidationError({"closed_at": gettext("A planned exercise can't be closed yet.")})
        if self.outcome == ExerciseOutcome.SUCCESS and self.plan_id:
            if self.met_rto is False or self.met_rpo is False:
                raise ValidationError(
                    {"outcome": gettext("RTO/PPO unfulfilled requires partial result or failed.")}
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
    REVIEW = "REVIEW", gettext_lazy("In revision")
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
    findings = models.TextField(verbose_name=gettext_lazy("Found"))
    action_plan = models.TextField(blank=True, verbose_name=gettext_lazy("Improvement plan"))
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Time limit for shares"))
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
            )
        ]

    def clean(self) -> None:
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError(
                {"period_end": gettext("The end of the period shall not precede the beginning.")}
            )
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
            raise ValidationError(gettext("Approved assessments cannot be excluded."))
        return super().delete(*args, **kwargs)

    @property
    def overall_score(self) -> Decimal:
        return (
            Decimal(self.quality_score + self.timeliness_score + self.support_score + self.compliance_score)
            / Decimal("4")
        ).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.supplier.legal_name} — {format_date(self.period_start)}–{format_date(self.period_end)}"


class NodeKind(models.TextChoices):
    IT_PROCESS = "IT_PROCESS", gettext_lazy("IT Process")
    BUSINESS_SERVICE = "BUSINESS_SERVICE", gettext_lazy("Business service")
    TECHNICAL_SERVICE = "TECHNICAL_SERVICE", gettext_lazy("Technical service")
    PRODUCT = "PRODUCT", gettext_lazy("Product")
    APPLICATION = "APPLICATION", gettext_lazy("Application")
    CI = "CI", gettext_lazy("Configuration Item")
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
        verbose_name=gettext_lazy("Configuration Item"),
    )
    kind = models.CharField(
        max_length=24, choices=NodeKind.choices, db_index=True, verbose_name=gettext_lazy("List")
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
        indexes = [models.Index(fields=["kind", "active"], name="node_kind_active_idx")]

    def clean(self) -> None:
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
        for field in ("service", "product", "application", "configuration_item"):
            local = getattr(self, field)
            if local and self.unit_id != local.unit_id:
                raise ValidationError(
                    {"unit": gettext("The unit of the node shall correspond to the linked record.")}
                )
        if expected and self.kind != expected:
            raise ValidationError({"kind": gettext("The node type does not match the linked object.")})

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


class PublicationState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In revision")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    PUBLISHED = "PUBLISHED", gettext_lazy("Published")
    WITHDRAWN = "WITHDRAWN", gettext_lazy("Withdrawn")


class PublicationResource(models.TextChoices):
    SERVICE = "SERVICE", gettext_lazy("Service")
    PROCESS = "PROCESS", gettext_lazy("Process")
    SUPPLIER = "SUPPLIER", gettext_lazy("Supplier")
    CONTRACT = "CONTRACT", gettext_lazy("Contract")
    PAGE = "PAGE", gettext_lazy("Organizational Page")
    GUIDING_DOCUMENT = "GUIDING_DOCUMENT", gettext_lazy("Reference document")
    INDICATOR = "INDICATOR", gettext_lazy("Performance indicator")
    PLAN = "PLAN", gettext_lazy("ICT Plan")


class Publication(TimeStampedUUIDModel):
    resource_type = models.CharField(
        max_length=24, choices=PublicationResource.choices, verbose_name=gettext_lazy("Resource type")
    )
    resource_id = models.UUIDField(null=True, blank=True, verbose_name=gettext_lazy("Resource id"))
    slug = models.SlugField(max_length=220, verbose_name=gettext_lazy("URL ID"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    state = models.CharField(
        max_length=12,
        choices=PublicationState.choices,
        default=PublicationState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    draft_payload = models.JSONField(default=dict, verbose_name=gettext_lazy("Draft payload"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_publications",
        verbose_name=gettext_lazy("Created by"),
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_publications",
        verbose_name=gettext_lazy("Updated by"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_publications",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_publications",
        verbose_name=gettext_lazy("Reviewer"),
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_publications",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="withdrawn_publications",
        verbose_name=gettext_lazy("Withdrawn by"),
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Withdrawn at"))
    withdraw_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Withdraw reason"))

    class Meta:
        verbose_name = gettext_lazy("Publication")
        verbose_name_plural = gettext_lazy("Publications")
        ordering = ["resource_type", "title"]
        constraints = [
            models.UniqueConstraint(
                fields=["resource_type", "resource_id"], name="uniq_publication_resource"
            ),
            models.UniqueConstraint(fields=["resource_type", "slug"], name="uniq_publication_slug"),
        ]

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.resource_type], kwargs={"slug": self.slug})

    def __str__(self) -> str:
        return self.title


class PublishedSnapshot(ImmutableIdentityModel):
    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False, verbose_name=gettext_lazy("Id")
    )
    publication = models.ForeignKey(
        Publication,
        on_delete=models.PROTECT,
        related_name="snapshots",
        verbose_name=gettext_lazy("Publication"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    slug = models.SlugField(max_length=220, verbose_name=gettext_lazy("URL ID"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    payload = models.JSONField(verbose_name=gettext_lazy("Payload"))
    search_text = models.TextField(editable=False, verbose_name=gettext_lazy("Search text"))
    checksum = models.CharField(max_length=64, editable=False, verbose_name=gettext_lazy("Checksum"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="approved_snapshots",
        verbose_name=gettext_lazy("Approved by"),
    )
    published_at = models.DateTimeField(
        default=timezone.now, db_index=True, verbose_name=gettext_lazy("Published at")
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Withdrawn at"))

    class Meta:
        verbose_name = gettext_lazy("Published snapshot")
        verbose_name_plural = gettext_lazy("Published snapshots")
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(fields=["publication", "revision"], name="uniq_publication_revision")
        ]
        indexes = [
            models.Index(fields=["publication", "withdrawn_at"], name="snapshot_current_idx"),
            models.Index(fields=["slug", "withdrawn_at"], name="snapshot_slug_current_idx"),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            allowed = set(kwargs.get("update_fields") or [])
            if allowed != {"withdrawn_at"}:
                raise ValidationError(gettext("Published snapshots are immutable."))
        searchable_payload = json.dumps(self.payload, ensure_ascii=False, default=str)
        self.search_text = f"{self.title}\n{searchable_payload}"[:20_000]
        encoded = json.dumps(
            {"slug": self.slug, "title": self.title, "payload": self.payload},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        self.checksum = hashlib.sha256(encoded).hexdigest()
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.publication.resource_type], kwargs={"slug": self.slug})

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Published snapshots cannot be deleted."))


class ImportStatus(models.TextChoices):
    UPLOADED = "UPLOADED", gettext_lazy("Received")
    VALIDATED = "VALIDATED", gettext_lazy("Validated")
    PROCESSING = "PROCESSING", gettext_lazy("Processing")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    FAILED = "FAILED", gettext_lazy("Failed")


class ImportBatch(TimeStampedUUIDModel):
    original_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Original name"))
    status = models.CharField(
        max_length=16,
        choices=ImportStatus.choices,
        default=ImportStatus.UPLOADED,
        verbose_name=gettext_lazy("Status"),
    )
    source_hash = models.CharField(max_length=64, unique=True, verbose_name=gettext_lazy("Source hash"))
    source_content = models.BinaryField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Source content")
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="imports",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    parameters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Parameters"))
    summary = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Summary"))
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Confirmed at"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))

    class Meta:
        verbose_name = gettext_lazy("Import batch")
        verbose_name_plural = gettext_lazy("Import batches")
        ordering = ["-created_at"]


class ImportRowStatus(models.TextChoices):
    VALID = "VALID", gettext_lazy("Valid")
    WARNING = "WARNING", gettext_lazy("With reservations")
    INVALID = "INVALID", gettext_lazy("Invalid")
    IMPORTED = "IMPORTED", gettext_lazy("Imported")


class ImportRow(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.CASCADE, related_name="rows", verbose_name=gettext_lazy("Batch")
    )
    row_number = models.PositiveIntegerField(verbose_name=gettext_lazy("Row number"))
    raw_data = models.JSONField(verbose_name=gettext_lazy("Raw data"))
    normalized_data = models.JSONField(default=dict, verbose_name=gettext_lazy("Normalized data"))
    status = models.CharField(
        max_length=12, choices=ImportRowStatus.choices, verbose_name=gettext_lazy("Status")
    )
    messages = models.JSONField(default=list, verbose_name=gettext_lazy("Messages"))
    contract = models.ForeignKey(
        Contract, on_delete=models.SET_NULL, null=True, blank=True, verbose_name=gettext_lazy("Contract")
    )

    class Meta:
        verbose_name = gettext_lazy("Import row")
        verbose_name_plural = gettext_lazy("Import rows")
        ordering = ["row_number"]
        constraints = [models.UniqueConstraint(fields=["batch", "row_number"], name="uniq_import_row")]


class ExportFormat(models.TextChoices):
    CSV = "CSV", "CSV"
    XLSX = "XLSX", "XLSX"
    PDF = "PDF", "PDF"


class ExportStatus(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    PROCESSING = "PROCESSING", gettext_lazy("Processing")
    READY = "READY", gettext_lazy("Ready")
    FAILED = "FAILED", gettext_lazy("Failed")


class ExportRequest(TimeStampedUUIDModel):
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="exports",
        verbose_name=gettext_lazy("Requested by"),
    )
    format = models.CharField(max_length=8, choices=ExportFormat.choices, verbose_name=gettext_lazy("Format"))
    resource = models.CharField(max_length=32, default="CONTRACTS", verbose_name=gettext_lazy("Resource"))
    parameters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Parameters"))
    status = models.CharField(
        max_length=12,
        choices=ExportStatus.choices,
        default=ExportStatus.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    filename = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Filename"))
    content_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Content type"))
    content = models.BinaryField(null=True, blank=True, editable=False, verbose_name=gettext_lazy("Content"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Expires at"))
    downloaded_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Downloaded at"))

    def save(self, *args, **kwargs):
        from core.localization import locale_snapshot

        if self._state.adding:
            self.parameters = {**self.parameters, "locale": locale_snapshot()}
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Export request")
        verbose_name_plural = gettext_lazy("Export requests")
        ordering = ["-created_at"]

    @property
    def available(self) -> bool:
        return bool(
            self.status == ExportStatus.READY
            and self.content
            and (self.expires_at is None or self.expires_at >= timezone.now())
        )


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
from .planning_value_models import (  # noqa: E402, F401
    PlanningDemand,
    PlanningProcurement,
    PlanningResourceEnvelope,
    PlanningResultReview,
    PlanningSolutionOption,
    PlanningStrategicReference,
    ValueStream,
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
