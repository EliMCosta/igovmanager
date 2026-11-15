from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.permissions import GOVERNANCE_READ_CAPABILITIES, has_action_capability


class GovernanceBody(TimeStampedUUIDModel):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="governance_bodies",
        verbose_name=gettext_lazy("Unit"),
    )
    mandate = models.TextField(verbose_name=gettext_lazy("Mandate and authority"))
    chair = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="chaired_governance_bodies",
        verbose_name=gettext_lazy("Chair"),
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="governance_bodies",
        verbose_name=gettext_lazy("Members"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    change_authority = models.BooleanField(
        default=False,
        verbose_name=gettext_lazy("Change advisory board"),
        help_text=gettext_lazy(
            "Its members deliberate on the normal changes of its unit, or of every unit when global."
        ),
    )

    class Meta:
        verbose_name = gettext_lazy("Governance body")
        verbose_name_plural = gettext_lazy("Governance bodies")
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_governance_body_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_governance_body_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding and self.unit_id is not None:
            previous_unit_id = type(self).objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            if previous_unit_id != self.unit_id:
                if self.governance_decisions.exclude(unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {
                            "unit": gettext(
                                "The unit cannot change as long as there are decisions of another scope."
                            )
                        }
                    )
                if self.approved_guiding_document_revisions.exclude(document__unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {
                            "unit": (
                                gettext(
                                    "The unit cannot change as long as there are revisions of documents from another scope."
                                )
                            )
                        }
                    )
        if self.chair_id and not self.chair.is_active:
            raise ValidationError({"chair": gettext("The presidency shall be assigned to an active person.")})
        if self.chair_id and not has_action_capability(
            self.chair,
            CapabilityCode.GOVERNANCE_MANAGE,
            "create" if self._state.adding else "update",
            unit_id=str(self.unit_id or ""),
        ):
            raise ValidationError({"chair": gettext("The chair must act within the body's scope.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.clean()
        super().save(*args, **kwargs)

    @property
    def display_name(self) -> str:
        from core.localization import builtin_record_name

        return builtin_record_name("governance_body", self.code, self.name) or self.name

    def __str__(self) -> str:
        from core.localization import builtin_record_name

        # A seeded body's code is an internal constant; its translated name says enough.
        return builtin_record_name("governance_body", self.code, self.name) or f"{self.code} — {self.name}"


class ObjectiveStatus(models.TextChoices):
    PLANNED = "PLANNED", pgettext_lazy("objective status", "Planned")
    ACTIVE = "ACTIVE", pgettext_lazy("objective status", "Active")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    ACHIEVED = "ACHIEVED", gettext_lazy("Achieved")
    CANCELLED = "CANCELLED", pgettext_lazy("objective status", "Cancelled")


class ICTStrategicObjective(TimeStampedUUIDModel):
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ict_strategic_objectives",
        verbose_name=gettext_lazy("Unit"),
    )
    status = models.CharField(
        max_length=12,
        choices=ObjectiveStatus.choices,
        default=ObjectiveStatus.PLANNED,
        verbose_name=gettext_lazy("Status"),
    )
    progress_percent = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name=gettext_lazy("Progress (%)"),
    )
    last_monitoring_period = models.ForeignKey(
        "PlanningMonitoringPeriod",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="consolidated_objectives",
        editable=False,
        verbose_name=gettext_lazy("Last monitoring period"),
    )

    class Meta:
        verbose_name = gettext_lazy("IT strategic objective")
        verbose_name_plural = gettext_lazy("IT strategic objectives")
        ordering = ["status", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_ict_objective_unit_code",
            ),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_ict_objective_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": gettext("A goal achieved must be at 100%.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.only("code", "unit_id").get(pk=self.pk)
            if previous.code != self.code or previous.unit_id != self.unit_id:
                raise ValidationError(gettext("The code and scope of the objective are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def _resolved_definition(self):
        if getattr(self, "_definition_resolved", False):
            return getattr(self, "resolved_definition", None)
        today = timezone.localdate()
        definitions = self.versions.select_related("owner", "plan_revision__plan__cycle").prefetch_related(
            "services", "processes"
        )
        active = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                start_date__lte=today,
                target_date__gte=today,
            )
            .order_by("-start_date", "-plan_revision__approved_at")
            .first()
        )
        if active:
            return active
        ended = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                target_date__lt=today,
            )
            .order_by("-target_date", "-plan_revision__approved_at")
            .first()
        )
        if ended:
            return ended
        return (
            definitions.filter(
                plan_revision__state="APPROVED",
                start_date__gt=today,
            )
            .order_by("start_date", "plan_revision__approved_at")
            .first()
        )

    @property
    def title(self) -> str:
        definition = self._resolved_definition()
        return definition.title if definition else self.code

    @property
    def description(self) -> str:
        definition = self._resolved_definition()
        return definition.description if definition else ""

    @property
    def target_description(self) -> str:
        definition = self._resolved_definition()
        return definition.target_description if definition else ""

    @property
    def start_date(self):
        definition = self._resolved_definition()
        return definition.start_date if definition else None

    @property
    def target_date(self):
        definition = self._resolved_definition()
        return definition.target_date if definition else None

    @property
    def owner(self):
        definition = self._resolved_definition()
        return definition.owner if definition else None

    @property
    def owner_id(self):
        definition = self._resolved_definition()
        return definition.owner_id if definition else None

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.target_date
            and self.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
            and self.target_date < timezone.localdate()
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class DecisionStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Pending")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In implementation")
    IMPLEMENTED = "IMPLEMENTED", gettext_lazy("Implemented")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class GovernanceDecision(TimeStampedUUIDModel):
    reference = models.CharField(max_length=60, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="decisions",
        verbose_name=gettext_lazy("Unit"),
    )
    decision_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="governance_decisions",
        verbose_name=gettext_lazy("Decision-making body"),
    )
    decided_on = models.DateField(verbose_name=gettext_lazy("Date of decision"))
    decision = models.TextField(verbose_name=gettext_lazy("Decision"))
    rationale = models.TextField(verbose_name=gettext_lazy("Reason"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_governance_decisions",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
    status = models.CharField(
        max_length=16,
        choices=DecisionStatus.choices,
        default=DecisionStatus.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="governance_decisions",
        verbose_name=gettext_lazy("Objective"),
    )
    evidence_url = models.URLField(blank=True, verbose_name=gettext_lazy("Evidence address"))
    status_note = models.TextField(blank=True, verbose_name=gettext_lazy("Status note"))

    class Meta:
        verbose_name = gettext_lazy("Governance decision")
        verbose_name_plural = gettext_lazy("Governance decisions")
        ordering = ["-decided_on", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "reference"], name="uniq_decision_unit_reference")
        ]

    def _validate_closed_immutability(self) -> None:
        if self._state.adding:
            return
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.status in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}:
            if self.status != previous.status:
                raise ValidationError(
                    {"status": gettext("Implemented or cancelled decisions are closed records.")}
                )
            immutable_fields = (
                "reference",
                "title",
                "decision",
                "rationale",
                "decision_body_id",
                "objective_id",
                "unit_id",
                "owner_id",
                "decided_on",
                "due_date",
                "evidence_url",
                "status_note",
            )
            if any(getattr(self, field) != getattr(previous, field) for field in immutable_fields):
                raise ValidationError(gettext("Implemented or cancelled decisions are closed records."))

    def clean(self) -> None:
        self.reference = self.reference.strip().upper()
        self._validate_closed_immutability()
        if self.decision_body_id:
            if not self.decision_body.active:
                previous_body_id = (
                    type(self).objects.filter(pk=self.pk).values_list("decision_body_id", flat=True).first()
                    if not self._state.adding
                    else None
                )
                if previous_body_id != self.decision_body_id:
                    raise ValidationError({"decision_body": gettext("Select an active decision body.")})
            if self.decision_body.unit_id not in {None, self.unit_id}:
                raise ValidationError(
                    {
                        "decision_body": (
                            gettext("The decision-making body shall be organizational or of the same unit.")
                        )
                    }
                )
        if self.objective_id and self.objective.unit_id not in {None, self.unit_id}:
            raise ValidationError(
                {
                    "objective": gettext(
                        "The decision and objective must belong to the same unit or organizational scope."
                    )
                }
            )
        # The owner implements the decision, so a new owner must be active and able to read it in its unit.
        previous_owner_id = (
            None
            if self._state.adding
            else type(self).objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
        )
        if (
            self.owner_id
            and self.owner_id != previous_owner_id
            and not (
                self.owner.is_active
                and any(
                    has_action_capability(self.owner, capability, "read", unit_id=str(self.unit_id or ""))
                    for capability in GOVERNANCE_READ_CAPABILITIES
                )
            )
        ):
            raise ValidationError(
                {"owner": gettext("The owner must be an active user who can read decisions in this unit.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.reference = self.reference.strip().upper()
        self._validate_closed_immutability()
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date
            and self.due_date < timezone.localdate()
            and self.status not in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
        )

    def __str__(self) -> str:
        return f"{self.reference} — {self.title}"
