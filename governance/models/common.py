from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy, pgettext_lazy

from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)


class GuidingDocumentKind(models.TextChoices):
    INSTITUTIONAL_PLAN = "INSTITUTIONAL_PLAN", gettext_lazy("Organizational plan")
    POLICY = "POLICY", gettext_lazy("Policy")
    STANDARD = "STANDARD", gettext_lazy("Standard")
    PROCEDURE = "PROCEDURE", gettext_lazy("Procedure")
    GUIDELINE = "GUIDELINE", gettext_lazy("Guideline")
    LAW = "LAW", gettext_lazy("Law")
    REGULATION = "REGULATION", gettext_lazy("Regulation")
    FRAMEWORK = "FRAMEWORK", gettext_lazy("Framework")
    CONTRACTUAL = "CONTRACTUAL", gettext_lazy("Contractual obligation")


class GuidingDocumentRevisionState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    SUPERSEDED = "SUPERSEDED", pgettext_lazy("revision state", "Replaced")
    REVOKED = "REVOKED", gettext_lazy("Repealed")


class IndicatorManagementLevel(models.TextChoices):
    STRATEGIC = "STRATEGIC", gettext_lazy("Strategic")
    TACTICAL = "TACTICAL", gettext_lazy("Tactical")
    OPERATIONAL = "OPERATIONAL", gettext_lazy("Operational")


class MeasurementState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class MeasurementResult(models.TextChoices):
    MET = "MET", gettext_lazy("Target met")
    WARNING = "WARNING", gettext_lazy("Attention range")
    MISSED = "MISSED", gettext_lazy("Target not met")


class EvaluationState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
