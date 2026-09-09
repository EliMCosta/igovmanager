from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from core.models import OrganizationUnit, Role, RoleAssignment, TimeStampedUUIDModel
from governance.models import (
    Contract,
    GovernanceRisk,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    ITProcess,
    Service,
)


class CatalogImportStatus(models.TextChoices):
    UPLOADED = "UPLOADED", "Recebido"
    VALIDATING = "VALIDATING", "Validando"
    VALIDATED = "VALIDATED", "Validado"
    PROCESSING = "PROCESSING", "Importando"
    COMPLETED = "COMPLETED", "Concluído"
    FAILED = "FAILED", "Falhou"


class SCFCatalogImport(TimeStampedUUIDModel):
    original_name = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=64, unique=True)
    source_content = models.BinaryField(null=True, blank=True, editable=False)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="scf_catalog_imports"
    )
    status = models.CharField(
        max_length=16, choices=CatalogImportStatus.choices, default=CatalogImportStatus.UPLOADED
    )
    detected_version = models.CharField(max_length=32, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    diff = models.JSONField(default=dict, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.original_name} — {self.get_status_display()}"


class ImmutableCatalogModel(models.Model):
    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("O catálogo SCF importado é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O catálogo SCF importado não pode ser excluído.")


class SCFCatalogRelease(ImmutableCatalogModel, TimeStampedUUIDModel):
    version = models.CharField(max_length=32, unique=True)
    source_hash = models.CharField(max_length=64, unique=True)
    source_name = models.CharField(max_length=255)
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="scf_catalog_releases"
    )
    summary = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"SCF {self.version}"


class SCFDomain(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="domains")
    code = models.CharField(max_length=16)
    name = models.CharField(max_length=220)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_domain_release_code")
        ]

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class ControlCadence(models.TextChoices):
    MONTHLY = "MONTHLY", "Mensal"
    QUARTERLY = "QUARTERLY", "Trimestral"
    SEMIANNUAL = "SEMIANNUAL", "Semestral"
    ANNUAL = "ANNUAL", "Anual"
    ON_DEMAND = "ON_DEMAND", "Sob demanda"
    UNSPECIFIED = "UNSPECIFIED", "Não definida"


class SCFControl(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="controls")
    domain = models.ForeignKey(SCFDomain, on_delete=models.PROTECT, related_name="controls")
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    code = models.CharField(max_length=40)
    source_domain_name = models.CharField(max_length=220)
    title = models.CharField(max_length=500)
    description = models.TextField()
    cadence = models.CharField(
        max_length=16, choices=ControlCadence.choices, default=ControlCadence.UNSPECIFIED
    )
    source_cadence = models.CharField(max_length=80, blank=True)
    question = models.TextField(blank=True)
    weight = models.PositiveSmallIntegerField(validators=[MinValueValidator(0), MaxValueValidator(10)])
    pptdf = models.CharField(max_length=40, blank=True)
    nist_function = models.CharField(max_length=40, blank=True)
    scrm_tiers = models.JSONField(default=dict, blank=True)
    solutions = models.JSONField(default=dict, blank=True)
    maturity_criteria = models.JSONField(default=dict, blank=True)
    community_reference = models.CharField(max_length=80, blank=True)
    errata = models.TextField(blank=True)
    deprecated = models.BooleanField(default=False)
    content_hash = models.CharField(max_length=64)
    source_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["source_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_control_release_code")
        ]
        indexes = [
            models.Index(fields=["release", "domain", "deprecated"], name="scf_control_filter_idx"),
            models.Index(fields=["release", "weight"], name="scf_control_weight_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ReferenceSourceKind(models.TextChoices):
    PROFILE = "PROFILE", "Perfil SCF"
    EXTERNAL = "EXTERNAL", "Lei, regulamento ou framework"


class SCFReferenceSource(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="reference_sources")
    key = models.CharField(max_length=190)
    name = models.CharField(max_length=500)
    raw_header = models.TextField()
    kind = models.CharField(max_length=12, choices=ReferenceSourceKind.choices)
    header_lines = models.JSONField(default=list)
    source_order = models.PositiveIntegerField(default=0)
    mapping_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["kind", "source_order", "name"]
        constraints = [models.UniqueConstraint(fields=["release", "key"], name="uniq_scf_source_release_key")]

    def __str__(self) -> str:
        return self.name


class SCFReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    source = models.ForeignKey(SCFReferenceSource, on_delete=models.PROTECT, related_name="references")
    reference = models.TextField()

    class Meta:
        ordering = ["source", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["source", "reference"], name="uniq_scf_source_reference")
        ]

    def __str__(self) -> str:
        return f"{self.source}: {self.reference}"


class SCFControlReferenceMapping(ImmutableCatalogModel, models.Model):
    id = models.BigAutoField(primary_key=True)
    control = models.ForeignKey(SCFControl, on_delete=models.PROTECT, related_name="reference_mappings")
    reference = models.ForeignKey(SCFReference, on_delete=models.PROTECT, related_name="control_mappings")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["control", "reference"], name="uniq_scf_control_reference")
        ]
        indexes = [models.Index(fields=["reference", "control"], name="scf_reference_control_idx")]


class SCFEvidenceRequest(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="evidence_requests")
    code = models.CharField(max_length=40)
    controls = models.ManyToManyField(SCFControl, related_name="evidence_requests")

    class Meta:
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_erl_release_code")]

    def __str__(self) -> str:
        return self.code


class SCFRiskReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="risk_codes")
    code = models.CharField(max_length=20)
    controls = models.ManyToManyField(SCFControl, related_name="risk_references")

    class Meta:
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_risk_release_code")]

    def __str__(self) -> str:
        return self.code


class SCFThreatReference(ImmutableCatalogModel, TimeStampedUUIDModel):
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="threat_codes")
    code = models.CharField(max_length=20)
    controls = models.ManyToManyField(SCFControl, related_name="threat_references")

    class Meta:
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(fields=["release", "code"], name="uniq_scf_threat_release_code")
        ]

    def __str__(self) -> str:
        return self.code


class ProgramStatus(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    ACTIVE = "ACTIVE", "Ativo"
    ARCHIVED = "ARCHIVED", "Arquivado"


class ComplianceProgram(TimeStampedUUIDModel):
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=220)
    description = models.TextField(blank=True)
    unit = models.ForeignKey(
        OrganizationUnit, on_delete=models.PROTECT, null=True, blank=True, related_name="compliance_programs"
    )
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="unit_programs"
    )
    status = models.CharField(max_length=12, choices=ProgramStatus.choices, default=ProgramStatus.DRAFT)
    current_baseline = models.ForeignKey(
        "BaselineRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_programs",
    )
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="archived_compliance_programs",
    )
    archived_at = models.DateTimeField(null=True, blank=True)
    archive_reason = models.TextField(blank=True)

    class Meta:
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
                raise ValidationError("O escopo e a herança não podem mudar após criar uma revisão.")
        if self.parent_id:
            if not self.unit_id:
                raise ValidationError({"unit": "Programa subordinado deve possuir uma unidade."})
            if self.parent.unit_id or self.parent.parent_id:
                raise ValidationError({"parent": "A herança aceita somente um programa institucional."})
        elif self.unit_id:
            raise ValidationError({"parent": "Programa de unidade deve herdar um programa institucional."})
        if self.current_baseline_id and self.current_baseline.program_id != self.pk:
            raise ValidationError({"current_baseline": "O baseline ativo deve pertencer ao programa."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_institutional(self) -> bool:
        return self.unit_id is None

    @property
    def baseline_outdated(self) -> bool:
        if not self.parent_id or not self.current_baseline_id or not self.parent.current_baseline_id:
            return False
        return self.current_baseline.parent_revision_id != self.parent.current_baseline_id

    def __str__(self) -> str:
        scope = self.unit.code if self.unit_id else "Institucional"
        return f"{self.code} — {self.name} ({scope})"


class BaselineState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    ACTIVE = "ACTIVE", "Ativo"
    SUPERSEDED = "SUPERSEDED", "Substituído"


class BaselineRevision(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(default=False, editable=False)
    program = models.ForeignKey(ComplianceProgram, on_delete=models.PROTECT, related_name="baselines")
    release = models.ForeignKey(SCFCatalogRelease, on_delete=models.PROTECT, related_name="program_baselines")
    parent_revision = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="adopted_by"
    )
    revision = models.PositiveIntegerField()
    state = models.CharField(max_length=12, choices=BaselineState.choices, default=BaselineState.DRAFT)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_compliance_baselines"
    )
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="activated_compliance_baselines",
    )
    activated_at = models.DateTimeField(null=True, blank=True)
    snapshot_hash = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["program", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["program", "revision"], name="uniq_program_baseline_revision")
        ]

    def clean(self) -> None:
        if self.program.parent_id:
            if not self.parent_revision_id:
                raise ValidationError(
                    {"parent_revision": "Baseline de unidade deve adotar uma revisão institucional."}
                )
            if self.parent_revision.program_id != self.program.parent_id:
                raise ValidationError(
                    {"parent_revision": "A revisão não pertence ao programa institucional pai."}
                )
            if self.parent_revision.release_id != self.release_id:
                raise ValidationError(
                    {"release": "Baseline pai e subordinado devem usar a mesma versão SCF."}
                )
        elif self.parent_revision_id:
            raise ValidationError({"parent_revision": "Baseline institucional não possui revisão pai."})

    def __str__(self) -> str:
        return f"{self.program.code} · revisão {self.revision} · SCF {self.release.version}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("state").first()
            if previous and previous.state != BaselineState.DRAFT:
                raise ValidationError("Revisões de baseline ativadas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state != BaselineState.DRAFT:
            raise ValidationError("Revisões de baseline ativadas não podem ser excluídas.")
        return super().delete(*args, **kwargs)


class RequirementClass(models.TextChoices):
    MCR = "MCR", "Requisito mínimo de conformidade"
    DSR = "DSR", "Requisito discricionário de segurança"


class DraftBaselineComponent:
    def _ensure_draft_baseline(self) -> None:
        if not self.baseline_id:
            return
        state = BaselineRevision.objects.select_for_update().values_list("state", flat=True).get(pk=self.baseline_id)
        if state != BaselineState.DRAFT:
            raise ValidationError("Os componentes de um baseline ativo são imutáveis.")

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self._ensure_draft_baseline()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        self._ensure_draft_baseline()
        return super().delete(*args, **kwargs)


class BaselineRequirementSource(models.TextChoices):
    SCF_SOURCE = "SCF_SOURCE", "Fonte SCF migrada"
    LOCAL = "LOCAL", "Obrigação local migrada"
    NORMATIVE = "NORMATIVE", "Normativo aprovado"


class BaselineRequirementSnapshot(DraftBaselineComponent, TimeStampedUUIDModel):
    baseline = models.ForeignKey(BaselineRevision, on_delete=models.CASCADE, related_name="requirements")
    source_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="baseline_snapshots",
    )
    source_type = models.CharField(max_length=12, choices=BaselineRequirementSource.choices)
    classification = models.CharField(max_length=3, choices=RequirementClass.choices)
    rationale = models.TextField(blank=True)
    title = models.CharField(max_length=240)
    reference = models.CharField(max_length=180)
    description = models.TextField()
    url = models.URLField(blank=True)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    content_hash = models.CharField(max_length=64)
    controls = models.ManyToManyField(SCFControl, related_name="baseline_requirement_snapshots")

    class Meta:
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
            raise ValidationError({"ends_on": "A vigência final deve ser posterior à inicial."})
        if self.source_type == BaselineRequirementSource.NORMATIVE and not self.source_revision_id:
            raise ValidationError({"source_revision": "Selecione a revisão normativa aprovada."})
        if self.source_revision_id:
            if (
                self.source_revision.document.kind
                in {GuidingDocumentKind.LAW, GuidingDocumentKind.REGULATION, GuidingDocumentKind.CONTRACTUAL}
                and self.classification != RequirementClass.MCR
            ):
                raise ValidationError(
                    {"classification": "Obrigações externas incluídas no baseline devem ser MCR."}
                )
            if self.source_revision.state != "APPROVED":
                raise ValidationError({"source_revision": "Selecione uma revisão normativa aprovada."})
            if self.source_revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
                raise ValidationError(
                    {"source_revision": "Planos institucionais não são requisitos de conformidade."}
                )
            if self.source_revision.document.unit_id not in {None, self.baseline.program.unit_id}:
                raise ValidationError({"source_revision": "O normativo está fora do escopo do programa."})
            if self.source_revision.catalog_release_id != self.baseline.release_id:
                raise ValidationError(
                    {"source_revision": "O normativo deve usar a mesma versão SCF do baseline."}
                )


class BaselineDirectControl(DraftBaselineComponent, TimeStampedUUIDModel):
    baseline = models.ForeignKey(BaselineRevision, on_delete=models.CASCADE, related_name="direct_controls")
    control = models.ForeignKey(SCFControl, on_delete=models.PROTECT, related_name="direct_baseline_uses")
    rationale = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["baseline", "control"], name="uniq_baseline_direct_control")
        ]

    def clean(self) -> None:
        if self.baseline_id and self.control_id and self.baseline.release_id != self.control.release_id:
            raise ValidationError({"control": "O controle deve pertencer à versão SCF do baseline."})


class ExecutionMode(models.TextChoices):
    CENTRAL = "CENTRAL", "Central"
    LOCAL = "LOCAL", "Local"


class ProgramControl(TimeStampedUUIDModel):
    baseline = models.ForeignKey(BaselineRevision, on_delete=models.CASCADE, related_name="controls")
    control = models.ForeignKey(SCFControl, on_delete=models.PROTECT, related_name="program_controls")
    classification = models.CharField(max_length=3, choices=RequirementClass.choices)
    origins = models.JSONField(default=list)
    inherited = models.BooleanField(default=False)
    execution_mode = models.CharField(
        max_length=8, choices=ExecutionMode.choices, default=ExecutionMode.LOCAL
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_compliance_controls",
    )
    target_maturity = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(5)]
    )
    cadence = models.CharField(
        max_length=16, choices=ControlCadence.choices, default=ControlCadence.UNSPECIFIED
    )
    next_due = models.DateField(null=True, blank=True)
    local_title = models.CharField(max_length=500, blank=True)
    implementation_guidance = models.TextField(blank=True)
    services = models.ManyToManyField(Service, blank=True, related_name="compliance_controls")
    processes = models.ManyToManyField(ITProcess, blank=True, related_name="compliance_controls")
    contracts = models.ManyToManyField(Contract, blank=True, related_name="compliance_controls")

    class Meta:
        ordering = ["control__source_order", "control__code"]
        constraints = [
            models.UniqueConstraint(fields=["baseline", "control"], name="uniq_baseline_program_control")
        ]
        indexes = [
            models.Index(fields=["baseline", "classification"], name="program_control_class_idx"),
            models.Index(fields=["next_due", "execution_mode"], name="program_control_due_idx"),
        ]

    def clean(self) -> None:
        if self.baseline_id and self.control_id and self.baseline.release_id != self.control.release_id:
            raise ValidationError({"control": "O controle deve pertencer à versão SCF do baseline."})
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": "O responsável operacional deve estar ativo."})
            if RoleAssignment.objects.filter(
                user=self.owner, role=Role.AUDITOR, role__active=True
            ).exists():
                raise ValidationError(
                    {"owner": "A unidade AUDIT não atua na gestão de conformidade."}
                )
            unit_id = self.baseline.program.unit_id
            if (
                not self.owner.is_superuser
                and not RoleAssignment.objects.filter(user=self.owner, role__active=True)
                .filter(Q(unit__isnull=True) | Q(unit_id=unit_id))
                .exists()
            ):
                raise ValidationError({"owner": "O responsável operacional não atua no escopo do programa."})

    def __str__(self) -> str:
        return f"{self.baseline.program.code}: {self.control.code}"

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        baseline_state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.baseline_id)
        )
        if baseline_state == BaselineState.DRAFT:
            self.clean()
        if self._state.adding and baseline_state != BaselineState.DRAFT:
            raise ValidationError("Controles não podem ser adicionados a um baseline ativo.")
        if self.pk and baseline_state != BaselineState.DRAFT:
            previous = type(self).objects.get(pk=self.pk)
            immutable_fields = (
                "control_id",
                "classification",
                "origins",
                "inherited",
                "execution_mode",
                "owner_id",
                "target_maturity",
                "cadence",
                "local_title",
                "implementation_guidance",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("A configuração de um baseline ativo é imutável.")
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

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError("Controles de um baseline ativo não podem ser excluídos.")
        return super().delete(*args, **kwargs)


class ResponsibilityKind(models.TextChoices):
    RESPONSIBLE = "R", "Responsável"
    ACCOUNTABLE = "A", "Prestador de contas"
    SUPPORTIVE = "S", "Apoio"
    CONSULTED = "C", "Consultado"
    INFORMED = "I", "Informado"


class ControlResponsibility(TimeStampedUUIDModel):
    program_control = models.ForeignKey(
        ProgramControl,
        on_delete=models.CASCADE,
        related_name="responsibilities",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="control_responsibilities",
    )
    responsibility = models.CharField(max_length=1, choices=ResponsibilityKind.choices)

    class Meta:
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
                raise ValidationError("O responsável operacional deve permanecer com o papel R.")
        if not self.user.is_active:
            raise ValidationError({"user": "A responsabilidade deve ser atribuída a uma pessoa ativa."})
        if RoleAssignment.objects.filter(
            user=self.user, role=Role.AUDITOR, role__active=True
        ).exists():
            raise ValidationError({"user": "A unidade AUDIT não atua na gestão de conformidade."})
        unit_id = self.program_control.baseline.program.unit_id
        if (
            not self.user.is_superuser
            and not RoleAssignment.objects.filter(user=self.user, role__active=True)
            .filter(Q(unit__isnull=True) | Q(unit_id=unit_id))
            .exists()
        ):
            raise ValidationError({"user": "A pessoa selecionada não possui atuação no escopo do programa."})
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
            raise ValidationError({"responsibility": "Cada controle deve possuir exatamente um papel A."})

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.program_control.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError("A matriz RASCI de um baseline ativo é imutável.")
        self.clean()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        state = (
            BaselineRevision.objects.select_for_update()
            .values_list("state", flat=True)
            .get(pk=self.program_control.baseline_id)
        )
        if state != BaselineState.DRAFT:
            raise ValidationError("A matriz RASCI de um baseline ativo é imutável.")
        if (
            self.user_id == self.program_control.owner_id
            and self.responsibility == ResponsibilityKind.RESPONSIBLE
        ):
            raise ValidationError("O responsável operacional deve permanecer com o papel R.")
        return super().delete(*args, **kwargs)


class ExceptionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", "Solicitada"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Rejeitada"
    REVOKED = "REVOKED", "Revogada"
    EXPIRED = "EXPIRED", "Expirada"


class ControlException(TimeStampedUUIDModel):
    program_control = models.ForeignKey(ProgramControl, on_delete=models.PROTECT, related_name="exceptions")
    justification = models.TextField()
    compensating_controls = models.TextField()
    valid_until = models.DateField()
    status = models.CharField(
        max_length=12, choices=ExceptionStatus.choices, default=ExceptionStatus.REQUESTED
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="requested_control_exceptions"
    )
    requested_at = models.DateTimeField(default=timezone.now)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_control_exceptions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["status", "valid_until"]
        indexes = [models.Index(fields=["status", "valid_until"], name="control_exception_due_idx")]

    def clean(self) -> None:
        if self.program_control_id and not self.program_control.inherited:
            raise ValidationError(
                {"program_control": "Somente controle institucional herdado aceita exceção."}
            )
        if self.program_control_id and self.program_control.classification == RequirementClass.MCR:
            raise ValidationError(
                {
                    "program_control": "Uma exceção não pode suspender a avaliação de MCR. Registre e teste a implementação alternativa do controle."
                }
            )
        if self.valid_until and self.valid_until <= timezone.localdate():
            raise ValidationError({"valid_until": "A validade deve ser uma data futura."})

    @property
    def effective(self) -> bool:
        return (
            self.program_control.classification == RequirementClass.DSR
            and self.status == ExceptionStatus.APPROVED
            and self.valid_until >= timezone.localdate()
        )


class ControlTest(TimeStampedUUIDModel):
    approved_revision = models.ForeignKey("compliance.ControlTestRevision", on_delete=models.PROTECT, null=True, blank=True, related_name="current_for_tests")
    program_control = models.ForeignKey(ProgramControl, on_delete=models.CASCADE, related_name="tests")
    name = models.CharField(max_length=240)
    objective = models.TextField()
    procedure = models.TextField()
    expected_result = models.TextField()
    default_executor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="default_compliance_tests",
    )
    active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]


class CampaignStatus(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    ACTIVE = "ACTIVE", "Em execução"
    COMPLETED = "COMPLETED", "Concluída"
    CANCELLED = "CANCELLED", "Cancelada"


class AssessmentCampaign(TimeStampedUUIDModel):
    program = models.ForeignKey(ComplianceProgram, on_delete=models.PROTECT, related_name="campaigns")
    baseline = models.ForeignKey(BaselineRevision, on_delete=models.PROTECT, related_name="campaigns")
    name = models.CharField(max_length=240)
    starts_on = models.DateField()
    due_date = models.DateField()
    status = models.CharField(max_length=12, choices=CampaignStatus.choices, default=CampaignStatus.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_assessment_campaigns"
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cancelled_assessment_campaigns",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-starts_on", "name"]

    def clean(self) -> None:
        if self.baseline_id and self.program_id != self.baseline.program_id:
            raise ValidationError({"baseline": "O baseline deve pertencer ao programa."})
        if self.starts_on and self.due_date and self.due_date < self.starts_on:
            raise ValidationError({"due_date": "O prazo deve ser posterior ao início."})


class AssessmentState(models.TextChoices):
    DRAFT = "RASCUNHO", "Rascunho"
    IN_PROGRESS = "EM_EXECUCAO", "Em execução"
    SUBMITTED = "SUBMETIDA", "Submetida"
    RETURNED = "DEVOLVIDA", "Devolvida"
    APPROVED = "APROVADA", "Aprovada"


class ConformityResult(models.TextChoices):
    CONFORMS = "CONFORME", "Conforme"
    PARTIAL = "PARCIAL", "Parcialmente conforme"
    NONCONFORMING = "NAO_CONFORME", "Não conforme"
    NOT_APPLICABLE = "NAO_APLICAVEL", "Não aplicável"


class ControlAssessment(TimeStampedUUIDModel):
    campaign = models.ForeignKey(AssessmentCampaign, on_delete=models.PROTECT, related_name="assessments")
    program_control = models.ForeignKey(ProgramControl, on_delete=models.PROTECT, related_name="assessments")
    executor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="assigned_control_assessments"
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_control_assessments",
    )
    due_date = models.DateField()
    state = models.CharField(max_length=16, choices=AssessmentState.choices, default=AssessmentState.DRAFT)
    result = models.CharField(max_length=20, choices=ConformityResult.choices, blank=True)
    actual_maturity = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(5)]
    )
    risks = models.ManyToManyField(GovernanceRisk, blank=True, related_name="control_assessments")
    justification = models.TextField(blank=True)
    snapshot = models.JSONField(default=dict, editable=False)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_control_assessments",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_control_assessments",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["state", "due_date", "program_control__control__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "program_control"], name="uniq_campaign_program_control"
            )
        ]
        indexes = [
            models.Index(fields=["state", "due_date"], name="control_assessment_due_idx"),
            models.Index(fields=["executor", "state"], name="control_assessment_exec_idx"),
        ]

    @property
    def overdue(self) -> bool:
        return self.state != AssessmentState.APPROVED and self.due_date < timezone.localdate()

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("state").first()
            if previous and previous.state == AssessmentState.APPROVED:
                raise ValidationError("Avaliações aprovadas são imutáveis.")
            allowed_transitions = {
                AssessmentState.DRAFT: {
                    AssessmentState.DRAFT,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                },
                AssessmentState.IN_PROGRESS: {
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                },
                AssessmentState.RETURNED: {
                    AssessmentState.RETURNED,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.SUBMITTED,
                },
                AssessmentState.SUBMITTED: {
                    AssessmentState.RETURNED,
                    AssessmentState.APPROVED,
                },
            }
            if previous and self.state not in allowed_transitions.get(previous.state, set()):
                raise ValidationError("Transição de estado da avaliação inválida.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == AssessmentState.APPROVED:
            raise ValidationError("Avaliações aprovadas não podem ser excluídas.")
        return super().delete(*args, **kwargs)


class TestResult(models.TextChoices):
    PASS = "PASS", "Passar"
    FAIL = "FAIL", "Falhar"


class TestExecution(TimeStampedUUIDModel):
    revision = models.ForeignKey("compliance.ControlTestRevision", on_delete=models.PROTECT, null=True, blank=True, related_name="executions")
    assessment = models.ForeignKey(ControlAssessment, on_delete=models.CASCADE, related_name="test_runs")
    test = models.ForeignKey(ControlTest, on_delete=models.PROTECT, null=True, blank=True)
    test_snapshot = models.JSONField(default=dict, editable=False)
    result = models.CharField(max_length=16, choices=TestResult.choices, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["assessment", "test"],
                condition=Q(test__isnull=False),
                name="uniq_assessment_control_test",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.result and self.result not in TestResult.values:
            raise ValidationError({"result": "Selecione Passar ou Falhar para o teste."})
        if self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list(
                "state", "campaign__status"
            ).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError("Testes de avaliação submetida ou aprovada são imutáveis.")
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError("Testes de campanha encerrada são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state, campaign_status = ControlAssessment.objects.values_list(
            "state", "campaign__status"
        ).get(pk=self.assessment_id)
        if state not in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }:
            raise ValidationError("Testes de avaliação submetida ou aprovada não podem ser excluídos.")
        if campaign_status != CampaignStatus.ACTIVE:
            raise ValidationError("Testes de campanha encerrada não podem ser excluídos.")
        return super().delete(*args, **kwargs)


class EvidenceKind(models.TextChoices):
    FILE = "FILE", "Arquivo"
    LINK = "LINK", "Link"


def evidence_upload_path(instance: EvidenceArtifact, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/evidence/{instance.program_id}/{timezone.localdate():%Y/%m}/{uuid.uuid4()}{suffix}"


class EvidenceArtifact(TimeStampedUUIDModel):
    program = models.ForeignKey(ComplianceProgram, on_delete=models.PROTECT, related_name="evidence")
    assessment = models.ForeignKey(
        ControlAssessment, on_delete=models.PROTECT, related_name="evidence", null=True, blank=True
    )
    test_execution = models.ForeignKey(
        TestExecution, on_delete=models.PROTECT, related_name="evidence", null=True, blank=True
    )
    finding_action = models.ForeignKey(
        "FindingAction", on_delete=models.PROTECT, related_name="evidence", null=True, blank=True
    )
    kind = models.CharField(max_length=8, choices=EvidenceKind.choices)
    title = models.CharField(max_length=240)
    description = models.TextField(blank=True)
    url = models.URLField(blank=True)
    file = models.FileField(upload_to=evidence_upload_path, max_length=500, blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=120, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    erl_code = models.CharField(max_length=40, blank=True)
    shared_with_descendants = models.BooleanField(default=False)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="uploaded_compliance_evidence"
    )
    supersedes = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="successors"
    )

    class Meta:
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.kind == EvidenceKind.FILE and not self.file:
            raise ValidationError({"file": "Selecione o arquivo da evidência."})
        if self.kind == EvidenceKind.FILE and self.url:
            raise ValidationError({"url": "Evidência em arquivo não pode conter um link."})
        if self.kind == EvidenceKind.LINK and not self.url:
            raise ValidationError({"url": "Informe o endereço da evidência."})
        if self.kind == EvidenceKind.LINK and self.file:
            raise ValidationError({"file": "Evidência em link não pode conter um arquivo."})
        if self.assessment_id and self.assessment.campaign.program_id != self.program_id:
            raise ValidationError({"assessment": "A avaliação deve pertencer ao mesmo programa."})
        if self.test_execution_id and self.test_execution.assessment_id != self.assessment_id:
            raise ValidationError({"test_execution": "O teste deve pertencer à avaliação informada."})
        if self.assessment_id and self.finding_action_id:
            raise ValidationError("A evidência deve pertencer a uma avaliação ou a uma providência, não a ambas.")
        if self.finding_action_id and self.finding_action.finding.program_id != self.program_id:
            raise ValidationError({"finding_action": "A providência deve pertencer ao mesmo programa."})
        if self.finding_action_id and self.erl_code:
            raise ValidationError({"erl_code": "Evidência de providência não utiliza referência ERL."})
        if (
            self.erl_code
            and self.assessment_id
            and not self.assessment.program_control.control.evidence_requests.filter(
                code=self.erl_code
            ).exists()
        ):
            raise ValidationError({"erl_code": "O ERL deve estar relacionado ao controle SCF avaliado."})
        if self.supersedes_id and self.supersedes.program_id != self.program_id:
            raise ValidationError({"supersedes": "A evidência sucedida deve pertencer ao mesmo programa."})
        if self.supersedes_id and bool(self.assessment_id) != bool(self.supersedes.assessment_id):
            raise ValidationError(
                {"supersedes": ("Evidências de avaliação e de providência não podem suceder umas às outras.")}
            )
        if (
            self.supersedes_id
            and self.assessment_id
            and self.supersedes.assessment.program_control.control_id
            != self.assessment.program_control.control_id
        ):
            raise ValidationError(
                {"supersedes": "A evidência sucedida deve estar relacionada ao mesmo controle SCF."}
            )
        if (
            self.supersedes_id
            and self.finding_action_id
            and self.supersedes.finding_action_id != self.finding_action_id
        ):
            raise ValidationError({"supersedes": "A evidência sucedida deve pertencer à mesma providência."})

    def delete(self, *args: Any, **kwargs: Any):
        if self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list(
                "state", "campaign__status"
            ).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError(
                    "Evidências de avaliação submetida ou aprovada não podem ser excluídas."
                )
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError("Evidências de campanha encerrada não podem ser excluídas.")
        if self.finding_action_id:
            status = FindingAction.objects.values_list("status", flat=True).get(pk=self.finding_action_id)
            if status == FindingActionStatus.COMPLETED:
                raise ValidationError("Evidências de providência concluída não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.assessment_id:
            state, campaign_status = ControlAssessment.objects.values_list(
                "state", "campaign__status"
            ).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError("Evidências não podem ser anexadas à avaliação submetida ou aprovada.")
            if campaign_status != CampaignStatus.ACTIVE:
                raise ValidationError("Evidências não podem ser anexadas a campanha encerrada.")
        if self._state.adding and self.finding_action_id:
            status = FindingAction.objects.values_list("status", flat=True).get(pk=self.finding_action_id)
            if status == FindingActionStatus.COMPLETED:
                raise ValidationError("Evidências não podem ser anexadas a providência concluída.")
        if self.pk:
            previous = (
                type(self)
                .objects.select_related("assessment", "finding_action")
                .filter(pk=self.pk)
                .first()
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
                raise ValidationError("Evidências de avaliação submetida ou aprovada são imutáveis.")
            if previous and previous.assessment_id:
                campaign_status = AssessmentCampaign.objects.values_list("status", flat=True).get(
                    pk=previous.assessment.campaign_id
                )
                if campaign_status != CampaignStatus.ACTIVE:
                    raise ValidationError("Evidências de campanha encerrada são imutáveis.")
            if (
                previous
                and previous.finding_action_id
                and previous.finding_action.status == FindingActionStatus.COMPLETED
            ):
                raise ValidationError("Evidências de providência concluída são imutáveis.")
        super().save(*args, **kwargs)


class FindingSeverity(models.TextChoices):
    UNTRIAGED = "UNTRIAGED", "Não triado"
    LOW = "LOW", "Baixa"
    MEDIUM = "MEDIUM", "Média"
    HIGH = "HIGH", "Alta"
    CRITICAL = "CRITICAL", "Crítica"


class ExternalAuditEngagementStatus(models.TextChoices):
    PLANNED = "PLANNED", "Planejada"
    IN_PROGRESS = "IN_PROGRESS", "Em andamento"
    REPORT_RECEIVED = "REPORT_RECEIVED", "Relatório recebido"
    CLOSED = "CLOSED", "Encerrada"


class ExternalAuditEngagement(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram,
        on_delete=models.PROTECT,
        related_name="external_audit_engagements",
    )
    reference = models.CharField(max_length=120)
    title = models.CharField(max_length=240)
    audit_firm = models.CharField(max_length=240)
    scope = models.TextField()
    starts_on = models.DateField()
    expected_report_on = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=ExternalAuditEngagementStatus.choices,
        default=ExternalAuditEngagementStatus.PLANNED,
    )
    notes = models.TextField(blank=True)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="registered_external_audit_engagements",
    )

    class Meta:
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
                {"expected_report_on": "A previsão do relatório não pode anteceder o início."}
            )


class ExternalAuditDiligenceStatus(models.TextChoices):
    RECEIVED = "RECEIVED", "Recebida"
    IN_PROGRESS = "IN_PROGRESS", "Em atendimento"
    UNDER_REVIEW = "UNDER_REVIEW", "Em revisão pela 2ª linha"
    RESPONDED = "RESPONDED", "Respondida"
    CLOSED = "CLOSED", "Encerrada"


class ExternalAuditDiligence(TimeStampedUUIDModel):
    engagement = models.ForeignKey(
        ExternalAuditEngagement,
        on_delete=models.PROTECT,
        related_name="diligences",
    )
    reference = models.CharField(max_length=120)
    title = models.CharField(max_length=240)
    request_text = models.TextField()
    received_on = models.DateField()
    response_due_date = models.DateField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_external_audit_diligences",
    )
    status = models.CharField(
        max_length=20,
        choices=ExternalAuditDiligenceStatus.choices,
        default=ExternalAuditDiligenceStatus.RECEIVED,
    )
    closure_notes = models.TextField(blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="closed_external_audit_diligences",
    )
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["status", "response_due_date", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["engagement", "reference"],
                name="uniq_external_audit_diligence_reference",
            )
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
                    {"received_on": "A diligência não pode anteceder o início da auditoria."}
                )
        if self.response_due_date and self.received_on:
            if self.response_due_date < self.received_on:
                raise ValidationError(
                    {"response_due_date": "O prazo de resposta não pode anteceder o recebimento."}
                )
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": "O responsável pela diligência deve estar ativo."})
            if RoleAssignment.objects.filter(
                user=self.owner, role=Role.AUDITOR, role__active=True
            ).exists():
                raise ValidationError(
                    {"owner": "A unidade AUDIT não atua no atendimento de diligências."}
                )
            if (
                not self.owner.is_superuser
                and not RoleAssignment.objects.filter(user=self.owner, role__active=True)
                .filter(Q(unit__isnull=True) | Q(unit_id=self.engagement.program.unit_id))
                .exists()
            ):
                raise ValidationError(
                    {"owner": "O responsável pela diligência não atua no escopo do programa."}
                )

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
                raise ValidationError("A solicitação original da diligência é imutável.")
        super().save(*args, **kwargs)

    @property
    def program(self):
        return self.engagement.program

    @property
    def overdue(self) -> bool:
        return bool(
            self.status not in {
                ExternalAuditDiligenceStatus.RESPONDED,
                ExternalAuditDiligenceStatus.CLOSED,
            }
            and self.response_due_date < timezone.localdate()
        )


class DiligenceArtifactDirection(models.TextChoices):
    RECEIVED = "RECEIVED", "Recebido com a diligência"
    RESPONSE = "RESPONSE", "Documento ou evidência da resposta"
    DELIVERY = "DELIVERY", "Comprovante de envio"


def diligence_artifact_upload_path(instance: ExternalAuditDiligenceArtifact, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/external-audit-diligences/{instance.diligence_id}/{uuid.uuid4()}{suffix}"


class ExternalAuditDiligenceArtifact(TimeStampedUUIDModel):
    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="artifacts",
    )
    direction = models.CharField(max_length=12, choices=DiligenceArtifactDirection.choices)
    title = models.CharField(max_length=240)
    description = models.TextField(blank=True)
    url = models.URLField(blank=True)
    file = models.FileField(upload_to=diligence_artifact_upload_path, max_length=500, blank=True)
    original_name = models.CharField(max_length=255, blank=True, editable=False)
    mime_type = models.CharField(max_length=120, blank=True, editable=False)
    size = models.PositiveBigIntegerField(default=0, editable=False)
    sha256 = models.CharField(max_length=64, editable=False)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_external_audit_diligence_artifacts",
    )

    class Meta:
        ordering = ["direction", "created_at"]

    def clean(self) -> None:
        if bool(self.file) == bool(self.url):
            raise ValidationError("Informe exatamente um arquivo ou um link.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Documentos de diligência são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Documentos de diligência não podem ser excluídos.")


class DiligenceResponseStatus(models.TextChoices):
    SUBMITTED = "SUBMITTED", "Submetida"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Devolvida"
    SENT = "SENT", "Enviada"


class ExternalAuditDiligenceResponse(TimeStampedUUIDModel):
    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="responses",
    )
    revision = models.PositiveIntegerField()
    response_text = models.TextField()
    status = models.CharField(max_length=12, choices=DiligenceResponseStatus.choices)
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_external_audit_diligence_responses",
    )
    review_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_external_audit_diligence_responses",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sent_external_audit_diligence_responses",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    delivery_reference = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["diligence", "revision"],
                name="uniq_audit_diligence_response_revision",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = ("diligence_id", "revision", "response_text", "prepared_by_id")
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError("O conteúdo original da resposta é imutável.")
            if previous and previous.status == DiligenceResponseStatus.SENT:
                raise ValidationError("Respostas enviadas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O histórico de respostas não pode ser excluído.")


class DiligenceExtensionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", "Solicitada"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Rejeitada"


class ExternalAuditDiligenceExtension(TimeStampedUUIDModel):
    diligence = models.ForeignKey(
        ExternalAuditDiligence,
        on_delete=models.PROTECT,
        related_name="deadline_extensions",
    )
    previous_due_date = models.DateField()
    requested_due_date = models.DateField()
    justification = models.TextField()
    status = models.CharField(
        max_length=12,
        choices=DiligenceExtensionStatus.choices,
        default=DiligenceExtensionStatus.REQUESTED,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_external_audit_diligence_extensions",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_external_audit_diligence_extensions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_notes = models.TextField(blank=True)

    class Meta:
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
                    {"requested_due_date": "O novo prazo deve ser posterior ao prazo vigente."}
                )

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
                raise ValidationError("A solicitação original de prorrogação é imutável.")
            if previous and previous.status != DiligenceExtensionStatus.REQUESTED:
                raise ValidationError("Prorrogações decididas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O histórico de prorrogações não pode ser excluído.")


def external_audit_report_upload_path(instance: ExternalAuditReport, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"compliance/external-audit-reports/{instance.program_id}/{uuid.uuid4()}{suffix}"


class ExternalAuditReport(TimeStampedUUIDModel):
    engagement = models.ForeignKey(
        ExternalAuditEngagement,
        on_delete=models.PROTECT,
        related_name="reports",
    )
    program = models.ForeignKey(
        ComplianceProgram, on_delete=models.PROTECT, related_name="external_audit_reports"
    )
    reference = models.CharField(max_length=120)
    title = models.CharField(max_length=240)
    issuer = models.CharField(max_length=240)
    issued_on = models.DateField()
    received_on = models.DateField()
    response_due_date = models.DateField()
    file = models.FileField(upload_to=external_audit_report_upload_path, max_length=500)
    original_name = models.CharField(max_length=255, editable=False)
    mime_type = models.CharField(max_length=120, editable=False)
    size = models.PositiveBigIntegerField(default=0, editable=False)
    sha256 = models.CharField(max_length=64, editable=False)
    notes = models.TextField(blank=True)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="registered_external_audit_reports",
    )

    class Meta:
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
                {"engagement": "A auditoria externa deve pertencer ao mesmo programa."}
            )
        if self.engagement_id and self.issued_on:
            if self.issued_on < self.engagement.starts_on:
                raise ValidationError(
                    {"issued_on": "O relatório não pode anteceder o início da auditoria."}
                )
        if self.issued_on and self.received_on and self.received_on < self.issued_on:
            raise ValidationError({"received_on": "O recebimento não pode anteceder a emissão."})
        if self.received_on and self.response_due_date and self.response_due_date < self.received_on:
            raise ValidationError({"response_due_date": "O prazo de resposta não pode anteceder o recebimento."})
        if self.sha256 and len(self.sha256) != 64:
            raise ValidationError({"sha256": "O hash SHA-256 do relatório é inválido."})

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
                raise ValidationError("A fonte do relatório de auditoria é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Relatórios de auditoria registrados não podem ser excluídos.")


class RiskDisposition(models.TextChoices):
    PENDING = "PENDING", "Triagem pendente"
    LINKED = "LINKED", "Vinculado a risco"
    NOT_APPLICABLE = "NOT_APPLICABLE", "Não requer vínculo"


class ComplianceFinding(TimeStampedUUIDModel):
    program = models.ForeignKey(
        ComplianceProgram, on_delete=models.PROTECT, related_name="findings"
    )
    assessment = models.ForeignKey(
        ControlAssessment,
        on_delete=models.PROTECT,
        related_name="findings",
        null=True,
        blank=True,
    )
    external_report = models.ForeignKey(
        ExternalAuditReport,
        on_delete=models.PROTECT,
        related_name="findings",
        null=True,
        blank=True,
    )
    reference = models.CharField(max_length=120, blank=True)
    title = models.CharField(max_length=240)
    description = models.TextField()
    recommendation = models.TextField(blank=True)
    severity = models.CharField(
        max_length=12, choices=FindingSeverity.choices, default=FindingSeverity.UNTRIAGED
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_compliance_findings",
    )
    response_due_date = models.DateField(null=True, blank=True)
    remediation_due_date = models.DateField(null=True, blank=True)
    legacy_workflow = models.JSONField(default=dict, blank=True, editable=False)
    risk_disposition = models.CharField(
        max_length=20, choices=RiskDisposition.choices, default=RiskDisposition.PENDING
    )
    risk_justification = models.TextField(blank=True)
    risks = models.ManyToManyField(GovernanceRisk, blank=True, related_name="compliance_findings")

    class Meta:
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

    def clean(self) -> None:
        if bool(self.assessment_id) == bool(self.external_report_id):
            raise ValidationError("Informe exatamente uma origem para o achado.")
        if self.assessment_id:
            if self.assessment.campaign.program_id != self.program_id:
                raise ValidationError({"assessment": "A avaliação deve pertencer ao mesmo programa."})
            if self.response_due_date:
                raise ValidationError(
                    {
                        "response_due_date": (
                            "Prazo de resposta só se aplica a achado de relatório externo."
                        )
                    }
                )
        if self.external_report_id:
            if self.external_report.program_id != self.program_id:
                raise ValidationError({"external_report": "O relatório deve pertencer ao mesmo programa."})
            if not self.reference.strip():
                raise ValidationError({"reference": "Informe a referência do achado no relatório."})
            if not self.response_due_date:
                raise ValidationError({"response_due_date": "Informe o prazo de resposta do achado."})
            if (
                self.response_due_date
                and self.response_due_date < self.external_report.received_on
            ):
                raise ValidationError(
                    {
                        "response_due_date": (
                            "O prazo de resposta não pode anteceder o recebimento do relatório."
                        )
                    }
                )
        if self.risk_disposition == RiskDisposition.NOT_APPLICABLE and not self.risk_justification.strip():
            raise ValidationError({"risk_justification": "Justifique por que o achado não requer vínculo com risco."})
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": "O responsável pelo achado deve estar ativo."})
            if RoleAssignment.objects.filter(
                user=self.owner, role=Role.AUDITOR, role__active=True
            ).exists():
                raise ValidationError(
                    {"owner": "A unidade AUDIT não atua na gestão de conformidade."}
                )
            if (
                not self.owner.is_superuser
                and not RoleAssignment.objects.filter(user=self.owner, role__active=True)
                .filter(Q(unit__isnull=True) | Q(unit_id=self.program.unit_id))
                .exists()
            ):
                raise ValidationError(
                    {"owner": "O responsável pelo achado não atua no escopo do programa."}
                )
        if (
            self.pk
            and self.remediation_due_date
            and self.actions.filter(due_date__gt=self.remediation_due_date).exists()
        ):
            raise ValidationError(
                {
                    "remediation_due_date": (
                        "O prazo do achado não pode anteceder o prazo de uma providência existente."
                    )
                }
            )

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
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in source_fields
            ):
                raise ValidationError("A origem e o conteúdo original do achado são imutáveis.")
            if previous and previous.legacy_workflow != self.legacy_workflow:
                raise ValidationError("O histórico do antigo fluxo de achados é imutável.")
        if self._state.adding and self.legacy_workflow:
            raise ValidationError("Novos achados não possuem ciclo de conclusão.")
        super().save(*args, **kwargs)

    @property
    def source_label(self) -> str:
        if self.external_report_id:
            return f"{self.external_report.reference} · {self.reference}"
        return self.assessment.program_control.control.code

    @property
    def risk_link_label(self) -> str:
        return "Riscos vinculados" if self.risks.exists() else "Vínculo com risco pendente"

    @property
    def overdue(self) -> bool:
        return bool(
            self.remediation_due_date
            and self.actions.exclude(status=FindingActionStatus.COMPLETED).exists()
            and self.remediation_due_date < timezone.localdate()
        )

    @property
    def response_overdue(self) -> bool:
        return bool(
            self.response_due_date
            and not self.responses.filter(status=FindingResponseStatus.SENT).exists()
            and self.response_due_date < timezone.localdate()
        )


class FindingActionStatus(models.TextChoices):
    OPEN = "OPEN", "Não iniciada"
    IN_PROGRESS = "IN_PROGRESS", "Em andamento"
    COMPLETED = "COMPLETED", "Concluída"


class FindingAction(TimeStampedUUIDModel):
    finding = models.ForeignKey(ComplianceFinding, on_delete=models.PROTECT, related_name="actions")
    title = models.CharField(max_length=240)
    description = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="assigned_finding_actions",
    )
    due_date = models.DateField()
    status = models.CharField(
        max_length=16, choices=FindingActionStatus.choices, default=FindingActionStatus.OPEN
    )
    completion_notes = models.TextField(blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="completed_finding_actions",
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["status", "due_date", "title"]
        indexes = [models.Index(fields=["status", "due_date"], name="finding_action_due_idx")]

    @property
    def overdue(self) -> bool:
        return self.status != FindingActionStatus.COMPLETED and self.due_date < timezone.localdate()

    def clean(self) -> None:
        if not self.finding_id or not self.owner_id:
            return
        if not self.owner.is_active:
            raise ValidationError({"owner": "O responsável pela providência deve estar ativo."})
        if RoleAssignment.objects.filter(
            user=self.owner, role=Role.AUDITOR, role__active=True
        ).exists():
            raise ValidationError(
                {"owner": "A unidade AUDIT não atua na gestão de conformidade."}
            )
        if (
            not self.owner.is_superuser
            and not RoleAssignment.objects.filter(user=self.owner, role__active=True)
            .filter(Q(unit__isnull=True) | Q(unit_id=self.finding.program.unit_id))
            .exists()
        ):
            raise ValidationError(
                {"owner": "O responsável pela providência não atua no escopo do programa."}
            )
        if self.finding.remediation_due_date and self.due_date > self.finding.remediation_due_date:
            raise ValidationError(
                {"due_date": "O prazo da providência não pode ultrapassar o prazo do achado."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("status").first()
            if previous and previous.status == FindingActionStatus.COMPLETED:
                raise ValidationError("Providências concluídas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.status == FindingActionStatus.COMPLETED:
            raise ValidationError("Providências concluídas não podem ser excluídas.")
        return super().delete(*args, **kwargs)


class FindingResponseStatus(models.TextChoices):
    SUBMITTED = "SUBMITTED", "Submetida"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Devolvida"
    SENT = "SENT", "Enviada"


class FindingResponse(TimeStampedUUIDModel):
    finding = models.ForeignKey(ComplianceFinding, on_delete=models.PROTECT, related_name="responses")
    revision = models.PositiveIntegerField()
    response_text = models.TextField()
    status = models.CharField(max_length=12, choices=FindingResponseStatus.choices)
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_finding_responses",
    )
    review_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_finding_responses",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sent_finding_responses",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    delivery_reference = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["finding", "revision"], name="uniq_finding_response_revision"
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = ("finding_id", "revision", "response_text", "prepared_by_id")
            if previous and any(
                getattr(previous, field) != getattr(self, field) for field in immutable_fields
            ):
                raise ValidationError("O conteúdo original da resposta é imutável.")
            if previous and previous.status == FindingResponseStatus.SENT:
                raise ValidationError("Respostas enviadas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O histórico de respostas não pode ser excluído.")


class FindingDeadlineKind(models.TextChoices):
    RESPONSE = "RESPONSE", "Prazo de resposta"
    REMEDIATION = "REMEDIATION", "Prazo das providências"


class DeadlineExtensionStatus(models.TextChoices):
    REQUESTED = "REQUESTED", "Solicitada"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Rejeitada"


class FindingDeadlineExtension(TimeStampedUUIDModel):
    finding = models.ForeignKey(
        ComplianceFinding, on_delete=models.PROTECT, related_name="deadline_extensions"
    )
    kind = models.CharField(max_length=12, choices=FindingDeadlineKind.choices)
    previous_due_date = models.DateField()
    requested_due_date = models.DateField()
    justification = models.TextField()
    status = models.CharField(
        max_length=12,
        choices=DeadlineExtensionStatus.choices,
        default=DeadlineExtensionStatus.REQUESTED,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_finding_deadline_extensions",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_finding_deadline_extensions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_notes = models.TextField(blank=True)

    class Meta:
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
                    {"requested_due_date": "O novo prazo deve ser posterior ao prazo vigente."}
                )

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
                raise ValidationError("A solicitação original de prorrogação é imutável.")
            if previous and previous.status != DeadlineExtensionStatus.REQUESTED:
                raise ValidationError("Prorrogações decididas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O histórico de prorrogações não pode ser excluído.")


class ReportFormat(models.TextChoices):
    PDF = "PDF", "PDF"
    CSV = "CSV", "CSV"


class ReportStatus(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    PROCESSING = "PROCESSING", "Processando"
    READY = "READY", "Pronto"
    FAILED = "FAILED", "Falhou"


def report_upload_path(instance: ComplianceReport, filename: str) -> str:
    return f"compliance/reports/{instance.program_id}/{uuid.uuid4()}-{Path(filename).name}"


class ComplianceReport(TimeStampedUUIDModel):
    program = models.ForeignKey(ComplianceProgram, on_delete=models.PROTECT, related_name="reports")
    campaign = models.ForeignKey(
        AssessmentCampaign, on_delete=models.PROTECT, null=True, blank=True, related_name="reports"
    )
    format = models.CharField(max_length=4, choices=ReportFormat.choices)
    status = models.CharField(max_length=12, choices=ReportStatus.choices, default=ReportStatus.PENDING)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="compliance_reports"
    )
    snapshot = models.JSONField(default=dict, blank=True)
    file = models.FileField(upload_to=report_upload_path, max_length=500, blank=True)
    filename = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    generated_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.campaign_id and self.campaign.program_id != self.program_id:
            raise ValidationError({"campaign": "A campanha deve pertencer ao programa."})
        if self.program_id and not self.campaign_id and not self.program.current_baseline_id:
            raise ValidationError("O programa precisa possuir um baseline ativo para gerar relatório.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("status").first()
            if previous and previous.status == ReportStatus.READY:
                raise ValidationError("Relatórios concluídos e seus snapshots são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.status == ReportStatus.READY:
            raise ValidationError("Relatórios concluídos não podem ser excluídos.")
        return super().delete(*args, **kwargs)

from compliance.review_models import ControlTestRevision, FindingDisposition  # noqa: E402, F401
