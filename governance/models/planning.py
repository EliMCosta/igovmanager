from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import reduce
from operator import or_
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import Truncator, slugify
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.fields import MoneyField
from core.localization import format_date
from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from governance import performance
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
from governance.models.common import (
    GuidingDocumentKind,
    GuidingDocumentRevisionState,
    IndicatorManagementLevel,
    MeasurementResult,
    MeasurementState,
)
from governance.models.contracts import Contract
from governance.models.strategy import GovernanceBody, ICTStrategicObjective, ObjectiveStatus
from governance.performance import evaluate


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


class KeyResultAmbition(models.TextChoices):
    COMMITTED = "COMMITTED", gettext_lazy("Committed (100%)")
    ASPIRATIONAL = "ASPIRATIONAL", gettext_lazy("Aspirational (70%)")


class ICTPlanKind(models.TextChoices):
    STRATEGIC = "STRATEGIC", gettext_lazy("IT strategic plan")
    TACTICAL = "TACTICAL", gettext_lazy("IT tactical plan")
    CONSOLIDATED = "CONSOLIDATED", gettext_lazy("consolidated strategic/tactical IT plan")


class PlanningTemplate(TimeStampedUUIDModel):
    require_solution_appraisal = models.BooleanField(
        gettext_lazy("Require a documented solution choice"), default=True, editable=False
    )
    require_resource_envelopes = models.BooleanField(
        gettext_lazy("Require annual budget and capacity limits"), default=False
    )
    code = models.CharField(max_length=40, unique=True, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    is_default = models.BooleanField(default=False, verbose_name=gettext_lazy("Is default"))
    minimum_tactical_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Minimum tactical plan months")
    )
    minimum_strategic_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Minimum strategic plan months")
    )
    maximum_strategic_months = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None, verbose_name=gettext_lazy("Maximum strategic plan months")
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
        if self.minimum_tactical_months is not None and not self.minimum_tactical_months:
            raise ValidationError(
                {"minimum_tactical_months": gettext("The minimum duration shall be positive.")}
            )
        if self.minimum_strategic_months is not None and not self.minimum_strategic_months:
            raise ValidationError(
                {"minimum_strategic_months": gettext("The minimum duration shall be positive.")}
            )
        if (
            self.minimum_strategic_months
            and self.maximum_strategic_months is not None
            and self.maximum_strategic_months < self.minimum_strategic_months
        ):
            raise ValidationError(
                {
                    "maximum_strategic_months": gettext(
                        "The maximum duration cannot be shorter than the minimum."
                    )
                }
            )
        if not self.maximum_review_interval_months:
            raise ValidationError(
                {"maximum_review_interval_months": gettext("The review interval should be positive.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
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
        default=PlanningMode.SEPARATE,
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
    monitoring_due_days = models.PositiveSmallIntegerField(
        default=15,
        validators=[MaxValueValidator(120)],
        verbose_name=gettext_lazy("Days to report after each period"),
        help_text=gettext_lazy("The monitoring report of each period is due this many days after it ends."),
    )
    deliberation_due_days = models.PositiveSmallIntegerField(
        default=15,
        validators=[MaxValueValidator(120)],
        verbose_name=gettext_lazy("Days to deliberate after submission"),
        help_text=gettext_lazy(
            "Work plan, needs inventory and plan draft deliberations are due this many days after submission."
        ),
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

    def team_editable(self) -> bool:
        """The team changes only while the work plan of the open review is in preparation."""
        foundation = (
            self.foundation_revisions.exclude(state=PlanningFoundationState.READY)
            .order_by("-revision")
            .first()
            or self.current_foundation
        )
        return foundation is None or foundation.state in {
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_RETURNED,
        }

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
        if not self.cycle.team_editable():
            previous = type(self).objects.filter(pk=self.pk).first() if self.pk else None
            document_fields = ("user_id", "role", "unit_id", "active", "visibility")
            if previous is None or any(
                getattr(previous, field) != getattr(self, field) for field in document_fields
            ):
                raise ValidationError(gettext("The team can only change during the preparation of a review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if not self.cycle.team_editable():
            raise ValidationError(gettext("The team can only change during the preparation of a review."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · {self.user} · {self.get_role_display()}"


class PlanningFoundationState(models.TextChoices):
    PREPARATION_DRAFT = "PREPARATION_DRAFT", gettext_lazy("Preparation draft")
    PREPARATION_REVIEW = "PREPARATION_REVIEW", gettext_lazy("Work plan in deliberation")
    PREPARATION_RETURNED = "PREPARATION_RETURNED", gettext_lazy("Returned work plan")
    DIAGNOSIS_DRAFT = "DIAGNOSIS_DRAFT", gettext_lazy("Diagnosis in preparation")
    INVENTORY_REVIEW = "INVENTORY_REVIEW", gettext_lazy("Inventory in deliberation")
    INVENTORY_RETURNED = "INVENTORY_RETURNED", gettext_lazy("Returned inventory")
    READY = "READY", gettext_lazy("Approved basis")


class PlanningFoundationRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("cycle_id",)
    semver_origin = "predecessor"

    PREPARATION_FIELDS = (
        "ict_mission",
        "ict_vision",
        "value_chain",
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
    ict_mission = models.TextField(blank=True, verbose_name=gettext_lazy("IT mission"))
    ict_vision = models.TextField(blank=True, verbose_name=gettext_lazy("IT vision"))
    value_chain = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational value chain and how IT services support each link."),
        verbose_name=gettext_lazy("Value chain"),
    )
    methodology = models.TextField(verbose_name=gettext_lazy("Methodology"))
    organizational_strategies = models.TextField(verbose_name=gettext_lazy("Organizational strategies"))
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
    ict_organization = models.TextField(blank=True, verbose_name=gettext_lazy("IT organization and capacity"))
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
        ] + semver_constraints("foundation", ["cycle"])

    def clean(self) -> None:
        if self.work_end and self.work_start and self.work_end < self.work_start:
            raise ValidationError({"work_end": gettext("The task finish cannot precede its start.")})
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
            raise ValidationError(gettext("Approved bases cannot be deleted."))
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
            raise ValidationError(gettext("The preparation has already been approved and cannot be deleted."))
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

    def clean(self) -> None:
        self.code = self.code.strip().upper()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not getattr(self, "_cloned", False):  # rows copied by _clone_row keep their accepted values
            self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningGuidingDocument(PlanningFoundationContent):
    """Exact approved institutional-plan revision selected as planning context."""

    document_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        related_name="planning_sources",
        verbose_name=gettext_lazy("Review of the organizational document"),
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
        from governance.models import GuidingDocument

        if not self.document_revision_id:
            return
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
        # A plan approved for a later validity may ground the cycle; an expired one may not.
        if not revision.effective_from or (
            revision.effective_to and revision.effective_to < timezone.localdate()
        ):
            raise ValidationError({"document_revision": gettext("The organizational plan must be in place.")})
        if (
            self.foundation_id
            and revision.document.unit_id
            and self.foundation.cycle.scope == PlanningScope.SELECTED_UNITS
            and not self.foundation.cycle.covered_units.filter(pk=revision.document.unit_id).exists()
        ):
            raise ValidationError({"document_revision": gettext("The unit must be covered by the cycle.")})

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

    def clean(self) -> None:
        self.code = self.code.strip().upper()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not getattr(self, "_cloned", False):  # rows copied by _clone_row keep their accepted values
            self.full_clean()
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

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {Truncator(self.description).chars(80)}"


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

    def clean(self) -> None:
        if not self.foundation_id or not self.template_section_id:
            return
        if (
            self.template_section.template_id != self.foundation.cycle.template_id
            or self.template_section.phase
            not in {FoundationItemPhase.PREPARATION, FoundationItemPhase.DIAGNOSIS}
        ):
            raise ValidationError(
                {"template_section": gettext("The section does not apply to this type of plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.content_phase = (
            FoundationItemPhase.DIAGNOSIS
            if self.template_section.phase == "DIAGNOSIS"
            else FoundationItemPhase.PREPARATION
        )
        if not getattr(self, "_cloned", False):  # rows copied by _clone_row keep their accepted values
            self.full_clean()
        super().save(*args, **kwargs)


class PlanningStakeholderCategory(models.TextChoices):
    GOVERNANCE = "GOVERNANCE", gettext_lazy("Senior management and governance bodies")
    BUSINESS = "BUSINESS", gettext_lazy("Business areas")
    IT = "IT", gettext_lazy("IT teams")
    CITIZEN = "CITIZEN", gettext_lazy("Citizens and service users")
    OVERSIGHT = "OVERSIGHT", gettext_lazy("Oversight and control bodies")
    PARTNER = "PARTNER", gettext_lazy("Suppliers and partners")
    OTHER = "OTHER", gettext_lazy("Other")


class PlanningStakeholderLevel(models.TextChoices):
    LOW = "LOW", gettext_lazy("Low")
    MEDIUM = "MEDIUM", gettext_lazy("Medium")
    HIGH = "HIGH", gettext_lazy("High")


class PlanningStakeholder(PlanningFoundationContent):
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    category = models.CharField(
        max_length=12, choices=PlanningStakeholderCategory.choices, verbose_name=gettext_lazy("Category")
    )
    influence = models.CharField(
        max_length=8,
        choices=PlanningStakeholderLevel.choices,
        default=PlanningStakeholderLevel.MEDIUM,
        verbose_name=gettext_lazy("Influence"),
    )
    interest = models.CharField(
        max_length=8,
        choices=PlanningStakeholderLevel.choices,
        default=PlanningStakeholderLevel.MEDIUM,
        verbose_name=gettext_lazy("Interest"),
    )
    expectations = models.TextField(verbose_name=gettext_lazy("Expectations and needs"))
    engagement = models.TextField(blank=True, verbose_name=gettext_lazy("Engagement strategy"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning stakeholder")
        verbose_name_plural = gettext_lazy("Planning stakeholders")

    def __str__(self) -> str:
        return self.name


def _maturity_field(label):
    return models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("5"))],
        verbose_name=label,
    )


class PlanningMaturityAssessment(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    dimension = models.CharField(max_length=220, verbose_name=gettext_lazy("Dimension"))
    framework = models.CharField(
        max_length=160,
        blank=True,
        help_text=gettext_lazy("Market framework or regulatory reference used in the assessment."),
        verbose_name=gettext_lazy("Reference framework"),
    )
    compliance_program = models.ForeignKey(
        "compliance.ComplianceProgram",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_maturity_assessments",
        help_text=gettext_lazy(
            "Empty levels are filled with the average maturity of the program's controls."
        ),
        verbose_name=gettext_lazy("Compliance program"),
    )
    current_level = _maturity_field(gettext_lazy("Current maturity"))
    target_level = _maturity_field(gettext_lazy("Target maturity"))
    assessed_on = models.DateField(verbose_name=gettext_lazy("Assessed on"))
    evidence = models.TextField(blank=True, verbose_name=gettext_lazy("Findings and evidence"))

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning maturity assessment")
        verbose_name_plural = gettext_lazy("Planning maturity assessments")

    @staticmethod
    def program_levels(program) -> dict[str, Decimal]:
        """Average control maturity of a compliance program, keyed by level field."""
        if program is None:
            return {}
        from compliance.services.dashboard import compliance_posture

        maturity = compliance_posture([program])["maturity"]
        return {
            field: Decimal(str(maturity[key])).quantize(Decimal("0.1"), ROUND_HALF_UP)
            for field, key in (("current_level", "current"), ("target_level", "target"))
            if maturity[key] is not None
        }

    def clean(self) -> None:
        # Filled on entry (forms here, the API serializer), not in save(): clones and later saves keep
        # deliberate blanks, so a cloned diagnosis hashes like its predecessor.
        program = self.compliance_program if self.compliance_program_id else None
        for field, value in self.program_levels(program).items():
            if getattr(self, field) is None:
                setattr(self, field, value)
        if self.current_level is None:
            raise ValidationError({"current_level": gettext("Record the current maturity level.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.current_level is None:
            raise ValidationError({"current_level": gettext("Record the current maturity level.")})
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.dimension


class PlanningCapabilityCondition(models.TextChoices):
    ADEQUATE = "ADEQUATE", gettext_lazy("Adequate")
    IMPROVEMENT = "IMPROVEMENT", gettext_lazy("Needs improvement")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class PlanningCapabilityCategory(models.TextChoices):
    DIGITAL_SERVICES = "DIGITAL_SERVICES", gettext_lazy("Digital services and business solutions")
    SECURITY = "SECURITY", gettext_lazy("Information security, privacy and continuity")
    INFRASTRUCTURE = "INFRASTRUCTURE", gettext_lazy("Infrastructure, platforms and operations")
    DATA = "DATA", gettext_lazy("Data governance")
    PEOPLE = "PEOPLE", gettext_lazy("People and culture")
    GOVERNANCE = "GOVERNANCE", gettext_lazy("IT governance and management")


class PlanningCapabilityAssessment(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Capability"))
    category = models.CharField(
        max_length=20, choices=PlanningCapabilityCategory.choices, verbose_name=gettext_lazy("Category")
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
        related_name="planning_capability_assessments",
        verbose_name=gettext_lazy("Business capability"),
    )
    value_streams = models.ManyToManyField(
        "governance.ValueStream",
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Supported value streams"),
    )
    condition = models.CharField(
        max_length=12, choices=PlanningCapabilityCondition.choices, verbose_name=gettext_lazy("Condition")
    )
    assessment = models.TextField(verbose_name=gettext_lazy("Current situation"))
    constraints = models.TextField(
        blank=True,
        help_text=gettext_lazy("Staff, budget, contractual or technical constraints."),
        verbose_name=gettext_lazy("Gaps and constraints"),
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="planning_capabilities", verbose_name=gettext_lazy("Services")
    )
    products = models.ManyToManyField(
        Product, blank=True, related_name="planning_capabilities", verbose_name=gettext_lazy("Products")
    )
    applications = models.ManyToManyField(
        Application,
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Applications"),
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Configuration items"),
    )
    governance_risks = models.ManyToManyField(
        "GovernanceRisk",
        blank=True,
        related_name="planning_capabilities",
        verbose_name=gettext_lazy("Critical corporate risks"),
    )

    class Meta(PlanningFoundationContent.Meta):
        verbose_name = gettext_lazy("Planning capability assessment")
        verbose_name_plural = gettext_lazy("Planning capability assessments")

    def __str__(self) -> str:
        return self.title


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
                frozen = ["foundation_id", "title", "instructions", "starts_on", "ends_on"]
                # extend_need_campaign may push the deadline of an open campaign (recorded with a reason).
                if (
                    self.__dict__.pop("_extension_allowed", False)
                    and previous.state == PlanningNeedCampaignState.OPEN
                    and self.ends_on > previous.ends_on
                ):
                    frozen.remove("ends_on")
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(gettext("The configuration of an open campaign is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def invalidate_consolidation(self) -> None:
        """Scores, criteria, triage or a manual rank changed: consolidate again before submitting."""
        if self.state == PlanningNeedCampaignState.CONSOLIDATED:
            self.state = PlanningNeedCampaignState.CLOSED
            self.save(update_fields=["state", "updated_at"])

    def __str__(self) -> str:
        return self.title

    class Meta:
        verbose_name = gettext_lazy("Planning need campaign")
        verbose_name_plural = gettext_lazy("Planning need campaigns")


class PlanningNeedCategory(models.TextChoices):
    INFORMATION = "INFORMATION", gettext_lazy("Information")
    SERVICE = "SERVICE", gettext_lazy("IT service")
    INFRASTRUCTURE = "INFRASTRUCTURE", gettext_lazy("IT infrastructure")
    CONTRACTING = "CONTRACTING", gettext_lazy("IT hiring")
    PERSONNEL = "PERSONNEL", gettext_lazy("IT staff")
    OTHER = "OTHER", gettext_lazy("Other")


class PlanningNeedState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    SUBMITTED = "SUBMITTED", gettext_lazy("Submitted")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    ACCEPTED = "ACCEPTED", pgettext_lazy("planning need state", "Accepted")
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
        verbose_name=gettext_lazy("Configuration items"),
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
        if (
            self.state in {PlanningNeedState.MERGED, PlanningNeedState.REJECTED}
            and not (self.decision_reason or "").strip()
        ):
            raise ValidationError({"decision_reason": gettext("Please state the reasons for the decision.")})
        if self.manual_rank and not (self.rank_override_reason or "").strip():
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
            raise ValidationError(gettext("Needs with a history of decision cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def weighted_score(self) -> Decimal:
        prefetched = "scores" in getattr(self, "_prefetched_objects_cache", {})
        scores = list(self.scores.all() if prefetched else self.scores.select_related("criterion"))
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
        verbose_name=gettext_lazy("Organizational objective version"),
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
                            "The organizational objective shall belong to a document selected for the cycle."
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
        verbose_name=gettext_lazy("Weight (%)"),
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
        self._invalidate_ranking()

    def _invalidate_ranking(self) -> None:
        campaign = PlanningNeedCampaign.objects.filter(foundation_id=self.foundation_id).first()
        if campaign is not None:
            campaign.invalidate_consolidation()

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
        result = super().delete(*args, **kwargs)
        self._invalidate_ranking()
        return result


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
        validators=[MinValueValidator(0), MaxValueValidator(5)], verbose_name=gettext_lazy("Score")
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
    # Set when the authority page chose a body other than the cycle's final-draft body: the plan then
    # stops following the cycle's changes.
    approval_body_customized = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Approving authority set for this plan")
    )
    cycle = models.ForeignKey(
        PlanningCycle, on_delete=models.PROTECT, related_name="plans", verbose_name=gettext_lazy("Cycle")
    )
    kind = models.CharField(max_length=16, choices=ICTPlanKind.choices, verbose_name=gettext_lazy("List"))
    # Required on tactical plans (enforced in clean()); strategic and consolidated plans have none.
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tactical_plans",
        verbose_name=gettext_lazy("Unit"),
    )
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
                condition=~models.Q(kind=ICTPlanKind.TACTICAL),
                name="uniq_cycle_plan_kind",
            ),
            models.UniqueConstraint(fields=["cycle", "code"], name="uniq_cycle_plan_code"),
            models.CheckConstraint(
                condition=models.Q(kind=ICTPlanKind.TACTICAL) | models.Q(unit__isnull=True),
                name="ict_plan_unit_only_tactical",
            ),
        ]

    @property
    def tactical_query_plan_id(self):
        return self.pk if self.kind == ICTPlanKind.TACTICAL else None

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.kind != ICTPlanKind.TACTICAL and self.unit_id:
            raise ValidationError({"unit": gettext("Only IT tactical plans belong to a unit.")})
        if self.kind == ICTPlanKind.TACTICAL:
            if not self.unit_id:
                raise ValidationError({"unit": gettext("Select the unit of the IT tactical plan.")})
            # Checked only when the unit is set, so later unit changes do not block existing plans.
            if self._state.adding or not type(self).objects.filter(pk=self.pk, unit_id=self.unit_id).exists():
                if not self.unit.active:
                    raise ValidationError({"unit": gettext("Select an active unit.")})
                if (
                    self.cycle.scope == PlanningScope.SELECTED_UNITS
                    and not self.cycle.covered_units.filter(pk=self.unit_id).exists()
                ):
                    raise ValidationError({"unit": gettext("Select a unit covered by the cycle.")})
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
    SUPERSEDED = "SUPERSEDED", pgettext_lazy("revision state", "Replaced")
    # A draft dropped before approval; kept as evidence of what it authorized.
    DISCARDED = "DISCARDED", gettext_lazy("Discarded")


def in_force_q(field: str = "plan_revision") -> models.Q:
    """Rows of the plan revision in force: approved and its plan's current revision."""
    return models.Q(
        **{
            f"{field}__state": ICTPlanRevisionState.APPROVED,
            f"{field}__plan__current_revision_id": models.F(f"{field}_id"),
        }
    )


class ICTPlanOrigin(models.TextChoices):
    NATIVE = "NATIVE", gettext_lazy("Prepared in iGovManager")
    LEGACY = "LEGACY", gettext_lazy("Imported history")


def _add_months(value: date, months: int) -> date:
    from calendar import monthrange

    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def planning_period_end(start, months):
    anniversary = _add_months(start, months)
    # A missing anniversary (e.g. 29 February) includes the last day of that month.
    return anniversary if anniversary.day < start.day else anniversary - timedelta(days=1)


class ICTPlanRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("plan_id",)
    semver_origin = "predecessor"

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
        related_name="tactical_revisions",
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
        ] + semver_constraints("ictplan", ["plan"])

    @property
    def in_force(self) -> bool:
        """As in_force_q: approved and the plan's current revision."""
        return self.state == ICTPlanRevisionState.APPROVED and self.plan.current_revision_id == self.pk

    def clean(self) -> None:
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError(
                {"end_date": gettext("The end of the term of validity shall not precede the beginning.")}
            )
        if self.next_review and self.start_date:
            if self.next_review < self.start_date:
                raise ValidationError(
                    {"next_review": gettext("The review cannot take place before the plan starts.")}
                )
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
            if self.end_date and self.next_review > self.end_date:
                raise ValidationError({"next_review": gettext("The review cannot take place after expiry.")})
        if self.plan.kind == ICTPlanKind.STRATEGIC and self.start_date and self.end_date:
            template = self.plan.cycle.template
            minimum, maximum = template.minimum_strategic_months, template.maximum_strategic_months
            if minimum and self.end_date < planning_period_end(self.start_date, minimum):
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The duration of the IT strategic plan is less than the minimum defined by the template."
                        )
                    }
                )
            if maximum and self.end_date > planning_period_end(self.start_date, maximum):
                raise ValidationError(
                    {
                        "end_date": gettext(
                            "The duration of the IT strategic plan exceeds the maximum defined by the template."
                        )
                    }
                )
        if self.plan.kind == ICTPlanKind.TACTICAL and self.start_date and self.end_date:
            minimum = self.plan.cycle.template.minimum_tactical_months
            minimum_end = planning_period_end(self.start_date, minimum) if minimum else None
            if minimum_end and self.end_date < minimum_end:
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
            if (
                ICTPlanRevision.objects.filter(
                    plan__cycle_id=self.plan.cycle_id,
                    plan__kind=ICTPlanKind.TACTICAL,
                    plan__unit_id=self.plan.unit_id,
                    start_date__lte=self.end_date,
                    end_date__gte=self.start_date,
                )
                .exclude(plan_id=self.plan_id)
                .exclude(state__in=[ICTPlanRevisionState.SUPERSEDED, ICTPlanRevisionState.DISCARDED])
                .exists()
            ):
                raise ValidationError(
                    {"end_date": gettext("Another IT tactical plan of this unit already covers this period.")}
                )
        if self.strategic_plan_revision_id:
            strategic = self.strategic_plan_revision
            if strategic.plan.cycle_id != self.plan.cycle_id or strategic.plan.kind != ICTPlanKind.STRATEGIC:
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
            if (
                self.start_date
                and self.end_date
                and (self.start_date < strategic.start_date or self.end_date > strategic.end_date)
            ):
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
            if previous and previous.state == ICTPlanRevisionState.DISCARDED:
                raise ValidationError(gettext("Discarded revisions cannot be changed."))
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
            raise ValidationError(gettext("Only editable revisions can be deleted."))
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
        objective_revision = self.strategic_plan_revision if self.plan.kind == ICTPlanKind.TACTICAL else self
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


def _single_parent(*names: str) -> models.Q:
    """Exactly one of the given foreign keys is set."""
    return reduce(or_, (models.Q(**{f"{name}__isnull": name != keep for name in names}) for keep in names))


def _commitment_progress(commitments, period):
    """Average commitment progress at the period end; unmeasured commitments count as zero."""
    linked = {
        row.commitment_id: row.measurement
        for row in period.indicator_measurements.select_related("measurement")
    }
    values = [
        commitment.key_result(
            linked.get(commitment.pk) or commitment.latest_measurement(period.period_end),
            today=period.period_end,
        )["progress"]
        for commitment in commitments.filter(plan_revision_id=period.plan_revision_id)
    ]
    if all(value is None for value in values):
        return None
    return round(sum(value or 0 for value in values) / len(values))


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
        from work.project_services import lock_graph

        lock_graph()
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
        from work.project_services import lock_graph

        lock_graph()
        self.plan_revision = ICTPlanRevision.objects.select_for_update().get(pk=self.plan_revision_id)
        if getattr(self, "annex_id", None) and self.annex.plan_revision_id != self.plan_revision_id:
            raise ValidationError(gettext("The Annex shall be part of the same revision of the plan."))
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("The contents of the plan cannot be deleted in this state."))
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
        if self.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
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
        verbose_name=gettext_lazy("Configuration items"),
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
        if self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}:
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
        if self.objective_id and self.objective.unit_id:
            if (
                self.plan_revision.plan.unit_id and self.objective.unit_id != self.plan_revision.plan.unit_id
            ) or (
                cycle.scope == PlanningScope.SELECTED_UNITS
                and not cycle.covered_units.filter(pk=self.objective.unit_id).exists()
            ):
                raise ValidationError(
                    {"objective": gettext("The unit of the goal is not covered by the cycle.")}
                )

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

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        plan_state = ICTPlanRevision.objects.values_list("state", flat=True).get(pk=self.plan_revision_id)
        if plan_state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("The contents of the plan cannot be deleted in this state."))
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if (
            not objective.versions.exists()
            and not objective.governance_decisions.exists()
            and not objective.indicators.exists()
            and not objective.processpractice_set.exists()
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

    def key_result_progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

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
        verbose_name=gettext_lazy("Organizational objective version"),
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
        if not self.institutional_objective_version_id:
            return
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
                            "The organizational objective shall belong to a document selected for the cycle."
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


class PlanningTacticalObjective(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_tactical_objectives",
        verbose_name=gettext_lazy("Owner"),
    )
    strategic_objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="tactical_objectives",
        verbose_name=gettext_lazy("IT strategic objective"),
    )
    programs = models.ManyToManyField(
        "work.Program",
        blank=True,
        related_name="tactical_objectives",
        verbose_name=gettext_lazy("Programs and initiatives"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Tactical objective")
        verbose_name_plural = gettext_lazy("Tactical objectives")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_tactical_objective_code"
            )
        ]

    def clean(self) -> None:
        if not self.plan_revision_id:
            return
        revision = self.plan_revision
        if revision.plan.kind not in {ICTPlanKind.TACTICAL, ICTPlanKind.CONSOLIDATED}:
            raise ValidationError(
                {
                    "plan_revision": gettext(
                        "Tactical objectives belong to an IT tactical plan or to the consolidated plan."
                    )
                }
            )
        if self.strategic_objective_id and self.strategic_objective.plan_revision_id != (
            revision.strategic_plan_revision_id or revision.pk
        ):
            raise ValidationError(
                {"strategic_objective": gettext("The objective must belong to the linked IT strategic plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningOperationalObjective(ICTPlanRevisionContent):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_operational_objectives",
        verbose_name=gettext_lazy("Owner"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        related_name="operational_objectives",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    program = models.ForeignKey(
        "work.Program",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="operational_objectives",
        verbose_name=gettext_lazy("Program"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Operational objective")
        verbose_name_plural = gettext_lazy("Operational objectives")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_operational_objective_code"
            )
        ]

    def clean(self) -> None:
        if not self.tactical_objective_id:
            return
        if self.tactical_objective.plan_revision_id != self.plan_revision_id:
            raise ValidationError(
                {"tactical_objective": gettext("The tactical objective must belong to the same revision.")}
            )
        if self.program_id and not self.tactical_objective.programs.filter(pk=self.program_id).exists():
            raise ValidationError(
                {"program": gettext("Select one of the programs of the tactical objective.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def progress(self, period):
        return _commitment_progress(self.indicator_commitments, period)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningIndicatorCommitment(ICTPlanRevisionContent):
    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Objective"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicator_commitments",
        verbose_name=gettext_lazy("Operational objective"),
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
    ambition = models.CharField(
        max_length=12,
        choices=KeyResultAmbition.choices,
        default=KeyResultAmbition.COMMITTED,
        verbose_name=gettext_lazy("Ambition"),
        help_text=gettext_lazy(
            "Committed key results are expected in full; aspirational ones succeed at 70%."
        ),
    )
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
            ),
            models.CheckConstraint(
                condition=_single_parent("objective", "tactical_objective", "operational_objective"),
                name="planning_commitment_single_level",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
        ]

    @property
    def level(self) -> str:
        if self.tactical_objective_id:
            return IndicatorManagementLevel.TACTICAL
        if self.operational_objective_id:
            return IndicatorManagementLevel.OPERATIONAL
        return IndicatorManagementLevel.STRATEGIC

    @property
    def parent(self):
        return self.objective or self.tactical_objective or self.operational_objective

    def clean(self) -> None:
        if self.objective_id and (
            self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
            or self.objective.plan_revision_id != self.plan_revision_id
        ):
            raise ValidationError(
                {"objective": gettext("Key results belong to IT strategic objectives of the same revision.")}
            )
        for field in ("tactical_objective", "operational_objective"):
            if (
                getattr(self, f"{field}_id")
                and getattr(self, field).plan_revision_id != self.plan_revision_id
            ):
                raise ValidationError({field: gettext("The objective must belong to the same revision.")})
        if self.ambition != KeyResultAmbition.COMMITTED and not self.objective_id:
            raise ValidationError(
                {"ambition": gettext("Only key results of IT strategic objectives can be aspirational.")}
            )
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError(
                {"target_date": gettext("The target must be within the duration of the plan.")}
            )
        if self.indicator_id and self.plan_revision_id:
            previous_indicator_id = (
                type(self).objects.filter(pk=self.pk).values_list("indicator_id", flat=True).first()
                if self.pk
                else None
            )
            if not self.indicator.active and (
                self._state.adding or previous_indicator_id != self.indicator_id
            ):
                raise ValidationError({"indicator": gettext("Select an active indicator.")})
            if self.parent is not None and self.indicator.management_level != self.level:
                raise ValidationError(
                    {"indicator": gettext("The indicator management level must match the objective level.")}
                )
            # Annual indices (iGG, iGovTI) fit a quarterly plan: the periodicity must be the plan's
            # cadence or a multiple of it, and a measurement is required only when it falls due.
            months = {"MONTHLY": 1, "BIMONTHLY": 2, "QUARTERLY": 3, "SEMIANNUAL": 6, "ANNUAL": 12}
            indicator_months = months.get(self.indicator.periodicity)
            cadence = months[self.plan_revision.plan.cycle.monitoring_cadence]
            if not indicator_months or indicator_months % cadence:
                raise ValidationError(
                    {
                        "indicator": gettext(
                            "The periodicity of the indicator must be the plan's monitoring cadence or a "
                            "multiple of it."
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

    def latest_measurement(self, on=None, *, user=None):
        from governance.services.planning import reusable_indicator_measurements
        from governance.services.planning_access import visible_indicator_measurements

        measurements = reusable_indicator_measurements(self.indicator.measurements.all(), self)
        if user is not None:
            measurements = visible_indicator_measurements(measurements, user)
        return (
            measurements.filter(state=MeasurementState.APPROVED, period_end__lte=on or timezone.localdate())
            .order_by("-period_end", "-approved_at", "-pk")
            .first()
        )

    def key_result(self, measurement=None, today=None, *, user=None):
        today = today or timezone.localdate()
        if measurement is None:
            measurement = self.latest_measurement(today, user=user)
        return performance.key_result(
            direction=self.definition_snapshot["direction"]["code"],
            baseline=self.baseline_value,
            target=self.target_value,
            value=measurement.actual_value if measurement else None,
            ambition=self.ambition,
            start=self.plan_revision.start_date,
            end=self.target_date,
            today=today,
        )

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
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Strategic IT objective"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Tactical objective"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="goals",
        verbose_name=gettext_lazy("Operational objective"),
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
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_goal_code"),
            models.CheckConstraint(
                condition=_single_parent(
                    "strategic_objective", "tactical_objective", "operational_objective"
                ),
                name="planning_goal_single_level",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
        ]

    @property
    def level(self) -> str:
        if self.tactical_objective_id:
            return IndicatorManagementLevel.TACTICAL
        if self.operational_objective_id:
            return IndicatorManagementLevel.OPERATIONAL
        return IndicatorManagementLevel.STRATEGIC

    @property
    def parent(self):
        return self.strategic_objective or self.tactical_objective or self.operational_objective

    @property
    def commitment_parent(self) -> dict:
        """Lookup selecting the indicator commitments of this goal's own objective."""
        return {
            "objective_id": self.strategic_objective_id,
            "tactical_objective_id": self.tactical_objective_id,
            "operational_objective_id": self.operational_objective_id,
        }

    def clean(self) -> None:
        if self.strategic_objective_id and (
            self.plan_revision.plan.kind not in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
            or self.strategic_objective.plan_revision_id != self.plan_revision_id
        ):
            raise ValidationError(
                {
                    "strategic_objective": gettext(
                        "Strategic goals belong to IT strategic objectives of the same revision."
                    )
                }
            )
        for field in ("tactical_objective", "operational_objective"):
            if (
                getattr(self, f"{field}_id")
                and getattr(self, field).plan_revision_id != self.plan_revision_id
            ):
                raise ValidationError({field: gettext("The objective must belong to the same revision.")})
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


def _validate_goal_indicator_commitments(sender, instance, action, reverse, pk_set, **kwargs) -> None:
    if action != "pre_add" or not pk_set:
        return
    if reverse:
        mismatch = PlanningGoal.objects.filter(pk__in=pk_set).exclude(
            plan_revision_id=instance.plan_revision_id
        )
    else:
        mismatch = PlanningIndicatorCommitment.objects.filter(pk__in=pk_set).exclude(
            plan_revision_id=instance.plan_revision_id
        )
    if mismatch.exists():
        raise ValidationError(
            {"indicator_commitments": gettext("The indicator must belong to the same revision.")}
        )


models.signals.m2m_changed.connect(
    _validate_goal_indicator_commitments,
    sender=PlanningGoal.indicator_commitments.through,
)


class PlanningActionStatus(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    ACTIVE = "ACTIVE", pgettext_lazy("plan action status", "Active")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class PlanningAction(ICTPlanRevisionContent):
    solution = models.ForeignKey(
        "governance.PlanningSolution",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Chosen solution"),
    )
    contributing_goals = models.ManyToManyField(
        "governance.PlanningGoal",
        blank=True,
        related_name="contributing_actions",
        verbose_name=gettext_lazy("Additional goals"),
    )
    execution_scope = models.TextField(gettext_lazy("Authorized execution scope"), blank=True)
    execution_mode = models.CharField(
        gettext_lazy("Execution mode"),
        max_length=12,
        default="DELIVERY",
        choices=[("DELIVERY", gettext_lazy("Delivery")), ("SUSTAIN", gettext_lazy("Service operation"))],
    )

    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="direct_actions",
        verbose_name=gettext_lazy("IT strategic objective"),
    )
    tactical_objective = models.ForeignKey(
        PlanningTacticalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Tactical objective"),
    )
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
    initiative_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"kind": ReferenceValueKind.INITIATIVE_TYPE},
        verbose_name=gettext_lazy("Initiative type"),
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
        verbose_name=gettext_lazy("Configuration items"),
    )
    annex = models.ForeignKey(
        "governance.PlanningAnnex",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Thematic annex"),
    )
    operational_objective = models.ForeignKey(
        PlanningOperationalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Operational objective"),
    )
    goal = models.ForeignKey(
        PlanningGoal,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name=gettext_lazy("Target"),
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
    planned_start = models.DateField(verbose_name=gettext_lazy("Planned start"))
    planned_end = models.DateField(verbose_name=gettext_lazy("Planned end"))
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
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Estimated cost"),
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
        verbose_name=gettext_lazy("Monitoring indicators (KPI)"),
    )

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning action")
        verbose_name_plural = gettext_lazy("Planning actions")
        constraints = [
            models.CheckConstraint(
                condition=_single_parent("objective", "tactical_objective", "operational_objective"),
                name="planning_action_single_objective",
                violation_error_message=gettext_lazy("Link exactly one objective."),
            ),
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_action_code"),
            models.CheckConstraint(
                condition=models.Q(estimated_cost__gte=0), name="planning_action_estimated_cost_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.solution_id and self.plan_revision_id != self.solution.plan_revision_id:
            raise ValidationError(gettext("The solution must belong to the action's revision."))
        from governance.services.action_alignment import validate_action_alignment

        validate_action_alignment(self)
        _validate_reference(
            self.initiative_type if self.initiative_type_id else None,
            ReferenceValueKind.INITIATIVE_TYPE,
            "initiative_type",
        )
        if self.strategic_action_id and (
            self.plan_revision.plan.kind != ICTPlanKind.TACTICAL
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
        # Keep legacy clients that supplied only a strategic goal compatible.
        if (
            not any((self.objective_id, self.tactical_objective_id, self.operational_objective_id))
            and self.goal_id
        ):
            self.objective_id = self.goal.strategic_objective_id
        self.code = self.code.strip().upper()
        self.full_clean(
            exclude=[
                "needs",
                "services",
                "processes",
                "contracts",
                "governance_risks",
                "linked_indicators",
            ]
        )
        super().save(*args, **kwargs)

    @property
    def strategic_objective(self):
        if self.objective_id:
            return self.objective
        if self.tactical_objective_id:
            return self.tactical_objective.strategic_objective
        if self.operational_objective_id:
            return self.operational_objective.tactical_objective.strategic_objective
        return self.goal.strategic_objective if self.goal_id else None

    def served_key_results(self):
        """Key results of the IT strategic objective the action ultimately serves."""
        objective = self.strategic_objective
        return (
            objective.indicator_commitments.all() if objective else PlanningIndicatorCommitment.objects.none()
        )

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
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    acceptance_criteria = models.TextField(verbose_name=gettext_lazy("Acceptance criteria"))

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same plan revision.")})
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


class PlanningPersonnelActionKind(models.TextChoices):
    TRAINING = "TRAINING", gettext_lazy("Training")
    HIRING = "HIRING", gettext_lazy("Hiring or replacement")
    REALLOCATION = "REALLOCATION", gettext_lazy("Reallocation")


class PlanningPersonnelAction(ICTPlanRevisionContent):
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="personnel_details",
        verbose_name=gettext_lazy("Plan action"),
    )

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
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    estimated_people = models.PositiveIntegerField(
        default=1, verbose_name=gettext_lazy("Estimated number of people")
    )
    kind = models.CharField(
        max_length=12,
        choices=PlanningPersonnelActionKind.choices,
        blank=True,
        verbose_name=gettext_lazy("Kind of personnel action"),
    )
    training_track = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"kind": ReferenceValueKind.TRAINING_TRACK},
        verbose_name=gettext_lazy("Training track"),
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Unit"),
    )
    capability = models.ForeignKey(
        PlanningCapabilityAssessment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="personnel_actions",
        verbose_name=gettext_lazy("Diagnosed capability"),
        help_text=gettext_lazy("Capability gap from the diagnosis that this action addresses."),
    )
    needs = models.ManyToManyField(
        PlanningNeed,
        blank=True,
        related_name="planning_personnel_actions",
        verbose_name=gettext_lazy("Needs met"),
    )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning personnel action")
        verbose_name_plural = gettext_lazy("Planning personnel actions")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_personnel_action_code"
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        track = self.training_track if self.training_track_id else None
        _validate_reference(track, ReferenceValueKind.TRAINING_TRACK, "training_track")
        if track and self.kind != PlanningPersonnelActionKind.TRAINING:
            raise ValidationError({"training_track": gettext("Only training actions have a training track.")})
        if not self.plan_revision_id:
            return
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same plan revision.")})
        cycle = self.plan_revision.plan.cycle
        if (
            self.unit_id
            and cycle.scope != PlanningScope.INSTITUTIONAL
            and not cycle.covered_units.filter(pk=self.unit_id).exists()
        ):
            raise ValidationError({"unit": gettext("Select a unit within the cycle scope.")})
        if self.capability_id and self.capability.foundation_id != self.plan_revision.foundation_id:
            raise ValidationError(
                {"capability": gettext("Select a capability from the diagnosis that grounds this plan.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not getattr(self, "_cloned", False):  # rows copied by _clone_row keep their accepted values
            self.full_clean(exclude=["needs"])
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
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Fiscal year"))
    category = models.CharField(max_length=120, verbose_name=gettext_lazy("Category"))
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
    planned_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Estimated value"),
    )
    appropriation = models.ForeignKey(
        "BudgetAppropriation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="budget_items",
        verbose_name=gettext_lazy("Appropriation"),
        help_text=gettext_lazy(
            "Authorized credit that funds this item; the planned amounts it funds cannot exceed it."
        ),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning budget item")
        verbose_name_plural = gettext_lazy("Planning budget items")
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "action", "fiscal_year", "category"],
                name="uniq_planning_budget_item",
            ),
            models.CheckConstraint(
                condition=models.Q(planned_amount__gte=0), name="planning_budget_item_amount_nonnegative"
            ),
        ]

    def __str__(self) -> str:
        return " · ".join(
            part
            for part in (self.action.code if self.action_id else "", str(self.fiscal_year), self.category)
            if part
        )

    def clean(self) -> None:
        from governance.expense_nature import normalize_expense_nature

        self.expense_nature = normalize_expense_nature(self.expense_nature)
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same plan revision.")})
        if (
            self.plan_revision_id
            and self.fiscal_year is not None
            and not (self.plan_revision.start_date.year <= self.fiscal_year <= self.plan_revision.end_date.year)
        ):
            raise ValidationError(
                {"fiscal_year": gettext("The financial year shall be in force of the plan.")}
            )
        if self.appropriation_id:
            if self.appropriation.fiscal_year != self.fiscal_year:
                raise ValidationError(
                    {"appropriation": gettext("Select an appropriation of the item's fiscal year.")}
                )
            # Tactical items detail strategic ones: only one layer may claim the credit.
            if self.plan_revision_id and self.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
                raise ValidationError(
                    {
                        "appropriation": gettext(
                            "Link appropriations in the tactical plan, not the strategic one."
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


def successor_action_ids(action_ids) -> set:
    """The actions and every later revision of them."""
    seen = frontier = set(action_ids)
    while frontier:
        frontier = (
            set(
                PlanningAction.objects.filter(predecessor_action_id__in=frontier).values_list("pk", flat=True)
            )
            - seen
        )
        seen = seen | frontier
    return seen


def revision_lineage_map(revision) -> dict:
    """Each action of ``revision`` and every earlier version of it, mapped to that action's pk, in one query."""
    parents = dict(
        PlanningAction.objects.filter(plan_revision__plan_id=revision.plan_id).values_list(
            "pk", "predecessor_action_id"
        )
    )
    result = {}
    for pk in PlanningAction.objects.filter(plan_revision=revision).values_list("pk", flat=True):
        cursor = pk
        while cursor and cursor not in result:
            result[cursor] = pk
            cursor = parents.get(cursor)
    return result


def action_lineage(action) -> set:
    """The action and every earlier revision of it."""
    ids = {action.pk}
    cursor = action
    while cursor.predecessor_action_id:
        if cursor.predecessor_action_id in ids:
            raise ValidationError(gettext("The action history contains a cycle."))
        ids.add(cursor.predecessor_action_id)
        cursor = cursor.predecessor_action
    return ids


def current_budget_item(item):
    """The budget item in force that continues ``item`` across plan revisions (itself if none)."""
    if not item.action_id or item.plan_revision.state == "APPROVED":
        return item
    return (
        PlanningBudgetItem.objects.filter(
            action_id__in=successor_action_ids({item.action_id}),
            plan_revision__state="APPROVED",
            fiscal_year=item.fiscal_year,
            category=item.category,
        ).first()
        or item
    )


def budget_item_lineage(item):
    """``item`` and its earlier revisions: the same action history, fiscal year and category."""
    if not item.action_id:
        return PlanningBudgetItem.objects.filter(pk=item.pk)
    return PlanningBudgetItem.objects.filter(
        action_id__in=action_lineage(item.action), fiscal_year=item.fiscal_year, category=item.category
    )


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
    trigger = models.TextField(blank=True, verbose_name=gettext_lazy("Risk trigger"))
    contingency = models.TextField(blank=True, verbose_name=gettext_lazy("Contingency action"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_risks",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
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

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same plan revision.")})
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
        from governance.models import RiskPolicy

        self.clean()
        if self.linked_risk_id:
            return
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError(gettext("Triage requires current risk policy."))
        if policy.beyond_capacity(self.probability, self.impact):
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
        if not self.plan_revision_id or not self.template_section_id:
            return
        if (
            self.template_section.template_id != self.plan_revision.plan.cycle.template_id
            or self.template_section.phase not in {"STRATEGY", "PLANNING"}
            or self.template_section.applies_to not in {None, "", self.plan_revision.plan.kind}
        ):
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
        raise ValidationError(gettext("Registered deliberations cannot be deleted."))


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
        verbose_name=gettext_lazy("CSV file"),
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
                raise ValidationError(
                    gettext("Withdrawal requires a person responsible, a date and a justification.")
                )
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Planning artifacts cannot be deleted."))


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
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    state = models.CharField(
        max_length=12,
        choices=PlanningMonitoringState.choices,
        default=PlanningMonitoringState.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    lessons_learned = models.TextField(blank=True, verbose_name=gettext_lazy("Lessons learned"))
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

    def __str__(self) -> str:
        return f"{self.plan_revision} · {self.span}"

    @property
    def span(self) -> str:
        return f"{format_date(self.period_start)}–{format_date(self.period_end)}"

    @property
    def is_final(self) -> bool:
        """The period that closes the plan validity: its report is the plan's results report."""
        return self.period_end == self.plan_revision.end_date

    @property
    def is_future(self) -> bool:
        return self.state == PlanningMonitoringState.OPEN and self.period_start > timezone.localdate()

    @property
    def state_label(self) -> str:
        """The state every period list shows: an open period not started yet is scheduled."""
        return gettext("Scheduled") if self.is_future else self.get_state_display()

    @property
    def has_ended(self) -> bool:
        return self.period_end <= timezone.localdate()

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
                    "lessons_learned",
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
    computed_progress_percent = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Progress calculated from key results (%)"),
    )
    deviation_reason = models.TextField(
        blank=True,
        verbose_name=gettext_lazy("Reason for differing from the calculated progress"),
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
        if self.objective_version_id and self.period_id:
            self.computed_progress_percent = self.objective_version.key_result_progress(self.period)
        computed = self.computed_progress_percent
        if (
            computed is not None
            and self.progress_percent is not None
            and abs(self.progress_percent - computed) > 5
            and not self.deviation_reason.strip()
        ):
            raise ValidationError(
                {
                    "deviation_reason": gettext(
                        "Explain why the reported progress differs from the %(value)s%% calculated from key results."
                    )
                    % {"value": computed}
                }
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
            raise ValidationError(gettext("The period does not accept deletions."))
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
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)


def official_action_updates(updates=None):
    """Action updates of approved monitoring periods, newest period first: an action's first one is its
    official status, the values its period's snapshot froze (approved periods take no more updates)."""
    updates = PlanningActionUpdate.objects.all() if updates is None else updates
    return updates.filter(period__state=PlanningMonitoringState.APPROVED).order_by("-period__period_end")


class PlanningPersonnelUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="personnel_updates",
        verbose_name=gettext_lazy("Period"),
    )
    personnel_action = models.ForeignKey(
        PlanningPersonnelAction,
        on_delete=models.PROTECT,
        related_name="progress_updates",
        verbose_name=gettext_lazy("Staff action"),
    )
    status = models.CharField(
        max_length=12, choices=PlanningActionStatus.choices, verbose_name=gettext_lazy("Status")
    )
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=gettext_lazy("Progress (%)")
    )
    people_reached = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("People reached"))
    narrative = models.TextField(verbose_name=gettext_lazy("Period report"))
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_personnel_updates",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Planning staff action update")
        verbose_name_plural = gettext_lazy("Planning staff action updates")
        ordering = ["personnel_action__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["period", "personnel_action"], name="uniq_planning_period_personnel_update"
            )
        ]

    def clean(self) -> None:
        if (
            self.personnel_action_id
            and self.personnel_action.plan_revision_id != self.period.plan_revision_id
        ):
            raise ValidationError(
                {"personnel_action": gettext("The action must belong to the monitored plan.")}
            )
        if self.status == PlanningActionStatus.COMPLETED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A completed action must be 100%.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept updates."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError(gettext("The period does not accept deletions."))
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
            from governance.services.planning import measurement_window

            # An indicator measured every N periods covers its own span ending with the period.
            if (self.measurement.period_start, self.measurement.period_end) != measurement_window(
                self.commitment, self.period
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
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        direction = self.commitment.definition_snapshot["direction"]["code"]
        return evaluate(direction, self.measurement.actual_value, self.commitment.target_value)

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
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Committed value"),
    )
    executed_amount = MoneyField(
        max_digits=20,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
        verbose_name=gettext_lazy("Executed value"),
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
            ),
            models.CheckConstraint(
                condition=models.Q(committed_amount__gte=0),
                name="planning_budget_execution_committed_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(executed_amount__gte=0),
                name="planning_budget_execution_executed_nonnegative",
            ),
        ]

    def clean(self) -> None:
        if self.budget_item_id and self.budget_item.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError(
                {"budget_item": gettext("The budget doesn't belong to the monitored plan.")}
            )
        if (
            self.executed_amount is not None
            and self.committed_amount is not None
            and self.executed_amount > self.committed_amount
        ):
            raise ValidationError(
                {"executed_amount": gettext("The executed amount cannot exceed the committed amount.")}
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
            raise ValidationError(gettext("The period does not accept deletions."))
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

    def __str__(self) -> str:
        return f"{self.risk} · {self.period.span}"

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
        from governance.models import RiskPolicy

        self.clean()
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError(gettext("Monitoring requires current risk policy."))
        if policy.beyond_capacity(self.probability, self.impact) and not (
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
            raise ValidationError(gettext("The period does not accept deletions."))
        return super().delete(*args, **kwargs)
