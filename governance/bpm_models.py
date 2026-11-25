"""Process improvement coordination; delivery remains in the owning modules."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from governance.release_models import ValidatedRecord


class ProcessCycle(ValidatedRecord):
    class State(models.TextChoices):
        ANALYZE = "ANALYZE", _("Analyze AS IS")
        DESIGN = "DESIGN", _("Design TO BE")
        IMPLEMENT = "IMPLEMENT", _("Implement")
        MEASURE = "MEASURE", _("Measure results")
        CLOSED = "CLOSED", _("Reviewed")
        DEFERRED = "DEFERRED", _("Deferred")
        CANCELLED = "CANCELLED", _("Cancelled")

    class Priority(models.TextChoices):
        NORMAL = "NORMAL", _("Normal")
        HIGH = "HIGH", _("High")
        CRITICAL = "CRITICAL", _("Critical")

    priority = models.CharField(
        _("Improvement priority"), max_length=8, choices=Priority.choices, default=Priority.NORMAL
    )
    priority_reason = models.TextField(_("Priority rationale and strategic contribution"), blank=True)
    value_stream = models.ForeignKey(
        "governance.ValueStream",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=_("Value stream"),
    )
    origin_measurement = models.ForeignKey(
        "governance.IndicatorMeasurement",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="triggered_process_cycles",
    )
    origin_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, related_name="bpm_cycles")
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="process_cycles"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_process_cycles"
    )
    title = models.CharField(_("Improvement"), max_length=220)
    problem = models.TextField(_("Problem or opportunity"))
    expected_outcome = models.TextField(_("Expected outcome"))
    analysis = models.TextField(_("Bottlenecks, causes and evidence"), blank=True)
    baseline_evidence = models.TextField(_("Baseline performance or measurement gaps"), blank=True)
    due_date = models.DateField(_("Target date"))
    state = models.CharField(max_length=12, choices=State.choices, default=State.ANALYZE, editable=False)
    # A simplified edit (bpm.steps_draft): the owner publishes a list of steps without review or analysis.
    light = models.BooleanField(_("Simplified edit"), default=False, editable=False)
    resume_state = models.CharField(max_length=12, blank=True, editable=False)
    version = models.PositiveIntegerField(default=1, editable=False)
    baseline = models.ForeignKey(
        "governance.ProcessModelRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="baseline_cycles",
        editable=False,
    )
    selected = models.ForeignKey(
        "governance.ProcessModelRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="selected_cycles",
        editable=False,
    )
    previous_cycle = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="followup", editable=False
    )
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator", on_delete=models.PROTECT, null=True, blank=True
    )
    target_value = models.DecimalField(
        _("Target value"), max_digits=20, decimal_places=4, null=True, blank=True
    )
    measurement = models.ForeignKey(
        "governance.IndicatorMeasurement", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    outcome = models.CharField(
        max_length=12,
        blank=True,
        editable=False,
        choices=[
            ("EFFECTIVE", _("Effective")),
            ("PARTIAL", _("Partially effective")),
            ("INEFFECTIVE", _("Ineffective")),
        ],
    )
    verification = models.TextField(blank=True, editable=False)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_process_cycles",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, editable=False)
    scope_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    approval_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    participants = models.ManyToManyField(
        "governance.ITProcess", blank=True, related_name="participating_bpm_cycles"
    )

    class Meta:
        ordering = ["-created_at", "pk"]

    @property
    def is_overdue(self):
        return bool(
            self.due_date
            and self.state in {"ANALYZE", "DESIGN", "IMPLEMENT", "MEASURE"}
            and self.due_date < timezone.localdate()
        )

    def __str__(self):
        return self.title

    def clean(self):
        if self.previous_cycle_id and self.previous_cycle.process_id != self.process_id:
            raise ValidationError(_("The source model belongs to another process."))
        if self.priority != self.Priority.NORMAL and not self.priority_reason.strip():
            raise ValidationError(
                {"priority_reason": _("Explain the urgency and strategic contribution of this priority.")}
            )
        previous = type(self).objects.filter(pk=self.pk).first() if not self._state.adding else None
        if (
            self.value_stream_id
            and (previous is None or previous.value_stream_id != self.value_stream_id)
            and not self.value_stream.processes.filter(pk=self.process_id).exists()
        ):
            raise ValidationError({"value_stream": _("Select a value stream linked to this process.")})
        if self.origin_measurement_id and (
            self.origin_measurement.state != "APPROVED"
            or self.origin_measurement.indicator.process_id != self.process_id
        ):
            raise ValidationError(_("Use an approved measurement of this process as the origin."))
        if (
            self.origin_measurement_id
            and self.indicator_id != self.origin_measurement.indicator_id
            and (previous is None or self.indicator_id != previous.indicator_id)
        ):
            raise ValidationError(
                _("Keep the origin indicator when starting an improvement from a measurement.")
            )
        process_key = self.origin_snapshot.get("process_key")
        if (
            previous is None  # the process may later stop listing the workflow; the origin stays
            and self.origin_snapshot.get("kind") == "operational"
            and self.process_id
            and process_key not in self.process.workflow_keys
            and process_key != f"itprocess:{self.process_id}"
        ):
            raise ValidationError(_("Use a workflow that supports this process as the origin."))
        if previous:
            if (
                previous.origin_measurement_id != self.origin_measurement_id
                or previous.origin_snapshot != self.origin_snapshot
            ):
                raise ValidationError(_("Preserve the improvement's original measurement evidence."))
        if (
            self.process_id
            and self.process.unit_id != self.unit_id
            and (
                previous is None
                or previous.unit_id != self.unit_id
                or self.state
                in {self.State.ANALYZE, self.State.DESIGN, self.State.IMPLEMENT, self.State.DEFERRED}
            )
        ):
            raise ValidationError(_("Use the unit responsible for the process."))
        if self.indicator_id and self.indicator.unit_id != self.unit_id:
            raise ValidationError(_("Select an indicator in this unit."))
        if (self.indicator_id is None) != (self.target_value is None):
            raise ValidationError(
                _("Select both an indicator and its target, or describe qualitative acceptance.")
            )


class ProcessModelRevision(BusinessVersionMixin, ValidatedRecord):
    semver = version_field()
    semver_scope = ("version_process_id",)
    semver_origin = "parent"
    version_process = models.ForeignKey(
        "governance.ITProcess",
        on_delete=models.PROTECT,
        editable=False,
        related_name="semantic_model_revisions",
    )

    cycle = models.ForeignKey(ProcessCycle, on_delete=models.PROTECT, related_name="revisions")
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="successors"
    )
    purpose = models.CharField(max_length=5, choices=[("AS_IS", _("AS IS")), ("TO_BE", _("TO BE"))])
    title = models.CharField(_("Model name"), max_length=220)
    xml = models.TextField()
    digest = models.CharField(max_length=64, editable=False)
    version = models.PositiveIntegerField(default=1, editable=False)
    state = models.CharField(
        max_length=10,
        default="DRAFT",
        editable=False,
        choices=[("DRAFT", _("Draft")), ("REVIEW", _("Awaiting review")), ("APPROVED", _("Approved"))],
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_process_models"
    )
    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="edited_process_models"
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_process_models",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_process_models",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    evidence = models.TextField(blank=True)
    solution = models.ForeignKey(
        "governance.PlanningSolutionOption", on_delete=models.PROTECT, null=True, blank=True
    )

    class Meta:
        constraints = semver_constraints("bpm", ["version_process"])
        ordering = ["-created_at", "pk"]

    def __str__(self):
        return self.title

    def clean(self):
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).first()
            if old and old.state == "APPROVED":
                raise ValidationError(_("Approved models are immutable. Create a new revision."))
        if self.parent_id and self.cycle_id and self.parent.cycle.process_id != self.cycle.process_id:
            raise ValidationError(_("The source model belongs to another process."))

    def prepare_semver(self, using=None, *, allocate=False):
        if self.cycle_id:
            self.version_process_id = self.cycle.process_id
        return super().prepare_semver(using, allocate=allocate)


# Explicit foreign keys preserve domain ownership and referential integrity.
BPM_TARGETS = {
    "improvement": "governance.ServiceImprovement",
    "task": "work.Task",
    "project": "work.Project",
    "program": "work.Program",
    "demand": "governance.PlanningDemand",
    "change": "governance.ChangeAssessment",
    "stage": "governance.ReleaseStage",
    "transition": "governance.ArchitectureTransition",
    "handover": "governance.PlanningOperationalHandover",
    "risk": "governance.GovernanceRisk",
    "control": "compliance.ProgramControl",
    "continuity": "governance.ContinuityPlan",
    "contract": "governance.Contract",
    "practice": "governance.ProcessPractice",
}


class ProcessDelivery(ValidatedRecord):
    class ReadinessArea(models.TextChoices):
        PROCEDURE = "PROCEDURE", _("Procedures and documentation")
        TRAINING = "TRAINING", _("Training and communication")
        RULES = "RULES", _("Responsibilities, rules and service levels")
        TECHNOLOGY = "TECHNOLOGY", _("Technology and resources")

    readiness_area = models.CharField(
        _("Operational readiness area"), max_length=12, choices=ReadinessArea.choices, blank=True, default=""
    )
    cycle = models.ForeignKey(ProcessCycle, on_delete=models.PROTECT, related_name="deliveries")
    kind = models.CharField(max_length=16, choices=[(key, key) for key in BPM_TARGETS])
    key = models.CharField(max_length=100)
    required = models.BooleanField(default=True)
    reason = models.TextField(_("Reason"))
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    # A pending referral waits for this person to create, link or decline its destination.
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bpm_referrals",
        verbose_name=_("Destination manager"),
    )
    title = models.CharField(_("Initiative name"), max_length=220, blank=True)
    for _name, _model in BPM_TARGETS.items():
        locals()[_name] = models.ForeignKey(
            _model, on_delete=models.PROTECT, null=True, blank=True, related_name="bpm_deliveries"
        )
    del _name, _model

    class Meta:
        constraints = [models.UniqueConstraint(fields=["cycle", "key"], name="unique_bpm_referral")]
        ordering = ["created_at", "pk"]

    @property
    def target(self):
        return getattr(self, self.kind)

    def clean(self):
        if self.readiness_area and self.kind not in {
            "task",
            "project",
            "change",
            "stage",
            "transition",
            "handover",
            "improvement",
        }:
            raise ValidationError(_("Operational readiness must be supported by delivery work."))
        populated = [name for name in BPM_TARGETS if getattr(self, f"{name}_id")]
        if populated and populated != [self.kind]:
            raise ValidationError(_("Select exactly one destination matching the referral type."))


class ProcessBaselineAdoption(ValidatedRecord):
    process = models.ForeignKey(
        "governance.ITProcess", on_delete=models.PROTECT, related_name="bpm_baselines"
    )
    revision = models.OneToOneField(ProcessModelRevision, on_delete=models.PROTECT, related_name="adoption")
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    evidence = models.TextField()
    delivery_snapshot = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at", "pk"]

    def clean(self):
        if not self._state.adding:
            raise ValidationError(_("Preserve baseline adoption history."))
        if self.revision_id and (
            self.revision.state != "APPROVED" or self.revision.cycle.process_id != self.process_id
        ):
            raise ValidationError(_("Adopt an approved model of this process."))


class ProcessElementReference(ValidatedRecord):
    revision = models.ForeignKey(
        ProcessModelRevision, on_delete=models.PROTECT, related_name="element_references"
    )
    element_id = models.CharField(max_length=255)
    delivery = models.ForeignKey(ProcessDelivery, on_delete=models.PROTECT, related_name="element_references")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "element_id", "delivery"], name="unique_bpmn_element_reference"
            )
        ]

    def clean(self):
        if (
            self.revision_id
            and self.delivery_id
            and (self.revision.state != "DRAFT" or self.revision.cycle_id != self.delivery.cycle_id)
        ):
            raise ValidationError(_("Link an element of a draft model to this cycle's context."))
