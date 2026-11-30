from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy, pgettext_lazy

from core.identity import ImmutableIdentityModel
from core.models import TimeStampedUUIDModel

from .models import Contract


class ImportStatus(models.TextChoices):
    UPLOADED = "UPLOADED", gettext_lazy("Received")
    VALIDATED = "VALIDATED", gettext_lazy("Validated")
    PROCESSING = "PROCESSING", gettext_lazy("Processing")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    FAILED = "FAILED", gettext_lazy("Failed")


class ImportBatch(TimeStampedUUIDModel):
    original_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Original name"))
    status = models.CharField(
        max_length=16,
        choices=ImportStatus.choices,
        default=ImportStatus.UPLOADED,
        verbose_name=gettext_lazy("Status"),
    )
    source_hash = models.CharField(max_length=64, verbose_name=gettext_lazy("Source hash"))
    source_content = models.BinaryField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Source content")
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="imports",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    parameters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Parameters"))
    summary = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Summary"))
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Confirmed at"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))

    class Meta:
        verbose_name = gettext_lazy("Import batch")
        verbose_name_plural = gettext_lazy("Import batches")
        ordering = ["-created_at"]
        constraints = [
            # The file of a failed batch can be sent again.
            models.UniqueConstraint(
                fields=["source_hash"],
                condition=~models.Q(status=ImportStatus.FAILED),
                name="uniq_import_source_hash_unless_failed",
            )
        ]


class ImportRowStatus(models.TextChoices):
    VALID = "VALID", gettext_lazy("Valid")
    WARNING = "WARNING", gettext_lazy("With reservations")
    INVALID = "INVALID", gettext_lazy("Invalid")
    IMPORTED = "IMPORTED", gettext_lazy("Imported")


class ImportRow(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.CASCADE, related_name="rows", verbose_name=gettext_lazy("Batch")
    )
    row_number = models.PositiveIntegerField(verbose_name=gettext_lazy("Row number"))
    raw_data = models.JSONField(verbose_name=gettext_lazy("Raw data"))
    normalized_data = models.JSONField(default=dict, verbose_name=gettext_lazy("Normalized data"))
    status = models.CharField(
        max_length=12, choices=ImportRowStatus.choices, verbose_name=gettext_lazy("Status")
    )
    messages = models.JSONField(default=list, verbose_name=gettext_lazy("Messages"))
    contract = models.ForeignKey(
        Contract, on_delete=models.SET_NULL, null=True, blank=True, verbose_name=gettext_lazy("Contract")
    )

    class Meta:
        verbose_name = gettext_lazy("Import row")
        verbose_name_plural = gettext_lazy("Import rows")
        ordering = ["row_number"]
        constraints = [models.UniqueConstraint(fields=["batch", "row_number"], name="uniq_import_row")]


class ExportFormat(models.TextChoices):
    CSV = "CSV", "CSV"
    XLSX = "XLSX", "XLSX"
    PDF = "PDF", "PDF"
    HTML = "HTML", "HTML"


class ExportStatus(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    PROCESSING = "PROCESSING", gettext_lazy("Processing")
    READY = "READY", gettext_lazy("Ready")
    FAILED = "FAILED", gettext_lazy("Failed")


class ExportRequest(TimeStampedUUIDModel):
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="exports",
        verbose_name=gettext_lazy("Requested by"),
    )
    format = models.CharField(max_length=8, choices=ExportFormat.choices, verbose_name=gettext_lazy("Format"))
    resource = models.CharField(max_length=32, default="CONTRACTS", verbose_name=gettext_lazy("Resource"))
    parameters = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Parameters"))
    status = models.CharField(
        max_length=12,
        choices=ExportStatus.choices,
        default=ExportStatus.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    filename = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Filename"))
    content_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Content type"))
    file = models.FileField(
        upload_to="exports/",
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("File"),
    )
    legacy_content = models.BinaryField(
        db_column="content",
        null=True,
        blank=True,
        editable=False,
        verbose_name=gettext_lazy("Content"),
    )
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Expires at"))
    downloaded_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Downloaded at"))

    def save(self, *args, **kwargs):
        from core.localization import locale_snapshot

        if self._state.adding:
            self.parameters = {**self.parameters, "locale": locale_snapshot()}
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Export request")
        verbose_name_plural = gettext_lazy("Export requests")
        ordering = ["-created_at"]

    @property
    def resource_label(self):
        from governance.services.export_registry import RESOURCES

        resource = RESOURCES.get(self.resource)
        return resource.label if resource else gettext_lazy("Contracts")

    @property
    def expired(self) -> bool:
        return bool(self.expires_at and self.expires_at < timezone.now())

    @property
    def content(self) -> bytes | None:
        if self.file:
            try:
                with self.file.open("rb") as handle:
                    return handle.read()
            except FileNotFoundError:
                return None
        if self.legacy_content is not None:
            return bytes(self.legacy_content)
        return None

    @content.setter
    def content(self, value: bytes | memoryview | None) -> None:
        self.file = ""
        self.legacy_content = value

    @property
    def has_content(self) -> bool:
        annotated = getattr(self, "_has_content", None)
        if annotated is not None:
            return bool(annotated)
        return bool(self.file) or bool(self.legacy_content)

    @property
    def availability_label(self):
        if self.expired:
            return pgettext_lazy("export availability", "Expired")
        if self.status == ExportStatus.READY and not self.has_content:
            return gettext_lazy("File unavailable")
        return self.get_status_display()

    @property
    def available(self) -> bool:
        return bool(self.status == ExportStatus.READY and self.has_content and not self.expired)
