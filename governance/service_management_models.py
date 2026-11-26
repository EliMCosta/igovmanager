"""Service governance records; operational work remains in its owning domain."""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from governance.models.indicators import IndicatorDirection
from governance.models.planning import PlanningScope
from governance.release_models import ValidatedRecord


class ManagedRecord(ValidatedRecord):
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=_("Unit"))
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=_("Owner"))
    title = models.CharField(_("Title"), max_length=220)

    class Meta:
        abstract = True
        ordering = ["title"]

    def __str__(self):
        return self.title

    def clean(self):
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": _("Select an active owner.")})
        for field in self._meta.fields:
            if not isinstance(field, models.ForeignKey) or field.name in {"unit", "owner"}:
                continue
            if getattr(self, field.attname):
                related = getattr(self, field.name)
                related_unit = getattr(related, "unit_id", None)
                if field.name == "continuity_exercise":
                    related_unit = related.plan.unit_id
                if field.name == "planning_action":
                    cycle = related.plan_revision.plan.cycle
                    if (
                        cycle.scope != PlanningScope.INSTITUTIONAL
                        and not cycle.covered_units.filter(pk=self.unit_id).exists()
                    ):
                        raise ValidationError({field.name: _("The record belongs to another unit.")})
                if related_unit and related_unit != self.unit_id:
                    raise ValidationError({field.name: _("The record belongs to another unit.")})
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.unit_id != self.unit_id:
                raise ValidationError({"unit": _("The unit of an existing record is immutable.")})


class ProcessPractice(ManagedRecord):
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, related_name="practices")
    framework = models.CharField(_("Framework"), max_length=100)
    framework_version = models.CharField(_("Framework version"), max_length=80)
    reference = models.CharField(_("Reference code"), max_length=100)
    applicability = models.TextField(_("Applicability rationale"))
    authority = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="process_authorities"
    )
    entry_criteria = models.TextField(_("Entry criteria"))
    exit_criteria = models.TextField(_("Exit criteria"))
    review_interval_days = models.PositiveIntegerField(
        _("Review interval (days)"), default=365, validators=[MinValueValidator(1)]
    )
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator", on_delete=models.PROTECT, null=True, blank=True
    )
    objective = models.ForeignKey(
        "governance.ICTStrategicObjective", on_delete=models.PROTECT, null=True, blank=True
    )

    class Meta(ManagedRecord.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["process", "framework", "framework_version", "reference"],
                name="process_framework_reference",
            )
        ]


class ServiceBenefit(ManagedRecord):
    baseline_value = models.DecimalField(
        _("Benefit baseline"), max_digits=20, decimal_places=4, null=True, blank=True
    )
    target_value = models.DecimalField(
        _("Benefit target"), max_digits=20, decimal_places=4, null=True, blank=True
    )
    handover_evidence = models.TextField(_("Operational acceptance and ownership"), blank=True)
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, related_name="benefits")
    planning_action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, null=True, blank=True
    )
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, null=True, blank=True)
    indicator = models.ForeignKey("governance.PerformanceIndicator", on_delete=models.PROTECT)
    expected_result = models.TextField(_("Expected benefit"))
    due_date = models.DateField(_("Review date"))


class ChangePolicy(ManagedRecord):
    code = models.CharField(_("Code"), max_length=80)
    revision = models.PositiveIntegerField(_("Revision"), default=1, validators=[MinValueValidator(1)])
    valid_from = models.DateTimeField(_("Valid from"))
    valid_until = models.DateTimeField(_("Valid until"))
    max_risk_score = models.PositiveSmallIntegerField(
        _("Maximum risk score"), validators=[MinValueValidator(1), MaxValueValidator(25)]
    )
    max_duration_minutes = models.PositiveIntegerField(
        _("Maximum duration (minutes)"), validators=[MinValueValidator(1)]
    )
    max_uses = models.PositiveIntegerField(_("Maximum uses"), validators=[MinValueValidator(1)])
    allowed_nodes = models.ManyToManyField("governance.TopologyNode", verbose_name=_("Allowed scope"))
    preconditions = models.TextField(_("Preconditions"))
    test_plan = models.TextField(_("Required tests"))
    rollback_plan = models.TextField(_("Rollback plan"))
    automatic_rollback = models.BooleanField(_("Authorize automatic rollback"), default=False)
    mode = models.CharField(
        _("Automation mode"),
        max_length=12,
        choices=[("OBSERVE", _("Observe")), ("AUTOMATIC", _("Automatic"))],
        default="OBSERVE",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="approved_change_policies",
    )
    approved_at = models.DateTimeField(null=True, blank=True, editable=False)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)
    review_due = models.DateField(_("Review date"))

    class Meta(ManagedRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["unit", "code", "revision"], name="change_policy_revision"),
            models.CheckConstraint(
                condition=Q(valid_until__gt=models.F("valid_from")), name="change_policy_validity"
            ),
        ]

    def clean(self):
        super().clean()
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValidationError(_("Validity must end after it starts."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.revoked_at and old.revoked_at != self.revoked_at:
                raise ValidationError(_("A revoked policy cannot be restored."))
            if old.approved_at and any(
                getattr(old, f.attname) != getattr(self, f.attname)
                for f in self._meta.fields
                if f.name not in {"updated_at", "revoked_at"}
            ):
                raise ValidationError(_("Approved policies are immutable; create another revision."))


class ChangeReview(ManagedRecord):
    change = models.OneToOneField(
        "governance.ChangeAssessment", on_delete=models.PROTECT, related_name="post_review"
    )
    due_date = models.DateField(_("Review deadline"))
    findings = models.TextField(_("Findings"), blank=True)
    evidence = models.TextField(_("Verification evidence"), blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="verified_change_reviews",
    )
    verified_at = models.DateTimeField(null=True, blank=True, editable=False)


class ChangeAuthorization(ValidatedRecord):
    change = models.ForeignKey(
        "governance.ChangeAssessment", on_delete=models.PROTECT, related_name="authorizations"
    )
    policy = models.ForeignKey(
        ChangePolicy, on_delete=models.PROTECT, null=True, blank=True, related_name="authorizations"
    )
    authority = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    snapshot = models.JSONField()

    def clean(self):
        if not self._state.adding:
            raise ValidationError(_("Authorization history is immutable."))

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Preserve authorization history."))


class ServiceAgreement(ManagedRecord):
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, related_name="agreements")
    revision = models.PositiveIntegerField(_("Revision"), default=1, validators=[MinValueValidator(1)])
    audience = models.CharField(_("Audience"), max_length=180)
    valid_from = models.DateField(_("Valid from"))
    valid_until = models.DateField(_("Valid until"))
    calendar = models.TextField(_("Service calendar and exclusions"))
    availability_target = models.DecimalField(
        _("Availability target (%)"),
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    response_minutes = models.PositiveIntegerField(
        _("Response target (minutes)"), validators=[MinValueValidator(1)]
    )
    resolution_minutes = models.PositiveIntegerField(
        _("Resolution target (minutes)"), validators=[MinValueValidator(1)]
    )
    contract = models.ForeignKey("governance.Contract", on_delete=models.PROTECT, null=True, blank=True)
    supplier_commitment = models.TextField(_("Supplier commitments"), blank=True)
    supplier_availability = models.DecimalField(
        _("Supplier availability commitment (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    supplier_response_minutes = models.PositiveIntegerField(
        _("Supplier response commitment (minutes)"), null=True, blank=True, validators=[MinValueValidator(1)]
    )
    supplier_resolution_minutes = models.PositiveIntegerField(
        _("Supplier resolution commitment (minutes)"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    indicator = models.ForeignKey("governance.PerformanceIndicator", on_delete=models.PROTECT)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="approved_service_agreements",
    )
    approved_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta(ManagedRecord.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["service", "audience", "revision"], name="service_agreement_revision"
            )
        ]

    def clean(self):
        super().clean()
        if self.indicator_id and (
            self.indicator.unit_id != self.unit_id
            or self.indicator.unit_of_measure.code != "PERCENT"
            or self.indicator.direction != IndicatorDirection.AT_LEAST
        ):
            raise ValidationError(
                {
                    "indicator": _(
                        "Select an availability indicator expressed as a minimum percentage in this unit."
                    )
                }
            )
        if self.valid_until and self.valid_from and self.valid_until < self.valid_from:
            raise ValidationError(_("Invalid agreement validity."))
        if self.contract_id and not self.supplier_commitment.strip():
            raise ValidationError({"supplier_commitment": _("Describe the supporting supplier commitment.")})
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.approved_at and any(
                getattr(old, f.attname) != getattr(self, f.attname)
                for f in self._meta.fields
                if f.name != "updated_at"
            ):
                raise ValidationError(_("Approved agreements are immutable; create another revision."))


class ServiceObservation(ManagedRecord):
    agreement = models.ForeignKey(ServiceAgreement, on_delete=models.PROTECT, related_name="observations")
    source = models.CharField(_("Source"), max_length=120)
    external_id = models.CharField(_("Source event identifier"), max_length=180)
    period_start = models.DateTimeField(_("Period start"))
    period_end = models.DateTimeField(_("Period end"))
    method = models.TextField(_("Calculation method"))
    evidence = models.TextField(_("Evidence"))
    quality = models.CharField(
        _("Data quality"),
        max_length=12,
        choices=[("COMPLETE", _("Complete")), ("INCOMPLETE", _("Incomplete"))],
    )
    availability = models.DecimalField(
        _("Availability (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    response_minutes = models.PositiveIntegerField(_("Response (minutes)"), null=True, blank=True)
    resolution_minutes = models.PositiveIntegerField(_("Resolution (minutes)"), null=True, blank=True)
    measurement = models.ForeignKey(
        "governance.IndicatorMeasurement",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="service_observations",
        related_query_name="serviceobservation",
    )
    digest = models.CharField(max_length=64, editable=False)

    @property
    def measurement_pending(self):
        return self.quality == "COMPLETE" and self.measurement_id is None

    class Meta(ManagedRecord.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "source", "external_id"], name="service_observation_event"
            )
        ]

    def clean(self):
        super().clean()
        if self.period_start and self.period_end and self.period_end <= self.period_start:
            raise ValidationError(_("The measurement period must have a positive duration."))
        if self.quality == "COMPLETE" and any(
            getattr(self, f) is None for f in ("availability", "response_minutes", "resolution_minutes")
        ):
            raise ValidationError(_("Complete observations require all three measurements."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(
                getattr(old, f.attname) != getattr(self, f.attname)
                for f in self._meta.fields
                if f.name not in {"updated_at", "measurement"}
            ):
                raise ValidationError(_("Observations are immutable; submit a new source event."))


class CapacityMetric(ManagedRecord):
    service = models.ForeignKey(
        "governance.Service",
        on_delete=models.PROTECT,
        related_name="capacity_metrics",
        verbose_name=_("Service"),
    )
    component = models.ForeignKey(
        "governance.TopologyNode",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=_("Component"),
    )
    resource_kind = models.CharField(
        _("Resource kind"),
        max_length=12,
        choices=[("TECHNICAL", _("Technical")), ("HUMAN", _("Human"))],
    )
    unit_of_measure = models.CharField(_("Unit of measure"), max_length=40)
    capacity = models.DecimalField(
        _("Installed capacity"),
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    warning_percent = models.DecimalField(
        _("Warning threshold (%)"),
        max_digits=5,
        decimal_places=2,
        default=80,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(100)],
    )
    critical_percent = models.DecimalField(
        _("Critical threshold (%)"),
        max_digits=5,
        decimal_places=2,
        default=95,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(100)],
    )
    forecast_days = models.PositiveIntegerField(
        _("Forecast horizon (days)"), default=90, validators=[MinValueValidator(1)]
    )

    def clean(self):
        super().clean()
        if (
            self.warning_percent is not None
            and self.critical_percent is not None
            and self.warning_percent >= self.critical_percent
        ):
            raise ValidationError(_("The warning threshold must be below the critical threshold."))


class CapacityObservation(ManagedRecord):
    metric = models.ForeignKey(
        CapacityMetric,
        on_delete=models.PROTECT,
        related_name="observations",
        verbose_name=_("Capacity metric"),
    )
    source = models.CharField(_("Source"), max_length=120)
    external_id = models.CharField(_("Source event identifier"), max_length=180)
    measured_at = models.DateTimeField(_("Measured at"))
    value = models.DecimalField(_("Used"), max_digits=20, decimal_places=4, validators=[MinValueValidator(0)])
    evidence = models.TextField(_("Evidence"), blank=True)
    capacity = models.DecimalField(_("Installed capacity"), max_digits=20, decimal_places=4, editable=False)
    utilization = models.DecimalField(_("Utilization (%)"), max_digits=9, decimal_places=2, editable=False)
    digest = models.CharField(max_length=64, editable=False)

    class Meta(ManagedRecord.Meta):
        ordering = ["-measured_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "source", "external_id"], name="capacity_observation_event"
            )
        ]

    def clean(self):
        super().clean()
        if not self._state.adding:
            raise ValidationError(_("Observations are immutable; submit a new source event."))


class ServiceImprovement(ManagedRecord):
    source_key = models.CharField(max_length=240, unique=True, editable=False)
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, null=True, blank=True)
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, null=True, blank=True)
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="improvements",
        verbose_name=_("Indicator"),
    )
    observation = models.ForeignKey(ServiceObservation, on_delete=models.PROTECT, null=True, blank=True)
    capacity_observation = models.ForeignKey(
        CapacityObservation, on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    change = models.ForeignKey("governance.ChangeAssessment", on_delete=models.PROTECT, null=True, blank=True)
    risk = models.ForeignKey("governance.GovernanceRisk", on_delete=models.PROTECT, null=True, blank=True)
    continuity_exercise = models.ForeignKey(
        "governance.ContinuityExercise", on_delete=models.PROTECT, null=True, blank=True
    )
    task = models.ForeignKey("work.Task", on_delete=models.PROTECT, null=True, blank=True)
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, null=True, blank=True)
    expected_result = models.TextField(_("Expected result"))
    priority = models.CharField(
        _("Priority"),
        max_length=8,
        choices=[("HIGH", _("High")), ("NORMAL", _("Normal")), ("LOW", _("Low"))],
        default="NORMAL",
    )
    due_date = models.DateField(_("Due date"))
    # The owner's treatment: started, then the action taken, which waits for independent verification.
    started_at = models.DateTimeField(_("Treatment started"), null=True, blank=True, editable=False)
    action_taken = models.TextField(_("Action taken"), blank=True, editable=False)
    action_recorded_at = models.DateTimeField(_("Action recorded"), null=True, blank=True, editable=False)
    verification = models.TextField(_("Effectiveness evidence"), blank=True)
    effective = models.BooleanField(null=True, editable=False)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="verified_service_improvements",
    )
    verified_at = models.DateTimeField(_("Verified at"), null=True, blank=True, editable=False)

    @property
    def awaiting_verification(self):
        """An action was recorded after the last verification and the improvement is not yet effective."""
        return (
            self.effective is not True
            and self.action_recorded_at is not None
            and (self.verified_at is None or self.verified_at < self.action_recorded_at)
        )

    def clean(self):
        super().clean()
        if not self._state.adding and type(self).objects.filter(pk=self.pk, effective=True).exists():
            old = type(self).objects.get(pk=self.pk)
            if any(
                getattr(old, f.attname) != getattr(self, f.attname)
                for f in self._meta.fields
                if f.name != "updated_at"
            ):
                raise ValidationError(_("Verified improvements are immutable."))


class ProcessCapabilityAssessment(ManagedRecord):
    framework_snapshot = models.JSONField(default=dict, editable=False)
    practice = models.ForeignKey(ProcessPractice, on_delete=models.PROTECT, related_name="assessments")
    assessed_on = models.DateField(_("Assessment date"))
    criteria = models.TextField(_("Assessment criteria"))
    evidence = models.TextField(_("Evidence"))
    current_level = models.PositiveSmallIntegerField(
        _("Current capability"), validators=[MaxValueValidator(5)]
    )
    target_level = models.PositiveSmallIntegerField(_("Target capability"), validators=[MaxValueValidator(5)])
    rationale = models.TextField(_("Assessment rationale"))

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.framework_snapshot = {
                "framework": self.practice.framework,
                "version": self.practice.framework_version,
                "reference": self.practice.reference,
            }
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if not self._state.adding:
            raise ValidationError(_("Capability assessments are immutable; record a new assessment."))


class ConfigurationObservation(ManagedRecord):
    deployment = models.ForeignKey("governance.DeploymentState", on_delete=models.PROTECT)
    observed_version = models.ForeignKey(
        "governance.ItemVersion", on_delete=models.PROTECT, null=True, blank=True
    )
    observed_at = models.DateTimeField(_("Observed at"))
    source = models.CharField(_("Source"), max_length=120)
    external_id = models.CharField(_("Source event identifier"), max_length=180)
    evidence = models.TextField(_("Evidence"))
    expected_version = models.ForeignKey(
        "governance.ItemVersion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="configuration_expectations",
    )
    drift = models.BooleanField(default=False, editable=False)

    class Meta(ManagedRecord.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "source", "external_id"], name="configuration_observation_event"
            )
        ]

    def clean(self):
        super().clean()
        if self.deployment_id and self.deployment.target_environment.unit_id != self.unit_id:
            raise ValidationError(_("The deployment belongs to another unit."))
        if (
            self.deployment_id
            and self.observed_version_id
            and self.observed_version.target_key != self.deployment.target_key
        ):
            raise ValidationError(_("The observed version belongs to another catalog item."))
        if not self._state.adding:
            raise ValidationError(_("Configuration observations are immutable."))


class ExecutionEvidenceCollection(ManagedRecord):
    stage = models.ForeignKey("governance.ReleaseStage", on_delete=models.PROTECT)
    test_execution = models.ForeignKey("compliance.TestExecution", on_delete=models.PROTECT)
    enabled = models.BooleanField(default=True)

    def clean(self):
        from core.holders import holds

        super().clean()
        if self.test_execution_id and self.test_execution.assessment.campaign.program.unit_id != self.unit_id:
            raise ValidationError(_("The compliance assessment belongs to another unit."))
        if self.test_execution_id and (
            not self.owner_id or not holds(self.owner, self.test_execution.assessment, "executor")
        ):
            raise ValidationError(_("The collection owner must be the assessment executor."))


class CollectedExecutionEvidence(ValidatedRecord):
    collection = models.ForeignKey(ExecutionEvidenceCollection, on_delete=models.PROTECT)
    execution = models.ForeignKey("integrations.ReleaseExecution", on_delete=models.PROTECT)
    evidence = models.ForeignKey("compliance.EvidenceArtifact", on_delete=models.PROTECT)
    digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["collection", "execution"], name="execution_evidence_once")
        ]
