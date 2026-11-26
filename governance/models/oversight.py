from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.fields import MoneyField
from core.localization import format_date, localized_date
from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.permissions import has_action_capability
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
from governance.models.common import EvaluationState, MeasurementResult, MeasurementState
from governance.models.contracts import Contract, Supplier
from governance.models.indicators import IndicatorMeasurement
from governance.models.risk import risk_level, risk_level_code


class AcceptanceRecommendation(models.TextChoices):
    ACCEPT = "ACCEPT", gettext_lazy("Accept fully")
    ACCEPT_WITH_DEDUCTION = "ACCEPT_WITH_DEDUCTION", gettext_lazy("Accept with deduction")
    REJECT = "REJECT", gettext_lazy("Do not accept")


class MonitoringKind(models.TextChoices):
    PERIODIC = "PERIODIC", gettext_lazy("Periodic")
    ONE_OFF = "ONE_OFF", gettext_lazy("One-off delivery")
    ON_DEMAND = "ON_DEMAND", gettext_lazy("On demand")


class ContractPerformanceReview(TimeStampedUUIDModel):
    """Contract execution monitoring: acceptance of what was delivered in a period."""

    audit_digest_fields = {"return_snapshot"}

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
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=gettext_lazy("Gross value of the period"),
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
    return_snapshot = models.JSONField(default=dict, blank=True, editable=False)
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

    @property
    def period_text(self):
        """The period as lazy text: stored recipes keep the dates and render them in the reader's language."""
        return format_lazy("{}–{}", localized_date(self.period_start), localized_date(self.period_end))

    def clean(self) -> None:
        if self.period_start and self.period_end and self.period_end < self.period_start:
            raise ValidationError({"period_end": gettext("The end of the period cannot precede its start.")})
        self._check_periodic_overlap()
        # The deduction is recalculated on submission and approval; before that the stored one is stale.
        if (
            self.state in {MeasurementState.REVIEW, MeasurementState.APPROVED}
            and self.gross_amount is not None
            and self.deduction_amount > self.gross_amount
        ):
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
        from work.project_services import lock_graph

        lock_graph()
        if self.kind == MonitoringKind.PERIODIC:
            # Without a DB constraint for overlapping dates, records of one contract are checked one at a time.
            list(Contract.objects.select_for_update().filter(pk=self.contract_id))
            self._check_periodic_overlap()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        current_state = (
            type(self).objects.filter(pk=self.pk).values_list("state", flat=True).first()
            if self.pk
            else None
        ) or self.state
        if current_state == MeasurementState.APPROVED:
            raise ValidationError(gettext("Approved monitoring records cannot be deleted."))
        if current_state == MeasurementState.REVIEW:
            raise ValidationError(gettext("Monitoring records under review cannot be deleted."))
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
        """Share of active SLA indicator weight whose measurements this period are all MET.

        Frozen into ``evidence_snapshot['weighted_attainment']`` on approval, like
        ``calculated_deduction_amount`` freezes into ``deduction_amount``: once
        approved, indicator weight/active edits shouldn't move the historical figure.
        """
        if self.state == MeasurementState.APPROVED and "weighted_attainment" in self.evidence_snapshot:
            frozen = self.evidence_snapshot["weighted_attainment"]
            return Decimal(frozen) if frozen is not None else None
        active_indicators = [
            item for item in self.contract.indicators.all() if item.active and item.weight > 0
        ]
        total_weight = sum((item.weight for item in active_indicators), Decimal("0"))
        if not total_weight:
            return None
        met_by_indicator: dict[Any, list[bool]] = {}
        for measurement in self.measurements.all():
            met_by_indicator.setdefault(measurement.indicator_id, []).append(
                measurement.result == MeasurementResult.MET
            )
        if not any(item.pk in met_by_indicator for item in active_indicators):
            return None
        met_weight = sum(
            (
                item.weight
                for item in active_indicators
                if met_by_indicator.get(item.pk) and all(met_by_indicator[item.pk])
            ),
            Decimal("0"),
        )
        return (met_weight / total_weight * 100).quantize(Decimal("0.01"))

    @property
    def attainment_summary(self) -> dict:
        """Distinguish an unmeasured review from measured zero, without rewriting history."""
        historical = self.state == MeasurementState.APPROVED
        measurements = (
            self.evidence_snapshot["measurements"]
            if historical and "measurements" in self.evidence_snapshot
            else list(self.measurements.all())
        )
        value = self.weighted_attainment
        return {
            "has_measurements": bool(measurements),
            "value": value if measurements else None,
            "historical_value": value if historical and not measurements else None,
        }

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
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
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
        previous = (
            type(self)
            .objects.filter(pk=self.pk)
            .values("status", "owner_id", "evidence_url", "notes")
            .first()
            if self.pk
            else None
        )
        previous_status = previous["status"] if previous else None
        # The next occurrence adds months to the deadline: a mistyped far-future year would overflow it.
        if self.due_date and self.due_date.year > 2200:
            raise ValidationError({"due_date": gettext("Enter a date up to the year 2200.")})
        if self.recurrence_months and not self.due_date:
            raise ValidationError(
                {"due_date": gettext("Set the deadline of a recurring obligation: the next one follows it.")}
            )
        # The owner updates the compliance, so a new owner needs inspection update in the contract unit.
        if (
            self.owner_id
            and self.contract_id
            and self.owner_id != (previous["owner_id"] if previous else None)
            and not (
                self.owner.is_active
                and has_action_capability(
                    self.owner,
                    CapabilityCode.CONTRACTS_INSPECT,
                    "update",
                    unit_id=str(self.contract.unit_id or ""),
                )
            )
        ):
            raise ValidationError(
                {
                    "owner": gettext(
                        "The owner must be able to update contract inspection in the contract unit."
                    )
                }
            )
        # A status change needs the proof; afterwards the proof cannot be cleared. Records closed before this
        # rule, with no proof stored, stay editable.
        changed = self.status != previous_status
        if self.status == ObligationStatus.COMPLIANT and not self.evidence_url:
            if changed or previous["evidence_url"]:
                raise ValidationError(
                    {"evidence_url": gettext("Link the evidence that the obligation was fulfilled.")}
                )
        if self.status == ObligationStatus.WAIVED and not self.notes.strip():
            if changed or previous["notes"].strip():
                raise ValidationError(
                    {"notes": gettext("Explain in the notes why the obligation was waived.")}
                )

    @property
    def recurrence_months(self) -> int | None:
        return self.RECURRENCE_MONTHS.get(self.frequency.code) if self.frequency_id else None

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        status_saved = update_fields is None or "status" in update_fields
        due_saved = update_fields is None or "due_date" in update_fields
        frequency_saved = (
            update_fields is None or "frequency" in update_fields or "frequency_id" in update_fields
        )
        with transaction.atomic():
            previous = (
                type(self)
                .objects.select_for_update()
                .filter(pk=self.pk)
                .values("status", "due_date", "frequency_id")
                .first()
                if self.pk
                else None
            )
            previous_status = previous["status"] if previous else None
            super().save(*args, **kwargs)
            if status_saved and self.status != previous_status:
                if self.status == ObligationStatus.COMPLIANT:
                    self.schedule_next_occurrence()
                elif previous_status == ObligationStatus.COMPLIANT:
                    # Undoing a fulfilment withdraws the occurrence it generated, if nobody acted on it yet.
                    type(self).objects.filter(
                        previous_occurrence=self, status=ObligationStatus.PENDING, evidence_url="", notes=""
                    ).delete()
                return
            if self.status == ObligationStatus.COMPLIANT and previous is not None:
                if (due_saved and self.due_date != previous["due_date"]) or (
                    frequency_saved and self.frequency_id != previous["frequency_id"]
                ):
                    self.schedule_next_occurrence()

    def next_due_date(self):
        from dateutil.relativedelta import relativedelta

        months = self.recurrence_months
        if not months or not self.due_date:
            return None
        # Every occurrence keeps the day of the first one, cut to the month's last day when it is shorter
        # (31 Mar → 30 Jun → 30 Sep → 31 Dec; 30 Jan → 28 Feb → 30 Mar). A first one at a month end stays
        # at month end (30 Apr → 31 Jul; 28 Feb → 31 Mar).
        anchor = self
        while anchor.previous_occurrence_id:
            anchor = anchor.previous_occurrence
        first = anchor.due_date or self.due_date
        day = 31 if (first + relativedelta(days=1)).day == 1 else first.day
        return self.due_date + relativedelta(months=months, day=day)

    def schedule_next_occurrence(self):
        """A fulfilled recurring duty (guarantee, clearance certificate) comes back as the next pending one."""
        next_due = self.next_due_date()
        if not next_due or next_due.year > 2200 or not self.contract.active:
            return None
        if self.contract.current_end_date and next_due > self.contract.current_end_date:
            return None
        existing = type(self).objects.filter(previous_occurrence=self).first()
        if existing:
            if existing.status == ObligationStatus.PENDING:
                changed_fields = []
                if existing.due_date != next_due:
                    existing.due_date = next_due
                    changed_fields.append("due_date")
                if existing.frequency_id != self.frequency_id:
                    existing.frequency = self.frequency
                    changed_fields.append("frequency")
                if changed_fields:
                    existing.save(update_fields=[*changed_fields, "updated_at"])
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

    @staticmethod
    def overdue_q() -> models.Q:
        """is_overdue as a query condition."""
        return models.Q(due_date__lt=timezone.localdate(), status=ObligationStatus.PENDING)

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.title}"


class ChangeStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    ASSESSED = "ASSESSED", gettext_lazy("Awaiting decision")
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
            ("STANDARD", pgettext_lazy("change class", "Standard")),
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
    precondition_evidence = models.TextField(
        blank=True,
        help_text=gettext_lazy("Include the rollback plan and how it was checked."),
        verbose_name=gettext_lazy("Precondition evidence"),
    )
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
    planned_start = models.DateTimeField(verbose_name=gettext_lazy("Planned start"))
    planned_end = models.DateTimeField(verbose_name=gettext_lazy("Planned end"))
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
    committee_decision = models.ForeignKey(
        "governance.GovernanceDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="authorized_changes",
        verbose_name=gettext_lazy("Change advisory board deliberation"),
    )
    # A standard change pre-authorized by the process owner model instead of a policy.
    owner_authorized_process = models.ForeignKey(
        "governance.ITProcess",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="owner_changes",
        verbose_name=gettext_lazy("Process authorized by its owner"),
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
        # Every failing rule is reported together, so one submit shows all that is left to fix.
        errors: dict[str, str | list[str]] = {}
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).only("unit_id", "status").first()
            if old and old.unit_id != self.unit_id:
                from governance.service_management_models import ChangeReview
                from integrations.operational_models import OperationalRecord

                if (
                    self.release_stages.exists()
                    or self.authorizations.exists()
                    or self.serviceimprovement_set.exists()
                    or OperationalRecord.objects.filter(change_id=self.pk).exists()
                    or ChangeReview.objects.filter(change_id=self.pk).exists()
                ):
                    errors["unit"] = gettext(
                        "The unit cannot change while related stages, records or authorizations exist."
                    )
        if self.policy_id and self.policy.unit_id != self.unit_id:
            errors["policy"] = gettext("The policy belongs to another unit.")
        elif (
            self.operational_class == "STANDARD"
            and not self.policy_id
            and not self.owner_authorized_process_id
        ):
            errors["policy"] = gettext("Select a standard change and its policy.")
        if self.operational_class == "EMERGENCY":
            if not self.emergency_reason.strip():
                errors["emergency_reason"] = gettext("Emergency changes require a justification.")
            if not self.review_due:
                errors["review_due"] = gettext("Emergency changes require a post-change review deadline.")
        classes = {code for code, _label in self._meta.get_field("operational_class").choices}
        if not self.change_type_id:
            # The built-in change types mirror the operational classes, so the class can fill the type.
            derived = ReferenceValue.objects.filter(
                kind=ReferenceValueKind.CHANGE_TYPE, code=self.operational_class, active=True
            ).first()
            if derived is None:
                errors["change_type"] = gettext("This field is required.")
            else:
                self.change_type = derived
        elif self.change_type.code in classes and self.change_type.code != self.operational_class:
            errors["change_type"] = gettext("The type of change must match the operational classification.")
        try:
            _validate_reference(
                self.change_type if self.change_type_id else None,
                ReferenceValueKind.CHANGE_TYPE,
                "change_type",
            )
        except ValidationError as exc:
            errors.setdefault("change_type", exc.message_dict["change_type"])
        if self.planned_end and self.planned_start and self.planned_end <= self.planned_start:
            errors["planned_end"] = gettext("The planned end must be after the beginning.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.external_reference = self.external_reference.strip().upper()
        # A short reference; retry the rare collision inside the unit instead of failing on the constraint.
        for _attempt in range(10):
            if self.external_reference:
                break
            candidate = f"MUD-{secrets.token_hex(4).upper()}"
            if not type(self).objects.filter(unit_id=self.unit_id, external_reference=candidate).exists():
                self.external_reference = candidate
        self.external_reference = self.external_reference or f"MUD-{str(self.pk).upper()}"
        super().save(*args, **kwargs)

    @property
    def risk_score(self) -> int | None:
        return self.likelihood * self.impact_score if self.impact_score is not None else None

    @property
    def risk_level(self) -> str:
        return (
            risk_level(self.likelihood, self.impact_score)
            if self.impact_score is not None
            else gettext("Not evaluated")
        )

    @property
    def risk_level_code(self) -> str:
        return risk_level_code(self.likelihood, self.impact_score) if self.impact_score is not None else ""

    def __str__(self) -> str:
        return f"{self.external_reference} — {self.title}"


class ContinuityPlanStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", pgettext_lazy("continuity plan status", "Returned")
    APPROVED = "APPROVED", pgettext_lazy("continuity plan status", "Approved")
    REVIEW_REQUIRED = "REVIEW_REQUIRED", pgettext_lazy("continuity plan status", "Review required")
    RETIRED = "RETIRED", pgettext_lazy("continuity plan status", "Withdrawn")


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
        verbose_name=gettext_lazy("Configuration item"),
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
        if self.last_review and self.next_review and self.next_review <= self.last_review:
            raise ValidationError({"next_review": gettext("The next revision should be after the last one.")})
        if self.status == ContinuityPlanStatus.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved plan shall record the approval authority.")}
            )
        previous = (
            type(self).objects.filter(pk=self.pk).values("unit_id", "owner_id").first()
            if not self._state.adding and self.pk
            else None
        )
        if self.owner_id and (previous is None or previous["owner_id"] != self.owner_id):
            if not self.owner.is_active:
                raise ValidationError({"owner": gettext("Select an active owner.")})
        if previous is not None and previous["unit_id"] != self.unit_id and self.exercises.exists():
            raise ValidationError(
                {"unit": gettext("The unit of a continuity plan with exercises cannot be changed.")}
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
                # The last approval stays recorded: the review compares with it (R3-XCUT-01).
                self.status = ContinuityPlanStatus.REVIEW_REQUIRED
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
    PLANNED = "PLANNED", pgettext_lazy("continuity exercise outcome", "Planned")
    SUCCESS = "SUCCESS", gettext_lazy("Successful")
    PARTIAL = "PARTIAL", gettext_lazy("Partial")
    FAILED = "FAILED", gettext_lazy("Failed")
    CANCELLED = "CANCELLED", pgettext_lazy("continuity exercise outcome", "Cancelled")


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
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Action deadline"))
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
        if self.occurred_on and self.scheduled_for and self.occurred_on < self.scheduled_for:
            raise ValidationError({"occurred_on": gettext("The execution cannot precede the planned date.")})
        if self.occurred_on and self.occurred_on > timezone.localdate():
            raise ValidationError({"occurred_on": gettext("Execution cannot be on a future date.")})
        if self.action_due and self.occurred_on and self.action_due < self.occurred_on:
            raise ValidationError(
                {"action_due": gettext("The corrective action deadline cannot precede the implementation.")}
            )
        if self.outcome not in {ExerciseOutcome.PLANNED, ExerciseOutcome.CANCELLED} and not self.occurred_on:
            raise ValidationError({"occurred_on": gettext("Report the date the exercise was carried out.")})
        if self.outcome == ExerciseOutcome.CANCELLED and not self.cancellation_reason:
            raise ValidationError({"cancellation_reason": gettext("Give the reason for the cancellation.")})
        if self.outcome == ExerciseOutcome.PLANNED and self.closed_at:
            raise ValidationError({"closed_at": gettext("A planned exercise can't be closed yet.")})
        if self.outcome == ExerciseOutcome.PLANNED and (
            self.occurred_on is not None
            or self.achieved_rto_hours is not None
            or self.achieved_rpo_hours is not None
        ):
            raise ValidationError(
                {"outcome": gettext("A planned exercise cannot record execution dates or achieved RTO/RPO.")}
            )
        if self.outcome == ExerciseOutcome.SUCCESS and self.plan_id:
            if self.met_rto is False or self.met_rpo is False:
                raise ValidationError(
                    {"outcome": gettext("RTO/RPO unfulfilled requires partial result or failed.")}
                )

    @property
    def met_rto(self) -> bool | None:
        if self.achieved_rto_hours is None or self.plan.target.rto_hours is None:
            return None
        return self.achieved_rto_hours <= self.plan.target.rto_hours

    @property
    def met_rpo(self) -> bool | None:
        if self.achieved_rpo_hours is None or self.plan.target.rpo_hours is None:
            return None
        return self.achieved_rpo_hours <= self.plan.target.rpo_hours

    def __str__(self) -> str:
        return f"{self.plan.code} — {format_date(self.scheduled_for)}"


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
    action_plan = models.TextField(blank=True, verbose_name=gettext_lazy("Action plan"))
    action_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Action deadline"))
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
        if self.contract_id and (
            self._state.adding
            or self.contract_id
            != type(self).objects.filter(pk=self.pk).values_list("contract_id", flat=True).first()
        ):
            # A contract is evaluated in its own unit, derived before the evaluator and uniqueness checks.
            # A stored evaluation keeps the unit it was recorded with (rows older than this rule may differ).
            self.unit_id = self.contract.unit_id
        validate_evaluator = bool(self.evaluator_id)
        approving = False
        if validate_evaluator and self.pk and self.state == EvaluationState.APPROVED:
            previous = type(self).objects.filter(pk=self.pk).only("state", "evaluator_id", "unit_id").first()
            same_assignment = bool(
                previous and previous.evaluator_id == self.evaluator_id and previous.unit_id == self.unit_id
            )
            validate_evaluator = not (same_assignment and previous.state == EvaluationState.APPROVED)
            # The evaluator was checked at submission; an evaluator who left since does not block the approval.
            approving = same_assignment and previous.state == EvaluationState.REVIEW
        if validate_evaluator:
            if not approving and not self.evaluator.is_active:
                raise ValidationError({"evaluator": gettext("The selected evaluator is not active.")})
            if not has_action_capability(
                self.evaluator,
                CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError(
                    {"evaluator": gettext("The evaluator has no management role in the scope of this unit.")}
                )
        # A stored approved row is immutable and may predate the rule: completing its plan stays possible.
        # Whitespace alone is not a plan, and a deadline without a plan names no corrective action.
        if self.action_plan.strip() and not self.action_due:
            if not type(self).objects.filter(pk=self.pk, state=EvaluationState.APPROVED).exists():
                raise ValidationError({"action_due": gettext("An action plan needs its deadline.")})
        elif self.action_due and not self.action_plan.strip():
            raise ValidationError(
                {"action_plan": gettext("Describe the action plan, or clear its deadline.")}
            )
        if self.state == EvaluationState.APPROVED and not self.approved_by_id:
            raise ValidationError(
                {"approved_by": gettext("An approved evaluation must record the approval authority.")}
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
            raise ValidationError(gettext("Approved evaluations cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def action_pending(self) -> bool:
        return (
            self.state == EvaluationState.APPROVED and bool(self.action_plan) and not self.action_completed_at
        )

    @property
    def action_deadline_past(self) -> bool:
        return bool(
            self.action_plan
            and self.action_due
            and self.action_due < timezone.localdate()
            and not self.action_completed_at
        )

    @property
    def action_overdue(self) -> bool:
        return self.state == EvaluationState.APPROVED and self.action_deadline_past

    @property
    def task_label(self) -> str:
        """Supplier, period and contract: tells apart the tasks of one supplier's evaluations."""
        parts = [self.supplier.legal_name, f"{self.period_end:%m/%Y}"]
        if self.contract_id:
            parts.append(self.contract.display_number)
        return " · ".join(parts)

    @property
    def overall_score(self) -> Decimal:
        return (
            Decimal(self.quality_score + self.timeliness_score + self.support_score + self.compliance_score)
            / Decimal("4")
        ).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.supplier.legal_name} — {format_date(self.period_start)}–{format_date(self.period_end)}"
