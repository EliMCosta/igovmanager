"""Built-in source catalogs, independent of user-imported control releases."""

from django.db import models
from django.utils.translation import gettext_lazy as _

from compliance.models import ImmutableCatalogModel
from core.models import TimeStampedUUIDModel


class SCFReferenceEdition(ImmutableCatalogModel, TimeStampedUUIDModel):
    version = models.CharField(max_length=32, unique=True, verbose_name=_("Version"))
    source_hash = models.CharField(max_length=64, verbose_name=_("Source hash"))
    catalog_hash = models.CharField(max_length=64, verbose_name=_("Catalog hash"))
    matrix_hash = models.CharField(max_length=64, verbose_name=_("Matrix hash"))

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("SCF reference edition")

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

    class Meta:
        abstract = True
        ordering = ["edition__version", "source_order", "code"]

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
