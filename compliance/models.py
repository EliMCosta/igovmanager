from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from compliance.lifecycle import archived, program_write
from core.holders import holder_field, holder_problem, resolved_user_id
from core.holders import register as register_held
from core.identity import ImmutableIdentityModel
from core.models import AuditEvent, CapabilityCode, OrganizationUnit, TimeStampedUUIDModel
from core.permissions import action_capability_candidates, has_action_capability, has_any_capability
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints
from core.visibility import VisibilityFields
from governance.models import (
    Contract,
    GovernanceRisk,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    ITProcess,
    Service,
)


class CatalogImportStatus(models.TextChoices):
    UPLOADED = "UPLOADED", gettext_lazy("Received")
    VALIDATING = "VALIDATING", gettext_lazy("Validating")
    NEEDS_MAPPING = "NEEDS_MAPPING", gettext_lazy("Needs column mapping")
    VALIDATED = "VALIDATED", gettext_lazy("Validated")
    PROCESSING = "PROCESSING", gettext_lazy("Importing")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    FAILED = "FAILED", gettext_lazy("Failed")


class CatalogImportFormat(models.TextChoices):
    CSV_LEGACY = "CSV_LEGACY", gettext_lazy("Legacy CSV")
    XLSX = "XLSX", gettext_lazy("SCF Excel workbook")


class SCFCatalogImport(TimeStampedUUIDModel):
    original_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Original name"))
    import_format = models.CharField(
        max_length=16,
        choices=CatalogImportFormat.choices,
        default=CatalogImportFormat.CSV_LEGACY,
        verbose_name=gettext_lazy("Import format"),
    )
    source_hash = models.CharField(max_length=64, unique=True, verbose_name=gettext_lazy("Source hash"))
    source_content = models.BinaryField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Source content")
    )
    staged_bundle = models.BinaryField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Staged bundle")
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="scf_catalog_imports",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="confirmed_scf_catalog_imports",
        verbose_name=gettext_lazy("Confirmed by"),
    )
    installed_release = models.ForeignKey(
        "SCFCatalogRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="import_batches",
        verbose_name=gettext_lazy("Installed release"),
    )
    status = models.CharField(
        max_length=16,
        choices=CatalogImportStatus.choices,
        default=CatalogImportStatus.UPLOADED,
        verbose_name=gettext_lazy("Status"),
    )
    detected_version = models.CharField(
        max_length=32, blank=True, verbose_name=gettext_lazy("Detected version")
    )
    mapping_overrides = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Mapping overrides")
    )
    equivalence_overrides = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Equivalence overrides")
    )
    summary = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Summary"))
    diff = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Diff"))
    warnings = models.JSONField(default=list, blank=True, verbose_name=gettext_lazy("Warnings"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Confirmed at"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))

    class Meta:
        verbose_name = gettext_lazy("SCF catalog import")
        verbose_name_plural = gettext_lazy("SCF catalog imports")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.original_name} — {self.get_status_display()}"


class ImmutableCatalogModel(ImmutableIdentityModel):
    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("The imported SCF catalog is unchangeable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The imported SCF catalog cannot be deleted."))


class SCFCatalogRelease(ImmutableCatalogModel, TimeStampedUUIDModel):
    version = models.CharField(max_length=32, verbose_name=gettext_lazy("Version"))
    version_year = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Version year"))
    version_minor = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Version minor"))
    source_hash = models.CharField(max_length=64, unique=True, verbose_name=gettext_lazy("Source hash"))
    is_builtin = models.BooleanField(default=False, verbose_name=gettext_lazy("Built-in catalog"))
    source_columns = models.JSONField(default=list, blank=True, verbose_name=gettext_lazy("Source columns"))
    source_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Source name"))
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="scf_catalog_releases",
        verbose_name=gettext_lazy("Imported by"),
    )
    summary = models.JSONField(default=dict, verbose_name=gettext_lazy("Summary"))

    class Meta:
        verbose_name = gettext_lazy("SCF catalog release")
        verbose_name_plural = gettext_lazy("SCF catalog releases")
        ordering = ["-is_builtin", "-version_year", "-version_minor", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["version", "is_builtin"], name="uniq_scf_release_version_origin")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and not self.version_year and not self.version_minor:
            from compliance.scf_versioning import parse_scf_version

            self.version_year, self.version_minor = parse_scf_version(self.version)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        origin = gettext("Built-in") if self.is_builtin else gettext("Preserved import")
        return f"SCF {self.version} · {origin}"


class SCFDomain(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="domains",
        verbose_name=gettext_lazy("Release"),
    )
    code = models.CharField(max_length=16, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    sort_order = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Display order"))
    translation_hash = models.CharField(
        max_length=64, blank=True, db_index=True, verbose_name=gettext_lazy("Translation hash")
    )

    class Meta:
        verbose_name = gettext_lazy("SCF domain")
        verbose_name_plural = gettext_lazy("SCF domains")
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_domain_release_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and not self.translation_hash:
            from compliance.scf_versioning import domain_translation_hash

            self.translation_hash = domain_translation_hash(self.name)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class ControlCadence(models.TextChoices):
    MONTHLY = "MONTHLY", gettext_lazy("Monthly")
    QUARTERLY = "QUARTERLY", gettext_lazy("Quarterly")
    SEMIANNUAL = "SEMIANNUAL", gettext_lazy("Semiannual")
    ANNUAL = "ANNUAL", gettext_lazy("Annual")
    ON_DEMAND = "ON_DEMAND", gettext_lazy("On demand")
    UNSPECIFIED = "UNSPECIFIED", gettext_lazy("Undefined")


class SCFControl(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="controls",
        verbose_name=gettext_lazy("Release"),
    )
    domain = models.ForeignKey(
        SCFDomain, on_delete=models.PROTECT, related_name="controls", verbose_name=gettext_lazy("Domain")
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name=gettext_lazy("Upper unit"),
    )
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    source_domain_name = models.CharField(max_length=220, verbose_name=gettext_lazy("Source domain name"))
    title = models.CharField(max_length=500, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    cadence = models.CharField(
        max_length=16,
        choices=ControlCadence.choices,
        default=ControlCadence.UNSPECIFIED,
        verbose_name=gettext_lazy("Cadence"),
    )
    source_cadence = models.CharField(max_length=80, blank=True, verbose_name=gettext_lazy("Source cadence"))
    question = models.TextField(blank=True, verbose_name=gettext_lazy("Question"))
    weight = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(10)],
        verbose_name=gettext_lazy("Weight"),
    )
    pptdf = models.CharField(max_length=40, blank=True, verbose_name=gettext_lazy("Pptdf"))
    nist_function = models.CharField(max_length=40, blank=True, verbose_name=gettext_lazy("Nist function"))
    scrm_tiers = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Scrm tiers"))
    solutions = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Solutions"))
    maturity_criteria = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Maturity criteria")
    )
    community_reference = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("Community reference")
    )
    errata = models.TextField(blank=True, verbose_name=gettext_lazy("Errata"))
    deprecated = models.BooleanField(default=False, verbose_name=gettext_lazy("Deprecated"))
    content_hash = models.CharField(max_length=64, verbose_name=gettext_lazy("Content hash"))
    requirement_hash = models.CharField(
        max_length=64, blank=True, db_index=True, verbose_name=gettext_lazy("Requirement hash")
    )
    body_hash = models.CharField(
        max_length=64, blank=True, db_index=True, verbose_name=gettext_lazy("Canonical body hash")
    )
    translation_hash = models.CharField(
        max_length=64, blank=True, db_index=True, verbose_name=gettext_lazy("Translation hash")
    )
    source_values = models.JSONField(
        default=list, blank=True, verbose_name=gettext_lazy("Original source values")
    )
    source_order = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Source order"))

    class Meta:
        verbose_name = gettext_lazy("SCF control")
        verbose_name_plural = gettext_lazy("SCF controls")
        ordering = ["source_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_control_release_code")
        ]
        indexes = [
            models.Index(fields=["release", "domain", "deprecated"], name="scf_control_filter_idx"),
            models.Index(fields=["release", "weight"], name="scf_control_weight_idx"),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            from compliance.scf_versioning import (
                control_body_hash,
                control_requirement_hash,
                control_translation_hash,
            )

            if not self.requirement_hash:
                self.requirement_hash = control_requirement_hash(
                    code=self.code,
                    title=self.title,
                    description=self.description,
                    question=self.question,
                    maturity_criteria=self.maturity_criteria,
                    deprecated=self.deprecated,
                    objectives=(),
                )
            if not self.body_hash:
                self.body_hash = control_body_hash(
                    title=self.title,
                    description=self.description,
                    question=self.question,
                    maturity_criteria=self.maturity_criteria,
                    deprecated=self.deprecated,
                    objective_statements=(),
                )
            if not self.translation_hash:
                self.translation_hash = control_translation_hash(
                    title=self.title,
                    description=self.description,
                    question=self.question,
                    maturity_criteria=self.maturity_criteria,
                    solutions=self.solutions,
                )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class SCFAssessmentObjective(ImmutableCatalogModel, TimeStampedUUIDModel):
    control = models.ForeignKey(SCFControl, on_delete=models.PROTECT, related_name="assessment_objectives")
    code = models.CharField(max_length=64)
    statement = models.TextField()
    statement_hash = models.CharField(max_length=64, blank=True, db_index=True)
    source_row = models.PositiveSmallIntegerField()
    source_metadata = models.JSONField(default=dict)

    class Meta:
        ordering = ["source_row"]
        constraints = [
            models.UniqueConstraint(fields=["control", "code"], name="uniq_scf_control_objective_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and not self.statement_hash:
            from compliance.scf_versioning import objective_statement_hash

            self.statement_hash = objective_statement_hash(self.statement)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.code


class EquivalenceMatchKind(models.TextChoices):
    EXACT_CODE = "EXACT_CODE", gettext_lazy("Same code")
    CONTENT_EXACT = "CONTENT_EXACT", gettext_lazy("Identical content")
    MANUAL = "MANUAL", gettext_lazy("Confirmed mapping")


class SCFControlEquivalence(ImmutableCatalogModel, TimeStampedUUIDModel):
    """Immutable mapping linking a control in an older SCF release to its counterpart in a newer release."""

    source_release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="outgoing_control_equivalences",
        verbose_name=gettext_lazy("Source release"),
    )
    target_release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="incoming_control_equivalences",
        verbose_name=gettext_lazy("Target release"),
    )
    source_control = models.ForeignKey(
        SCFControl,
        on_delete=models.PROTECT,
        related_name="outgoing_equivalences",
        verbose_name=gettext_lazy("Source control"),
    )
    target_control = models.ForeignKey(
        SCFControl,
        on_delete=models.PROTECT,
        related_name="incoming_equivalences",
        verbose_name=gettext_lazy("Target control"),
    )
    match_kind = models.CharField(
        max_length=16,
        choices=EquivalenceMatchKind.choices,
        default=EquivalenceMatchKind.EXACT_CODE,
        verbose_name=gettext_lazy("Match kind"),
    )
    content_equal = models.BooleanField(default=False, verbose_name=gettext_lazy("Identical content"))

    class Meta:
        verbose_name = gettext_lazy("SCF control equivalence")
        verbose_name_plural = gettext_lazy("SCF control equivalences")
        constraints = [
            models.UniqueConstraint(
                fields=["source_release", "target_release", "source_control"],
                name="uniq_scf_ctrl_equiv_source",
            ),
            models.UniqueConstraint(
                fields=["source_release", "target_release", "target_control"],
                name="uniq_scf_ctrl_equiv_target",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source_control.code} -> {self.target_control.code} ({self.match_kind})"


class SCFObjectiveEquivalence(ImmutableCatalogModel, TimeStampedUUIDModel):
    """Immutable mapping linking an Assessment Objective across SCF releases."""

    control_equivalence = models.ForeignKey(
        SCFControlEquivalence,
        on_delete=models.PROTECT,
        related_name="objective_equivalences",
        verbose_name=gettext_lazy("Control equivalence"),
    )
    source_objective = models.ForeignKey(
        SCFAssessmentObjective,
        on_delete=models.PROTECT,
        related_name="outgoing_equivalences",
        verbose_name=gettext_lazy("Source objective"),
    )
    target_objective = models.ForeignKey(
        SCFAssessmentObjective,
        on_delete=models.PROTECT,
        related_name="incoming_equivalences",
        verbose_name=gettext_lazy("Target objective"),
    )
    match_kind = models.CharField(
        max_length=16,
        choices=EquivalenceMatchKind.choices,
        default=EquivalenceMatchKind.EXACT_CODE,
        verbose_name=gettext_lazy("Match kind"),
    )

    class Meta:
        verbose_name = gettext_lazy("SCF objective equivalence")
        verbose_name_plural = gettext_lazy("SCF objective equivalences")
        constraints = [
            models.UniqueConstraint(
                fields=["control_equivalence", "source_objective"],
                name="uniq_scf_ao_equiv_source",
            ),
            models.UniqueConstraint(
                fields=["control_equivalence", "target_objective"],
                name="uniq_scf_ao_equiv_target",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source_objective.code} -> {self.target_objective.code}"


class ReferenceSourceKind(models.TextChoices):
    PROFILE = "PROFILE", gettext_lazy("SCF profile")
    EXTERNAL = "EXTERNAL", gettext_lazy("Law, regulation or framework")


class SCFReferenceSource(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="reference_sources",
        verbose_name=gettext_lazy("Release"),
    )
    key = models.CharField(max_length=190, verbose_name=gettext_lazy("Key"))
    name = models.CharField(max_length=500, verbose_name=gettext_lazy("Name"))
    raw_header = models.TextField(verbose_name=gettext_lazy("Raw header"))
    kind = models.CharField(
        max_length=12, choices=ReferenceSourceKind.choices, verbose_name=gettext_lazy("List")
    )
    header_lines = models.JSONField(default=list, verbose_name=gettext_lazy("Header lines"))
    source_order = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Source order"))
    mapping_count = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Mapping count"))

    class Meta:
        verbose_name = gettext_lazy("SCF reference source")
        verbose_name_plural = gettext_lazy("SCF reference sources")
        ordering = ["kind", "source_order", "name"]
        constraints = [models.UniqueConstraint(fields=["release", "key"], name="uniq_scf_source_release_key")]

    def __str__(self) -> str:
        return self.name


class SCFReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    source = models.ForeignKey(
        SCFReferenceSource,
        on_delete=models.PROTECT,
        related_name="references",
        verbose_name=gettext_lazy("Origin"),
    )
    reference = models.TextField(verbose_name=gettext_lazy("Reference"))

    class Meta:
        verbose_name = gettext_lazy("SCF reference")
        verbose_name_plural = gettext_lazy("SCF references")
        ordering = ["source", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["source", "reference"], name="uniq_scf_source_reference")
        ]

    def __str__(self) -> str:
        return f"{self.source}: {self.reference}"


class SCFControlReferenceMapping(ImmutableCatalogModel, models.Model):
    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    control = models.ForeignKey(
        SCFControl,
        on_delete=models.PROTECT,
        related_name="reference_mappings",
        verbose_name=gettext_lazy("Control"),
    )
    reference = models.ForeignKey(
        SCFReference,
        on_delete=models.PROTECT,
        related_name="control_mappings",
        verbose_name=gettext_lazy("Reference"),
    )

    class Meta:
        verbose_name = gettext_lazy("SCF control reference mapping")
        verbose_name_plural = gettext_lazy("SCF control reference mappings")
        constraints = [
            models.UniqueConstraint(fields=["control", "reference"], name="uniq_scf_control_reference")
        ]
        indexes = [models.Index(fields=["reference", "control"], name="scf_reference_control_idx")]


class SCFEvidenceRequest(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="evidence_requests",
        verbose_name=gettext_lazy("Release"),
    )
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    controls = models.ManyToManyField(
        SCFControl, related_name="evidence_requests", verbose_name=gettext_lazy("Controls")
    )

    class Meta:
        verbose_name = gettext_lazy("SCF evidence request")
        verbose_name_plural = gettext_lazy("SCF evidence requests")
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_erl_release_code")]

    def __str__(self) -> str:
        return self.code


class SCFRiskReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="risk_codes",
        verbose_name=gettext_lazy("Release"),
    )
    code = models.CharField(max_length=20, verbose_name=gettext_lazy("Code"))
    controls = models.ManyToManyField(
        SCFControl, related_name="risk_references", verbose_name=gettext_lazy("Controls")
    )

    class Meta:
        verbose_name = gettext_lazy("SCF risk reference")
        verbose_name_plural = gettext_lazy("SCF risk references")
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_risk_release_code")]

    def __str__(self) -> str:
        return self.code


class SCFThreatReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="threat_codes",
        verbose_name=gettext_lazy("Release"),
    )
    code = models.CharField(max_length=20, verbose_name=gettext_lazy("Code"))
    controls = models.ManyToManyField(
        SCFControl, related_name="threat_references", verbose_name=gettext_lazy("Controls")
    )

    class Meta:
        verbose_name = gettext_lazy("SCF threat reference")
        verbose_name_plural = gettext_lazy("SCF threat references")
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_threat_release_code")
        ]

    def __str__(self) -> str:
        return self.code


class ProgramStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    ARCHIVED = "ARCHIVED", gettext_lazy("Archived")


class ComplianceProgram(TimeStampedUUIDModel):
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=220, verbose_name=gettext_lazy("Name"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="compliance_programs",
        verbose_name=gettext_lazy("Unit"),
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="unit_programs",
        verbose_name=gettext_lazy("Upper unit"),
    )
    status = models.CharField(
        max_length=12,
        choices=ProgramStatus.choices,
        default=ProgramStatus.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    current_baseline = models.ForeignKey(
        "BaselineRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_programs",
        verbose_name=gettext_lazy("Current baseline"),
    )
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="archived_compliance_programs",
        verbose_name=gettext_lazy("Archived by"),
    )
    archived_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Archived at"))
    archive_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Archive reason"))

    class Meta:
        verbose_name = gettext_lazy("Compliance program")
        verbose_name_plural = gettext_lazy("Compliance programs")
        ordering = ["code", "unit__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"], condition=Q(unit__isnull=True), name="uniq_global_compliance_program_code"
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=Q(unit__isnull=False),
                name="uniq_unit_compliance_program_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("unit_id", "parent_id").first()
            if (
                previous
                and (previous.unit_id != self.unit_id or previous.parent_id != self.parent_id)
                and self.baselines.exists()
            ):
                raise ValidationError(
                    gettext("The scope and inheritance cannot change after creating a review.")
                )
        if self.parent_id:
            if not self.unit_id:
                raise ValidationError({"unit": gettext("Subordinate program must have a unit.")})
            if self.parent.unit_id or self.parent.parent_id:
                raise ValidationError(
                    {"parent": gettext("The inheritance accepts only one organizational program.")}
                )
        elif self.unit_id:
            raise ValidationError(
                {"parent": gettext("Unit program shall inherit an organizational program.")}
            )
        if self.current_baseline_id and self.current_baseline.program_id != self.pk:
            raise ValidationError(
                {"current_baseline": gettext("The active baseline must belong to the program.")}
            )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_institutional(self) -> bool:
        return self.unit_id is None

    @property
    def is_archived(self) -> bool:
        return self.status == ProgramStatus.ARCHIVED

    @property
    def baseline_outdated(self) -> bool:
        if not self.parent_id or not self.current_baseline_id or not self.parent.current_baseline_id:
            return False
        return self.current_baseline.parent_revision_id != self.parent.current_baseline_id

    def __str__(self) -> str:
        scope = self.unit.code if self.unit_id else gettext("Organizational")
        return f"{self.code} — {self.name} ({scope})"

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)


class BaselineState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    SUPERSEDED = "SUPERSEDED", gettext_lazy("Replaced")


class BaselineRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("program_id",)

    legacy_unplanned = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Legacy unplanned")
    )
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="baselines",
        verbose_name=gettext_lazy("Program"),
    )
    release = models.ForeignKey(
        SCFCatalogRelease,
        on_delete=models.PROTECT,
        related_name="program_baselines",
        verbose_name=gettext_lazy("Release"),
    )
    parent_revision = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="adopted_by",
        verbose_name=gettext_lazy("Parent revision"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    state = models.CharField(
        max_length=12,
        choices=BaselineState.choices,
        default=BaselineState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_compliance_baselines",
        verbose_name=gettext_lazy("Created by"),
    )
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="activated_compliance_baselines",
        verbose_name=gettext_lazy("Activated by"),
    )
    activated_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Activated at"))
    snapshot_hash = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Snapshot hash"))

    class Meta:
        verbose_name = gettext_lazy("Baseline revision")
        verbose_name_plural = gettext_lazy("Baseline revisions")
        ordering = ["program", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["program", "revision"], name="uniq_program_baseline_revision")
        ] + semver_constraints("baseline", ["program"])

    def clean(self) -> None:
        if self.program.parent_id:
            if not self.parent_revision_id:
                raise ValidationError(
                    {"parent_revision": gettext("Unit baseline shall adopt an organizational review.")}
                )
            if self.parent_revision.program_id != self.program.parent_id:
                raise ValidationError(
                    {
                        "parent_revision": gettext(
                            "The review does not belong to the parent organizational program."
                        )
                    }
                )
            if self.parent_revision.release_id != self.release_id:
                raise ValidationError(
                    {"release": gettext("Source and subordinate base line shall use the same SCF version.")}
                )
        elif self.parent_revision_id:
            raise ValidationError(
                {"parent_revision": gettext("Organizational baseline has no parent review.")}
            )

    def __str__(self) -> str:
        return gettext("{value0} · revision {value1} · SCF {value2}").format(
            value0=f"{self.program.code}", value1=f"{self.revision}", value2=f"{self.release.version}"
        )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("state").first()
            if previous and previous.state != BaselineState.DRAFT:
                raise ValidationError(gettext("Activated baseline revisions are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        if self.state != BaselineState.DRAFT:
            raise ValidationError(gettext("Activated baseline revisions cannot be deleted."))
        return super().delete(*args, **kwargs)


class RequirementClass(models.TextChoices):
    MCR = "MCR", gettext_lazy("Minimum compliance requirement")
    DSR = "DSR", gettext_lazy("Security discretionary requirement")


class DraftBaselineComponent:
    def _ensure_draft_baseline(self) -> None:
        if not self.baseline_id:
            return
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError(gettext("The components of an active baseline are immutable."))

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self._ensure_draft_baseline()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        self._ensure_draft_baseline()
        return super().delete(*args, **kwargs)


class BaselineRequirementSource(models.TextChoices):
    SCF_SOURCE = "SCF_SOURCE", gettext_lazy("Migrated SCF source")
    LOCAL = "LOCAL", gettext_lazy("Migrated local obligation")
    NORMATIVE = "NORMATIVE", gettext_lazy("Approved standard")


class BaselineRequirementSnapshot(DraftBaselineComponent, TimeStampedUUIDModel):
    baseline = models.ForeignKey(
        BaselineRevision,
        on_delete=models.CASCADE,
        related_name="requirements",
        verbose_name=gettext_lazy("Baseline"),
    )
    source_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="baseline_snapshots",
        verbose_name=gettext_lazy("Source revision"),
    )
    source_type = models.CharField(
        max_length=12, choices=BaselineRequirementSource.choices, verbose_name=gettext_lazy("Source type")
    )
    classification = models.CharField(
        max_length=3, choices=RequirementClass.choices, verbose_name=gettext_lazy("Classification")
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    reference = models.CharField(max_length=180, verbose_name=gettext_lazy("Reference"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))
    starts_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Start date"))
    ends_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("End of campaign"))
    content_hash = models.CharField(max_length=64, verbose_name=gettext_lazy("Content hash"))
    controls = models.ManyToManyField(
        SCFControl, related_name="baseline_requirement_snapshots", verbose_name=gettext_lazy("Controls")
    )

    class Meta:
        verbose_name = gettext_lazy("Baseline requirement snapshot")
        verbose_name_plural = gettext_lazy("Baseline requirement snapshots")
        ordering = ["reference", "title"]
        constraints = [
            models.UniqueConstraint(
                fields=["baseline", "source_revision"],
                condition=Q(source_revision__isnull=False),
                name="uniq_baseline_normative_revision",
            )
        ]

    def clean(self) -> None:
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": gettext("The final period shall be after the initial period.")})
        if self.source_type == BaselineRequirementSource.NORMATIVE and not self.source_revision_id:
            raise ValidationError({"source_revision": gettext("Select the approved normative review.")})
        if self.source_revision_id:
            if (
                self.source_revision.document.kind
                in {GuidingDocumentKind.LAW, GuidingDocumentKind.REGULATION, GuidingDocumentKind.CONTRACTUAL}
                and self.classification != RequirementClass.MCR
            ):
                raise ValidationError(
                    {"classification": gettext("External obligations included in the baseline must be MCR.")}
                )
            if self.source_revision.state != "APPROVED":
                raise ValidationError({"source_revision": gettext("Select a approved normative review.")})
            if self.source_revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
                raise ValidationError(
                    {"source_revision": gettext("Organizational plans are not compliance requirements.")}
                )
            if self.source_revision.document.unit_id not in {None, self.baseline.program.unit_id}:
                raise ValidationError(
                    {"source_revision": gettext("The regulation is out of the scope of the program.")}
                )
            if self.source_revision.catalog_release_id != self.baseline.release_id:
                raise ValidationError(
                    {
                        "source_revision": gettext(
                            "The standard shall use the same SCF version of the baseline."
                        )
                    }
                )

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class BaselineDirectControl(DraftBaselineComponent, TimeStampedUUIDModel):
    baseline = models.ForeignKey(
        BaselineRevision,
        on_delete=models.CASCADE,
        related_name="direct_controls",
        verbose_name=gettext_lazy("Baseline"),
    )
    control = models.ForeignKey(
        SCFControl,
        on_delete=models.PROTECT,
        related_name="direct_baseline_uses",
        verbose_name=gettext_lazy("Control"),
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))

    class Meta:
        verbose_name = gettext_lazy("Baseline direct control")
        verbose_name_plural = gettext_lazy("Baseline direct controls")
        constraints = [
            models.UniqueConstraint(
                fields=["baseline", "control"],
                name="uniq_baseline_direct_control",
                violation_error_message=gettext_lazy(
                    "This control is already a direct control of the baseline."
                ),
            )
        ]

    def clean(self) -> None:
        if self.baseline_id and self.control_id and self.baseline.release_id != self.control.release_id:
            raise ValidationError(
                {"control": gettext("The control must belong to the SCF version of the baseline.")}
            )

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class ExecutionMode(models.TextChoices):
    CENTRAL = "CENTRAL", gettext_lazy("Central")
    LOCAL = "LOCAL", gettext_lazy("Local")


class ProgramControl(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        "governance.Product",
        blank=True,
        related_name="compliance_controls",
        verbose_name=gettext_lazy("Products"),
    )
    applications = models.ManyToManyField(
        "governance.Application",
        blank=True,
        related_name="compliance_controls",
        verbose_name=gettext_lazy("Applications"),
    )
    configuration_items = models.ManyToManyField(
        "governance.ConfigurationItem",
        blank=True,
        related_name="compliance_controls",
        verbose_name=gettext_lazy("Configuration items"),
    )
    baseline = models.ForeignKey(
        BaselineRevision,
        on_delete=models.CASCADE,
        related_name="controls",
        verbose_name=gettext_lazy("Baseline"),
    )
    control = models.ForeignKey(
        SCFControl,
        on_delete=models.PROTECT,
        related_name="program_controls",
        verbose_name=gettext_lazy("Control"),
    )
    classification = models.CharField(
        max_length=3, choices=RequirementClass.choices, verbose_name=gettext_lazy("Classification")
    )
    origins = models.JSONField(default=list, verbose_name=gettext_lazy("Origins"))
    inherited = models.BooleanField(default=False, verbose_name=gettext_lazy("Inherited"))
    execution_mode = models.CharField(
        max_length=8,
        choices=ExecutionMode.choices,
        default=ExecutionMode.LOCAL,
        verbose_name=gettext_lazy("Execution mode"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_compliance_controls",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    default_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="default_reviewed_compliance_controls",
        verbose_name=gettext_lazy("Default assurance reviewer"),
    )
    default_reviewer_holder = holder_field(gettext_lazy("Default reviewer position or role"))
    target_maturity = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Target maturity"),
    )
    cadence = models.CharField(
        max_length=16,
        choices=ControlCadence.choices,
        default=ControlCadence.UNSPECIFIED,
        verbose_name=gettext_lazy("Cadence"),
    )
    next_due = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Next due"))
    local_title = models.CharField(max_length=500, blank=True, verbose_name=gettext_lazy("Local title"))
    implementation_guidance = models.TextField(
        blank=True, verbose_name=gettext_lazy("Implementation guidance")
    )
    services = models.ManyToManyField(
        Service, blank=True, related_name="compliance_controls", verbose_name=gettext_lazy("Services")
    )
    processes = models.ManyToManyField(
        ITProcess, blank=True, related_name="compliance_controls", verbose_name=gettext_lazy("Processes")
    )
    contracts = models.ManyToManyField(
        Contract, blank=True, related_name="compliance_controls", verbose_name=gettext_lazy("Contracts")
    )

    class Meta:
        verbose_name = gettext_lazy("Program control")
        verbose_name_plural = gettext_lazy("Program controls")
        ordering = ["control__source_order", "control__code"]
        constraints = [
            models.UniqueConstraint(fields=["baseline", "control"], name="uniq_baseline_program_control")
        ]
        indexes = [
            models.Index(fields=["baseline", "classification"], name="program_control_class_idx"),
            models.Index(fields=["next_due", "execution_mode"], name="program_control_due_idx"),
        ]

    def clean(self) -> None:
        errors = {}
        if self.baseline_id and self.control_id and self.baseline.release_id != self.control.release_id:
            errors["control"] = gettext("The control must belong to the SCF version of the baseline.")
        if self.owner_id:
            if not self.owner.is_active:
                errors["owner"] = gettext("The operational manager shall be active.")
            elif (
                self.baseline_id
                and not has_action_capability(
                    self.owner,
                    CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                    "create" if self._state.adding else "update",
                    unit_id=str(self.baseline.program.unit_id or ""),
                )
                and not (
                    self.owner_holder_id
                    and self.owner_holder.position_id
                    and self.owner_holder.position.leadership == "HEAD"
                    and resolved_user_id(self.owner_holder) == self.owner_id
                    and has_action_capability(
                        self.owner,
                        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                        "execute",
                        unit_id=str(self.baseline.program.unit_id or ""),
                    )
                )
            ):
                errors["owner"] = gettext(
                    "The operational manager does not act within the scope of the program."
                )
        if self.default_reviewer_id:
            from compliance.permissions import can_review_program, same_or_overlapping_party
            from core.models import UserIdentity

            cached_identity = self.default_reviewer._state.fields_cache.get("identity_metadata")
            is_technical = (
                bool(cached_identity and cached_identity.technical_account)
                or UserIdentity.objects.filter(
                    user_id=self.default_reviewer_id, technical_account=True
                ).exists()
            )
            if not self.default_reviewer.is_active:
                errors["default_reviewer"] = gettext("The default assurance reviewer must be active.")
            elif is_technical:
                errors["default_reviewer"] = gettext(
                    "The reviewer shall have the role of Conformity Manager within the scope of the program."
                )
            elif same_or_overlapping_party(
                self.owner_id,
                self.owner_holder,
                self.default_reviewer_id,
                self.default_reviewer_holder,
            ):
                errors["default_reviewer"] = gettext("The reviewer cannot run a campaign control.")
            elif self.baseline_id and not can_review_program(self.default_reviewer, self.baseline.program):
                errors["default_reviewer"] = gettext(
                    "The reviewer shall have the role of Conformity Manager within the scope of the program."
                )
        else:
            from compliance.permissions import same_or_overlapping_party

            if same_or_overlapping_party(
                self.owner_id,
                self.owner_holder,
                self.default_reviewer_id,
                self.default_reviewer_holder,
            ):
                errors["default_reviewer"] = gettext("The reviewer cannot run a campaign control.")
        if self.baseline_id:
            unit_id = str(self.baseline.program.unit_id or "")
            action = "create" if self._state.adding else "update"
            if "owner" not in errors and holder_problem(
                self, "owner", CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, action, unit_id
            ):
                errors["owner"] = gettext(
                    "The operational manager does not act within the scope of the program."
                )
            if "default_reviewer" not in errors and holder_problem(
                self, "default_reviewer", CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review", unit_id
            ):
                errors["default_reviewer"] = gettext(
                    "The reviewer shall have the role of Conformity Manager within the scope of the program."
                )
        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        return f"{self.baseline.program.code}: {self.control.code}"

    @program_write("self")
    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        # Graph and audit before the rows: approvals and removals move next_due on draft rows
        # while already holding the audit lock.
        AuditEvent.lock_trail()
        baseline_state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.baseline_id)
        )
        if baseline_state == BaselineState.DRAFT:
            self.clean()
        if self._state.adding and baseline_state != BaselineState.DRAFT:
            raise ValidationError(gettext("Controls cannot be added to an active baseline."))
        if self.pk and baseline_state != BaselineState.DRAFT:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "control_id",
                "classification",
                "origins",
                "inherited",
                "execution_mode",
                "owner_id",
                "owner_holder_id",
                "default_reviewer_id",
                "default_reviewer_holder_id",
                "target_maturity",
                "cadence",
                "local_title",
                "implementation_guidance",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError(gettext("The configuration of an active baseline is unchangeable."))
        super().save(*args, **kwargs)
        if baseline_state == BaselineState.DRAFT and self.owner_id:
            ControlResponsibility.objects.get_or_create(
                program_control=self,
                user_id=self.owner_id,
                responsibility=ResponsibilityKind.RESPONSIBLE,
            )
            if not self.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE).exists():
                ControlResponsibility.objects.create(
                    program_control=self,
                    user_id=self.owner_id,
                    responsibility=ResponsibilityKind.ACCOUNTABLE,
                )

    @program_write("self")
    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError(gettext("Controls of an active baseline cannot be deleted."))
        return super().delete(*args, **kwargs)

    @property
    def rasci_cells(self) -> list[tuple[str, list]]:
        by_kind: dict[str, list] = {kind: [] for kind in "RASCI"}
        for assignment in self.responsibilities.all():
            if assignment.responsibility in by_kind:
                by_kind[assignment.responsibility].append(assignment.user)
        return [(kind, by_kind[kind]) for kind in "RASCI"]


class ResponsibilityKind(models.TextChoices):
    RESPONSIBLE = "R", gettext_lazy("Owner")
    ACCOUNTABLE = "A", gettext_lazy("Accountable")
    SUPPORTIVE = "S", gettext_lazy("Support")
    CONSULTED = "C", gettext_lazy("Consulted")
    INFORMED = "I", gettext_lazy("Informed")


class ControlResponsibility(TimeStampedUUIDModel):
    program_control = models.ForeignKey(
        ProgramControl,
        on_delete=models.CASCADE,
        related_name="responsibilities",
        verbose_name=gettext_lazy("Program control"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="control_responsibilities",
        verbose_name=gettext_lazy("User"),
    )
    responsibility = models.CharField(
        max_length=1, choices=ResponsibilityKind.choices, verbose_name=gettext_lazy("Responsibility")
    )

    class Meta:
        verbose_name = gettext_lazy("Control responsibility")
        verbose_name_plural = gettext_lazy("Control responsibilities")
        ordering = ["program_control__control__code", "responsibility", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["program_control", "user", "responsibility"],
                name="uniq_control_user_responsibility",
            ),
            models.UniqueConstraint(
                fields=["program_control"],
                condition=Q(responsibility="A"),
                name="uniq_control_accountable",
            ),
        ]
        indexes = [
            models.Index(
                fields=["program_control", "responsibility"],
                name="control_responsibility_idx",
            )
        ]

    def clean(self) -> None:
        if not self.program_control_id or not self.user_id:
            return
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values("user_id", "responsibility").first()
            if (
                previous
                and previous["user_id"] == self.program_control.owner_id
                and previous["responsibility"] == ResponsibilityKind.RESPONSIBLE
                and (
                    self.user_id != self.program_control.owner_id
                    or self.responsibility != ResponsibilityKind.RESPONSIBLE
                )
            ):
                raise ValidationError(gettext("The operational manager shall remain with role R."))
        if not self.user.is_active:
            raise ValidationError(
                {"user": gettext("The responsibility shall be assigned to an active person.")}
            )
        unit_id = self.program_control.baseline.program.unit_id
        # Exact unit, not inherited read: the picker and baseline readiness use the program unit.
        if not has_any_capability(
            self.user,
            *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
            unit_id=str(unit_id or ""),
        ):
            raise ValidationError(
                {"user": gettext("The selected person has no role in the scope of the program.")}
            )
        if (
            self.responsibility == ResponsibilityKind.ACCOUNTABLE
            and type(self)
            .objects.filter(
                program_control=self.program_control,
                responsibility=ResponsibilityKind.ACCOUNTABLE,
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError({"responsibility": gettext("Each control must have exactly an A-role.")})

    @program_write("self")
    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.program_control.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError(gettext("The RASCI matrix of an active baseline is unchangeable."))
        self.clean()
        super().save(*args, **kwargs)

    @program_write("self")
    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.program_control.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError(gettext("The RASCI matrix of an active baseline is unchangeable."))
        if (
            self.user_id == self.program_control.owner_id
            and self.responsibility == ResponsibilityKind.RESPONSIBLE
        ):
            raise ValidationError(gettext("The operational manager shall remain with role R."))
        return super().delete(*args, **kwargs)


class ExceptionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", gettext_lazy("Requested")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Rejected")
    REVOKED = "REVOKED", gettext_lazy("Repealed")
    EXPIRED = "EXPIRED", gettext_lazy("Expired")


class ControlException(TimeStampedUUIDModel):
    program_control = models.ForeignKey(
        ProgramControl,
        on_delete=models.PROTECT,
        related_name="exceptions",
        verbose_name=gettext_lazy("Program control"),
    )
    justification = models.TextField(verbose_name=gettext_lazy("Reason"))
    compensating_controls = models.TextField(verbose_name=gettext_lazy("Compensating controls"))
    valid_until = models.DateField(verbose_name=gettext_lazy("Valid until"))
    status = models.CharField(
        max_length=12,
        choices=ExceptionStatus.choices,
        default=ExceptionStatus.REQUESTED,
        verbose_name=gettext_lazy("Status"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_control_exceptions",
        verbose_name=gettext_lazy("Requested by"),
    )
    requested_at = models.DateTimeField(default=timezone.now, verbose_name=gettext_lazy("Requested at"))
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_control_exceptions",
        verbose_name=gettext_lazy("Decided by"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decided at"))
    decision_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Decision notes"))

    class Meta:
        verbose_name = gettext_lazy("Control exception")
        verbose_name_plural = gettext_lazy("Control exceptions")
        ordering = ["status", "valid_until"]
        indexes = [models.Index(fields=["status", "valid_until"], name="control_exception_due_idx")]

    def clean(self) -> None:
        if self.program_control_id and not self.program_control.inherited:
            raise ValidationError(
                {"program_control": gettext("Only inherited organizational control accepts exception.")}
            )
        if self.program_control_id and self.program_control.classification == RequirementClass.MCR:
            raise ValidationError(
                {
                    "program_control": gettext(
                        "An exception cannot suspend the assessment of an MCR. Record and test the alternative implementation of the control."
                    )
                }
            )
        if self.valid_until and self.valid_until <= timezone.localdate():
            raise ValidationError({"valid_until": gettext("The validity must be a future date.")})

    @property
    def effective(self) -> bool:
        return (
            self.program_control.classification == RequirementClass.DSR
            and self.status == ExceptionStatus.APPROVED
            and self.valid_until >= timezone.localdate()
        )

    @property
    def effect_label(self):
        """Decision and operational effect together, even before the expiry job runs."""
        if self.status != ExceptionStatus.APPROVED:
            return self.get_status_display()
        if self.valid_until < timezone.localdate():
            return gettext("Exception expired; no longer in effect")
        if self.program_control.baseline.state == BaselineState.DRAFT:
            return gettext("Exception approved; awaiting baseline activation")
        if self.program_control.baseline.state == BaselineState.ACTIVE and self.effective:
            return gettext("Exception in effect")
        return gettext("Exception approved; baseline is not active")

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class ControlTest(TimeStampedUUIDModel):
    copy_requires_review = models.BooleanField(default=False, db_default=False, editable=False)
    approved_revision = models.ForeignKey(
        "compliance.ControlTestRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_tests",
        verbose_name=gettext_lazy("Approved revision"),
    )
    program_control = models.ForeignKey(
        ProgramControl,
        on_delete=models.CASCADE,
        related_name="tests",
        verbose_name=gettext_lazy("Program control"),
    )
    name = models.CharField(max_length=240, verbose_name=gettext_lazy("Name"))
    objective = models.TextField(verbose_name=gettext_lazy("Objective"))
    procedure = models.TextField(verbose_name=gettext_lazy("Procedure"))
    expected_result = models.TextField(verbose_name=gettext_lazy("Expected result"))
    default_executor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="default_compliance_tests",
        verbose_name=gettext_lazy("Default executor"),
    )
    default_executor_holder = holder_field(gettext_lazy("Default executor position or role"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    sort_order = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Display order"))

    class Meta:
        verbose_name = gettext_lazy("Control test")
        verbose_name_plural = gettext_lazy("Control tests")
        ordering = ["sort_order", "name"]

    def clean(self) -> None:
        if self.program_control_id:
            baseline = self.program_control.baseline
            if baseline.state == BaselineState.SUPERSEDED:
                raise ValidationError(gettext("Superseded baselines are immutable."))
            # Only a new or changed executor is checked: one who lost the role later must not block
            # unrelated edits (sort order, name) of the test.
            if self.default_executor_id and (
                self._state.adding
                or type(self).objects.filter(pk=self.pk).values_list("default_executor_id", flat=True).first()
                != self.default_executor_id
            ):
                from compliance.permissions import can_execute_program

                if (
                    not self.default_executor.is_active
                    or self.default_executor.is_superuser
                    or not can_execute_program(self.default_executor, baseline.program)
                ):
                    raise ValidationError(
                        {
                            "default_executor": gettext(
                                "The assessor may not perform the assessment in this scope."
                            )
                        }
                    )
            if holder_problem(
                self,
                "default_executor",
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                "execute",
                str(baseline.program.unit_id or ""),
            ):
                raise ValidationError(
                    {
                        "default_executor": gettext(
                            "The assessor may not perform the assessment in this scope."
                        )
                    }
                )

    @program_write("self")
    def delete(self, *args, **kwargs):
        if self.program_control_id and self.program_control.baseline.state == BaselineState.SUPERSEDED:
            raise ValidationError(gettext("Superseded baselines are immutable."))
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        if self.program_control_id and self.program_control.baseline.state == BaselineState.SUPERSEDED:
            raise ValidationError(gettext("Superseded baselines are immutable."))
        return super().save(*args, **kwargs)


class CampaignStatus(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    ACTIVE = "ACTIVE", gettext_lazy("Running")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class AssessmentCampaign(VisibilityFields, TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="campaigns",
        verbose_name=gettext_lazy("Program"),
    )
    baseline = models.ForeignKey(
        BaselineRevision,
        on_delete=models.PROTECT,
        related_name="campaigns",
        verbose_name=gettext_lazy("Baseline"),
    )
    name = models.CharField(max_length=240, verbose_name=gettext_lazy("Name"))
    starts_on = models.DateField(verbose_name=gettext_lazy("Start of campaign"))
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    status = models.CharField(
        max_length=12,
        choices=CampaignStatus.choices,
        default=CampaignStatus.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_assessment_campaigns",
        verbose_name=gettext_lazy("Created by"),
    )
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cancelled_assessment_campaigns",
        verbose_name=gettext_lazy("Cancelled by"),
    )
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Cancelled at"))
    cancellation_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Cancellation reason"))
    closure_note = models.TextField(
        blank=True,
        verbose_name=gettext_lazy("Closing note"),
        help_text=gettext_lazy("Why it closed with open items."),
    )

    class Meta:
        verbose_name = gettext_lazy("Assessment campaign")
        verbose_name_plural = gettext_lazy("Assessment campaigns")
        ordering = ["-starts_on", "name"]

    def __str__(self) -> str:
        return self.name

    @property
    def overdue(self) -> bool:
        """Running past its deadline with assessments still open."""
        return (
            self.status == CampaignStatus.ACTIVE
            and not archived(self)
            and self.due_date < timezone.localdate()
            and self.assessments.exclude(state__in=CLOSED_ASSESSMENT_STATES).exists()
        )

    def clean(self) -> None:
        if self.baseline_id and self.program_id != self.baseline.program_id:
            raise ValidationError({"baseline": gettext("The baseline must belong to the program.")})
        if self.starts_on and self.due_date and self.due_date < self.starts_on:
            raise ValidationError({"due_date": gettext("The period shall be later than the beginning.")})

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class AssessmentState(models.TextChoices):
    DRAFT = "DRAFT", gettext_lazy("Draft")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("Running")
    SUBMITTED = "SUBMITTED", gettext_lazy("Submitted")
    RETURNED = "RETURNED", gettext_lazy("Returned")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REMOVED = "REMOVED", gettext_lazy("Removed from campaign")


# Assessments no longer open: approved, or taken out of their campaign with a reason.
CLOSED_ASSESSMENT_STATES = (AssessmentState.APPROVED, AssessmentState.REMOVED)

# States in which the assessment sits with the executor (drafting or redoing it),
# as opposed to SUBMITTED (with the reviewer) or APPROVED (closed). Late alerts and
# the executor task exist only in these states.
ASSESSMENT_EXECUTOR_STATES = (AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED)


class ConformityResult(models.TextChoices):
    CONFORMS = "CONFORMS", gettext_lazy("Compliant")
    PARTIAL = "PARTIAL", gettext_lazy("Partially compliant")
    NONCONFORMING = "NONCONFORMING", gettext_lazy("Not conforming")
    NOT_APPLICABLE = "NOT_APPLICABLE", gettext_lazy("Not applicable")


class ObjectiveResult(models.TextChoices):
    MET = "MET", gettext_lazy("Met")
    NOT_MET = "NOT_MET", gettext_lazy("Not met")
    NOT_APPLICABLE = "NOT_APPLICABLE", gettext_lazy("Not applicable")


class AssessmentMethod(models.TextChoices):
    EXAMINE = "EXAMINE", gettext_lazy("Examination")
    INTERVIEW = "INTERVIEW", gettext_lazy("Interview")


# The codes stored before compliance 0003 renamed them (Portuguese). The rows were converted; frozen records
# keep them: audit trail snapshots, submitted PDCA period snapshots and recorded process events.
LEGACY_ASSESSMENT_STATES = {
    "RASCUNHO": AssessmentState.DRAFT,
    "EM_EXECUCAO": AssessmentState.IN_PROGRESS,
    "SUBMETIDA": AssessmentState.SUBMITTED,
    "DEVOLVIDA": AssessmentState.RETURNED,
    "APROVADA": AssessmentState.APPROVED,
    "REMOVIDA": AssessmentState.REMOVED,
}
LEGACY_CONFORMITY_RESULTS = {
    "CONFORME": ConformityResult.CONFORMS,
    "PARCIAL": ConformityResult.PARTIAL,
    "NAO_CONFORME": ConformityResult.NONCONFORMING,
    "NAO_APLICAVEL": ConformityResult.NOT_APPLICABLE,
}


class ControlAssessment(TimeStampedUUIDModel):
    campaign = models.ForeignKey(
        AssessmentCampaign,
        on_delete=models.PROTECT,
        related_name="assessments",
        verbose_name=gettext_lazy("Campaign"),
    )
    program_control = models.ForeignKey(
        ProgramControl,
        on_delete=models.PROTECT,
        related_name="assessments",
        verbose_name=gettext_lazy("Program control"),
    )
    executor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_control_assessments",
        verbose_name=gettext_lazy("Executor"),
    )
    executor_holder = holder_field(gettext_lazy("Executor position or role"))
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_control_assessments",
        verbose_name=gettext_lazy("Reviewer"),
    )
    reviewer_holder = holder_field(gettext_lazy("Reviewer position or role"))
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    state = models.CharField(
        max_length=16,
        choices=AssessmentState.choices,
        default=AssessmentState.DRAFT,
        verbose_name=gettext_lazy("Status"),
    )
    result = models.CharField(
        max_length=20, choices=ConformityResult.choices, blank=True, verbose_name=gettext_lazy("Result")
    )
    actual_maturity = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(5)],
        verbose_name=gettext_lazy("Actual maturity"),
    )
    risks = models.ManyToManyField(
        GovernanceRisk, blank=True, related_name="control_assessments", verbose_name=gettext_lazy("Risks")
    )
    risk_triage_reason = models.TextField(
        blank=True, verbose_name=gettext_lazy("Reason to request risk triage")
    )
    risk_triage_due_date = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Risk triage deadline")
    )
    justification = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    examination_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Examination record"))
    interview_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Interview record"))
    objective_results = models.JSONField(default=list, blank=True)
    correction_proposal = models.JSONField(default=dict, blank=True, editable=False)
    snapshot = models.JSONField(default=dict, editable=False, verbose_name=gettext_lazy("Snapshot"))
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_control_assessments",
        verbose_name=gettext_lazy("Submitted by"),
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Submitted at"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_control_assessments",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    review_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Review notes"))
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="removed_control_assessments",
        verbose_name=gettext_lazy("Removed by"),
    )
    removed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Removed at"))
    removal_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Reason for removal"))

    class Meta:
        verbose_name = gettext_lazy("Control assessment")
        verbose_name_plural = gettext_lazy("Control assessments")
        ordering = ["state", "due_date", "program_control__control__code"]
        constraints = [
            models.CheckConstraint(
                condition=Q(executor__isnull=False) | Q(executor_holder__isnull=False),
                name="assessment_executor_or_holder",
            ),
            models.UniqueConstraint(
                fields=["campaign", "program_control"], name="uniq_campaign_program_control"
            ),
        ]
        indexes = [
            models.Index(fields=["state", "due_date"], name="control_assessment_due_idx"),
            models.Index(fields=["executor", "state"], name="control_assessment_exec_idx"),
        ]

    def __str__(self) -> str:
        # The same control is assessed again by each campaign: the trail tells them apart.
        return f"{self.program_control.control.code} · {self.campaign.name}"

    @property
    def overdue(self) -> bool:
        return (
            not archived(self)
            and self.state not in CLOSED_ASSESSMENT_STATES
            and self.due_date < timezone.localdate()
        )

    @property
    def in_charge(self):
        """Who acts on the assessment now: the executor while it is with them, then the reviewer."""
        if self.state in ASSESSMENT_EXECUTOR_STATES:
            return self.executor
        return self.reviewer if self.state == AssessmentState.SUBMITTED else None

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("state").first()
            if previous and previous.state == AssessmentState.APPROVED:
                raise ValidationError(gettext("Approved evaluations are immutable."))
            if previous and previous.state == AssessmentState.REMOVED:
                raise ValidationError(gettext("Removed assessments are kept for history only."))
            allowed_transitions = {
                AssessmentState.DRAFT: {
                    AssessmentState.DRAFT,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                    AssessmentState.REMOVED,
                },
                AssessmentState.IN_PROGRESS: {
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                    AssessmentState.REMOVED,
                },
                AssessmentState.RETURNED: {
                    AssessmentState.RETURNED,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                    AssessmentState.REMOVED,
                },
                AssessmentState.SUBMITTED: {
                    AssessmentState.RETURNED,
                    AssessmentState.APPROVED,
                    AssessmentState.REMOVED,
                },
            }
            if previous and self.state not in allowed_transitions.get(previous.state, set()):
                raise ValidationError(gettext("Invalid evaluation status transition."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        if self.state == AssessmentState.APPROVED:
            raise ValidationError(gettext("Approved assessments cannot be deleted."))
        return super().delete(*args, **kwargs)


class TestResult(models.TextChoices):
    PASS = "PASS", gettext_lazy("Pass")
    FAIL = "FAIL", gettext_lazy("Fail")


class TestExecution(TimeStampedUUIDModel):
    revision = models.ForeignKey(
        "compliance.ControlTestRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="executions",
        verbose_name=gettext_lazy("Revision"),
    )
    assessment = models.ForeignKey(
        ControlAssessment,
        on_delete=models.CASCADE,
        related_name="test_runs",
        verbose_name=gettext_lazy("Assessment"),
    )
    test = models.ForeignKey(
        ControlTest, on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Test")
    )
    test_snapshot = models.JSONField(default=dict, editable=False, verbose_name=gettext_lazy("Test snapshot"))
    result = models.CharField(
        max_length=16, choices=TestResult.choices, blank=True, verbose_name=gettext_lazy("Result")
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    skip_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Reason the test was not run"))

    class Meta:
        verbose_name = gettext_lazy("Test execution")
        verbose_name_plural = gettext_lazy("Test executions")
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["assessment", "test"],
                condition=Q(test__isnull=False),
                name="uniq_assessment_control_test",
            ),
            models.CheckConstraint(
                condition=Q(result="") | Q(skip_reason=""), name="compliance_test_result_or_skip"
            ),
        ]

    @property
    def reference_label(self):
        name = self.test_snapshot.get("name")
        if name:
            assessment = self._state.fields_cache.get("assessment")
            prefetched = getattr(assessment, "_prefetched_objects_cache", None) or {}
            siblings = prefetched.get("test_runs")
            if siblings is None:
                siblings = prefetched.get("test_executions")
            if siblings is not None:
                duplicate = any(
                    sibling.pk != self.pk and sibling.test_snapshot.get("name") == name
                    for sibling in siblings
                )
            else:
                duplicate = (
                    TestExecution.objects.filter(assessment_id=self.assessment_id, test_snapshot__name=name)
                    .exclude(pk=self.pk)
                    .exists()
                )
            if not duplicate:
                return name
        return f"{name or gettext('Test')} · {str(self.pk)[:8]}"

    def clean(self):
        if self.result and self.skip_reason:
            raise ValidationError(
                {"skip_reason": gettext("Clear the test result before recording a reason to skip.")}
            )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        if self.result and self.result not in TestResult.values:
            raise ValidationError({"result": gettext("Select pass or fail for the test.")})
        if self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
                pk=self.assessment_id
            )
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError(gettext("Trial tests submitted or approved are immutable."))
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError(gettext("Campaign tests terminated are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
            pk=self.assessment_id
        )
        if state not in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }:
            raise ValidationError(gettext("Tests submitted or approved may not be deleted."))
        if campaign_status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("Campaign tests closed cannot be deleted."))
        return super().delete(*args, **kwargs)


class EvidenceKind(models.TextChoices):
    FILE = "FILE", gettext_lazy("File")
    LINK = "LINK", gettext_lazy("Link")


def evidence_upload_path(instance: EvidenceArtifact, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/evidence/{instance.program_id}/{timezone.localdate():%Y/%m}/{uuid.uuid4()}{suffix}"


class EvidenceArtifact(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="evidence",
        verbose_name=gettext_lazy("Program"),
    )
    assessment = models.ForeignKey(
        ControlAssessment,
        on_delete=models.PROTECT,
        related_name="evidence",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Assessment"),
    )
    test_execution = models.ForeignKey(
        TestExecution,
        on_delete=models.PROTECT,
        related_name="evidence",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Test execution"),
    )
    finding_action = models.ForeignKey(
        "FindingAction",
        on_delete=models.PROTECT,
        related_name="evidence",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Finding action"),
    )
    kind = models.CharField(max_length=8, choices=EvidenceKind.choices, verbose_name=gettext_lazy("List"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))
    file = models.FileField(
        upload_to=evidence_upload_path, max_length=500, blank=True, verbose_name=gettext_lazy("CSV file")
    )
    original_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Original name"))
    mime_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Mime type"))
    size = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Size"))
    sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Sha256"))
    erl_code = models.CharField(max_length=40, blank=True, verbose_name=gettext_lazy("Erl code"))
    shared_with_descendants = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Shared with descendants")
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_compliance_evidence",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    supersedes = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
        verbose_name=gettext_lazy("Supersedes"),
    )
    valid_until = models.DateField(
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Valid until"),
        help_text=gettext_lazy(
            "Leave blank when the evidence does not expire (e.g. a policy until revised)."
        ),
    )
    reused_from = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reuses",
        verbose_name=gettext_lazy("Reused from"),
    )

    class Meta:
        verbose_name = gettext_lazy("Evidence artifact")
        verbose_name_plural = gettext_lazy("Evidence artifacts")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.title

    @property
    def expired(self) -> bool:
        return bool(self.valid_until and self.valid_until < timezone.localdate())

    @property
    def access_url(self) -> str:
        """Current destination, separate from the original URL covered by sha256."""
        from core.navigation import current_management_link

        if self.kind != EvidenceKind.LINK:
            return ""
        collected = next(iter(self.collectedexecutionevidence_set.all()), None)
        if collected is not None:
            return reverse(
                "management:release-record",
                kwargs={"kind": "stages", "pk": collected.execution.stage_id},
            )
        return current_management_link(self.url)

    def clean(self) -> None:
        if self.kind == EvidenceKind.FILE and not self.file:
            raise ValidationError({"file": gettext("Select the evidence file.")})
        if self.kind == EvidenceKind.FILE and self.url:
            raise ValidationError({"url": gettext("File evidence cannot contain a link.")})
        if self.kind == EvidenceKind.LINK and not self.url:
            raise ValidationError({"url": gettext("Please state the address of the evidence.")})
        if self.kind == EvidenceKind.LINK and self.file:
            raise ValidationError({"file": gettext("Link evidence cannot contain a file.")})
        if self.assessment_id and self.assessment.campaign.program_id != self.program_id:
            raise ValidationError({"assessment": gettext("The assessment must belong to the same program.")})
        if self.test_execution_id and self.test_execution.assessment_id != self.assessment_id:
            raise ValidationError(
                {"test_execution": gettext("The test must belong to the selected assessment.")}
            )
        if self.assessment_id and self.finding_action_id:
            raise ValidationError(
                gettext("The evidence must belong to an assessment or an action, not both.")
            )
        if self.finding_action_id and self.finding_action.finding.program_id != self.program_id:
            raise ValidationError({"finding_action": gettext("Action must belong to the same program.")})
        if self.finding_action_id and self.erl_code:
            raise ValidationError({"erl_code": gettext("Evidence of action does not use ERL reference.")})
        if (
            self.erl_code
            and self.assessment_id
            and not self.assessment.program_control.control.evidence_requests.filter(
                code=self.erl_code
            ).exists()
        ):
            raise ValidationError(
                {"erl_code": gettext("The ERL should be related to the assessed SCF control.")}
            )
        if self.supersedes_id and self.supersedes.program_id != self.program_id:
            raise ValidationError(
                {"supersedes": gettext("The successful evidence must belong to the same program.")}
            )
        if self.supersedes_id and bool(self.assessment_id) != bool(self.supersedes.assessment_id):
            raise ValidationError(
                {"supersedes": (gettext("Assessment and action evidence cannot supersede each other."))}
            )
        if (
            self.supersedes_id
            and self.assessment_id
            and self.supersedes.assessment.program_control.control.code
            != self.assessment.program_control.control.code
        ):
            raise ValidationError(
                {"supersedes": gettext("Successful evidence should be related to the same SCF control.")}
            )
        if (
            self.supersedes_id
            and self.finding_action_id
            and self.supersedes.finding_action_id != self.finding_action_id
        ):
            raise ValidationError(
                {"supersedes": gettext("Successful evidence must belong to the same action.")}
            )

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        if self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
                pk=self.assessment_id
            )
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError(
                    gettext("Evidence of a submitted or approved assessment cannot be deleted.")
                )
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError(gettext("End of campaign evidence cannot be deleted."))
        if self.finding_action_id:
            status = FindingAction.objects.values_list("status", flat=True).get(pk=self.finding_action_id)
            if status in CLOSED_ACTION_STATUSES:
                raise ValidationError(gettext("Evidence of completed action cannot be deleted."))
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
                pk=self.assessment_id
            )
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError(
                    gettext("Evidence cannot be attached to a submitted or approved assessment.")
                )
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError(gettext("Evidence cannot be attached to the closed campaign."))
        if self._state.adding and self.finding_action_id:
            status = FindingAction.objects.values_list("status", flat=True).get(pk=self.finding_action_id)
            if status in CLOSED_ACTION_STATUSES:
                raise ValidationError(gettext("Evidence cannot be attached to the completed action."))
        if self.pk:
            previous = (
                type(self).objects.select_related("assessment", "finding_action").filter(pk=self.pk).first()
            )
            if (
                previous
                and previous.assessment_id
                and previous.assessment.state
                not in {
                    AssessmentState.DRAFT,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.RETURNED,
                }
            ):
                raise ValidationError(
                    gettext("Evidence of a submitted or approved assessment cannot be changed.")
                )
            if previous and previous.assessment_id:
                campaign_status = AssessmentCampaign.objects.values_list("status", flat=True).get(
                    pk=previous.assessment.campaign_id
                )
                if campaign_status != CampaignStatus.ACTIVE:
                    raise ValidationError(gettext("Ended campaign evidence is immutable."))
            if (
                previous
                and previous.finding_action_id
                and previous.finding_action.status in CLOSED_ACTION_STATUSES
            ):
                raise ValidationError(gettext("Evidences of completed action are immutable."))
        super().save(*args, **kwargs)


class FindingSeverity(models.TextChoices):
    UNTRIAGED = "UNTRIAGED", gettext_lazy("Severity to classify")
    LOW = "LOW", gettext_lazy("Low")
    MEDIUM = "MEDIUM", gettext_lazy("Medium")
    HIGH = "HIGH", gettext_lazy("High")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class ExternalAuditEngagementStatus(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In progress")
    REPORT_RECEIVED = "REPORT_RECEIVED", gettext_lazy("Report received")
    CLOSED = "CLOSED", gettext_lazy("Closed")


class ExternalAuditEngagement(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="external_audit_engagements",
        verbose_name=gettext_lazy("Program"),
    )
    reference = models.CharField(max_length=120, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    audit_firm = models.CharField(max_length=240, verbose_name=gettext_lazy("Audit firm"))
    scope = models.TextField(verbose_name=gettext_lazy("Coverage"))
    starts_on = models.DateField(verbose_name=gettext_lazy("Start date"))
    expected_report_on = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Expected report on")
    )
    status = models.CharField(
        max_length=20,
        choices=ExternalAuditEngagementStatus.choices,
        default=ExternalAuditEngagementStatus.PLANNED,
        verbose_name=gettext_lazy("Status"),
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    closure_justification = models.TextField(blank=True, verbose_name=gettext_lazy("Closure justification"))
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="registered_external_audit_engagements",
        verbose_name=gettext_lazy("Registered by"),
    )

    class Meta:
        verbose_name = gettext_lazy("External audit engagement")
        verbose_name_plural = gettext_lazy("External audit engagements")
        ordering = ["-starts_on", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["program", "reference"],
                name="uniq_external_audit_engagement_reference",
            )
        ]

    def __str__(self) -> str:
        return f"{self.reference} — {self.title}"

    def clean(self) -> None:
        if self.expected_report_on and self.expected_report_on < self.starts_on:
            raise ValidationError(
                {"expected_report_on": gettext("The report's forecast cannot precede the start.")}
            )

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    @program_write("self")
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class ExternalAuditDiligenceStatus(models.TextChoices):
    RECEIVED = "RECEIVED", gettext_lazy("Received")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In attendance")
    UNDER_REVIEW = "UNDER_REVIEW", gettext_lazy("In review by the 2nd line")
    RESPONDED = "RESPONDED", gettext_lazy("Answered")
    CLOSED = "CLOSED", gettext_lazy("Closed")


class ExternalAuditDiligence(TimeStampedUUIDModel):
    engagement = models.ForeignKey(
        ExternalAuditEngagement,
        on_delete=models.PROTECT,
        related_name="diligences",
        verbose_name=gettext_lazy("Engagement"),
    )
    reference = models.CharField(max_length=120, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    request_text = models.TextField(verbose_name=gettext_lazy("Request text"))
    received_on = models.DateField(verbose_name=gettext_lazy("Received on"))
    response_due_date = models.DateField(verbose_name=gettext_lazy("Response due date"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_external_audit_diligences",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    status = models.CharField(
        max_length=20,
        choices=ExternalAuditDiligenceStatus.choices,
        default=ExternalAuditDiligenceStatus.RECEIVED,
        verbose_name=gettext_lazy("Status"),
    )
    closure_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Closure notes"))
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="closed_external_audit_diligences",
        verbose_name=gettext_lazy("Closed by"),
    )
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Closing date"))

    class Meta:
        verbose_name = gettext_lazy("External audit request")
        verbose_name_plural = gettext_lazy("External audit requests")
        ordering = ["status", "response_due_date", "reference"]
        constraints = [
            models.CheckConstraint(
                condition=Q(owner__isnull=False) | Q(owner_holder__isnull=False),
                name="diligence_owner_or_holder",
            ),
            models.UniqueConstraint(
                fields=["engagement", "reference"],
                name="uniq_external_audit_diligence_reference",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "response_due_date"],
                name="audit_diligence_due_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.engagement.reference} · {self.reference}"

    def clean(self) -> None:
        if self.received_on and self.engagement_id:
            if self.received_on < self.engagement.starts_on:
                raise ValidationError(
                    {"received_on": gettext("The audit request cannot precede the start of the audit.")}
                )
        if self.response_due_date and self.received_on:
            if self.response_due_date < self.received_on:
                raise ValidationError(
                    {"response_due_date": gettext("The deadline for reply cannot precede receipt.")}
                )
        if not self.owner_id and not self.owner_holder_id:
            raise ValidationError({"owner": gettext("This field is required.")})
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": gettext("The audit request owner must be active.")})
            if not has_action_capability(
                self.owner,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                "update",
                unit_id=str(self.engagement.program.unit_id or ""),
            ):
                raise ValidationError(
                    {
                        "owner": gettext(
                            "The person responsible for the audit request does not act within the program's scope."
                        )
                    }
                )
        if self.engagement_id and holder_problem(
            self,
            "owner",
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            "update",
            str(self.engagement.program.unit_id or ""),
        ):
            raise ValidationError(
                {
                    "owner": gettext(
                        "The person responsible for the audit request does not act within the program's scope."
                    )
                }
            )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = (
                "engagement_id",
                "reference",
                "title",
                "request_text",
                "received_on",
            )
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The original audit request cannot be changed."))
        super().save(*args, **kwargs)

    @property
    def program(self):
        return self.engagement.program

    @property
    def overdue(self) -> bool:
        return bool(
            self.status
            not in {
                ExternalAuditDiligenceStatus.RESPONDED,
                ExternalAuditDiligenceStatus.CLOSED,
            }
            and not archived(self)
            and self.response_due_date < timezone.localdate()
        )

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)


class DiligenceArtifactDirection(models.TextChoices):
    RECEIVED = "RECEIVED", gettext_lazy("Received with the request")
    RESPONSE = "RESPONSE", gettext_lazy("Document or evidence of response")
    DELIVERY = "DELIVERY", gettext_lazy("Proof of shipment")


def diligence_artifact_upload_path(instance: ExternalAuditDiligenceArtifact, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/external-audit-diligences/{instance.diligence_id}/{uuid.uuid4()}{suffix}"


class ExternalAuditDiligenceArtifact(TimeStampedUUIDModel):
    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="artifacts",
        verbose_name=gettext_lazy("Audit request"),
    )
    direction = models.CharField(
        max_length=12,
        choices=DiligenceArtifactDirection.choices,
        verbose_name=gettext_lazy("Document type"),
    )
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    url = models.URLField(blank=True, verbose_name=gettext_lazy("Url"))
    file = models.FileField(
        upload_to=diligence_artifact_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("File"),
    )
    original_name = models.CharField(
        max_length=255, blank=True, editable=False, verbose_name=gettext_lazy("Original name")
    )
    mime_type = models.CharField(
        max_length=120, blank=True, editable=False, verbose_name=gettext_lazy("Mime type")
    )
    size = models.PositiveBigIntegerField(default=0, editable=False, verbose_name=gettext_lazy("Size"))
    sha256 = models.CharField(max_length=64, editable=False, verbose_name=gettext_lazy("Sha256"))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_external_audit_diligence_artifacts",
        verbose_name=gettext_lazy("Uploaded by"),
    )

    class Meta:
        verbose_name = gettext_lazy("External audit request artifact")
        verbose_name_plural = gettext_lazy("External audit request artifacts")
        ordering = ["direction", "created_at"]

    def clean(self) -> None:
        if bool(self.file) == bool(self.url):
            raise ValidationError(gettext("Report exactly a file or a link."))

    def __str__(self) -> str:
        return self.title

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("Industrious documents are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Audit request documents cannot be deleted."))


class DiligenceResponseStatus(models.TextChoices):
    SUBMITTED = "SUBMITTED", pgettext_lazy("response status", "Submitted")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Returned")
    SENT = "SENT", gettext_lazy("Sent")


class ExternalAuditDiligenceResponse(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("diligence_id",)

    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="responses",
        verbose_name=gettext_lazy("Audit request"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    response_text = models.TextField(verbose_name=gettext_lazy("Response text"))
    status = models.CharField(
        max_length=12, choices=DiligenceResponseStatus.choices, verbose_name=gettext_lazy("Status")
    )
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_external_audit_diligence_responses",
        verbose_name=gettext_lazy("Prepared by"),
    )
    review_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Review notes"))
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_external_audit_diligence_responses",
        verbose_name=gettext_lazy("Reviewed by"),
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Reviewed at"))
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sent_external_audit_diligence_responses",
        verbose_name=gettext_lazy("Sent by"),
    )
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Sent at"))
    delivery_reference = models.CharField(
        max_length=240, blank=True, verbose_name=gettext_lazy("Delivery reference")
    )

    class Meta:
        verbose_name = gettext_lazy("External audit request response")
        verbose_name_plural = gettext_lazy("External audit request responses")
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["diligence", "revision"],
                name="uniq_audit_diligence_response_revision",
            )
        ] + semver_constraints("diligence", ["diligence"])

    def __str__(self) -> str:
        return f"{self.diligence} · v{self.revision}"

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = ("diligence_id", "revision", "response_text", "prepared_by_id")
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The original content of the answer is unchangeable."))
            if previous and previous.status == DiligenceResponseStatus.SENT:
                raise ValidationError(gettext("Answers sent are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The response history cannot be deleted."))


class DiligenceExtensionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", gettext_lazy("Requested")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Rejected")


class ExternalAuditDiligenceExtension(TimeStampedUUIDModel):
    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="deadline_extensions",
        verbose_name=gettext_lazy("Audit request"),
    )
    previous_due_date = models.DateField(verbose_name=gettext_lazy("Previous due date"))
    requested_due_date = models.DateField(verbose_name=gettext_lazy("Requested due date"))
    justification = models.TextField(verbose_name=gettext_lazy("Reason"))
    status = models.CharField(
        max_length=12,
        choices=DiligenceExtensionStatus.choices,
        default=DiligenceExtensionStatus.REQUESTED,
        verbose_name=gettext_lazy("Status"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_external_audit_diligence_extensions",
        verbose_name=gettext_lazy("Requested by"),
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_external_audit_diligence_extensions",
        verbose_name=gettext_lazy("Decided by"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decided at"))
    decision_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Decision notes"))

    class Meta:
        verbose_name = gettext_lazy("Audit request deadline extension")
        verbose_name_plural = gettext_lazy("Audit request deadline extensions")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["diligence"],
                condition=Q(status=DiligenceExtensionStatus.REQUESTED),
                name="uniq_pending_audit_diligence_extension",
            )
        ]

    def clean(self) -> None:
        if self.requested_due_date and self.previous_due_date:
            if self.requested_due_date <= self.previous_due_date:
                raise ValidationError(
                    {"requested_due_date": gettext("The new deadline shall be after the current deadline.")}
                )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = (
                "diligence_id",
                "previous_due_date",
                "requested_due_date",
                "justification",
                "requested_by_id",
            )
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The original extension request is unchangeable."))
            if previous and previous.status != DiligenceExtensionStatus.REQUESTED:
                raise ValidationError(gettext("Decided extensions are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The extension history cannot be deleted."))


def external_audit_report_upload_path(instance: ExternalAuditReport, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/external-audit-reports/{instance.program_id}/{uuid.uuid4()}{suffix}"


class ExternalAuditReport(TimeStampedUUIDModel):
    engagement = models.ForeignKey(
        ExternalAuditEngagement,
        on_delete=models.PROTECT,
        related_name="reports",
        verbose_name=gettext_lazy("Engagement"),
    )
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="external_audit_reports",
        verbose_name=gettext_lazy("Program"),
    )
    reference = models.CharField(max_length=120, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    issuer = models.CharField(max_length=240, verbose_name=gettext_lazy("Issuer"))
    issued_on = models.DateField(verbose_name=gettext_lazy("Issued on"))
    received_on = models.DateField(verbose_name=gettext_lazy("Received on"))
    response_due_date = models.DateField(verbose_name=gettext_lazy("Response due date"))
    file = models.FileField(
        upload_to=external_audit_report_upload_path, max_length=500, verbose_name=gettext_lazy("CSV file")
    )
    original_name = models.CharField(
        max_length=255, editable=False, verbose_name=gettext_lazy("Original name")
    )
    mime_type = models.CharField(max_length=120, editable=False, verbose_name=gettext_lazy("Mime type"))
    size = models.PositiveBigIntegerField(default=0, editable=False, verbose_name=gettext_lazy("Size"))
    sha256 = models.CharField(max_length=64, editable=False, verbose_name=gettext_lazy("Sha256"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="registered_external_audit_reports",
        verbose_name=gettext_lazy("Registered by"),
    )

    class Meta:
        verbose_name = gettext_lazy("External audit report")
        verbose_name_plural = gettext_lazy("External audit reports")
        ordering = ["-received_on", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["program", "issuer", "reference"],
                name="uniq_external_audit_report_reference",
            )
        ]

    def __str__(self) -> str:
        return f"{self.reference} — {self.title}"

    def clean(self) -> None:
        if self.engagement_id and self.engagement.program_id != self.program_id:
            raise ValidationError(
                {"engagement": gettext("The external audit shall belong to the same program.")}
            )
        if self.engagement_id and self.issued_on:
            if self.issued_on < self.engagement.starts_on:
                raise ValidationError(
                    {"issued_on": gettext("The report shall not precede the beginning of the audit.")}
                )
        if self.issued_on and self.received_on and self.received_on < self.issued_on:
            raise ValidationError({"received_on": gettext("The receipt may not precede the issue.")})
        if self.received_on and self.response_due_date and self.response_due_date < self.received_on:
            raise ValidationError(
                {"response_due_date": gettext("The deadline for reply cannot precede receipt.")}
            )
        if self.sha256 and len(self.sha256) != 64:
            raise ValidationError({"sha256": gettext("Invalid hash SHA-256 in the report.")})

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = (
                "engagement_id",
                "program_id",
                "reference",
                "title",
                "issuer",
                "issued_on",
                "received_on",
                "response_due_date",
                "file",
                "original_name",
                "mime_type",
                "size",
                "sha256",
                "registered_by_id",
            )
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The source of the audit report is unchangeable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Registered audit reports cannot be deleted."))


class RiskDisposition(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Screening pending")
    LINKED = "LINKED", gettext_lazy("Linked to risk")
    NOT_APPLICABLE = "NOT_APPLICABLE", gettext_lazy("No link required")


class ComplianceFinding(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="findings",
        verbose_name=gettext_lazy("Program"),
    )
    assessment = models.ForeignKey(
        ControlAssessment,
        on_delete=models.PROTECT,
        related_name="findings",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Assessment"),
    )
    external_report = models.ForeignKey(
        ExternalAuditReport,
        on_delete=models.PROTECT,
        related_name="findings",
        null=True,
        blank=True,
        verbose_name=gettext_lazy("External report"),
    )
    reference = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Reference"))
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    recommendation = models.TextField(blank=True, verbose_name=gettext_lazy("Recommendation for acceptance"))
    severity = models.CharField(
        max_length=12,
        choices=FindingSeverity.choices,
        default=FindingSeverity.UNTRIAGED,
        verbose_name=gettext_lazy("Severity"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_compliance_findings",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    response_due_date = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Response due date")
    )
    remediation_due_date = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Remediation due date")
    )
    legacy_workflow = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Legacy workflow")
    )
    risk_disposition = models.CharField(
        max_length=20,
        choices=RiskDisposition.choices,
        default=RiskDisposition.PENDING,
        verbose_name=gettext_lazy("Risk disposition"),
    )
    risk_justification = models.TextField(blank=True, verbose_name=gettext_lazy("Risk justification"))
    related_controls = models.ManyToManyField(
        SCFControl,
        blank=True,
        related_name="linked_findings",
        verbose_name=gettext_lazy("Related controls"),
        help_text=gettext_lazy("Controls that must be retested to verify this finding."),
    )
    risks = models.ManyToManyField(
        GovernanceRisk, blank=True, related_name="compliance_findings", verbose_name=gettext_lazy("Risks")
    )

    class Meta:
        verbose_name = gettext_lazy("Compliance finding")
        verbose_name_plural = gettext_lazy("Compliance findings")
        ordering = ["-created_at", "-severity"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(assessment__isnull=False, external_report__isnull=True)
                    | Q(assessment__isnull=True, external_report__isnull=False)
                ),
                name="finding_exactly_one_source",
            ),
            models.UniqueConstraint(
                fields=["assessment"],
                condition=Q(assessment__isnull=False),
                name="uniq_assessment_finding",
            ),
            models.UniqueConstraint(
                fields=["external_report", "reference"],
                condition=Q(external_report__isnull=False),
                name="uniq_external_report_finding_reference",
            ),
        ]
        indexes = [
            models.Index(fields=["response_due_date"], name="finding_response_due_idx"),
        ]

    def __str__(self) -> str:
        # An assessment's finding names its campaign: the same control fails again in the next one.
        return f"{self.reference} — {self.title}" if self.reference else self.display_title

    def clean(self) -> None:
        if bool(self.assessment_id) == bool(self.external_report_id):
            raise ValidationError(gettext("Report exactly one source for the finding."))
        if self.assessment_id:
            if self.assessment.campaign.program_id != self.program_id:
                raise ValidationError(
                    {"assessment": gettext("The assessment must belong to the same program.")}
                )
            if self.response_due_date:
                raise ValidationError(
                    {
                        "response_due_date": (
                            gettext("Response time only applies to the finding of an external report.")
                        )
                    }
                )
        if self.external_report_id:
            if self.external_report.program_id != self.program_id:
                raise ValidationError(
                    {"external_report": gettext("The report must belong to the same program.")}
                )
            if not self.reference.strip():
                raise ValidationError(
                    {"reference": gettext("Report the reference to the finding in the report.")}
                )
            if not self.response_due_date:
                raise ValidationError(
                    {"response_due_date": gettext("Report the response deadline for the finding.")}
                )
            if self.response_due_date and self.response_due_date < self.external_report.received_on:
                raise ValidationError(
                    {
                        "response_due_date": (
                            gettext("The deadline for reply shall not precede receipt of the report.")
                        )
                    }
                )
        if self.risk_disposition == RiskDisposition.NOT_APPLICABLE and not self.risk_justification.strip():
            raise ValidationError(
                {"risk_justification": gettext("Justify why the finding does not require a link with risk.")}
            )
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError(
                    {"owner": gettext("The person responsible for the finding must be active.")}
                )
            if not has_action_capability(
                self.owner,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.program.unit_id or ""),
            ):
                raise ValidationError(
                    {
                        "owner": gettext(
                            "The person responsible for the finding does not act within the scope of the program."
                        )
                    }
                )
        if self.program_id and holder_problem(
            self,
            "owner",
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            "create" if self._state.adding else "update",
            str(self.program.unit_id or ""),
        ):
            raise ValidationError(
                {
                    "owner": gettext(
                        "The person responsible for the finding does not act within the scope of the program."
                    )
                }
            )
        if (
            self.pk
            and self.remediation_due_date
            and self.actions.filter(due_date__gt=self.remediation_due_date).exists()
        ):
            raise ValidationError(
                {
                    "remediation_due_date": (
                        gettext("The finding deadline cannot precede the deadline of an existing action.")
                    )
                }
            )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            source_fields = (
                "program_id",
                "assessment_id",
                "external_report_id",
                "reference",
                "title",
                "description",
                "recommendation",
            )
            if previous and any(getattr(previous, field) != getattr(self, field) for field in source_fields):
                raise ValidationError(
                    gettext("The origin and original content of the finding are immutable.")
                )
            if previous and previous.legacy_workflow != self.legacy_workflow:
                raise ValidationError(gettext("The history of the old flow of findings is unchangeable."))
        if self._state.adding and self.legacy_workflow:
            raise ValidationError(gettext("New findings do not have a completion cycle."))
        super().save(*args, **kwargs)

    @property
    def source_label(self) -> str:
        if self.external_report_id:
            return f"{self.external_report.reference} · {self.reference}"
        return self.assessment.program_control.control.code

    @property
    def display_title_lazy(self):
        """Assessment titles are stored in the approver's language; rebuild them for the reader."""
        if not self.assessment_id:
            return self.title
        from core.localization import localized_choice_label

        assessment = self.assessment
        code = assessment.program_control.control.code
        result = localized_choice_label(assessment, "result")
        if not assessment.result:  # no conclusion recorded: never render a dangling "— ·"
            return format_lazy("{} · {}", code, assessment.campaign.name)
        return format_lazy("{} — {} · {}", code, result, assessment.campaign.name)

    @property
    def display_title(self) -> str:
        return str(self.display_title_lazy)

    @property
    def risk_link_label(self) -> str:
        return (
            gettext("Related institutional risks")
            if self.risks.exists()
            else gettext("Liaison with pending risk")
        )

    @property
    def overdue(self) -> bool:
        return bool(
            not archived(self)
            and self.remediation_due_date
            and self.actions.exclude(status__in=CLOSED_ACTION_STATUSES).exists()
            and self.remediation_due_date < timezone.localdate()
        )

    @property
    def response_overdue(self) -> bool:
        return bool(
            self.response_due_date
            and not self.responses.filter(status=FindingResponseStatus.SENT).exists()
            and not archived(self)
            and self.response_due_date < timezone.localdate()
        )

    @program_write("self")
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)


class FindingActionStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Not started")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In progress")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


# Terminal states: excluded from every "open action" check (alerts, pending
# followups, responsibility lists) and immutable once reached.
CLOSED_ACTION_STATUSES = (FindingActionStatus.COMPLETED, FindingActionStatus.CANCELLED)


class FindingAction(TimeStampedUUIDModel):
    finding = models.ForeignKey(
        ComplianceFinding,
        on_delete=models.PROTECT,
        related_name="actions",
        verbose_name=gettext_lazy("Finding"),
    )
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_finding_actions",
        verbose_name=gettext_lazy("Owner"),
    )
    owner_holder = holder_field(gettext_lazy("Owner position or role"))
    due_date = models.DateField(verbose_name=gettext_lazy("Deadline"))
    status = models.CharField(
        max_length=16,
        choices=FindingActionStatus.choices,
        default=FindingActionStatus.OPEN,
        verbose_name=gettext_lazy("Status"),
    )
    completion_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Completion notes"))
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="completed_finding_actions",
        verbose_name=gettext_lazy("Completed by"),
    )
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))

    class Meta:
        verbose_name = gettext_lazy("Finding action")
        verbose_name_plural = gettext_lazy("Finding actions")
        ordering = ["status", "due_date", "title"]
        indexes = [models.Index(fields=["status", "due_date"], name="finding_action_due_idx")]
        constraints = [
            models.CheckConstraint(
                condition=Q(owner__isnull=False) | Q(owner_holder__isnull=False),
                name="finding_action_owner_or_holder",
            ),
        ]

    @property
    def overdue(self) -> bool:
        return (
            not archived(self)
            and self.status not in CLOSED_ACTION_STATUSES
            and self.due_date < timezone.localdate()
        )

    def __str__(self) -> str:
        return self.title

    @property
    def is_closed(self) -> bool:
        return self.status in CLOSED_ACTION_STATUSES

    def clean(self) -> None:
        if not self.finding_id:
            return
        if not self.owner_id and not self.owner_holder_id:
            raise ValidationError({"owner": gettext("This field is required.")})
        action = "create" if self._state.adding else "update"
        unit_id = str(self.finding.program.unit_id or "")
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": gettext("The person responsible for the action must be active.")})
        if (
            self.owner_id
            and not has_action_capability(
                self.owner, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, action, unit_id=unit_id
            )
        ) or holder_problem(self, "owner", CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, action, unit_id):
            raise ValidationError(
                {
                    "owner": gettext(
                        "The person responsible for action does not act within the scope of the program."
                    )
                }
            )
        if self.finding.remediation_due_date and self.due_date > self.finding.remediation_due_date:
            raise ValidationError(
                {"due_date": gettext("The period of action may not exceed the deadline of the finding.")}
            )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("status").first()
            if previous and previous.status in CLOSED_ACTION_STATUSES:
                raise ValidationError(gettext("Completed actions are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        if self.status in CLOSED_ACTION_STATUSES:
            raise ValidationError(gettext("Actions completed cannot be deleted."))
        return super().delete(*args, **kwargs)


class FindingConfirmation(TimeStampedUUIDModel):
    """Independent decision on correction evidence, without another assessment."""

    finding = models.ForeignKey(ComplianceFinding, on_delete=models.PROTECT, related_name="confirmations")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    result = models.CharField(max_length=16, choices=TestResult.choices)
    notes = models.TextField()
    controls = models.ManyToManyField(SCFControl, related_name="finding_confirmations")
    evidence = models.ManyToManyField(EvidenceArtifact, related_name="correction_confirmations")

    class Meta:
        ordering = ["-created_at", "-pk"]

    @program_write("self")
    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Correction confirmation decisions are immutable."))
        return super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Correction confirmation decisions are immutable."))


class FindingRetest(TimeStampedUUIDModel):
    assessment = models.OneToOneField(
        ControlAssessment, on_delete=models.CASCADE, related_name="finding_retest"
    )
    finding = models.ForeignKey(ComplianceFinding, on_delete=models.PROTECT, related_name="retests")
    corrected_at = models.DateTimeField(
        null=True, blank=True, verbose_name=gettext_lazy("Correction applied at")
    )
    tested_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Retest performed at"))
    result = models.CharField(
        max_length=16, choices=TestResult.choices, blank=True, verbose_name=gettext_lazy("Retest result")
    )
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Work performed and result observed"))
    evidence = models.ForeignKey(
        EvidenceArtifact,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="finding_retests",
        verbose_name=gettext_lazy("Retest evidence"),
    )

    @program_write("self")
    def save(self, *args, **kwargs):
        assessment = self.assessment
        state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
            pk=self.assessment_id
        )
        if state not in ASSESSMENT_EXECUTOR_STATES or campaign_status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("A submitted retest is read only."))
        if self.finding.program_id != assessment.campaign.program_id:
            raise ValidationError(gettext("The finding must belong to the same program."))
        if (
            not self._state.adding
            and type(self)
            .objects.filter(pk=self.pk)
            .exclude(assessment_id=self.assessment_id, finding_id=self.finding_id)
            .exists()
        ):
            raise ValidationError(gettext("The finding and assessment of a retest cannot change."))
        if self.evidence_id and self.evidence.assessment_id != self.assessment_id:
            raise ValidationError(gettext("Choose evidence from this reassessment."))
        return super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        state, campaign_status = ControlAssessment.objects.values_list("state", "campaign__status").get(
            pk=self.assessment_id
        )
        if state not in ASSESSMENT_EXECUTOR_STATES or campaign_status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("A submitted retest is read only."))
        return super().delete(*args, **kwargs)


class FindingResponseStatus(models.TextChoices):
    SUBMITTED = "SUBMITTED", pgettext_lazy("response status", "Submitted")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Returned")
    SENT = "SENT", gettext_lazy("Sent")


class FindingResponse(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("finding_id",)

    finding = models.ForeignKey(
        ComplianceFinding,
        on_delete=models.PROTECT,
        related_name="responses",
        verbose_name=gettext_lazy("Finding"),
    )
    revision = models.PositiveIntegerField(verbose_name=gettext_lazy("Revision"))
    response_text = models.TextField(verbose_name=gettext_lazy("Response text"))
    status = models.CharField(
        max_length=12, choices=FindingResponseStatus.choices, verbose_name=gettext_lazy("Status")
    )
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_finding_responses",
        verbose_name=gettext_lazy("Prepared by"),
    )
    review_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Review notes"))
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_finding_responses",
        verbose_name=gettext_lazy("Reviewed by"),
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Reviewed at"))
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sent_finding_responses",
        verbose_name=gettext_lazy("Sent by"),
    )
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Sent at"))
    delivery_reference = models.CharField(
        max_length=240, blank=True, verbose_name=gettext_lazy("Delivery reference")
    )

    class Meta:
        verbose_name = gettext_lazy("Finding response")
        verbose_name_plural = gettext_lazy("Finding responses")
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(fields=["finding", "revision"], name="uniq_finding_response_revision")
        ] + semver_constraints("finding", ["finding"])

    def __str__(self) -> str:
        return f"{self.finding} · v{self.revision}"

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = ("finding_id", "revision", "response_text", "prepared_by_id")
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The original content of the answer is unchangeable."))
            if previous and previous.status == FindingResponseStatus.SENT:
                raise ValidationError(gettext("Answers sent are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The response history cannot be deleted."))


class FindingDeadlineKind(models.TextChoices):
    RESPONSE = "RESPONSE", gettext_lazy("Reply deadline")
    REMEDIATION = "REMEDIATION", gettext_lazy("Finding deadline")


class DeadlineExtensionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", gettext_lazy("Requested")
    APPROVED = "APPROVED", gettext_lazy("Approved")
    REJECTED = "REJECTED", gettext_lazy("Rejected")


class FindingDeadlineExtension(TimeStampedUUIDModel):
    finding = models.ForeignKey(
        ComplianceFinding,
        on_delete=models.PROTECT,
        related_name="deadline_extensions",
        verbose_name=gettext_lazy("Finding"),
    )
    kind = models.CharField(
        max_length=12, choices=FindingDeadlineKind.choices, verbose_name=gettext_lazy("List")
    )
    previous_due_date = models.DateField(verbose_name=gettext_lazy("Previous due date"))
    requested_due_date = models.DateField(verbose_name=gettext_lazy("Requested due date"))
    justification = models.TextField(verbose_name=gettext_lazy("Reason"))
    status = models.CharField(
        max_length=12,
        choices=DeadlineExtensionStatus.choices,
        default=DeadlineExtensionStatus.REQUESTED,
        verbose_name=gettext_lazy("Status"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_finding_deadline_extensions",
        verbose_name=gettext_lazy("Requested by"),
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_finding_deadline_extensions",
        verbose_name=gettext_lazy("Decided by"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decided at"))
    decision_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Decision notes"))

    class Meta:
        verbose_name = gettext_lazy("Finding deadline extension")
        verbose_name_plural = gettext_lazy("Finding deadline extensions")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["finding", "kind"],
                condition=Q(status=DeadlineExtensionStatus.REQUESTED),
                name="uniq_pending_finding_deadline_extension",
            )
        ]

    def clean(self) -> None:
        if self.requested_due_date and self.previous_due_date:
            if self.requested_due_date <= self.previous_due_date:
                raise ValidationError(
                    {"requested_due_date": gettext("The new deadline shall be after the current deadline.")}
                )

    @program_write("self")
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = (
                "finding_id",
                "kind",
                "previous_due_date",
                "requested_due_date",
                "justification",
                "requested_by_id",
            )
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError(gettext("The original extension request is unchangeable."))
            if previous and previous.status != DeadlineExtensionStatus.REQUESTED:
                raise ValidationError(gettext("Decided extensions are immutable."))
        super().save(*args, **kwargs)

    @program_write("self")
    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The extension history cannot be deleted."))


class ReportFormat(models.TextChoices):
    PDF = "PDF", "PDF"
    CSV = "CSV", "CSV"


class ReportStatus(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    PROCESSING = "PROCESSING", gettext_lazy("Processing")
    READY = "READY", gettext_lazy("Ready")
    FAILED = "FAILED", gettext_lazy("Failed")


def report_upload_path(instance: ComplianceReport, filename: str) -> str:
    return f"compliance/reports/{instance.program_id}/{uuid.uuid4()}-{Path(filename).name}"


class ComplianceReport(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="reports",
        verbose_name=gettext_lazy("Program"),
    )
    campaign = models.ForeignKey(
        AssessmentCampaign,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reports",
        verbose_name=gettext_lazy("Campaign"),
    )
    format = models.CharField(max_length=4, choices=ReportFormat.choices, verbose_name=gettext_lazy("Format"))
    status = models.CharField(
        max_length=12,
        choices=ReportStatus.choices,
        default=ReportStatus.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="compliance_reports",
        verbose_name=gettext_lazy("Requested by"),
    )
    snapshot = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Snapshot"))
    file = models.FileField(
        upload_to=report_upload_path, max_length=500, blank=True, verbose_name=gettext_lazy("CSV file")
    )
    filename = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Filename"))
    sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Sha256"))
    generated_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Generated at"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))

    class Meta:
        verbose_name = gettext_lazy("Compliance report")
        verbose_name_plural = gettext_lazy("Compliance reports")
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.campaign_id and self.campaign.program_id != self.program_id:
            raise ValidationError({"campaign": gettext("The campaign must belong to the program.")})
        if self.program_id and not self.campaign_id and not self.program.current_baseline_id:
            raise ValidationError(gettext("The program needs to have an active baseline to generate report."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("status").first()
            if previous and previous.status == ReportStatus.READY:
                raise ValidationError(gettext("Completed reports and their snapshots are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.status == ReportStatus.READY:
            raise ValidationError(gettext("Completed reports cannot be deleted."))
        return super().delete(*args, **kwargs)


from compliance.review_models import (  # noqa: E402, F401
    ControlTestRevision,
    FindingDisposition,
    ProcedureReuse,
)
from compliance.scf_reference_models import (  # noqa: E402, F401
    SCFReferenceEdition,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.scf_translation_models import (  # noqa: E402, F401
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
    SCFCatalogTranslationStatus,
)

register_held(ProgramControl, "owner")
register_held(ProgramControl, "default_reviewer")
register_held(ControlTest, "default_executor")
register_held(ControlAssessment, "executor", ~Q(state__in=CLOSED_ASSESSMENT_STATES))
register_held(ControlAssessment, "reviewer", ~Q(state__in=CLOSED_ASSESSMENT_STATES))
register_held(ExternalAuditDiligence, "owner", ~Q(status=ExternalAuditDiligenceStatus.CLOSED))
register_held(ComplianceFinding, "owner")
register_held(FindingAction, "owner", ~Q(status__in=CLOSED_ACTION_STATUSES))
