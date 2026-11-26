"""Per-instance local translation overlay for immutable SCF catalogs (CC BY-ND 4.0 compliant)."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy

from core.models import TimeStampedUUIDModel


class SCFCatalogTranslationKind(models.TextChoices):
    DOMAIN = "DOMAIN", gettext_lazy("Domain")
    CONTROL = "CONTROL", gettext_lazy("Control")
    OBJECTIVE = "OBJECTIVE", gettext_lazy("Assessment objective")
    RISK = "RISK", gettext_lazy("SCF risk")
    THREAT = "THREAT", gettext_lazy("SCF threat")


class SCFCatalogTranslationStatus(models.TextChoices):
    ORIGINAL = "ORIGINAL", gettext_lazy("Original (pending)")
    TRANSLATED = "TRANSLATED", gettext_lazy("Translated")


class SCFCatalogTranslation(TimeStampedUUIDModel):
    """Local per-instance translation keyed by canonical content hash so translations survive SCF upgrades.

    Official SCF tables remain immutable and in English; rows start pre-populated with the
    original English text (status=ORIGINAL) so users, scripts, and MCP assistants can
    translate them directly by editing.
    """

    entity_kind = models.CharField(
        max_length=16,
        choices=SCFCatalogTranslationKind.choices,
        db_index=True,
        verbose_name=gettext_lazy("Entity type"),
    )
    content_hash = models.CharField(
        max_length=64,
        db_index=True,
        verbose_name=gettext_lazy("Content hash"),
    )
    language = models.CharField(
        max_length=16,
        db_index=True,
        verbose_name=gettext_lazy("Language"),
    )
    status = models.CharField(
        max_length=16,
        choices=SCFCatalogTranslationStatus.choices,
        default=SCFCatalogTranslationStatus.ORIGINAL,
        db_index=True,
        verbose_name=gettext_lazy("Status"),
    )
    reference_code = models.CharField(
        max_length=64,
        db_index=True,
        verbose_name=gettext_lazy("Reference code"),
    )
    domain_code = models.CharField(
        max_length=16,
        blank=True,
        db_index=True,
        verbose_name=gettext_lazy("Domain code"),
    )
    latest_edition = models.CharField(
        max_length=32,
        blank=True,
        db_index=True,
        verbose_name=gettext_lazy("Latest edition"),
    )
    source_fields = models.JSONField(
        default=dict,
        verbose_name=gettext_lazy("Original English fields"),
    )
    translated_fields = models.JSONField(
        default=dict,
        verbose_name=gettext_lazy("Translated fields"),
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scf_catalog_translations",
        verbose_name=gettext_lazy("Updated by"),
    )
    translated_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Translated at"),
    )

    class Meta:
        verbose_name = gettext_lazy("SCF catalog translation")
        verbose_name_plural = gettext_lazy("SCF catalog translations")
        ordering = ["language", "entity_kind", "reference_code"]
        constraints = [
            models.UniqueConstraint(
                fields=["entity_kind", "content_hash", "language"],
                name="uniq_scf_translation_kind_hash_lang",
            )
        ]
        indexes = [
            models.Index(
                fields=["language", "entity_kind", "status"],
                name="scf_trans_lang_kind_status_idx",
            ),
            models.Index(
                fields=["language", "latest_edition", "entity_kind", "status"],
                name="scf_trans_edition_filter_idx",
            ),
            models.Index(
                fields=["language", "reference_code"],
                name="scf_trans_lang_code_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"[{self.language}] {self.entity_kind} · {self.reference_code} ({self.status})"
