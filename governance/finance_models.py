"""Budget appropriations, credit movements and monthly forecasts of IT spending (personnel excluded)."""

from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.localization import format_money
from core.models import TimeStampedUUIDModel
from governance.models import FinancialEntryType, net_financial_amount


class BudgetAppropriation(TimeStampedUUIDModel):
    """Credit authorized for a fiscal year: commitments consume it, plan budget items fit within it."""

    # ponytail: the fiscal year is the calendar year, as everywhere else in the ledger.
    fiscal_year = models.PositiveSmallIntegerField(
        verbose_name=gettext_lazy("Fiscal year"),
        validators=[MinValueValidator(2000), MaxValueValidator(2100)],
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        related_name="budget_appropriations",
        verbose_name=gettext_lazy("Unit"),
    )
    code = models.CharField(
        max_length=60,
        verbose_name=gettext_lazy("Code"),
        help_text=gettext_lazy("Budget line identifier used by the organization."),
    )
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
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
    initial_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Initial authorized amount"),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Budget appropriation")
        verbose_name_plural = gettext_lazy("Budget appropriations")
        ordering = ["-fiscal_year", "code"]
        constraints = [
            models.UniqueConstraint(fields=["fiscal_year", "code"], name="uniq_budget_appropriation"),
            models.CheckConstraint(
                condition=models.Q(initial_amount__gte=0), name="budget_appropriation_amount_nonnegative"
            ),
        ]

    def movement_total(self) -> Decimal:
        incoming = self.incoming_transfers.aggregate(total=models.Sum("amount"))["total"] or Decimal(0)
        own = self.movements.aggregate(
            total=models.Sum(
                models.Case(
                    models.When(kind=MovementKind.SUPPLEMENT, then="amount"),
                    default=-models.F("amount"),
                    output_field=models.DecimalField(max_digits=20, decimal_places=4),
                )
            )
        )["total"] or Decimal(0)
        return own + incoming

    def authorized(self) -> Decimal:
        return (self.initial_amount or Decimal(0)) + self.movement_total()

    def committed(self, *, exclude=None) -> Decimal:
        entries = self.financial_entries.all()
        if exclude is not None:
            entries = entries.exclude(pk=exclude)
        return net_financial_amount(entries, FinancialEntryType.COMMITMENT)

    def available(self) -> Decimal:
        return self.authorized() - self.committed()

    def clean(self) -> None:
        from governance.expense_nature import normalize_expense_nature

        self.code = self.code.strip()
        self.expense_nature = normalize_expense_nature(self.expense_nature)
        if self.pk and self.initial_amount is not None:
            previous = type(self).objects.filter(pk=self.pk).values("fiscal_year", "unit_id").first()
            # Entries, plan budget items, forecasts and transfers all hold to the appropriation's year.
            if (
                previous is not None
                and previous["fiscal_year"] != self.fiscal_year
                and (
                    self.financial_entries.exists()
                    or self.budget_items.exists()
                    or self.forecasts.exists()
                    or self.movements.exists()
                    or self.incoming_transfers.exists()
                )
            ):
                raise ValidationError(
                    {
                        "fiscal_year": gettext(
                            "An appropriation with entries, budget items, forecasts or movements "
                            "cannot change its fiscal year."
                        )
                    }
                )
            # Its unit scopes the expenses, forecasts and credit movements charged to it.
            if (
                previous is not None
                and previous["unit_id"] != self.unit_id
                and (
                    self.financial_entries.exists()
                    or self.forecasts.exists()
                    or self.movements.exists()
                    or self.incoming_transfers.exists()
                )
            ):
                raise ValidationError(
                    {
                        "unit": gettext(
                            "An appropriation with entries, forecasts or movements cannot change its unit."
                        )
                    }
                )
            if self.initial_amount + self.movement_total() < self.committed():
                raise ValidationError(
                    {"initial_amount": gettext("The authorized amount cannot fall below what is committed.")}
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        from work.project_services import lock_graph

        # Graph before the row, as a commitment on this appropriation takes them (FinancialEntry.save).
        lock_graph()
        if self.pk:
            list(type(self).objects.select_for_update().filter(pk=self.pk))
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} · {self.name} · {self.fiscal_year}"


class MovementKind(models.TextChoices):
    SUPPLEMENT = "SUPPLEMENT", gettext_lazy("Supplement")
    REDUCTION = "REDUCTION", gettext_lazy("Reduction")
    TRANSFER = "TRANSFER", gettext_lazy("Transfer")


class BudgetMovement(TimeStampedUUIDModel):
    """Change to authorized credit; recorded once and corrected by an opposite movement."""

    appropriation = models.ForeignKey(
        BudgetAppropriation,
        on_delete=models.PROTECT,
        related_name="movements",
        verbose_name=gettext_lazy("Appropriation"),
    )
    kind = models.CharField(max_length=12, choices=MovementKind.choices, verbose_name=gettext_lazy("Type"))
    target = models.ForeignKey(
        BudgetAppropriation,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="incoming_transfers",
        verbose_name=gettext_lazy("Receiving appropriation"),
        help_text=gettext_lazy("Transfers only: the appropriation that receives the credit."),
    )
    amount = MoneyField(max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Amount"))
    occurred_on = models.DateField(verbose_name=gettext_lazy("Date of occurrence"))
    reference = models.CharField(max_length=100, verbose_name=gettext_lazy("Reference"))
    reason = models.TextField(verbose_name=gettext_lazy("Reason"))

    class Meta:
        verbose_name = gettext_lazy("Budget movement")
        verbose_name_plural = gettext_lazy("Budget movements")
        ordering = ["-occurred_on", "-created_at"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="budget_movement_amount_positive"),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="TRANSFER", target__isnull=False)
                    | (~models.Q(kind="TRANSFER") & models.Q(target__isnull=True))
                ),
                name="budget_movement_transfer_target",
            ),
        ]

    def clean(self) -> None:
        if self.amount is not None and self.amount <= 0:
            raise ValidationError({"amount": gettext("Enter a positive amount.")})
        if self.reference is not None and not self.reference.strip():
            raise ValidationError({"reference": gettext("Enter the reference for the budget movement.")})
        if self.reason is not None and not self.reason.strip():
            raise ValidationError({"reason": gettext("Explain why the credit is moved.")})
        if self.kind == MovementKind.TRANSFER:
            if not self.target_id:
                raise ValidationError(
                    {"target": gettext("Select the appropriation that receives the credit.")}
                )
            if self.target_id == self.appropriation_id:
                raise ValidationError({"target": gettext("Transfer to a different appropriation.")})
            if self.appropriation_id and self.target.fiscal_year != self.appropriation.fiscal_year:
                raise ValidationError({"target": gettext("Transfer within the same fiscal year.")})
        elif self.target_id:
            raise ValidationError({"target": gettext("Only a transfer has a receiving appropriation.")})
        if self.kind != MovementKind.SUPPLEMENT and self.amount and self.appropriation_id:
            available = self.appropriation.available()
            if self.amount > available:
                raise ValidationError(
                    {
                        "amount": gettext(
                            "The authorized amount cannot fall below what is committed. Available: {value0}."
                        ).format(value0=format_money(max(available, Decimal(0))))
                    }
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(
                gettext("A budget movement cannot be changed; record an opposite movement.")
            )
        from work.project_services import lock_graph

        # Commitments and other movements on these appropriations wait for this one; graph first, as they
        # take it. Validate against the locked rows, not those loaded before the wait.
        lock_graph()
        ids = {self.appropriation_id, self.target_id} - {None}
        locked = BudgetAppropriation.objects.select_for_update().filter(pk__in=ids).order_by("pk").in_bulk()
        if self.appropriation_id in locked:
            self.appropriation = locked[self.appropriation_id]
        if self.target_id in locked:
            self.target = locked[self.target_id]
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("A budget movement cannot be deleted; record an opposite movement."))

    def signed_amount(self, appropriation) -> Decimal:
        """The movement's effect on ``appropriation``."""
        if self.kind == MovementKind.SUPPLEMENT or appropriation.pk == self.target_id:
            return self.amount
        return -self.amount

    def __str__(self) -> str:
        return f"{self.get_kind_display()} — {self.reference}"


def month_start(value: date) -> date:
    return value.replace(day=1)


class FinancialForecast(TimeStampedUUIDModel):
    """Expected accrual in a month: a contract's adjusted month, or spending expected without a contract."""

    period = models.DateField(
        verbose_name=gettext_lazy("Accrual month"),
        help_text=gettext_lazy("Month in which the service or goods are expected to be delivered."),
    )
    amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Expected amount"),
    )
    contract = models.ForeignKey(
        "governance.Contract",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="financial_forecasts",
        verbose_name=gettext_lazy("Contract"),
    )
    appropriation = models.ForeignKey(
        BudgetAppropriation,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="forecasts",
        verbose_name=gettext_lazy("Appropriation"),
    )
    supplier = models.ForeignKey(
        "governance.Supplier",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="financial_forecasts",
        verbose_name=gettext_lazy("Supplier"),
    )
    description = models.CharField(max_length=220, blank=True, verbose_name=gettext_lazy("Description"))

    class Meta:
        verbose_name = gettext_lazy("Financial forecast")
        verbose_name_plural = gettext_lazy("Financial forecasts")
        ordering = ["period"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(contract__isnull=False, appropriation__isnull=True, supplier__isnull=True)
                    | models.Q(contract__isnull=True, appropriation__isnull=False, supplier__isnull=False)
                ),
                name="financial_forecast_shape",
            ),
            models.UniqueConstraint(
                fields=["contract", "period"],
                condition=models.Q(contract__isnull=False),
                name="uniq_contract_forecast_month",
            ),
            models.CheckConstraint(condition=models.Q(amount__gte=0), name="financial_forecast_nonnegative"),
        ]

    def clean(self) -> None:
        if self.period:
            self.period = month_start(self.period)
        if self.contract_id:
            if self.appropriation_id or self.supplier_id:
                raise ValidationError(gettext("A contract month forecast has no appropriation or supplier."))
            return
        errors = {}
        if not self.appropriation_id:
            errors["appropriation"] = gettext("Select the appropriation that will be charged.")
        if not self.supplier_id:
            errors["supplier"] = gettext("Select the supplier.")
        if not self.description.strip():
            errors["description"] = gettext("Describe the expected expense.")
        if errors:
            raise ValidationError(errors)
        if self.period and self.period.year != self.appropriation.fiscal_year:
            raise ValidationError(
                {"period": gettext("The month must fall within the appropriation's fiscal year.")}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.period:%Y-%m} — {self.contract or self.description}"
