"""Versioned catalogue and coordinated releases."""

import hashlib
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from core.models import TimeStampedUUIDModel

TARGET_FIELDS = (
    "product",
    "service",
    "application",
    "configuration_item",
    "technical_document",
    "guiding_document",
)


def one_target():
    condition = Q()
    for field in TARGET_FIELDS:
        condition |= Q(**{f"{name}__isnull": name != field for name in TARGET_FIELDS})
    return condition


def artifact_path(instance, filename):
    return f"release-artifacts/{instance.pk}/{Path(filename).name}"


class ValidatedRecord(TimeStampedUUIDModel):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class TechnicalDocument(ValidatedRecord):
    code = models.CharField("Código", max_length=80)
    title = models.CharField("Título", max_length=240)
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    description = models.TextField("Descrição", blank=True)

    class Meta:
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="release_document_code")]

    def __str__(self):
        return f"{self.code} — {self.title}"


class VersionTarget(models.Model):
    product = models.ForeignKey("governance.Product", on_delete=models.PROTECT, null=True, blank=True)
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, null=True, blank=True)
    application = models.ForeignKey("governance.Application", on_delete=models.PROTECT, null=True, blank=True)
    configuration_item = models.ForeignKey(
        "governance.ConfigurationItem", on_delete=models.PROTECT, null=True, blank=True
    )
    technical_document = models.ForeignKey(TechnicalDocument, on_delete=models.PROTECT, null=True, blank=True)
    guiding_document = models.ForeignKey(
        "governance.GuidingDocument", on_delete=models.PROTECT, null=True, blank=True
    )

    class Meta:
        abstract = True

    @property
    def target_field(self):
        fields = [name for name in TARGET_FIELDS if getattr(self, f"{name}_id")]
        if len(fields) != 1:
            raise ValidationError("Selecione exatamente um item do catálogo.")
        return fields[0]

    @property
    def target(self):
        return getattr(self, self.target_field)

    @property
    def target_key(self):
        return f"{self.target_field}:{getattr(self, self.target_field + '_id')}"

    def target_values(self):
        return {f"{name}_id": getattr(self, f"{name}_id") for name in TARGET_FIELDS}


class ItemVersion(VersionTarget, ValidatedRecord):
    class State(models.TextChoices):
        DRAFT = "DRAFT", "Em desenvolvimento"
        READY = "READY", "Pronta para lançamento"
        LEGACY = "LEGACY", "Legado — confirmar situação"
        RETIRED = "RETIRED", "Retirada"

    label = models.CharField("Versão", max_length=80)
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT, null=True, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    origin = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="successors"
    )
    content = models.JSONField("Conteúdo", default=dict)
    notes = models.TextField("Notas de alteração", blank=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.DRAFT)
    guiding_revision = models.OneToOneField(
        "governance.GuidingDocumentRevision", on_delete=models.PROTECT, null=True, blank=True
    )
    file = models.FileField(upload_to=artifact_path, max_length=500, blank=True)
    url = models.URLField("Link do artefato", blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_item_versions",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(condition=one_target(), name="version_one_target"),
            *[
                models.UniqueConstraint(
                    fields=[name, "label"],
                    condition=Q(**{f"{name}__isnull": False}),
                    name=f"version_label_{name}",
                )
                for name in TARGET_FIELDS
            ],
        ]

    def __str__(self):
        return f"{self.target} · {self.label}"

    def clean(self):
        from governance.services.releases import validate_version_content

        self.label = self.label.strip()
        if self.url:
            if self.file:
                raise ValidationError("Selecione arquivo ou link para o artefato.")
            self.sha256 = hashlib.sha256(self.url.encode()).hexdigest()
        if self.unit_id != self.target.unit_id:
            raise ValidationError("A unidade da versão deve corresponder ao item.")
        if self.origin_id and (self.origin_id == self.pk or self.origin.target_key != self.target_key):
            raise ValidationError("A origem deve ser outra versão do mesmo item.")
        if bool(self.guiding_document_id) != bool(self.guiding_revision_id):
            raise ValidationError("Documento direcionador exige a revisão original.")
        if self.guiding_revision_id and self.guiding_revision.document_id != self.guiding_document_id:
            raise ValidationError("A revisão pertence a outro documento.")
        validate_version_content(self)
        old = type(self).objects.filter(pk=self.pk).first()
        if old:
            if old.target_key != self.target_key or old.label != self.label:
                raise ValidationError("Item e identificador da versão são imutáveis.")
            if old.state != self.State.DRAFT:
                frozen = (
                    "content",
                    "notes",
                    "origin_id",
                    "file",
                    "url",
                    "sha256",
                    "size",
                    "original_name",
                    "guiding_revision_id",
                )
                if any(getattr(old, field) != getattr(self, field) for field in frozen):
                    raise ValidationError("A versão é imutável; crie uma nova versão.")
                if self.state not in {old.state, self.State.RETIRED}:
                    raise ValidationError("Uma versão aprovada não pode voltar ao desenvolvimento.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Versões são preservadas no histórico; retire a versão.")


class VersionDependency(ValidatedRecord):
    source = models.ForeignKey(ItemVersion, on_delete=models.PROTECT, related_name="dependencies")
    accepted_version = models.ForeignKey(ItemVersion, on_delete=models.PROTECT, related_name="consumers")
    relation = models.CharField(
        max_length=20,
        choices=[
            ("DEPENDS_ON", "Depende de"),
            ("COMPOSED_OF", "Composto por"),
            ("HOSTED_ON", "Hospedado em"),
            ("DOCUMENTED_BY", "Documentado por"),
        ],
        default="DEPENDS_ON",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "accepted_version", "relation"], name="version_dependency_unique"
            ),
            models.CheckConstraint(
                condition=~Q(source=models.F("accepted_version")), name="version_dependency_not_self"
            ),
        ]

    def clean(self):
        from governance.services.releases import validate_dependency

        if not self.source_id or not self.accepted_version_id:
            return
        validate_dependency(self)

    def delete(self, *args, **kwargs):
        if ItemVersion.objects.get(pk=self.source_id).state != ItemVersion.State.DRAFT:
            raise ValidationError("Dependências de uma versão aprovada são imutáveis.")
        return super().delete(*args, **kwargs)


class DeploymentTarget(ValidatedRecord):
    class Environment(models.TextChoices):
        TEST = "TEST", "Homologação"
        PRODUCTION = "PRODUCTION", "Produção"

    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    environment = models.CharField("Ambiente", max_length=12, choices=Environment.choices)
    audience = models.CharField("Público", max_length=120, default="Geral")

    class Meta:
        ordering = ["environment", "audience"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "environment", "audience"], name="release_target_unique")
        ]

    def __str__(self):
        return f"{self.get_environment_display()} / {self.audience}"

    def clean(self):
        self.audience = self.audience.strip()
        old = type(self).objects.filter(pk=self.pk).first()
        if old and any(
            getattr(old, field) != getattr(self, field) for field in ("unit_id", "environment", "audience")
        ):
            raise ValidationError("O destino é estável; cadastre outro ambiente ou público.")


class Release(ValidatedRecord):
    class State(models.TextChoices):
        DRAFT = "DRAFT", "Em planejamento"
        APPROVED = "APPROVED", "Aprovado"
        RUNNING = "RUNNING", "Em execução"
        COMPLETED = "COMPLETED", "Concluído"
        CANCELLED = "CANCELLED", "Cancelado"

    code = models.CharField("Código", max_length=80)
    title = models.CharField("Título", max_length=240)
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    justification = models.TextField("Justificativa")
    notes = models.TextField("Notas do lançamento", blank=True)
    acceptance_criteria = models.TextField("Critérios de aceite")
    communication = models.TextField("Plano de comunicação")
    deployment_plan = models.TextField("Plano de implantação")
    rollback_plan = models.TextField("Plano de reversão")
    state = models.CharField(max_length=12, choices=State.choices, default=State.DRAFT)
    versions = models.ManyToManyField(ItemVersion, through="ReleaseItem", related_name="releases")
    risks = models.ManyToManyField("governance.GovernanceRisk", blank=True)
    contracts = models.ManyToManyField("governance.Contract", blank=True)
    continuity_plans = models.ManyToManyField("governance.ContinuityPlan", blank=True)
    evidence = models.ManyToManyField("compliance.EvidenceArtifact", blank=True)
    approval_snapshot = models.JSONField(default=dict, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_releases",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="release_code_unique")]

    def __str__(self):
        return f"{self.code} — {self.title}"

    def clean(self):
        from governance.services.releases import protect_release_edit

        protect_release_edit(self)


class ReleaseItem(ValidatedRecord):
    release = models.ForeignKey(Release, on_delete=models.PROTECT, related_name="items")
    version = models.ForeignKey(ItemVersion, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["release", "version"], name="release_item_unique")]

    def __str__(self):
        return f"{self.release.code} · {self.version}"

    def clean(self):
        if not self.release_id or not self.version_id:
            return
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.release_id != self.release_id:
            raise ValidationError("O vínculo ao release é imutável.")
        if (
            previous
            and previous.version_id != self.version_id
            and self.stages.filter(actual_start__isnull=False).exists()
        ):
            raise ValidationError("Um item já executado é imutável; registre outro lançamento.")
        if Release.objects.get(pk=self.release_id).state != Release.State.DRAFT:
            raise ValidationError("Replaneje o release antes de alterar os itens.")
        others = type(self).objects.filter(release=self.release).exclude(pk=self.pk).select_related("version")
        if any(row.version.target_key == self.version.target_key for row in others):
            raise ValidationError("Um release contém uma única versão de cada item.")


class ReleaseStage(ValidatedRecord):
    class State(models.TextChoices):
        PLANNED = "PLANNED", "Planejada"
        BLOCKED = "BLOCKED", "Bloqueada"
        RUNNING = "RUNNING", "Em execução"
        VERIFYING = "VERIFYING", "Aguardando confirmação"
        DEPLOYED = "DEPLOYED", "Implantada — aguarda aceite"
        ACCEPTED = "ACCEPTED", "Disponibilizada"
        FAILED = "FAILED", "Falhou"
        ROLLED_BACK = "ROLLED_BACK", "Revertida"

    release = models.ForeignKey(Release, on_delete=models.PROTECT, related_name="stages")
    position = models.PositiveIntegerField("Ordem")
    title = models.CharField("Etapa", max_length=180)
    target = models.ForeignKey(DeploymentTarget, on_delete=models.PROTECT, related_name="stages")
    executor = models.ForeignKey("integrations.ReleaseExecutor", on_delete=models.PROTECT)
    change = models.ForeignKey(
        "governance.ChangeAssessment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="release_stages",
    )
    planned_start = models.DateTimeField("Início autorizado")
    planned_end = models.DateTimeField("Fim autorizado")
    state = models.CharField(max_length=16, choices=State.choices, default=State.PLANNED)
    required = models.BooleanField("Obrigatória", default=True)
    actual_start = models.DateTimeField(null=True, blank=True)
    actual_end = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    acceptance_notes = models.TextField(blank=True)
    blocker = models.TextField(blank=True)
    items = models.ManyToManyField(ReleaseItem, through="StageItem", related_name="stages")

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["release", "position"], name="release_stage_order"),
            models.CheckConstraint(
                condition=Q(planned_end__gt=models.F("planned_start")), name="release_stage_window"
            ),
        ]

    @property
    def unit_id(self):
        return self.release.unit_id

    def clean(self):
        # ModelForm calls clean even when required relationship fields are invalid.
        if not all((self.target_id, self.release_id, self.executor_id)):
            return
        if self.target.unit_id != self.release.unit_id or self.executor.unit_id != self.release.unit_id:
            raise ValidationError("Destino, executor e release devem pertencer à mesma unidade.")
        if self.change_id and self.change.unit_id != self.release.unit_id:
            raise ValidationError("A mudança deve pertencer à unidade do release.")
        old = type(self).objects.filter(pk=self.pk).first()
        fields = (
            "release_id",
            "position",
            "title",
            "target_id",
            "executor_id",
            "change_id",
            "planned_start",
            "planned_end",
            "required",
        )
        if (old and any(getattr(old, f) != getattr(self, f) for f in fields)) or not old:
            if Release.objects.get(pk=self.release_id).state != Release.State.DRAFT:
                raise ValidationError("Replaneje o release antes de alterar as etapas.")
            if old and old.actual_start:
                raise ValidationError("Etapas executadas são imutáveis; acrescente outra etapa.")

    def __str__(self):
        return f"{self.release.code} · {self.title}"


class StageItem(ValidatedRecord):
    stage = models.ForeignKey(ReleaseStage, on_delete=models.PROTECT, related_name="stage_items")
    item = models.ForeignKey(ReleaseItem, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["stage", "item"], name="release_stage_item_unique")]

    def __str__(self):
        return f"{self.stage} · {self.item.version}"

    def clean(self):
        if not self.stage_id or not self.item_id:
            return
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.stage_id != self.stage_id:
            raise ValidationError("A etapa do item é imutável.")
        if self.stage.release_id != self.item.release_id:
            raise ValidationError("O item não pertence ao release da etapa.")
        if (
            Release.objects.get(pk=self.stage.release_id).state != Release.State.DRAFT
            or self.stage.actual_start
        ):
            raise ValidationError("Replaneje uma etapa ainda não executada para alterar seus itens.")


class DeploymentState(VersionTarget, ValidatedRecord):
    target_environment = models.ForeignKey(
        DeploymentTarget, on_delete=models.PROTECT, related_name="deployed_items"
    )
    installed = models.ForeignKey(
        ItemVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="installed_at"
    )
    available = models.ForeignKey(
        ItemVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="available_at"
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmation_notes = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=one_target(), name="deployment_one_target"),
            *[
                models.UniqueConstraint(
                    fields=["target_environment", name],
                    condition=Q(**{f"{name}__isnull": False}),
                    name=f"deployed_{name}_unique",
                )
                for name in TARGET_FIELDS
            ],
        ]

    def clean(self):
        for version in (self.installed, self.available):
            if version and version.target_key != self.target_key:
                raise ValidationError("A versão não corresponde ao item do destino.")


class ReleaseEvent(ValidatedRecord):
    release = models.ForeignKey(Release, on_delete=models.PROTECT, related_name="events")
    stage = models.ForeignKey(ReleaseStage, on_delete=models.PROTECT, null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    action = models.CharField(max_length=40)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def action_label(self):
        return {
            "APPROVED": "Lançamento aprovado",
            "DEPLOY": "Implantação solicitada",
            "DEPLOYED": "Implantação confirmada",
            "ACCEPTED": "Aceite e disponibilização",
            "COMPLETED": "Lançamento concluído",
            "REPLANNED": "Lançamento replanejado",
            "ROLLBACK": "Reversão solicitada",
            "ROLLED_BACK": "Reversão confirmada",
            "FAILED": "Falha confirmada",
            "BLOCKED": "Etapa bloqueada",
            "VERIFYING": "Aguardando confirmação",
            "CANCELLED": "Lançamento cancelado",
        }.get(self.action, self.action)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("O histórico de releases é imutável.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("O histórico de releases é imutável.")
