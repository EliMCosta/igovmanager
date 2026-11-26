from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext, gettext_lazy

from core.models import (  # noqa: F401  GovernanceSettings and default_alert_days are re-exported
    CapabilityCode,
    GovernanceSettings,
    OrganizationUnit,
    TimeStampedUUIDModel,
    default_alert_days,
)
from core.permissions import has_action_capability
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from governance import performance
from governance.models.common import GuidingDocumentKind, GuidingDocumentRevisionState
from governance.models.planning import PlanningVisibility
from governance.models.strategy import GovernanceBody


class GuidingDocumentVisibility(models.TextChoices):
    INTERNAL = "INTERNAL", gettext_lazy("Internal")
    PUBLISHABLE = "PUBLISHABLE", gettext_lazy("Publishable")


class GuidingDocumentSourceKind(models.TextChoices):
    FILE = "FILE", gettext_lazy("PDF file")
    LINK = "LINK", gettext_lazy("Official link")


class GuidingDocument(TimeStampedUUIDModel):
    code = models.CharField(max_length=80, verbose_name=gettext_lazy("Code"))
    kind = models.CharField(
        max_length=24, choices=GuidingDocumentKind.choices, verbose_name=gettext_lazy("Kind")
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_documents",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_guiding_documents",
        verbose_name=gettext_lazy("Owner"),
    )
    slug = models.SlugField(max_length=220, unique=True, blank=True, verbose_name=gettext_lazy("URL ID"))
    visibility = models.CharField(
        max_length=12,
        choices=GuidingDocumentVisibility.choices,
        default=GuidingDocumentVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )
    current_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_documents",
        verbose_name=gettext_lazy("Current revision"),
    )

    class Meta:
        verbose_name = gettext_lazy("Guiding document")
        verbose_name_plural = gettext_lazy("Guiding documents")
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_guiding_document_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_guiding_document_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN and self.unit_id:
            raise ValidationError({"unit": gettext("Organizational plans should have organizational scope.")})
        previous = (
            type(self).objects.filter(pk=self.pk).values("unit_id", "kind", "owner_id").first()
            if self.pk
            else None
        )
        if (
            previous
            and (previous["unit_id"] != self.unit_id or previous["kind"] != self.kind)
            and self.revisions.exists()
        ):
            raise ValidationError(
                gettext("The type and scope of the document cannot change after creating a revision.")
            )
        if self.owner_id and (
            previous is None
            or previous["owner_id"] != self.owner_id
            or previous["unit_id"] != self.unit_id
        ):
            if not self.owner.is_active:
                raise ValidationError(
                    {"owner": gettext("The person responsible for the document shall be active.")}
                )
            if not has_action_capability(
                self.owner,
                CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError(
                    {"owner": gettext("The person responsible shall act within the scope of the document.")}
                )
        if self.current_revision_id and self.current_revision.document_id != self.pk:
            raise ValidationError(
                {"current_revision": gettext("The current revision must belong to the document.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(self.code)[:180] or "guiding-document"
            if self.unit_id:
                base = f"{base}-{str(self.unit_id)[:8]}"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.current_revision_id:
            return f"{self.code} — {self.current_revision.title}"
        return self.code


def guiding_document_upload_path(instance: GuidingDocumentRevision, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"governance/guiding-documents/{instance.document_id}/{uuid.uuid4()}{suffix}"


class GuidingDocumentRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("document_id",)

    _FROZEN_AFTER_SUBMISSION = (
        "document_id",
        "revision",
        "title",
        "summary",
        "issuer",
        "reference",
        "jurisdiction",
        "approval_body_id",
        "published_on",
        "effective_from",
        "effective_to",
        "next_review",
        "catalog_release_id",
        "source_kind",
        "url",
        "original_name",
        "mime_type",
        "size",
        "source_sha256",
        "content_hash",
        "content_hash_version",
        "created_by_id",
        "submitted_by_id",
        "submitted_at",
        "mission",
        "vision",
        "values",
    )

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="revisions",
        verbose_name=gettext_lazy("Document"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    state = models.CharField(
        max_length=12,
        choices=GuidingDocumentRevisionState.choices,
        default=GuidingDocumentRevisionState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    summary = models.TextField(verbose_name=gettext_lazy("Summary"))
    mission = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational plan mission."),
        verbose_name=gettext_lazy("Mission"),
    )
    vision = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational plan vision."),
        verbose_name=gettext_lazy("Vision"),
    )
    values = models.TextField(
        blank=True,
        help_text=gettext_lazy("Organizational values, one per line."),
        verbose_name=gettext_lazy("Values"),
    )
    issuer = models.CharField(max_length=255, verbose_name=gettext_lazy("Issuer"))
    reference = models.CharField(max_length=180, verbose_name=gettext_lazy("Reference"))
    jurisdiction = models.CharField(max_length=180, blank=True, verbose_name=gettext_lazy("Jurisdiction"))
    approval_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
        verbose_name=gettext_lazy("Approving body"),
    )
    published_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Published on"))
    effective_from = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Start of validity"))
    effective_to = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("End of term"))
    next_review = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Next revision"))
    catalog_release = models.ForeignKey(
        "compliance.SCFCatalogRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_document_revisions",
        verbose_name=gettext_lazy("SCF catalog version"),
    )
    controls = models.ManyToManyField(
        "compliance.SCFControl",
        blank=True,
        related_name="guiding_document_revisions",
        verbose_name=gettext_lazy("Controls"),
    )
    source_kind = models.CharField(
        max_length=8, choices=GuidingDocumentSourceKind.choices, verbose_name=gettext_lazy("Official source")
    )
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))
    file = models.FileField(
        upload_to=guiding_document_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("PDF file"),
    )
    original_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Original name"))
    mime_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Mime type"))
    size = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Size"))
    source_sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Source sha256"))
    content_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Content hash")
    )
    # Existing submissions used the first hash format; new submissions explicitly select the current one.
    content_hash_version = models.PositiveSmallIntegerField(default=1, db_default=1, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_guiding_document_revisions",
        verbose_name=gettext_lazy("Created by"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_guiding_document_revisions",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_guiding_document_revisions",
        verbose_name=gettext_lazy("Reviewer"),
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_guiding_document_revisions",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="revoked_guiding_document_revisions",
        verbose_name=gettext_lazy("Revoked by"),
    )
    revoked_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Revoked at"))
    revoke_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Revoke reason"))

    class Meta:
        verbose_name = gettext_lazy("Guiding document revision")
        verbose_name_plural = gettext_lazy("Guiding document revisions")
        ordering = ["document", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "revision"],
                name="uniq_guiding_document_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(
                    state__in=[
                        GuidingDocumentRevisionState.DRAFT,
                        GuidingDocumentRevisionState.REVIEW,
                        GuidingDocumentRevisionState.RETURNED,
                    ]
                ),
                name="uniq_guiding_document_open_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(state=GuidingDocumentRevisionState.APPROVED),
                name="uniq_guiding_document_approved_revision",
            ),
        ] + semver_constraints("guiding", ["document"])
        indexes = [
            models.Index(fields=["state", "next_review"], name="guiding_doc_review_idx"),
            models.Index(fields=["state", "effective_to"], name="guiding_doc_expiry_idx"),
        ]

    def clean(self) -> None:
        if self.source_kind == GuidingDocumentSourceKind.FILE:
            if not self.file:
                raise ValidationError({"file": gettext("Select the PDF file.")})
            if self.url:
                raise ValidationError({"url": gettext("A file revision cannot have a link.")})
        elif self.source_kind == GuidingDocumentSourceKind.LINK:
            if not self.url:
                raise ValidationError({"url": gettext("Report the official link.")})
            if self.file:
                raise ValidationError({"file": gettext("A link revision cannot have a file.")})
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError(
                {"effective_to": gettext("The end of the term cannot precede the beginning.")}
            )
        if self.next_review and self.effective_from and self.next_review < self.effective_from:
            raise ValidationError(
                {"next_review": gettext("The review shall not precede the beginning of the period.")}
            )
        # An existing revision keeps a body deactivated after selection, so returning it
        # for correction still saves; submission rechecks the body is active.
        if (
            self.approval_body_id
            and not self.approval_body.active
            and not type(self).objects.filter(pk=self.pk, approval_body_id=self.approval_body_id).exists()
        ):
            raise ValidationError({"approval_body": gettext("Select an active approving body.")})
        if self.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
            if self.catalog_release_id:
                raise ValidationError(
                    {"catalog_release": gettext("Organizational plans do not use SCF catalog.")}
                )
            if not self.effective_from or not self.effective_to:
                raise ValidationError(
                    {"effective_from": gettext("Enter the full validity period of the organizational plan.")}
                )
            if not self.approval_body_id:
                raise ValidationError(
                    {"approval_body": gettext("Enter the body that approves the organizational plan.")}
                )
        elif not self.catalog_release_id:
            raise ValidationError(
                {"catalog_release": gettext("Select the SCF catalog applicable to the document.")}
            )
        if self.approval_body_id and self.approval_body.unit_id not in {
            None,
            self.document.unit_id,
        }:
            raise ValidationError(
                {"approval_body": gettext("The approving body shall be organizational or of the same unit.")}
            )

    @property
    def effective_status(self) -> str:
        if self.state == GuidingDocumentRevisionState.REVOKED:
            return "REVOKED"
        if (
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.effective_to
            and self.effective_to < timezone.localdate()
        ):
            return "EXPIRED"
        return self.state

    @property
    def review_due(self) -> bool:
        return bool(
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.next_review
            and self.next_review <= timezone.localdate()
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            if self.state != GuidingDocumentRevisionState.DRAFT:
                raise ValidationError(gettext("A revision should be created as a draft."))
        else:
            previous = type(self).objects.get(pk=self.pk)
            allowed_transitions = {
                GuidingDocumentRevisionState.DRAFT: {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.REVIEW,
                },
                GuidingDocumentRevisionState.REVIEW: {
                    GuidingDocumentRevisionState.REVIEW,
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.APPROVED,
                },
                GuidingDocumentRevisionState.RETURNED: {
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.REVIEW,
                },
            }
            if self.state not in allowed_transitions.get(previous.state, set()):
                if previous.state == GuidingDocumentRevisionState.REVIEW:
                    raise ValidationError(gettext("Submission reviews are immutable."))
                raise ValidationError(gettext("Approved reviews are immutable."))
            if (
                previous.state == GuidingDocumentRevisionState.REVIEW
                and self.state != GuidingDocumentRevisionState.RETURNED
            ):
                changed = any(
                    getattr(previous, field) != getattr(self, field)
                    for field in self._FROZEN_AFTER_SUBMISSION
                )
                if previous.file.name != self.file.name:
                    changed = True
                if changed:
                    raise ValidationError(gettext("Submission reviews are immutable."))
        self.clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}:
            raise ValidationError(gettext("Only editable revisions can be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1} — {value2}").format(
            value0=f"{self.document.code}", value1=f"{self.revision}", value2=f"{self.title}"
        )


class InstitutionalTheme(TimeStampedUUIDModel):
    """Strategic theme grouping institutional objectives within an institutional plan revision."""

    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_themes",
        verbose_name=gettext_lazy("Review of the organizational document"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational theme")
        verbose_name_plural = gettext_lazy("Organizational themes")
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "code"],
                name="uniq_institutional_theme_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self.document_revision_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {"document_revision": gettext("Themes can only integrate organizational plans.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError(gettext("The review of the theme is immutable."))
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Themes can only change in an editable review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Themes can only be deleted from an editable review."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class InstitutionalObjective(TimeStampedUUIDModel):
    """Stable identity for an OEI throughout revisions of one institutional plan."""

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="institutional_objectives",
        verbose_name=gettext_lazy("Document"),
    )
    code = models.CharField(max_length=60, verbose_name=gettext_lazy("Code"))

    class Meta:
        verbose_name = gettext_lazy("Organizational objective")
        verbose_name_plural = gettext_lazy("Organizational objectives")
        ordering = ["document", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "code"],
                name="uniq_institutional_objective_document_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {"document": gettext("organizational objectives can only belong to organizational plans.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_id != self.document_id or previous.code != self.code:
                raise ValidationError(
                    gettext("The document and code of the organizational objective are immutable.")
                )
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.versions.exists():
            raise ValidationError(gettext("An organizational goal with version history cannot be deleted."))
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return self.code


class InstitutionalObjectiveVersion(TimeStampedUUIDModel):
    objective = models.ForeignKey(
        InstitutionalObjective,
        on_delete=models.PROTECT,
        related_name="versions",
        verbose_name=gettext_lazy("Objective"),
    )
    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_objective_versions",
        verbose_name=gettext_lazy("Review of the organizational document"),
    )
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    expected_outcome = models.TextField(verbose_name=gettext_lazy("Expected result"))
    theme = models.ForeignKey(
        InstitutionalTheme,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="objectives",
        verbose_name=gettext_lazy("Strategic theme"),
    )
    sort_order = models.PositiveSmallIntegerField(default=100, verbose_name=gettext_lazy("Display order"))
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
        verbose_name=gettext_lazy("Visibility"),
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational objective version")
        verbose_name_plural = gettext_lazy("Organizational objective versions")
        ordering = ["sort_order", "objective__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "objective"],
                name="uniq_institutional_objective_revision",
            )
        ]

    def clean(self) -> None:
        if not self.document_revision_id or not self.objective_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError(
                {
                    "document_revision": gettext(
                        "organizational objectives can only integrate organizational plans."
                    )
                }
            )
        if self.objective.document_id != self.document_revision.document_id:
            raise ValidationError(
                {
                    "objective": gettext(
                        "The organizational objective must belong to the same organizational plan."
                    )
                }
            )
        if self.theme_id and self.theme.document_revision_id != self.document_revision_id:
            raise ValidationError({"theme": gettext("The theme should be the same.")})
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("organizational objectives can only change in an editable review."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError(gettext("The review of the organizational objective is unchangeable."))
            if previous.objective_id != self.objective_id:
                raise ValidationError(gettext("The identity of the organizational goal is unchangeable."))
        self.full_clean()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(
                gettext("organizational objectives can only be deleted from an editable review.")
            )
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if not objective.versions.exists():
            objective.delete()
        return result

    @property
    def code(self) -> str:
        return self.objective.code

    def __str__(self) -> str:
        return f"{self.objective.code} — {self.title}"


class InstitutionalIndicatorTarget(TimeStampedUUIDModel):
    """Annual quantitative target for an institutional objective indicator."""

    institutional_objective_version = models.ForeignKey(
        InstitutionalObjectiveVersion,
        on_delete=models.CASCADE,
        related_name="indicator_targets",
        verbose_name=gettext_lazy("Organizational objective version"),
    )
    indicator = models.ForeignKey(
        "PerformanceIndicator",
        on_delete=models.PROTECT,
        related_name="institutional_targets",
        verbose_name=gettext_lazy("Plan indicator"),
    )
    fiscal_year = models.PositiveSmallIntegerField(verbose_name=gettext_lazy("Fiscal year"))
    baseline_value = models.DecimalField(
        max_digits=20, decimal_places=4, null=True, blank=True, verbose_name=gettext_lazy("Reference value")
    )
    target_value = models.DecimalField(
        max_digits=20, decimal_places=4, verbose_name=gettext_lazy("Target value")
    )

    class Meta:
        verbose_name = gettext_lazy("Organizational indicator target")
        verbose_name_plural = gettext_lazy("Organizational indicator targets")
        ordering = ["institutional_objective_version", "indicator__code", "fiscal_year"]
        constraints = [
            models.UniqueConstraint(
                fields=["institutional_objective_version", "indicator", "fiscal_year"],
                name="uniq_institutional_indicator_target",
            )
        ]

    def clean(self) -> None:
        if not self.institutional_objective_version_id or not self.indicator_id:
            return
        if self.indicator.institutional_objective_id != self.institutional_objective_version.objective_id:
            raise ValidationError(
                {"indicator": gettext("The indicator shall be linked to this organizational objective.")}
            )
        revision = self.institutional_objective_version.document_revision
        if self.fiscal_year is not None:
            if revision.effective_from and self.fiscal_year < revision.effective_from.year:
                raise ValidationError(
                    {"fiscal_year": gettext("The exercise shall not precede the beginning of the plan.")}
                )
            if revision.effective_to and self.fiscal_year > revision.effective_to.year:
                raise ValidationError(
                    {"fiscal_year": gettext("The exercise cannot exceed the end of the plan.")}
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.institutional_objective_version_id != self.institutional_objective_version_id:
                raise ValidationError(
                    gettext("The version of the organizational goal of the goal is unchangeable.")
                )
        revision_state = (
            GuidingDocumentRevision.objects.filter(
                pk=self.institutional_objective_version.document_revision_id
            )
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Goals can only change in an editable review."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.institutional_objective_version.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError(gettext("Targets can only be deleted from an editable review."))
        return super().delete(*args, **kwargs)

    def progress(self, measurement, today=None):
        return performance.key_result(
            direction=self.indicator.direction,
            baseline=self.baseline_value,
            target=self.target_value,
            value=measurement.actual_value if measurement else None,
            start=date(self.fiscal_year, 1, 1),
            end=date(self.fiscal_year, 12, 31),
            today=today or timezone.localdate(),
        )

    def __str__(self) -> str:
        return f"{self.indicator.code} {self.fiscal_year} — {self.target_value}"
