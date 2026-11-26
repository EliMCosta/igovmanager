"""Built-in source catalogs, independent of user-imported control releases."""

from django.db import models
from django.utils.translation import gettext_lazy as _

from compliance.models import ImmutableCatalogModel
from core.models import TimeStampedUUIDModel


class SCFReferenceEdition(ImmutableCatalogModel, TimeStampedUUIDModel):
    version = models.CharField(max_length=32, unique=True, verbose_name=_("Version"))
    version_year = models.PositiveSmallIntegerField(default=0, verbose_name=_("Version year"))
    version_minor = models.PositiveSmallIntegerField(default=0, verbose_name=_("Version minor"))
    source_hash = models.CharField(max_length=64, verbose_name=_("Source hash"))
    catalog_hash = models.CharField(max_length=64, verbose_name=_("Catalog hash"))
    matrix_hash = models.CharField(max_length=64, verbose_name=_("Matrix hash"))
    catalog_payload = models.BinaryField(blank=True, default=b"", editable=False)
    matrix_payload = models.BinaryField(blank=True, default=b"", editable=False)

    class Meta:
        ordering = ["-version_year", "-version_minor", "-created_at"]
        verbose_name = _("SCF reference edition")

    def save(self, *args, **kwargs):
        if self._state.adding and not self.version_year and not self.version_minor:
            from compliance.scf_versioning import parse_scf_version

            self.version_year, self.version_minor = parse_scf_version(self.version)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"SCF {self.version}"


class SCFCatalogEntry(ImmutableCatalogModel, TimeStampedUUIDModel):
    code = models.CharField(max_length=20, verbose_name=_("Code"))
    grouping = models.CharField(max_length=220, verbose_name=_("Grouping"))
    title = models.CharField(max_length=500, verbose_name=_("Title"))
    description = models.TextField(verbose_name=_("Description"))
    old_code = models.CharField(max_length=80, blank=True, verbose_name=_("Previous code"))
    nist_function = models.CharField(max_length=80, blank=True, verbose_name=_("NIST function"))
    materiality = models.JSONField(default=dict, verbose_name=_("Source materiality"))
    source_order = models.PositiveSmallIntegerField(default=0, verbose_name=_("Display order"))
    source_row = models.PositiveSmallIntegerField(verbose_name=_("Source row"))
    translation_hash = models.CharField(
        max_length=64, blank=True, db_index=True, verbose_name=_("Translation hash")
    )

    class Meta:
        abstract = True
        ordering = ["edition__version", "source_order", "code"]

    def save(self, *args, **kwargs):
        if self._state.adding and not self.translation_hash:
            from compliance.scf_versioning import reference_entry_translation_hash

            self.translation_hash = reference_entry_translation_hash(
                grouping=self.grouping,
                title=self.title,
                description=self.description,
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"SCF {self.edition.version} · {self.code} — {self.title}"


class SCFRiskCatalogEntry(SCFCatalogEntry):
    edition = models.ForeignKey(
        SCFReferenceEdition, on_delete=models.PROTECT, related_name="risks", verbose_name=_("Edition")
    )

    class Meta(SCFCatalogEntry.Meta):
        abstract = False
        verbose_name = _("SCF catalog risk")
        constraints = [models.UniqueConstraint(fields=["edition", "code"], name="uniq_scf_catalog_risk")]


class SCFThreatCatalogEntry(SCFCatalogEntry):
    edition = models.ForeignKey(
        SCFReferenceEdition, on_delete=models.PROTECT, related_name="threats", verbose_name=_("Edition")
    )

    class Meta(SCFCatalogEntry.Meta):
        abstract = False
        verbose_name = _("SCF catalog threat")
        constraints = [models.UniqueConstraint(fields=["edition", "code"], name="uniq_scf_catalog_threat")]
