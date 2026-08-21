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

from core.models import OrganizationUnit, RoleAssignment, TimeStampedUUIDModel
from governance.models import Contract, GovernanceRisk, ITProcess, NormativeRevision, Service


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
        state = BaselineRevision.objects.values_list("state", flat=True).get(pk=self.baseline_id)
        if state != BaselineState.DRAFT:
            raise ValidationError("Os componentes de um baseline ativo são imutáveis.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self._ensure_draft_baseline()
        super().save(*args, **kwargs)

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
        NormativeRevision,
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
            if self.source_revision.state != "APPROVED":
                raise ValidationError({"source_revision": "Selecione uma revisão normativa aprovada."})
            if self.source_revision.instrument.unit_id not in {None, self.baseline.program.unit_id}:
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
            unit_id = self.baseline.program.unit_id
            if (
                not self.owner.is_superuser
                and not RoleAssignment.objects.filter(user=self.owner)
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
        unit_id = self.program_control.baseline.program.unit_id
        if (
            not self.user.is_superuser
            and not RoleAssignment.objects.filter(user=self.user)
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
        if self.valid_until and self.valid_until <= timezone.localdate():
            raise ValidationError({"valid_until": "A validade deve ser uma data futura."})

    @property
    def effective(self) -> bool:
        return self.status == ExceptionStatus.APPROVED and self.valid_until >= timezone.localdate()


class ControlTest(TimeStampedUUIDModel):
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
    PASS = "PASS", "Passou"
    FAIL = "FAIL", "Falhou"
    INCONCLUSIVE = "INCONCLUSIVE", "Inconclusivo"


class TestExecution(TimeStampedUUIDModel):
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
        if self.assessment_id:
            state = ControlAssessment.objects.values_list("state", flat=True).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError("Testes de avaliação submetida ou aprovada são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = ControlAssessment.objects.values_list("state", flat=True).get(pk=self.assessment_id)
        if state not in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }:
            raise ValidationError("Testes de avaliação submetida ou aprovada não podem ser excluídos.")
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
        if (
            self.supersedes_id
            and self.assessment_id
            and self.supersedes.assessment_id
            and self.supersedes.assessment.program_control.control_id
            != self.assessment.program_control.control_id
        ):
            raise ValidationError(
                {"supersedes": "A evidência sucedida deve estar relacionada ao mesmo controle SCF."}
            )

    def delete(self, *args: Any, **kwargs: Any):
        if self.assessment_id:
            state = ControlAssessment.objects.values_list("state", flat=True).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError(
                    "Evidências de avaliação submetida ou aprovada não podem ser excluídas."
                )
        return super().delete(*args, **kwargs)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.assessment_id:
            state = ControlAssessment.objects.values_list("state", flat=True).get(pk=self.assessment_id)
            if state not in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            }:
                raise ValidationError("Evidências não podem ser anexadas à avaliação submetida ou aprovada.")
        if self.pk:
            previous = type(self).objects.select_related("assessment").filter(pk=self.pk).first()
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
        super().save(*args, **kwargs)


class FindingSeverity(models.TextChoices):
    UNTRIAGED = "UNTRIAGED", "Não triado"
    LOW = "LOW", "Baixa"
    MEDIUM = "MEDIUM", "Média"
    HIGH = "HIGH", "Alta"
    CRITICAL = "CRITICAL", "Crítica"


class FindingStatus(models.TextChoices):
    OPEN = "ABERTO", "Aberto"
    REMEDIATING = "EM_REMEDIACAO", "Em remediação"
    VERIFYING = "AGUARDANDO_VERIFICACAO", "Aguardando verificação"
    CLOSED = "ENCERRADO", "Encerrado"


class ComplianceFinding(TimeStampedUUIDModel):
    assessment = models.OneToOneField(ControlAssessment, on_delete=models.PROTECT, related_name="finding")
    title = models.CharField(max_length=240)
    description = models.TextField()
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
    due_date = models.DateField(null=True, blank=True)
    remediation_plan = models.TextField(blank=True)
    status = models.CharField(max_length=24, choices=FindingStatus.choices, default=FindingStatus.OPEN)
    verification_notes = models.TextField(blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="verified_compliance_findings",
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    risks = models.ManyToManyField(GovernanceRisk, blank=True, related_name="compliance_findings")

    class Meta:
        ordering = ["status", "-severity", "due_date"]
        indexes = [models.Index(fields=["status", "due_date"], name="compliance_finding_due_idx")]

    @property
    def overdue(self) -> bool:
        return bool(
            self.due_date and self.status != FindingStatus.CLOSED and self.due_date < timezone.localdate()
        )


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
