from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.identity import ImmutableIdentityModel
from core.models import TimeStampedUUIDModel
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from core.semver import validator as semver_validator


class PublicationState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    REVIEW = "REVIEW", gettext_lazy("In review")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    PUBLISHED = "PUBLISHED", gettext_lazy("Published")
    WITHDRAWN = "WITHDRAWN", gettext_lazy("Withdrawn")


class PublicationCorrectionRequest(TimeStampedUUIDModel):
    class State(models.TextChoices):
        OPEN = "OPEN", pgettext_lazy("editorial correction status", "Open")
        ANSWERED = "ANSWERED", gettext_lazy("Answered")
        CLOSED = "CLOSED", gettext_lazy("Closed")
        CANCELLED = "CANCELLED", gettext_lazy("Cancelled")

    publication = models.ForeignKey(
        "governance.Publication", on_delete=models.PROTECT, related_name="correction_requests"
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="requested_publication_corrections"
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="assigned_publication_corrections"
    )
    description = models.TextField(verbose_name=gettext_lazy("Correction requested"))
    response = models.TextField(blank=True, verbose_name=gettext_lazy("Response"))
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.OPEN, verbose_name=gettext_lazy("Status")
    )
    answered_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = gettext_lazy("Editorial correction request")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["publication"],
                condition=models.Q(state__in=["OPEN", "ANSWERED"]),
                name="one_active_publication_correction",
            )
        ]

    def __str__(self):
        return f"{gettext('Editorial correction request')} · {str(self.pk)[:8]}"


class PublicationResource(models.TextChoices):
    SERVICE = "SERVICE", gettext_lazy("Service")
    PROCESS = "PROCESS", gettext_lazy("Process")
    SUPPLIER = "SUPPLIER", gettext_lazy("Supplier")
    CONTRACT = "CONTRACT", gettext_lazy("Contract")
    PAGE = "PAGE", gettext_lazy("Organizational page")
    GUIDING_DOCUMENT = "GUIDING_DOCUMENT", gettext_lazy("Reference document")
    INDICATOR = "INDICATOR", gettext_lazy("Performance indicator")
    PLAN = "PLAN", gettext_lazy("IT plan")


# Resource kinds the public portal actually serves. INDICATOR is deliberately absent: its public
# routes always 404 (indicator publication was removed from the public side; the enum value is
# kept only for historical publications).
_PUBLIC_URL_NAMES = {
    PublicationResource.SERVICE: "public:service-detail",
    PublicationResource.PROCESS: "public:process-detail",
    PublicationResource.SUPPLIER: "public:supplier-detail",
    PublicationResource.CONTRACT: "public:contract-detail",
    PublicationResource.PAGE: "public:page-detail",
    PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
    PublicationResource.PLAN: "public:planning-detail",
}


class Publication(TimeStampedUUIDModel):
    draft_semver = models.CharField(
        gettext_lazy("Semantic version"),
        max_length=80,
        default="0.1.0-alpha.1",
        validators=[semver_validator],
    )
    resource_type = models.CharField(
        max_length=24, choices=PublicationResource.choices, verbose_name=gettext_lazy("Resource type")
    )
    resource_id = models.UUIDField(null=True, blank=True, verbose_name=gettext_lazy("Resource id"))
    slug = models.SlugField(max_length=220, verbose_name=gettext_lazy("URL ID"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    state = models.CharField(
        max_length=12,
        choices=PublicationState.choices,
        default=PublicationState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    draft_payload = models.JSONField(default=dict, verbose_name=gettext_lazy("Draft payload"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_publications",
        verbose_name=gettext_lazy("Created by"),
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_publications",
        verbose_name=gettext_lazy("Updated by"),
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_publications",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_publications",
        verbose_name=gettext_lazy("Reviewer"),
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_publications",
        verbose_name=gettext_lazy("Returned by"),
    )
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Returned at"))
    return_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Return reason"))
    # The draft as the reviewer returned it: the reviewer of the resubmission sees what changed since.
    returned_payload = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Payload when returned")
    )
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="withdrawn_publications",
        verbose_name=gettext_lazy("Withdrawn by"),
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Withdrawn at"))
    withdraw_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Withdraw reason"))

    class Meta:
        verbose_name = gettext_lazy("Publication")
        verbose_name_plural = gettext_lazy("Publications")
        ordering = ["resource_type", "title"]
        constraints = [
            models.UniqueConstraint(
                fields=["resource_type", "resource_id"], name="uniq_publication_resource"
            ),
            models.UniqueConstraint(fields=["resource_type", "slug"], name="uniq_publication_slug"),
        ]

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.resource_type], kwargs={"slug": self.slug})

    def __str__(self) -> str:
        return self.title


class PublishedSnapshot(BusinessVersionMixin, ImmutableIdentityModel):
    semver = version_field()
    semver_scope = ("publication_id",)

    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False, verbose_name=gettext_lazy("Id")
    )
    publication = models.ForeignKey(
        Publication,
        on_delete=models.PROTECT,
        related_name="snapshots",
        verbose_name=gettext_lazy("Publication"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    slug = models.SlugField(max_length=220, verbose_name=gettext_lazy("URL ID"))
    title = models.CharField(max_length=255, verbose_name=gettext_lazy("Title"))
    payload = models.JSONField(verbose_name=gettext_lazy("Payload"))
    search_text = models.TextField(editable=False, verbose_name=gettext_lazy("Search text"))
    checksum = models.CharField(max_length=64, editable=False, verbose_name=gettext_lazy("Checksum"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="approved_snapshots",
        verbose_name=gettext_lazy("Approved by"),
    )
    published_at = models.DateTimeField(
        default=timezone.now, db_index=True, verbose_name=gettext_lazy("Published at")
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Withdrawn at"))

    class Meta:
        verbose_name = gettext_lazy("Published snapshot")
        verbose_name_plural = gettext_lazy("Published snapshots")
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(fields=["publication", "revision"], name="uniq_publication_revision")
        ] + semver_constraints("publication", ["publication"])
        indexes = [
            models.Index(fields=["publication", "withdrawn_at"], name="snapshot_current_idx"),
            models.Index(fields=["slug", "withdrawn_at"], name="snapshot_slug_current_idx"),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            allowed = set(kwargs.get("update_fields") or [])
            if allowed != {"withdrawn_at"}:
                raise ValidationError(gettext("Published snapshots are immutable."))
        searchable_payload = json.dumps(self.payload, ensure_ascii=False, default=str)
        self.search_text = f"{self.title}\n{searchable_payload}"[:20_000]
        encoded = json.dumps(
            {"slug": self.slug, "title": self.title, "payload": self.payload},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        self.checksum = hashlib.sha256(encoded).hexdigest()
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.publication.resource_type], kwargs={"slug": self.slug})

    @property
    def public_url(self) -> str | None:
        """The live public-portal URL for this snapshot, or None if its resource kind has no public page.

        Indicator publication was removed from the public side (docs/nginx already block it; the
        resource kind is kept only so historical publications still resolve on the management side).
        """
        name = _PUBLIC_URL_NAMES.get(self.publication.resource_type)
        return reverse(name, kwargs={"slug": self.slug}) if name else None

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Published snapshots cannot be deleted."))
