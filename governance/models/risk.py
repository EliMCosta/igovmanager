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
            raise ValidationError({"version": gettext("Enter the policy version.")})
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
    def inherent_level(self) -> str:
        return risk_level(self.inherent_score)

    @property
    def residual_level(self) -> str:
        return risk_level(self.residual_score)

    @property
    def inherent_level_code(self) -> Criticality:
        return risk_level_code(self.inherent_score)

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
            and self.residual_score <= policy.tolerance_limit
            and self.residual_score < policy.escalation_threshold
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
        RiskTreatmentAction.objects.filter(risk=OuterRef("pk")).filter(late_task | late_finding_action)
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


register_held(GovernanceRisk, "owner", ~Q(status=RiskStatus.CLOSED))
