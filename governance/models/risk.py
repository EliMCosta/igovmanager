from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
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
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from core.visibility import VisibilityFields
from governance.models.catalog import (
    Application,
    ConfigurationItem,
    Criticality,
    ITProcess,
    Product,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    _validate_reference,
)
from governance.models.contracts import Contract


class RiskResponse(models.TextChoices):
    AVOID = "AVOID", gettext_lazy("Avoid")
    MITIGATE = "MITIGATE", gettext_lazy("Mitigate")
    TRANSFER = "TRANSFER", gettext_lazy("Transfer / share")
    ACCEPT = "ACCEPT", gettext_lazy("Accept")


class RiskStatus(models.TextChoices):
    # A risk is masculine in Portuguese; the plain "Open"/"Closed" are shared with other records.
    OPEN = "OPEN", pgettext_lazy("risk status", "Open")
    TREATING = "TREATING", gettext_lazy("Under treatment")
    MONITORING = "MONITORING", gettext_lazy("In monitoring")
    CLOSED = "CLOSED", pgettext_lazy("risk status", "Closed")


class RiskPolicyState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    SUPERSEDED = "SUPERSEDED", gettext_lazy("Replaced")


def default_risk_policy_review_date() -> date:
    return timezone.localdate() + timedelta(days=365)


LEVELS = (Criticality.LOW, Criticality.MEDIUM, Criticality.HIGH, Criticality.CRITICAL)
SCALE = range(1, 6)


def level_rank(level) -> int:
    """Position of a level in LOW < MEDIUM < HIGH < CRITICAL."""
    return LEVELS.index(Criticality(level))


def matrix_from_thresholds(medium: int = 6, high: int = 12, critical: int = 20) -> dict[str, str]:
    """A probability × impact matrix whose level follows the product, as before cell matrices."""
    matrix = {}
    for probability in SCALE:
        for impact in SCALE:
            score = probability * impact
            level = (
                Criticality.CRITICAL
                if score >= critical
                else Criticality.HIGH
                if score >= high
                else Criticality.MEDIUM
                if score >= medium
                else Criticality.LOW
            )
            matrix[f"{probability},{impact}"] = level.value
    return matrix


DEFAULT_LEVEL_MATRIX = matrix_from_thresholds()


def default_level_matrix() -> dict[str, str]:
    return dict(DEFAULT_LEVEL_MATRIX)


# Shown when a policy leaves a scale value unnamed (ISO 31000 6.3.4: how likelihood and consequence are defined).
DEFAULT_PROBABILITY_LABELS = (
    gettext_lazy("Rare"),
    gettext_lazy("Unlikely"),
    gettext_lazy("Possible"),
    gettext_lazy("Likely"),
    gettext_lazy("Almost certain"),
)
DEFAULT_IMPACT_LABELS = (
    gettext_lazy("Very low"),
    gettext_lazy("Low"),
    gettext_lazy("Moderate"),
    gettext_lazy("High"),
    gettext_lazy("Very high"),
)


def validate_level_matrix(matrix) -> None:
    """All 25 cells hold a level, and no level falls as probability or impact rises (ISO 31010 B.10)."""
    if not isinstance(matrix, dict) or set(matrix) != {f"{p},{i}" for p in SCALE for i in SCALE}:
        raise ValidationError({"level_matrix": gettext("Assign a level to each of the 25 matrix cells.")})
    try:
        ranks = {cell: level_rank(level) for cell, level in matrix.items()}
    except ValueError as exc:
        raise ValidationError({"level_matrix": gettext("The matrix holds an unknown level.")}) from exc
    for probability in SCALE:
        for impact in SCALE:
            rank = ranks[f"{probability},{impact}"]
            if (probability < 5 and ranks[f"{probability + 1},{impact}"] < rank) or (
                impact < 5 and ranks[f"{probability},{impact + 1}"] < rank
            ):
                raise ValidationError(
                    {
                        "level_matrix": gettext(
                            "The level cannot fall as probability or impact rises (cell {value0} × {value1})."
                        ).format(value0=probability, value1=impact)
                    }
                )


def validate_scale(scale, field: str) -> None:
    """Up to five entries {label, description, percent}, in scale order; blanks fall back to the defaults."""
    if not isinstance(scale, list) or len(scale) > 5 or any(not isinstance(item, dict) for item in scale):
        raise ValidationError({field: gettext("Describe at most five scale values.")})
    for item in scale:
        percent = item.get("percent")
        if percent not in (None, "") and not (isinstance(percent, int | float) and 0 <= percent <= 100):
            raise ValidationError({field: gettext("Percentages range from 0 to 100.")})


class RiskPolicy(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ()

    """The institution-wide risk criteria: matrix, scales and decision levels (ISO 31000 6.3.4, COSO ERM 7)."""

    version = models.PositiveIntegerField(unique=True, verbose_name=gettext_lazy("Version"))
    state = models.CharField(
        max_length=12,
        choices=RiskPolicyState.choices,
        default=RiskPolicyState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    level_matrix = models.JSONField(
        default=default_level_matrix, verbose_name=gettext_lazy("Probability × impact matrix")
    )
    probability_scale = models.JSONField(
        default=list, blank=True, verbose_name=gettext_lazy("Probability scale")
    )
    impact_scale = models.JSONField(default=list, blank=True, verbose_name=gettext_lazy("Impact scale"))
    appetite_level = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.MEDIUM,
        verbose_name=gettext_lazy("Risk appetite"),
    )
    capacity_level = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.HIGH,
        verbose_name=gettext_lazy("Risk capacity"),
    )
    escalation_level = models.CharField(
        max_length=12,
        choices=Criticality.choices,
        default=Criticality.CRITICAL,
        verbose_name=gettext_lazy("Escalation level"),
    )
    review_interval_months = models.PositiveSmallIntegerField(
        default=6,
        validators=[MinValueValidator(1), MaxValueValidator(60)],
        verbose_name=gettext_lazy("Risk reassessment interval (months)"),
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

    TRACKED_FIELDS = (
        "version",
        "state",
        "level_matrix",
        "probability_scale",
        "impact_scale",
        "appetite_level",
        "capacity_level",
        "escalation_level",
        "review_interval_months",
        "effective_from",
        "next_review",
        "notes",
        "created_by_id",
        "approved_by_id",
        "approved_at",
    )

    class Meta:
        constraints = semver_constraints("riskpolicy", [])
        verbose_name = gettext_lazy("Risk policy")
        verbose_name_plural = gettext_lazy("Risk policies")
        ordering = ["-version"]

    def clean(self) -> None:
        if not self.version:
            raise ValidationError({"version": gettext("Enter the policy version.")})
        validate_level_matrix(self.level_matrix)
        validate_scale(self.probability_scale, "probability_scale")
        validate_scale(self.impact_scale, "impact_scale")
        if (
            self.appetite_level in Criticality.values
            and self.capacity_level in Criticality.values
            and level_rank(self.appetite_level) > level_rank(self.capacity_level)
        ):
            raise ValidationError({"capacity_level": gettext("Capacity cannot be below appetite.")})
        if (
            self.escalation_level in Criticality.values
            and self.capacity_level in Criticality.values
            and level_rank(self.escalation_level) < level_rank(self.capacity_level)
        ):
            raise ValidationError({"escalation_level": gettext("Escalation cannot occur below capacity.")})
        if (
            not self._state.adding
            and self.pk
            and self.capacity_level in Criticality.values
            and not getattr(self, "_defer_tolerance_check", False)
            and any(
                level_rank(max_level) > level_rank(self.capacity_level)
                for max_level in self.category_tolerances.values_list("max_level", flat=True)
            )
        ):
            raise ValidationError(
                {"capacity_level": gettext("Capacity cannot be below an existing category tolerance.")}
            )
        if self.effective_from and self.next_review and self.next_review < self.effective_from:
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
                    if any(getattr(previous, field) != getattr(self, field) for field in self.TRACKED_FIELDS):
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

    def level_for(self, probability: int, impact: int) -> Criticality:
        return Criticality(self.level_matrix[f"{probability},{impact}"])

    def matrix_rows(self) -> list[dict]:
        """The matrix for display: highest impact first, probability left to right."""
        return [
            {
                "impact": impact,
                "label": self.scale_label("impact", impact),
                "cells": [{"probability": p, "level": self.level_for(p, impact)} for p in SCALE],
            }
            for impact in reversed(SCALE)
        ]

    def beyond_capacity(self, probability: int, impact: int) -> bool:
        """At or above escalation, or above capacity: never accepted, and material for planning."""
        rank = level_rank(self.level_for(probability, impact))
        return rank >= level_rank(self.escalation_level) or rank > level_rank(self.capacity_level)

    def scale_label(self, kind: str, value: int) -> str:
        """The policy's name for a probability or impact value, or the default one."""
        scale = self.probability_scale if kind == "probability" else self.impact_scale
        defaults = DEFAULT_PROBABILITY_LABELS if kind == "probability" else DEFAULT_IMPACT_LABELS
        entry = scale[value - 1] if len(scale) >= value else {}
        return entry.get("label") or str(defaults[value - 1])

    def scale_rows(self, kind: str) -> list[dict]:
        scale = self.probability_scale if kind == "probability" else self.impact_scale
        return [
            {
                "value": value,
                "label": self.scale_label(kind, value),
                "description": (scale[value - 1] if len(scale) >= value else {}).get("description", ""),
                "percent": (scale[value - 1] if len(scale) >= value else {}).get("percent"),
            }
            for value in SCALE
        ]

    @property
    def probability_rows(self) -> list[dict]:
        return self.scale_rows("probability")

    @property
    def impact_rows(self) -> list[dict]:
        return self.scale_rows("impact")

    def tolerance_for(self, category_id, unit) -> tuple[Criticality, Any]:
        """The most specific category tolerance: the unit, its ancestors, then the whole organization.

        Returns the level and the RiskCategoryTolerance it came from (None: the policy capacity applies).
        A tolerance never exceeds the capacity.
        """
        entries = {entry.unit_id: entry for entry in self.category_tolerances.filter(category_id=category_id)}
        node, seen = unit, set()
        while node is not None and node.pk not in seen:
            seen.add(node.pk)
            if node.pk in entries:
                return Criticality(entries[node.pk].max_level), entries[node.pk]
            node = node.parent
        if None in entries:
            return Criticality(entries[None].max_level), entries[None]
        return Criticality(self.capacity_level), None


def _matrix(policy: RiskPolicy | None) -> dict[str, str]:
    return policy.level_matrix if policy else DEFAULT_LEVEL_MATRIX


def risk_level_code(probability: int, impact: int, policy: RiskPolicy | None = None) -> Criticality:
    policy = policy or RiskPolicy.current()
    return Criticality(_matrix(policy)[f"{probability},{impact}"])


def risk_level(probability: int, impact: int, policy: RiskPolicy | None = None) -> str:
    return str(risk_level_code(probability, impact, policy).label)


def level_cells(minimum, policy: RiskPolicy | None, *, above: bool = False) -> list[tuple[int, int]]:
    """The (probability, impact) cells at, or strictly above, a level."""
    floor = level_rank(minimum) + (1 if above else 0)
    return [
        tuple(int(part) for part in cell.split(","))
        for cell, level in _matrix(policy).items()
        if level_rank(level) >= floor
    ]


def level_q(
    minimum,
    policy: RiskPolicy | None,
    *,
    probability: str = "residual_probability",
    impact: str = "residual_impact",
    above: bool = False,
) -> Q:
    """SQL filter for records whose cell is at (or above) a level: the matrix is not a product threshold."""
    query = Q(pk__in=[])
    for p, i in level_cells(minimum, policy, above=above):
        query |= Q(**{probability: p, impact: i})
    return query


class RiskCategoryTolerance(TimeStampedUUIDModel):
    """The highest acceptable level for a risk category, organization-wide or for a unit (COSO ERM 7, 11)."""

    policy = models.ForeignKey(
        RiskPolicy,
        on_delete=models.CASCADE,
        related_name="category_tolerances",
        verbose_name=gettext_lazy("Policy"),
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="risk_tolerances",
        limit_choices_to={"kind": ReferenceValueKind.RISK_CATEGORY},
        verbose_name=gettext_lazy("Category"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risk_tolerances",
        verbose_name=gettext_lazy("Unit (blank: whole organization)"),
    )
    max_level = models.CharField(
        max_length=12, choices=Criticality.choices, verbose_name=gettext_lazy("Highest acceptable level")
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))

    class Meta:
        verbose_name = gettext_lazy("Category risk tolerance")
        verbose_name_plural = gettext_lazy("Category risk tolerances")
        ordering = ["category__sort_order", "category__label", "unit__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["policy", "category", "unit"], name="uniq_risk_category_tolerance_unit"
            ),
            models.UniqueConstraint(
                fields=["policy", "category"],
                condition=Q(unit__isnull=True),
                name="uniq_risk_category_tolerance_global",
            ),
        ]

    def clean(self) -> None:
        _validate_reference(
            self.category if self.category_id else None, ReferenceValueKind.RISK_CATEGORY, "category"
        )
        if self.policy_id and level_rank(self.max_level) > level_rank(self.policy.capacity_level):
            raise ValidationError({"max_level": gettext("A tolerance cannot exceed the policy capacity.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self._require_draft()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        self._require_draft()
        return super().delete(*args, **kwargs)

    def _require_draft(self) -> None:
        # The stored state: an approval elsewhere does not refresh this instance's policy.
        state = RiskPolicy.objects.filter(pk=self.policy_id).values_list("state", flat=True).first()
        if state != RiskPolicyState.DRAFT:
            raise ValidationError(gettext("Approved or replaced policies are immutable."))

    def __str__(self) -> str:
        return f"{self.category} — {self.get_max_level_display()}"


# Odd weights only, so ties are rarer (Metodologia 6.3.2).
PRIORITY_WEIGHTS = [(weight, str(weight)) for weight in (1, 3, 5, 7, 9)]


def acceptance_problem(policy: RiskPolicy, probability: int, impact: int, *, category_id, unit) -> str | None:
    """Why a residual cell cannot be accepted under a policy, or None.

    Accepting needs the level below escalation, within capacity and within the category tolerance
    (Metodologia 5.3–5.4; COSO ERM 7).
    """
    if policy.beyond_capacity(probability, impact):
        return gettext(
            "The risk exposure requires escalation to organizational governance and cannot be accepted under the current policy. Register treatment or formally review the policy."
        )
    tolerance, _entry = policy.tolerance_for(category_id, unit)
    if level_rank(policy.level_for(probability, impact)) > level_rank(tolerance):
        return gettext(
            "The residual level exceeds the tolerance for this risk category ({value0}): treat the risk or formally review the policy."
        ).format(value0=tolerance.label)
    return None


class GovernanceRisk(VisibilityFields, TimeStampedUUIDModel):
    visibility_capability = (
        "governance.strategy.manage"  # CapabilityCode.GOVERNANCE_MANAGE: who reads and manages risks
    )
    scf_risks = models.ManyToManyField(
        "compliance.SCFRiskCatalogEntry",
        blank=True,
        related_name="institutional_risks",
        verbose_name=gettext_lazy("Risk references from the SCF catalog"),
    )
    scf_threats = models.ManyToManyField(
        "compliance.SCFThreatCatalogEntry",
        blank=True,
        related_name="institutional_risks",
        verbose_name=gettext_lazy("Threat references from the SCF catalog"),
    )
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
        verbose_name=gettext_lazy("Configuration items"),
    )
    program = models.ForeignKey(
        "governance.RiskManagementProgram",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risks",
        verbose_name=gettext_lazy("Sectoral IT risk matrix"),
    )
    institutional_id = models.CharField(
        max_length=40,
        unique=True,
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Sectoral matrix ID"),
    )
    institutionalized_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Entered sectoral matrix at")
    )
    enterprise_matrix = models.BooleanField(
        default=False,
        verbose_name=gettext_lazy("Enterprise risk matrix (COSO ERM)"),
    )
    enterprise_marked_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Marked for enterprise matrix at"),
    )
    enterprise_marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="marked_enterprise_risks",
        verbose_name=gettext_lazy("Marked for enterprise matrix by"),
    )
    risk_factors = models.TextField(gettext_lazy("Causes and risk factors"), blank=True)
    potential_consequences = models.TextField(gettext_lazy("Potential consequences"), blank=True)
    context = models.TextField(
        gettext_lazy("Risk context"),
        blank=True,
        help_text=gettext_lazy("Where and when the event may occur: process, activity, environment."),
    )
    observations = models.TextField(gettext_lazy("Observation"), blank=True)
    external_decision_required = models.BooleanField(
        gettext_lazy("Depends on external decision"), default=False
    )
    requested_resources = models.TextField(gettext_lazy("Resources requested"), blank=True)
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Risk event"))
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
        null=True,
        blank=True,
        related_name="owned_risks",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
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
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
    next_review = models.DateField(verbose_name=gettext_lazy("Reassess risk by"))
    status = models.CharField(
        max_length=12,
        choices=RiskStatus.choices,
        default=RiskStatus.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    # A second risk manager's approval of an acceptance above appetite; a new acceptance or
    # residual clears it (governance.services.risks.record_risk_snapshot).
    acceptance_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="approved_risk_acceptances",
        verbose_name=gettext_lazy("Acceptance approved by"),
    )
    acceptance_approved_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Acceptance approved at")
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
    objectives = models.ManyToManyField(
        "governance.InstitutionalObjective",
        blank=True,
        related_name="risks",
        verbose_name=gettext_lazy("Organizational objectives affected"),
    )
    # Metodologia 6.3; COSO ERM 12: the governance body weighs what severity alone does not tell.
    priority_weight = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        choices=PRIORITY_WEIGHTS,
        verbose_name=gettext_lazy("Priority weight"),
    )
    priority_rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Priority rationale"))

    class Meta:
        verbose_name = gettext_lazy("Risk")
        verbose_name_plural = gettext_lazy("Risks")
        ordering = ["status", "-impact", "-probability", "code"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_risk_unit_code"),
            models.CheckConstraint(
                condition=Q(owner__isnull=False) | Q(owner_holder__isnull=False), name="risk_owner_or_holder"
            ),
        ]

    def clean(self) -> None:
        from governance.services.risks import validate_risk_owner

        if not self.owner_id and not self.owner_holder_id:
            raise ValidationError({"owner": gettext("This field is required.")})
        validate_risk_owner(self.owner if self.owner_id else None, self.unit_id)
        if holder_problem(self, "owner", CapabilityCode.GOVERNANCE_MANAGE, "update", self.unit_id):
            raise ValidationError(
                {"owner": gettext("The risk owner must be active and able to update risks in this unit.")}
            )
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
    def priority_score(self) -> int | None:
        """Inherent severity × priority weight (Metodologia 6.3.2: 5 × 4 × 7 = 140)."""
        return self.inherent_score * self.priority_weight if self.priority_weight else None

    @property
    def inherent_level(self) -> str:
        return risk_level(self.probability, self.impact)

    @property
    def residual_level(self) -> str:
        return risk_level(self.residual_probability, self.residual_impact)

    @property
    def inherent_level_code(self) -> Criticality:
        return risk_level_code(self.probability, self.impact)

    @property
    def residual_level_code(self) -> Criticality:
        return risk_level_code(self.residual_probability, self.residual_impact)

    @property
    def review_overdue(self) -> bool:
        return self.status != RiskStatus.CLOSED and (
            self.next_review < timezone.localdate()
            or (self.response == RiskResponse.ACCEPT and not self.acceptance_valid)
        )

    @property
    def treatment_overdue(self) -> bool:
        """The treatment deadline passed, or one of its open actions (task or finding action) is late."""
        if self.status != RiskStatus.TREATING:
            return False
        if self.due_date is not None and self.due_date < timezone.localdate():
            return True
        late = getattr(self, "late_treatment_action", None)  # annotated by risk lists
        if late is None:
            late = type(self).objects.filter(pk=self.pk).filter(late_treatment_action_exists()).exists()
        return late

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
            and acceptance_problem(
                policy,
                self.residual_probability,
                self.residual_impact,
                category_id=self.category_id,
                unit=self.unit,
            )
            is None
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


def late_treatment_action_exists():
    """Exists() over a risk's open treatment actions whose own deadline has passed."""
    from governance.grc_models import RiskTreatmentAction

    today = timezone.localdate()
    late_task = Q(task__due_date__lt=today) & ~Q(task__status__in=["DONE", "CANCELLED"])
    late_finding_action = Q(finding_action__due_date__lt=today) & ~Q(
        finding_action__status__in=["COMPLETED", "CANCELLED"]
    )
    return Exists(
        RiskTreatmentAction.objects.active()
        .filter(risk=OuterRef("pk"))
        .filter(late_task | late_finding_action)
    )


def treatment_overdue_q():
    return Q(status=RiskStatus.TREATING) & (
        Q(due_date__lt=timezone.localdate()) | Q(late_treatment_action_exists())
    )


class GovernanceRiskControl(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        GovernanceRisk,
        on_delete=models.CASCADE,
        related_name="control_links",
        verbose_name=gettext_lazy("Risk"),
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
        verbose_name = gettext_lazy("Risk control")
        verbose_name_plural = gettext_lazy("Risk controls")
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


class RiskFactorRole(models.TextChoices):
    CAUSE = "CAUSE", gettext_lazy("Cause (risk factor)")
    CONSEQUENCE = "CONSEQUENCE", gettext_lazy("Consequence")


class RiskFactorSource(models.TextChoices):
    EXTERNAL = "EXTERNAL", gettext_lazy("External")
    INTERNAL = "INTERNAL", gettext_lazy("Internal")


class RiskFactor(TimeStampedUUIDModel):
    """A cause or a consequence of the risk event, the two sides of a bow-tie (ISO 31010; Metodologia 5.1.2).

    Treatment actions address one of them (Metodologia 6.4.3).
    """

    risk = models.ForeignKey(
        GovernanceRisk, on_delete=models.CASCADE, related_name="factors", verbose_name=gettext_lazy("Risk")
    )
    role = models.CharField(max_length=12, choices=RiskFactorRole.choices, verbose_name=gettext_lazy("Type"))
    source = models.CharField(
        max_length=10,
        choices=RiskFactorSource.choices,
        blank=True,
        verbose_name=gettext_lazy("Environment"),
    )
    factor_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risk_factors",
        limit_choices_to={"kind": ReferenceValueKind.RISK_FACTOR_TYPE},
        verbose_name=gettext_lazy("Factor type"),
    )
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    position = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Order"))

    class Meta:
        verbose_name = gettext_lazy("Risk cause or consequence")
        verbose_name_plural = gettext_lazy("Risk causes and consequences")
        ordering = ["risk", "role", "position", "created_at"]

    def clean(self) -> None:
        if self.role == RiskFactorRole.CONSEQUENCE:
            # Environment and type classify causes only.
            self.source, self.factor_type = "", None
        elif not self.source:
            raise ValidationError({"source": gettext("Say whether the cause is external or internal.")})
        _validate_reference(
            self.factor_type if self.factor_type_id else None,
            ReferenceValueKind.RISK_FACTOR_TYPE,
            "factor_type",
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.get_role_display()}: {self.description[:80]}"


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
        verbose_name=gettext_lazy("Risk"),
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
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
    next_review = models.DateField(verbose_name=gettext_lazy("Reassess risk by"))
    status = models.CharField(max_length=12, choices=RiskStatus.choices, verbose_name=gettext_lazy("Status"))
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    accepted_until = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Accepted until"))
    priority_weight = models.PositiveSmallIntegerField(
        null=True, blank=True, choices=PRIORITY_WEIGHTS, verbose_name=gettext_lazy("Priority weight")
    )

    class Meta:
        verbose_name = gettext_lazy("Risk assessment")
        verbose_name_plural = gettext_lazy("Risk assessments")
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.policy_id and self.policy.state != RiskPolicyState.APPROVED:
            raise ValidationError({"policy": gettext("The evaluation should use an approved policy.")})
        if self.response == RiskResponse.ACCEPT and not self.accepted_until:
            raise ValidationError({"accepted_until": gettext("Acceptance shall be valid.")})
        # A closure only records the acceptance in force; it is not a fresh acceptance.
        if self.response == RiskResponse.ACCEPT and self.decision != RiskAssessmentDecision.CLOSURE:
            if self.accepted_until <= timezone.localdate():
                raise ValidationError(
                    {"accepted_until": gettext("The validity of acceptance must be future.")}
                )
            problem = acceptance_problem(
                self.policy,
                self.residual_probability,
                self.residual_impact,
                category_id=self.risk.category_id,
                unit=self.risk.unit,
            )
            if problem:
                raise ValidationError(problem)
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


register_held(GovernanceRisk, "owner", ~Q(status=RiskStatus.CLOSED))
