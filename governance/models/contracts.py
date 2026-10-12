from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone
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
from governance.models.catalog import ReferenceValue, ReferenceValueKind
from governance.models.common import EvaluationState, MeasurementState


class SupplierStatus(models.TextChoices):
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    INACTIVE = "INACTIVE", gettext_lazy("Inactive")
    BLOCKED = "BLOCKED", pgettext_lazy("supplier status", "Blocked")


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


def renewal_window_open(end_date: date | None, on: date | None = None) -> bool:
    """Renewal decisions and renewal starts wait until start_renewal_days before the end of the term."""
    if end_date is None:
        return True
    return (end_date - (on or timezone.localdate())).days <= GovernanceSettings.load().start_renewal_days


def renewal_window_message(*, start: bool = False) -> str:
    message = (
        gettext("The renewal can only start from {value0} days before the end of the term.")
        if start
        else gettext(
            "The renewal decision can only be recorded from {value0} days before the end of the term."
        )
    )
    return message.format(value0=GovernanceSettings.load().start_renewal_days)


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


def instrument_value_order(item):
    """The latest instrument in this order sets the contract's current value."""
    return (item.signed_at or item.start_date or date.min, item.created_at, item.sequence)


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
    def renewal_needs_attention(self) -> bool:
        return self.renewal_state in {
            RenewalState.START,
            RenewalState.URGENT,
            RenewalState.EXPIRED,
            RenewalState.NO_DATE,
        }

    @property
    def value_at_risk(self) -> Decimal:
        return (self.current_value or Decimal("0")) if self.renewal_needs_attention else Decimal("0")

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
    def active_indicator_weight_total(self) -> Decimal | None:
        """Sum of active indicator weights; None when the contract has no indicators."""
        indicators = self.indicators.all()
        if not indicators:
            return None
        return sum((item.weight for item in indicators if item.active), Decimal("0"))

    @property
    def is_closed(self) -> bool:
        return self.status == ContractStatus.CLOSED

    def quality_issues(self, profile=None) -> list[str]:
        """Missing record data; each Issue's section names where it is filled in."""
        from core.issues import Issue

        profile = profile or GovernanceSettings.load()
        issues: list[str] = []
        if not self.number:
            issues.append(Issue(gettext("Contract number"), section="record"))
        if not self.supplier_id:
            issues.append(Issue(gettext("supplier"), section="record"))
        elif profile.require_tax_id and not self.supplier.tax_id:
            issues.append(Issue(gettext("tax identifier"), section="supplier"))
        if not self.unit_id:
            issues.append(Issue(gettext("unit"), section="record"))
        if profile.require_procurement_reference and not self.procurement_process:
            issues.append(Issue(gettext("procurement process"), section="record"))
        if not self.current_end_date:
            issues.append(Issue(gettext("duration"), section="instrument"))
        if self.current_value is None:
            issues.append(Issue(gettext("amount"), section="instrument"))
        prefetched_assignments = getattr(self, "_prefetched_objects_cache", {}).get("assignments")
        roles = (
            {assignment.role for assignment in prefetched_assignments if assignment.is_current()}
            if prefetched_assignments is not None
            else set(self.assignments.current().values_list("role", flat=True))
        )
        if ContractAssignmentRole.MANAGER not in roles:
            issues.append(Issue(gettext("manager"), section="assignment"))
        if profile.require_technical_reviewer and ContractAssignmentRole.INSPECTOR not in roles:
            issues.append(Issue(gettext("technical reviewer"), section="assignment"))
        if (
            profile.require_administrative_reviewer
            and ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR not in roles
        ):
            issues.append(Issue(gettext("Administrative reviewer"), section="assignment"))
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
        if not renewal_window_open(self.current_end_date):
            raise ValidationError({"renewal_decision": renewal_window_message()})
        days = self.days_to_expiry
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
        dated = [item for item in instruments if item.end_date]
        latest_valued = max(valued, key=instrument_value_order, default=None)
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

    def is_scheduled(self, on=None) -> bool:
        """Designated, but the designation starts later."""
        return self.active and bool(self.starts_on) and self.starts_on > (on or timezone.localdate())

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
            ),
            # An administrative change formalizes e.g. a price adjustment: it has no end and never sets the term.
            models.CheckConstraint(
                condition=~models.Q(instrument_type="APOSTILLE") | models.Q(end_date__isnull=True),
                name="apostille_without_end_date",
            ),
        ]

    def clean(self) -> None:
        if self.instrument_type == InstrumentType.APOSTILLE and self.end_date:
            raise ValidationError({"end_date": gettext("An administrative change has no end date.")})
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
        from governance.models import budget_item_lineage, current_budget_item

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
            shortfall = (
                net_financial_amount(scope, following)
                + added
                - net_financial_amount(scope, self.entry_type)
                - kept
            )
            if shortfall > 0:
                return gettext(
                    "The change would leave less committed than recognized, or less recognized than paid, "
                    "by {value0}. Reverse the later entries first."
                ).format(value0=format_money(shortfall))
        return None

    def _restored_error(self):
        """Message if this stored entry, now that less of it is reversed, breaks the ledger order or a limit.

        Runs on the ledger left after one of its reversals shrank, moved or was deleted, so the original
        passes the same checks as a new entry of its amount: order, credit, plan item and procurement
        limits, the accepted amount of its monitoring, a closed contract and a blocked supplier.
        """
        from governance.models import budget_item_lineage, current_budget_item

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
        excess = max(
            net_financial_amount(scope, self.entry_type) - net_financial_amount(scope, preceding)
            for scope in scopes
        )
        if excess > 0:
            return gettext(
                "The change would leave less committed than recognized, or less recognized than paid, "
                "by {value0}. Reverse the later entries first."
            ).format(value0=format_money(excess))
        return None

    def clean(self) -> None:
        from governance.models import budget_item_lineage, current_budget_item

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
                # What the entry can still give up before the entries that rely on it are short.
                headroom = min(
                    net_financial_amount(scope, original.entry_type) - net_financial_amount(scope, following)
                    for scope in scopes
                )
                if self.amount > headroom:
                    limit = max(min(headroom, original.amount - reversed_amount), Decimal("0"))
                    raise ValidationError(
                        {
                            "amount": gettext(
                                "The reversal would leave less committed than recognized, "
                                "or less recognized than paid. You can reverse at most {value0} of this "
                                "entry now. Reverse the later entries first to free the rest."
                            ).format(value0=format_money(limit))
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
        from governance.models import (
            BudgetAppropriation,
            PlanningBudgetItem,
            budget_item_lineage,
            current_budget_item,
        )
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
        # Contract entries without a plan budget item may recognize before committing, never pay before it.
        if item is None and self.contract_id and self.entry_type != FinancialEntryType.PAYMENT:
            return
        # A recognized obligation needs a commitment, and a payment an obligation, on the same item and payee.
        preceding = {
            FinancialEntryType.SETTLEMENT: FinancialEntryType.COMMITMENT,
            FinancialEntryType.PAYMENT: FinancialEntryType.SETTLEMENT,
        }[self.entry_type]
        own = self._peers()
        if item is not None:
            own = own.filter(budget_item__in=budget_item_lineage(item))
        balance = net_financial_amount(own, preceding) - net_financial_amount(own, self.entry_type)
        if self.amount > balance:
            raise ValidationError(
                {
                    "amount": (
                        gettext("The amount exceeds what this contract has committed on the budget item.")
                        if preceding == FinancialEntryType.COMMITMENT and self.contract_id
                        else (
                            gettext(
                                "The payment exceeds what this contract has recognized on the budget item."
                            )
                            if item is not None
                            else gettext("The payment exceeds what this contract has recognized.")
                        )
                        if self.contract_id
                        else gettext("The amount exceeds what this expense has committed.")
                        if preceding == FinancialEntryType.COMMITMENT
                        else gettext("The payment exceeds what this expense has recognized.")
                    )
                    + " "
                    + (
                        gettext("Recognized and not yet paid: {value0}.")
                        if preceding == FinancialEntryType.SETTLEMENT
                        else gettext("Available: {value0}.")
                    ).format(value0=format_money(max(balance, Decimal("0"))))
                }
            )

    @transaction.atomic
    def save(self, *args, **kwargs):
        from governance.models import (
            BudgetAppropriation,
            PlanningBudgetItem,
            budget_item_lineage,
            current_budget_item,
        )

        previous = None if self._state.adding else type(self).objects.filter(pk=self.pk).first()
        # A reversal charges its original's contract, appropriation and item (copied in clean()): lock those.
        original = type(self).objects.filter(pk=self.reversal_of_id).first() if self.reversal_of_id else None
        contract_ids = {
            self.contract_id,
            previous and previous.contract_id,
            original and original.contract_id,
        }
        # Serialize entries and reversals on the contract, including edits to their source amounts.
        from work.project_services import lock_graph

        lock_graph()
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
        from governance.models import BudgetAppropriation
        from work.project_services import lock_graph

        lock_graph()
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
