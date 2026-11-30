"""Institutional risk management and periodic internal reporting."""

import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.fields import MoneyField
from core.holders import holder_field
from core.holders import register as register_held
from core.models import TimeStampedUUIDModel
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints


def grc_upload(instance, filename):
    return f"grc/{instance.pk}/{uuid.uuid4()}{Path(filename).suffix.lower()}"


REPORT_KINDS = [
    ("RISKS", gettext_lazy("Organizational risk management")),
    ("PERFORMANCE", gettext_lazy("Compliance and performance")),
]
REPORT_CADENCES = [
    ("MONTHLY", gettext_lazy("Monthly")),
    ("QUARTERLY", gettext_lazy("Quarterly")),
    ("ANNUAL", gettext_lazy("Annual")),
]


class RiskManagementProgram(TimeStampedUUIDModel):
    code = models.CharField(
        max_length=40, unique=True, default="RISCOS-TI", verbose_name=gettext_lazy("Code")
    )
    name = models.CharField(
        max_length=220,
        default=gettext_lazy("Sectoral IT risk matrix (RISCOS-TI)"),
        verbose_name=gettext_lazy("Name"),
    )

    def __str__(self):
        from core.localization import builtin_record_name

        return builtin_record_name("risk_program", self.code, self.name) or self.name

    class Meta:
        verbose_name = gettext_lazy("Risk management program")
        verbose_name_plural = gettext_lazy("Risk management programs")


class RiskInstitutionalOrigin(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        related_name="institutional_origins",
        verbose_name=gettext_lazy("Risk"),
    )
    finding = models.ForeignKey(
        "compliance.ComplianceFinding",
        on_delete=models.PROTECT,
        related_name="institutional_origins",
        verbose_name=gettext_lazy("Finding"),
    )
    confirmed_at = models.DateTimeField(null=True, verbose_name=gettext_lazy("Confirmed at"))

    class Meta:
        verbose_name = gettext_lazy("Risk organizational origin")
        verbose_name_plural = gettext_lazy("Risk organizational origins")
        constraints = [
            models.UniqueConstraint(fields=["risk", "finding"], name="unique_institutional_risk_origin")
        ]


class RiskTreatmentReferral(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        related_name="referrals",
        verbose_name=gettext_lazy("Risk"),
    )
    authority = models.CharField(gettext_lazy("Addressee body"), max_length=220)
    reference = models.CharField(gettext_lazy("Protocol"), max_length=120)
    sent_on = models.DateField(gettext_lazy("Date of shipment"), default=timezone.localdate)
    expected_on = models.DateField(gettext_lazy("Expected return"))
    sent_document = models.FileField(gettext_lazy("Sent document (PDF)"), upload_to=grc_upload, blank=True)
    sent_document_name = models.CharField(
        max_length=255, blank=True, verbose_name=gettext_lazy("Sent document name")
    )
    sent_sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Sent sha256"))
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Recorded by")
    )
    treatment_snapshot = models.JSONField(
        default=dict, editable=False, verbose_name=gettext_lazy("Treatment snapshot")
    )
    treatment_hash = models.CharField(
        max_length=64, editable=False, verbose_name=gettext_lazy("Treatment hash")
    )
    outcome = models.CharField(
        max_length=12,
        default="PENDING",
        choices=[
            ("PENDING", gettext_lazy("Awaiting external return")),
            ("APPROVED", gettext_lazy("Approved")),
            ("RETURNED", gettext_lazy("Returned for adjustments")),
            ("REJECTED", gettext_lazy("Rejected")),
            ("SUPERSEDED", gettext_lazy("Replaced")),
        ],
        verbose_name=gettext_lazy("Result"),
    )
    decided_on = models.DateField(gettext_lazy("Date of decision"), null=True, blank=True)
    notes = models.TextField(gettext_lazy("Orientation received"), blank=True)
    # The return document; the sent one has its own fields above.
    document = models.FileField(gettext_lazy("Return document (PDF)"), upload_to=grc_upload, blank=True)
    document_name = models.CharField(
        max_length=255, blank=True, verbose_name=gettext_lazy("Return document name")
    )
    sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Return document SHA-256"))
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="recorded_risk_returns",
        verbose_name=gettext_lazy("Returned by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Risk treatment referral")
        verbose_name_plural = gettext_lazy("Risk treatment referrals")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.authority} · {self.reference}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.outcome != "PENDING":
                raise ValidationError(gettext("The registered return is immutable. Register new referral."))
            for field in (
                "risk_id",
                "authority",
                "reference",
                "sent_on",
                "sent_document",
                "sent_document_name",
                "sent_sha256",
                "treatment_hash",
                "treatment_snapshot",
                "recorded_by_id",
            ):
                if getattr(old, field) != getattr(self, field):
                    raise ValidationError(gettext("A sent referral can't be changed."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Preserve referral history."))


class RiskTreatmentActionQuerySet(models.QuerySet):
    def active(self):
        return self.filter(detached_at__isnull=True)


class RiskTreatmentAction(TimeStampedUUIDModel):
    objects = RiskTreatmentActionQuerySet.as_manager()

    risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        related_name="treatment_actions",
        verbose_name=gettext_lazy("Risk"),
    )
    task = models.OneToOneField(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="risk_treatment_action",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Task"),
    )
    finding_action = models.ForeignKey(
        "compliance.FindingAction",
        on_delete=models.PROTECT,
        related_name="risk_treatment_links",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Finding action"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )
    detached_at = models.DateTimeField(null=True, editable=False, verbose_name=gettext_lazy("Detached at"))
    # 5W2H beyond who, what and when, which the task or finding action carries (Metodologia 6.4.3;
    # ISO 31000 6.5.3: rationale, resources, performance measures).
    addresses = models.ForeignKey(
        "governance.RiskFactor",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="treatment_actions",
        verbose_name=gettext_lazy("Cause or consequence addressed"),
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Why"))
    approach = models.TextField(blank=True, verbose_name=gettext_lazy("How"))
    location = models.CharField(max_length=220, blank=True, verbose_name=gettext_lazy("Where"))
    deliverable = models.CharField(
        max_length=300, blank=True, verbose_name=gettext_lazy("Expected deliverable")
    )
    planned_cost = MoneyField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Planned cost")
    )
    actual_cost = MoneyField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Actual cost")
    )

    class Meta:
        verbose_name = gettext_lazy("Risk treatment action")
        verbose_name_plural = gettext_lazy("Risk treatment actions")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(task__isnull=False, finding_action__isnull=True)
                    | models.Q(task__isnull=True, finding_action__isnull=False)
                ),
                name="risk_treatment_one_execution_source",
            ),
            models.UniqueConstraint(
                fields=["risk", "finding_action"],
                condition=models.Q(finding_action__isnull=False, detached_at__isnull=True),
                name="uniq_risk_treatment_finding_action",
            ),
            models.CheckConstraint(
                condition=models.Q(detached_at__isnull=True) | models.Q(finding_action__isnull=False),
                name="risk_treatment_detachment_requires_finding",
            ),
        ]

    def clean(self) -> None:
        if self.addresses_id and self.addresses.risk_id != self.risk_id:
            raise ValidationError({"addresses": gettext("Choose a cause or consequence of this risk.")})

    def save(self, *args, **kwargs):
        if self.addresses_id:
            self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return str(self.display_title)

    @property
    def display_title(self):
        return self.finding_action.title if self.finding_action_id else self.task.display_title

    @property
    def assignee(self):
        return self.finding_action.owner if self.finding_action_id else self.task.assignee

    @property
    def assignee_label(self) -> str:
        """Who carries it out: the person, or the position or role a finding action is held by."""
        from core.holders import holder_label

        return (
            holder_label(self.finding_action, "owner")
            if self.finding_action_id
            else holder_label(self.task, "assignee")
        )

    def held_by(self, user) -> bool:
        from core.holders import holds

        return (
            holds(user, self.finding_action, "owner")
            if self.finding_action_id
            else holds(user, self.task, "assignee")
        )

    @property
    def due_date(self):
        return self.finding_action.due_date if self.finding_action_id else self.task.due_date

    @property
    def status(self):
        if not self.finding_action_id:
            return self.task.status
        return {"OPEN": "TODO", "COMPLETED": "DONE"}.get(
            self.finding_action.status, self.finding_action.status
        )

    @property
    def is_terminal(self):
        return self.status in {"DONE", "CANCELLED"}

    def get_status_display(self):
        source = self.finding_action if self.finding_action_id else self.task
        return source.get_status_display()


class ContingencyStatus(models.TextChoices):
    READY = "READY", gettext_lazy("Ready")
    ACTIVATED = "ACTIVATED", gettext_lazy("Activated")
    CLOSED = "CLOSED", pgettext_lazy("contingency status", "Closed")


class RiskContingencyPlan(TimeStampedUUIDModel):
    """What to do once the risk event happens, with the resources reserved for it (Metodologia 6.4.4).

    ISO 31000 6.5.3 counts contingencies among the resources of a treatment plan; a business continuity
    plan (ISO 22301) can carry the recovery itself.
    """

    risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        related_name="contingency_plans",
        verbose_name=gettext_lazy("Risk"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    trigger = models.TextField(verbose_name=gettext_lazy("Activation trigger"))
    actions = models.TextField(
        verbose_name=gettext_lazy("Actions (what, who, where, how)"),
        help_text=gettext_lazy("Describe each action with its owner, place, method and timing (5W2H)."),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risk_contingency_plans",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    reserved_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Reserved resources"),
    )
    used_amount = MoneyField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Resources used")
    )
    continuity_plan = models.ForeignKey(
        "governance.ContinuityPlan",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risk_contingencies",
        verbose_name=gettext_lazy("Business continuity plan"),
    )
    status = models.CharField(
        max_length=10,
        choices=ContingencyStatus.choices,
        default=ContingencyStatus.READY,
        verbose_name=gettext_lazy("Status"),
    )
    activated_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Activated at")
    )
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="activated_risk_contingencies",
        verbose_name=gettext_lazy("Activated by"),
    )
    activation_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Activation notes"))

    class Meta:
        verbose_name = gettext_lazy("Risk contingency plan")
        verbose_name_plural = gettext_lazy("Risk contingency plans")
        ordering = ["risk", "title"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(owner__isnull=False) | models.Q(owner_holder__isnull=False),
                name="risk_contingency_owner_or_holder",
            )
        ]

    def clean(self) -> None:
        if not self.owner_id and not self.owner_holder_id:
            raise ValidationError({"owner": gettext("This field is required.")})
        if self.continuity_plan_id and self.risk_id and self.continuity_plan.unit_id != self.risk.unit_id:
            raise ValidationError(
                {"continuity_plan": gettext("The continuity plan must belong to the risk unit.")}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.title


class ActionReviewOutcome(models.TextChoices):
    DELIVERED = "DELIVERED", gettext_lazy("Delivered")
    NOT_DELIVERED = "NOT_DELIVERED", gettext_lazy("Not delivered")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In progress")
    NEEDS_COMPLEMENT = "NEEDS_COMPLEMENT", gettext_lazy("Needs complement")


class RiskActionReview(TimeStampedUUIDModel):
    """The second line's periodic check of a treatment action (Metodologia 6.4.10; ISO 31000 6.6).

    Immutable: a later period, or a renegotiated deadline, is a new review.
    """

    action = models.ForeignKey(
        RiskTreatmentAction,
        on_delete=models.PROTECT,
        related_name="reviews",
        verbose_name=gettext_lazy("Treatment action"),
    )
    period_end = models.DateField(verbose_name=gettext_lazy("End of the period reviewed"))
    outcome = models.CharField(
        max_length=16, choices=ActionReviewOutcome.choices, verbose_name=gettext_lazy("Result")
    )
    evidence = models.FileField(upload_to=grc_upload, blank=True, verbose_name=gettext_lazy("Evidence"))
    evidence_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Evidence name"))
    evidence_sha256 = models.CharField(
        max_length=64, blank=True, verbose_name=gettext_lazy("Evidence SHA-256")
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    process_reference = models.CharField(
        max_length=120,
        blank=True,
        verbose_name=gettext_lazy("Administrative process"),
        help_text=gettext_lazy("Number of the electronic process (e.g. SEI) holding the deliverable."),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    complement_required = models.TextField(blank=True, verbose_name=gettext_lazy("Complement required"))
    new_due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Renegotiated deadline"))
    actual_cost = MoneyField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Actual cost so far"),
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="risk_action_reviews",
        verbose_name=gettext_lazy("Reviewed by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Treatment action review")
        verbose_name_plural = gettext_lazy("Treatment action reviews")
        ordering = ["-period_end", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["action", "period_end"],
                condition=models.Q(new_due_date__isnull=True),
                name="uniq_risk_action_review_period",
            )
        ]

    def clean(self) -> None:
        has_evidence = bool(self.evidence or self.evidence_url)
        if self.outcome == ActionReviewOutcome.DELIVERED and not has_evidence:
            raise ValidationError({"evidence": gettext("A delivered action needs its evidence.")})
        if self.outcome == ActionReviewOutcome.NEEDS_COMPLEMENT and not self.complement_required.strip():
            raise ValidationError({"complement_required": gettext("Say what the deliverable still lacks.")})
        if self.new_due_date:
            if self.outcome not in {ActionReviewOutcome.NOT_DELIVERED, ActionReviewOutcome.NEEDS_COMPLEMENT}:
                raise ValidationError(
                    {
                        "new_due_date": gettext(
                            "Only an undelivered or incomplete action has its deadline renegotiated."
                        )
                    }
                )
            if self.new_due_date <= timezone.localdate():
                raise ValidationError(
                    {"new_due_date": gettext("The renegotiated deadline must be in the future.")}
                )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Action reviews are kept as recorded."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Action reviews are kept as recorded."))

    def __str__(self) -> str:
        return f"{self.action} — {self.get_outcome_display()}"


class GRCReportProfile(TimeStampedUUIDModel):
    program = models.ForeignKey(
        RiskManagementProgram,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="report_profiles",
        verbose_name=gettext_lazy("Program"),
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Unit"),
    )
    kind = models.CharField(
        max_length=16,
        choices=REPORT_KINDS,
        default="RISKS",
        verbose_name=gettext_lazy("List"),
    )
    name = models.CharField(gettext_lazy("Template name"), max_length=220)
    cadence = models.CharField(
        gettext_lazy("Frequency"),
        max_length=12,
        choices=REPORT_CADENCES,
        default="QUARTERLY",
    )
    recipients = models.CharField(gettext_lazy("Organizational addressees"), max_length=500)
    columns = models.JSONField(default=list, verbose_name=gettext_lazy("Columns"))
    filters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Filters"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Owner")
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = gettext_lazy("Grc report profile")
        verbose_name_plural = gettext_lazy("Grc report profiles")


class GRCReport(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("version_series",)
    semver_origin = "predecessor"
    version_series = models.UUIDField(default=uuid.uuid4, editable=False)

    program = models.ForeignKey(
        RiskManagementProgram,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reports",
        verbose_name=gettext_lazy("Program"),
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Unit"),
    )
    profile = models.ForeignKey(
        GRCReportProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Profile"),
    )
    kind = models.CharField(
        max_length=16,
        choices=GRCReportProfile._meta.get_field("kind").choices,
        default="RISKS",
        verbose_name=gettext_lazy("List"),
    )
    cadence = models.CharField(
        max_length=12,
        choices=GRCReportProfile._meta.get_field("cadence").choices,
        default="QUARTERLY",
        verbose_name=gettext_lazy("Cadence"),
    )
    period_start = models.DateField(gettext_lazy("Start of period"))
    period_end = models.DateField(gettext_lazy("End of period"))
    as_of = models.DateField(gettext_lazy("Reference date"), default=timezone.localdate)
    due_date = models.DateField(gettext_lazy("Preparation period"))
    recipients = models.CharField(gettext_lazy("Addressees"), max_length=500)
    columns = models.JSONField(default=list, verbose_name=gettext_lazy("Columns"))
    filters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Filters"))
    layout = models.CharField(
        max_length=12,
        choices=[
            ("AUTO", gettext_lazy("Automatic")),
            ("TABLE", gettext_lazy("Landscape table")),
            ("CARDS", gettext_lazy("Fact sheets")),
        ],
        default="AUTO",
        verbose_name=gettext_lazy("Layout"),
    )
    state = models.CharField(
        max_length=12,
        choices=[
            ("DRAFT", gettext_lazy("Draft")),
            ("REVIEW", gettext_lazy("In review")),
            ("RETURNED", gettext_lazy("Returned")),
            ("VALIDATED", gettext_lazy("Validated")),
        ],
        default="DRAFT",
        verbose_name=gettext_lazy("Status"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="grc_reports",
        verbose_name=gettext_lazy("Created by"),
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="grc_report_reviews",
        verbose_name=gettext_lazy("Reviewer"),
    )
    review_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Review notes"))
    snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Snapshot")
    )
    content_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Content hash")
    )
    validated_at = models.DateTimeField(null=True, editable=False, verbose_name=gettext_lazy("Validated at"))
    predecessor = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Predecessor")
    )
    version = models.PositiveIntegerField(default=1, verbose_name=gettext_lazy("Version"))
    csv_file = models.FileField(upload_to=grc_upload, blank=True, verbose_name=gettext_lazy("Csv file"))
    pdf_file = models.FileField(upload_to=grc_upload, blank=True, verbose_name=gettext_lazy("Pdf file"))
    generation_state = models.CharField(
        max_length=12, default="PENDING", verbose_name=gettext_lazy("Generation state")
    )
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))
    file_hashes = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("File hashes"))

    # The governance body's deliberation on a validated risk report (Metodologia 6.4.8): the returned
    # correspondence carrying it.
    homologation = models.OneToOneField(
        "governance.GRCReportCorrespondence",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="homologated_report",
        verbose_name=gettext_lazy("Homologation"),
    )
    homologated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="homologated_grc_reports",
        verbose_name=gettext_lazy("Homologation recorded by"),
    )
    homologated_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Homologation recorded at")
    )

    class Meta:
        verbose_name = gettext_lazy("Grc report")
        verbose_name_plural = gettext_lazy("Grc reports")
        ordering = ["-period_end", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["profile", "period_start", "version"], name="unique_scheduled_grc_report"
            )
        ] + semver_constraints("grcreport", ["version_series"])

    def __str__(self):
        from core.localization import format_date

        return f"{self.get_kind_display()} {format_date(self.period_start)}–{format_date(self.period_end)}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.state in {"REVIEW", "VALIDATED"}:
                fields = (
                    "program_id",
                    "profile_id",
                    "predecessor_id",
                    "due_date",
                    "unit_id",
                    "kind",
                    "cadence",
                    "period_start",
                    "period_end",
                    "as_of",
                    "recipients",
                    "columns",
                    "filters",
                    "layout",
                    "snapshot",
                    "content_hash",
                    "created_by_id",
                    "version",
                    # A report still in review may be handed to another reviewer (reassign_report).
                    *(("reviewer_id",) if old.state == "VALIDATED" else ()),
                )
                if any(getattr(old, f) != getattr(self, f) for f in fields):
                    raise ValidationError(
                        gettext("The submitted content is immutable; return or create new version.")
                    )
            if old.state == "VALIDATED" and any(
                getattr(old, field) != getattr(self, field)
                for field in ("state", "review_notes", "validated_at")
            ):
                raise ValidationError(gettext("Validated report is immutable."))
            if old.homologation_id and any(
                getattr(old, field) != getattr(self, field)
                for field in ("homologation_id", "homologated_by_id", "homologated_at")
            ):
                raise ValidationError(gettext("A recorded homologation is kept as it was."))
            if old.generation_state == "READY" and any(
                getattr(old, field) != getattr(self, field)
                for field in ("pdf_file", "csv_file", "file_hashes", "generation_state")
            ):
                raise ValidationError(gettext("Validated files are immutable; create new version."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Preserve report history."))

    def prepare_semver(self, using=None, *, allocate=False):
        if self.predecessor_id:
            self.version_series = self.predecessor.version_series
        return super().prepare_semver(using, allocate=allocate)


class GRCReportCorrespondence(TimeStampedUUIDModel):
    report = models.ForeignKey(
        GRCReport,
        on_delete=models.PROTECT,
        related_name="correspondence",
        verbose_name=gettext_lazy("Report"),
    )
    direction = models.CharField(
        max_length=8,
        choices=[("SENT", gettext_lazy("Upload")), ("RECEIVED", gettext_lazy("Return"))],
        verbose_name=gettext_lazy("Target direction"),
    )
    authority = models.CharField(pgettext_lazy("correspondence authority", "Order"), max_length=220)
    reference = models.CharField(gettext_lazy("Protocol"), max_length=120)
    occurred_on = models.DateField(gettext_lazy("Date"), default=timezone.localdate)
    notes = models.TextField(gettext_lazy("Guidelines"), blank=True)
    document = models.FileField(upload_to=grc_upload, blank=True, verbose_name=gettext_lazy("Document"))
    sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Sha256"))
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Recorded by")
    )
    task = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Task")
    )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Registered correspondence is unchangeable."))
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Grc report correspondence")
        verbose_name_plural = gettext_lazy("Grc report correspondences")


register_held(RiskContingencyPlan, "owner", ~models.Q(status=ContingencyStatus.CLOSED))
