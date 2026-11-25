from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.localization import format_date
from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from governance.models.catalog import (
    Application,
    ConfigurationItem,
    ITProcess,
    Product,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    _validate_reference,
)
from governance.models.common import IndicatorManagementLevel, MeasurementResult, MeasurementState
from governance.models.contracts import Contract
from governance.models.documents import InstitutionalObjective
from governance.models.planning import PlanningMonitoringPeriod, planning_period_end
from governance.models.strategy import ICTStrategicObjective
from governance.performance import evaluate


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


PERIODICITY_MONTHS = {"MONTHLY": 1, "BIMONTHLY": 2, "QUARTERLY": 3, "SEMIANNUAL": 6, "ANNUAL": 12}


def validate_measurement_period(
    indicator, period_start, period_end, *, initial_partial=False, partial_reason="", exclude_pk=None
) -> None:
    """A measurement typed by hand covers one closed period of the indicator's periodicity."""
    if not (indicator and period_start and period_end) or period_end < period_start:
        return
    if period_end > timezone.localdate():
        raise ValidationError({"period_end": gettext("The period cannot end after today.")})
    months = PERIODICITY_MONTHS.get(indicator.periodicity)
    if initial_partial:
        errors = {}
        if not partial_reason.strip():
            errors["partial_reason"] = gettext("Explain why the first measurement covers a partial period.")
        if not months or period_end >= planning_period_end(period_start, months):
            errors["period_end"] = gettext(
                "An initial partial period must be shorter than one complete period."
            )
        if (
            indicator.measurements.exclude(state=MeasurementState.CANCELLED)
            .exclude(pk=exclude_pk)
            .filter(models.Q(period_start__lte=period_end) | models.Q(initial_partial=True))
            .exists()
        ):
            errors["initial_partial"] = gettext(
                "Only the first measurement may cover an initial partial period."
            )
        if errors:
            raise ValidationError(errors)
        return
    if months and period_end != planning_period_end(period_start, months):
        raise ValidationError(
            {
                "period_end": gettext(
                    "The period must match the indicator periodicity (%(periodicity)s): end it on %(date)s."
                )
                % {
                    "periodicity": indicator.get_periodicity_display().lower(),
                    "date": format_date(planning_period_end(period_start, months)),
                }
            }
        )


def validate_measurement_overlap(indicator, period_start, period_end, exclude_pk=None) -> None:
    """Overlapping windows of one periodic indicator would each deduct on the same value."""
    if not (indicator and period_start and period_end) or indicator.periodicity not in PERIODICITY_MONTHS:
        return
    if (
        IndicatorMeasurement.objects.filter(
            indicator=indicator, period_start__lte=period_end, period_end__gte=period_start
        )
        .exclude(state=MeasurementState.CANCELLED)
        .exclude(pk=exclude_pk)
        .exists()
    ):
        raise ValidationError(
            {"period_start": gettext("This period overlaps another measurement of the indicator.")}
        )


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
        verbose_name=gettext_lazy("Configuration item"),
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
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Attention limit")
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
        verbose_name=gettext_lazy("Rule of deduction"),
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
        verbose_name=gettext_lazy("Weight in the SLA (%)"),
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
            # Keyed on a scope field: the form shows it there, and indicator_exactly_one_scope is then
            # skipped instead of surfacing its raw constraint name.
            raise ValidationError(
                {
                    "objective": gettext(
                        "Link the indicator to exactly one service, product, application, CI, process, contract, objective or organizational goal."
                    )
                }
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
        if self.owner_id and not self.owner.is_active:
            stored_owner_id = (
                PerformanceIndicator.objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
                if not self._state.adding and self.pk
                else None
            )
            if self._state.adding or stored_owner_id != self.owner_id:
                raise ValidationError({"owner": gettext("Select an active owner.")})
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

    @transaction.atomic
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
            PerformanceIndicator.objects.select_for_update()
            .filter(pk=self.pk)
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
            if self.pk and not self._state.adding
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


class IndicatorMeasurement(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Legacy unplanned")
    )
    indicator = models.ForeignKey(
        PerformanceIndicator,
        on_delete=models.PROTECT,
        related_name="measurements",
        verbose_name=gettext_lazy("Plan indicator"),
    )
    period_start = models.DateField(verbose_name=gettext_lazy("Start of period"))
    period_end = models.DateField(verbose_name=gettext_lazy("End of period"))
    initial_partial = models.BooleanField(default=False, verbose_name=gettext_lazy("Initial partial period"))
    partial_reason = models.TextField(
        blank=True, verbose_name=gettext_lazy("Reason for the initial partial period")
    )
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
                fields=["indicator", "period_start", "period_end"],
                condition=~models.Q(state=MeasurementState.CANCELLED),
                name="uniq_indicator_period",
            ),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="measurement_deduction_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if not self._state.adding and self.pk:
            stored_indicator_id = (
                IndicatorMeasurement.objects.filter(pk=self.pk).values_list("indicator_id", flat=True).first()
            )
            if stored_indicator_id and stored_indicator_id != self.indicator_id:
                raise ValidationError(
                    {"indicator": gettext("The indicator of an existing measurement cannot be changed.")}
                )
        if (
            self.deduction_amount
            and self.deduction_amount > 0
            and self.indicator_id
            and not self.indicator.contract_id
        ):
            raise ValidationError(
                {"deduction_amount": gettext("Deductions apply only to contract indicators.")}
            )
        if self.initial_partial:
            if self.source_monitoring_period_id:
                raise ValidationError(
                    {"initial_partial": gettext("Planning measurements use their period of origin.")}
                )
            validate_measurement_period(
                self.indicator if self.indicator_id else None,
                self.period_start,
                self.period_end,
                initial_partial=True,
                partial_reason=self.partial_reason,
                exclude_pk=self.pk,
            )
        elif self.partial_reason.strip():
            raise ValidationError(
                {"partial_reason": gettext("Select initial partial period or clear its reason.")}
            )
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError(
                {"period_end": gettext("The end of the period shall not precede the beginning.")}
            )
        if self._meets_target_with_new_deduction():
            raise ValidationError(
                {"deduction_amount": gettext("A measurement that meets the target cannot carry a deduction.")}
            )
        if self.state != MeasurementState.CANCELLED:
            if (
                self.indicator_id
                and self.period_start
                and self.indicator.measurements.filter(
                    initial_partial=True, period_start__gt=self.period_start
                )
                .exclude(state=MeasurementState.CANCELLED)
                .exclude(pk=self.pk)
                .exists()
            ):
                raise ValidationError(
                    {"period_start": gettext("A measurement cannot precede the initial partial period.")}
                )
            validate_measurement_overlap(
                self.indicator if self.indicator_id else None, self.period_start, self.period_end, self.pk
            )
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved measurement shall record the approval holder.")}
            )
        if self.state == MeasurementState.CANCELLED and not self.source_monitoring_period_id:
            raise ValidationError(gettext("Only measurements originated in the planning can be cancelled."))
        if self.source_monitoring_period_id:
            from governance.services.planning import applicable_indicator_commitments, measurement_window

            # An indicator measured every N periods covers its own span ending with the period.
            period = self.source_monitoring_period
            commitment = (
                applicable_indicator_commitments(period.plan_revision)
                .filter(indicator_id=self.indicator_id)
                .first()
            )
            window = (
                measurement_window(commitment, period)
                if commitment
                else (period.period_start, period.period_end)
            )
            if (self.period_start, self.period_end) != window:
                raise ValidationError(gettext("The measurement shall cover exactly its period of origin."))

    def _meets_target_with_new_deduction(self) -> bool:
        # A deduction is refused when the measurement meets its target, unless it was already stored on a
        # measurement that met it: legacy drafts keep moving through the workflow.
        if not self.deduction_amount or not self.indicator_id or not isinstance(self.actual_value, Decimal):
            return False
        try:
            if self.result != MeasurementResult.MET:
                return False
        except (TypeError, ArithmeticError):
            return False
        stored = IndicatorMeasurement.objects.filter(pk=self.pk).first() if self.pk else None
        return not (
            stored
            and stored.deduction_amount == self.deduction_amount
            and isinstance(stored.actual_value, Decimal)
            and stored.result == MeasurementResult.MET
        )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        # Serialize the first-period and overlap checks across browser, API and service writes.
        period_fields = {"indicator", "period_start", "period_end", "initial_partial", "partial_reason"}
        if self.indicator_id and (
            self._state.adding
            or kwargs.get("update_fields") is None
            or period_fields.intersection(kwargs["update_fields"])
        ):
            PerformanceIndicator.objects.select_for_update().get(pk=self.indicator_id)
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
