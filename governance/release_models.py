"""Versioned catalogue and coordinated releases."""

from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.models import TimeStampedUUIDModel
from core.semver import REGEX, lock_scope, parse, validate, validator

TARGET_FIELDS = (
    "product",
    "service",
    "application",
    "configuration_item",
    "technical_document",
    "guiding_document",
    "process",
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
    code = models.CharField(gettext_lazy("Code"), max_length=80)
    title = models.CharField(gettext_lazy("Title"), max_length=240)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Owner")
    )
    description = models.TextField(gettext_lazy("Description"), blank=True)

    class Meta:
        verbose_name = gettext_lazy("Technical document")
        verbose_name_plural = gettext_lazy("Technical documents")
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="release_document_code")]

    def __str__(self):
        return f"{self.code} — {self.title}"


class VersionTarget(models.Model):
    product = models.ForeignKey(
        "governance.Product",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Product"),
    )
    service = models.ForeignKey(
        "governance.Service",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Service"),
    )
    application = models.ForeignKey(
        "governance.Application",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Application"),
    )
    configuration_item = models.ForeignKey(
        "governance.ConfigurationItem",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Configuration item"),
    )
    technical_document = models.ForeignKey(
        TechnicalDocument,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Technical document"),
    )
    guiding_document = models.ForeignKey(
        "governance.GuidingDocument",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Guiding document"),
    )
    process = models.ForeignKey(
        "governance.ITProcess",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Process"),
    )

    class Meta:
        abstract = True

    @property
    def target_field(self):
        fields = [name for name in TARGET_FIELDS if getattr(self, f"{name}_id")]
        if len(fields) != 1:
            raise ValidationError(gettext("Select exactly one item from the catalog."))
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
        DRAFT = "DRAFT", gettext_lazy("Developing")
        READY = "READY", gettext_lazy("Ready for release")
        LEGACY = "LEGACY", gettext_lazy("Legacy — Confirmation")
        RETIRED = "RETIRED", gettext_lazy("Withdrawn")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        editable=False,
        related_name="created_item_versions",
    )
    label = models.CharField(gettext_lazy("Version"), max_length=80, validators=[validator])
    legacy_label = models.CharField(max_length=80, blank=True, editable=False)
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Owner"),
    )
    origin = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
        verbose_name=gettext_lazy("Origin"),
    )
    content = models.JSONField(gettext_lazy("Content"), default=dict)
    notes = models.TextField(gettext_lazy("Amendment notes"), blank=True)
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.DRAFT, verbose_name=gettext_lazy("Status")
    )
    guiding_revision = models.OneToOneField(
        "governance.GuidingDocumentRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Guiding revision"),
    )
    # A critical process version is its approved TO BE model, released like any catalog item.
    process_revision = models.OneToOneField(
        "governance.ProcessModelRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="release_version",
        verbose_name=gettext_lazy("Process model"),
    )
    file = models.FileField(
        upload_to=artifact_path, max_length=500, blank=True, verbose_name=gettext_lazy("Artifact file")
    )
    url = models.URLField(gettext_lazy("Artefact link"), blank=True)
    original_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Original name"))
    sha256 = models.CharField(max_length=64, blank=True, verbose_name=gettext_lazy("Sha256"))
    size = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Size"))
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_item_versions",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))

    class Meta:
        verbose_name = gettext_lazy("Item version")
        verbose_name_plural = gettext_lazy("Item versions")
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(condition=one_target(), name="version_one_target"),
            models.CheckConstraint(
                condition=Q(label__regex=REGEX) & ~Q(label__contains="\n"), name="itemversion_semver_format"
            ),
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

    def save(self, *args, **kwargs):
        from django.db import router

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with lock_scope(type(self), self.target_values(), using):
            if (
                type(self)
                .objects.using(using)
                .filter(**self.target_values(), label=self.label)
                .exclude(pk=self.pk)
                .exists()
            ):
                raise ValidationError({"label": gettext("This version already exists for this item.")})
            return super().save(*args, **kwargs)

    def get_semver_phase_display(self):
        phase = self.label.partition("-")[2].partition(".")[0]
        return {
            "": gettext("Stable"),
            "alpha": gettext("Alpha"),
            "beta": gettext("Beta"),
            "rc": gettext("Release candidate"),
        }[phase]

    def clean(self):
        from governance.services.releases import validate_version_content

        validate(self.label)
        if self.origin_id and parse(self.label) <= parse(self.origin.label):
            raise ValidationError({"label": gettext("The new version must follow its origin.")})
        if self.guiding_revision_id and self.label != self.guiding_revision.semver:
            raise ValidationError({"label": gettext("Use the semantic version of the document revision.")})
        if self.url:
            if self.file:
                raise ValidationError(gettext("Select file or link to the artifact."))
            self.sha256 = ""
        if self.unit_id != self.target.unit_id:
            raise ValidationError(gettext("The version unit must match the item."))
        if self.origin_id and (self.origin_id == self.pk or self.origin.target_key != self.target_key):
            raise ValidationError(gettext("The origin must be another version of the same item."))
        if bool(self.guiding_document_id) != bool(self.guiding_revision_id):
            raise ValidationError(gettext("Guiding document requires the original revision."))
        if self.guiding_revision_id and self.guiding_revision.document_id != self.guiding_document_id:
            raise ValidationError(gettext("The revision belongs to another document."))
        if bool(self.process_id) != bool(self.process_revision_id):
            raise ValidationError(gettext("A process version requires its approved TO BE model."))
        if self.process_revision_id:
            revision = self.process_revision
            if (
                revision.version_process_id != self.process_id
                or revision.purpose != "TO_BE"
                or revision.state != "APPROVED"
            ):
                raise ValidationError(gettext("Use an approved TO BE model of this process."))
            if self.label != revision.semver:
                raise ValidationError({"label": gettext("Use the semantic version of the process model.")})
            if self.content != {"model_digest": revision.digest}:
                raise ValidationError({"content": gettext("The content is the digest of the process model.")})
        validate_version_content(self)
        old = type(self).objects.filter(pk=self.pk).first()
        if old:
            if old.created_by_id != self.created_by_id:
                raise ValidationError("Version creator is immutable.")
            if (
                old.target_key != self.target_key
                or old.label != self.label
                or old.legacy_label != self.legacy_label
            ):
                raise ValidationError(gettext("Version item and identifier are immutable."))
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
                    "process_revision_id",
                )
                if any(getattr(old, field) != getattr(self, field) for field in frozen):
                    raise ValidationError(gettext("The version is immutable; create a new version."))
                if self.state not in {old.state, self.State.RETIRED}:
                    raise ValidationError(gettext("An approved version cannot go back to development."))

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Versions are preserved in the history; remove the version."))


class VersionDependency(ValidatedRecord):
    source = models.ForeignKey(
        ItemVersion,
        on_delete=models.PROTECT,
        related_name="dependencies",
        verbose_name=gettext_lazy("Origin"),
    )
    accepted_version = models.ForeignKey(
        ItemVersion,
        on_delete=models.PROTECT,
        related_name="consumers",
        verbose_name=gettext_lazy("Accepted version"),
    )
    relation = models.CharField(
        max_length=20,
        choices=[
            ("DEPENDS_ON", gettext_lazy("Depends on")),
            ("COMPOSED_OF", gettext_lazy("Composed of")),
            ("HOSTED_ON", gettext_lazy("Hosted on")),
            ("DOCUMENTED_BY", gettext_lazy("Documented by")),
        ],
        default="DEPENDS_ON",
        verbose_name=gettext_lazy("Relationship"),
    )

    class Meta:
        verbose_name = gettext_lazy("Version dependency")
        verbose_name_plural = gettext_lazy("Version dependencies")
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
            raise ValidationError(gettext("Dependencies of an approved version are immutable."))
        return super().delete(*args, **kwargs)


class DeploymentTarget(ValidatedRecord):
    # Keep interpreting the audience identifier stored by older Portuguese installations.
    GENERAL_AUDIENCES = ("General", "Geral")

    class Environment(models.TextChoices):
        TEST = "TEST", gettext_lazy("Staging")
        PRODUCTION = "PRODUCTION", gettext_lazy("Production")

    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=gettext_lazy("Unit")
    )
    environment = models.CharField(gettext_lazy("Environment"), max_length=12, choices=Environment.choices)
    audience = models.CharField(gettext_lazy("Public"), max_length=120, default="General")

    class Meta:
        verbose_name = gettext_lazy("Deployment target")
        verbose_name_plural = gettext_lazy("Deployment targets")
        ordering = ["environment", "audience"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "environment", "audience"], name="release_target_unique")
        ]

    def __str__(self):
        return f"{self.get_environment_display()} / {self.audience_label}"

    @property
    def audience_label(self):
        """The general audience is stored by its identifier and read in the reader's language (XCUT-11)."""
        return gettext("General") if self.audience in self.GENERAL_AUDIENCES else self.audience

    def clean(self):
        self.audience = self.audience.strip()
        if self._state.adding and self.audience == gettext("General"):
            self.audience = "General"  # typed as offered, in the reader's language
        old = type(self).objects.filter(pk=self.pk).first()
        if old and any(
            getattr(old, field) != getattr(self, field) for field in ("unit_id", "environment", "audience")
        ):
            raise ValidationError(
                gettext("The destination is stable; register another environment or public.")
            )


class Release(ValidatedRecord):
    class State(models.TextChoices):
        DRAFT = "DRAFT", gettext_lazy("Planning")
        APPROVED = "APPROVED", gettext_lazy("Approved")
        RUNNING = "RUNNING", gettext_lazy("Running")
        COMPLETED = "COMPLETED", gettext_lazy("Completed")
        CANCELLED = "CANCELLED", gettext_lazy("Cancelled")

    code = models.CharField(gettext_lazy("Code"), max_length=80)
    title = models.CharField(gettext_lazy("Title"), max_length=240)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Owner")
    )
    justification = models.TextField(gettext_lazy("Reason"))
    notes = models.TextField(pgettext_lazy("release record", "Release notes"), blank=True)
    acceptance_criteria = models.TextField(gettext_lazy("Acceptance criteria"))
    communication = models.TextField(gettext_lazy("Communication plan"))
    deployment_plan = models.TextField(gettext_lazy("Implementation plan"))
    rollback_plan = models.TextField(gettext_lazy("Reversion plan"))
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.DRAFT, verbose_name=gettext_lazy("Status")
    )
    versions = models.ManyToManyField(
        ItemVersion, through="ReleaseItem", related_name="releases", verbose_name=gettext_lazy("Versions")
    )
    risks = models.ManyToManyField(
        "governance.GovernanceRisk", blank=True, verbose_name=gettext_lazy("Risks")
    )
    contracts = models.ManyToManyField(
        "governance.Contract", blank=True, verbose_name=gettext_lazy("Contracts")
    )
    continuity_plans = models.ManyToManyField(
        "governance.ContinuityPlan", blank=True, verbose_name=gettext_lazy("Continuity plans")
    )
    evidence = models.ManyToManyField(
        "compliance.EvidenceArtifact", blank=True, verbose_name=gettext_lazy("Evidence")
    )
    approval_snapshot = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Approval snapshot")
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_releases",
        verbose_name=gettext_lazy("Approved by"),
    )
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Approved at"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))

    class Meta:
        verbose_name = pgettext_lazy("release record", "Release")
        verbose_name_plural = pgettext_lazy("release record", "Releases")
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="release_code_unique")]

    def __str__(self):
        return f"{self.code} — {self.title}"

    def clean(self):
        from governance.services.releases import protect_release_edit

        protect_release_edit(self)


class ReleaseItem(ValidatedRecord):
    release = models.ForeignKey(
        Release,
        on_delete=models.PROTECT,
        related_name="items",
        verbose_name=pgettext_lazy("release record", "Release"),
    )
    version = models.ForeignKey(ItemVersion, on_delete=models.PROTECT, verbose_name=gettext_lazy("Version"))

    class Meta:
        verbose_name = gettext_lazy("Release item")
        verbose_name_plural = gettext_lazy("Release items")
        constraints = [models.UniqueConstraint(fields=["release", "version"], name="release_item_unique")]

    def __str__(self):
        return f"{self.release.code} · {self.version}"

    @transaction.atomic
    def save(self, *args, **kwargs):
        from governance.services.releases import lock_releases

        lock_releases()
        return super().save(*args, **kwargs)

    def clean(self):
        if not self.release_id or not self.version_id:
            return
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.release_id != self.release_id:
            raise ValidationError(gettext("The link to the release is unchangeable."))
        if previous and previous.version_id != self.version_id and self.project_links.exists():
            raise ValidationError(gettext("Remove project links before changing the release version."))
        if (
            previous
            and previous.version_id != self.version_id
            and self.stages.filter(actual_start__isnull=False).exists()
        ):
            raise ValidationError(
                gettext("An item already executed is unchangeable; register another release.")
            )
        if Release.objects.get(pk=self.release_id).state != Release.State.DRAFT:
            raise ValidationError(gettext("Replan the release before changing the items."))
        others = type(self).objects.filter(release=self.release).exclude(pk=self.pk).select_related("version")
        if any(row.version.target_key == self.version.target_key for row in others):
            raise ValidationError(gettext("A release contains a single version of each item."))


class ReleaseStage(ValidatedRecord):
    acceptance_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_release_acceptances",
        verbose_name=gettext_lazy("Acceptance owner"),
    )
    activation_required = models.BooleanField(
        default=False, verbose_name=gettext_lazy("External activation required")
    )
    support_changed = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Support instructions changed")
    )
    support_instructions = models.TextField(
        blank=True, verbose_name=gettext_lazy("Updated support instructions")
    )
    functional_accepted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class State(models.TextChoices):
        PLANNED = "PLANNED", gettext_lazy("Planned")
        BLOCKED = "BLOCKED", gettext_lazy("Blocked")
        RUNNING = "RUNNING", gettext_lazy("Running")
        VERIFYING = "VERIFYING", gettext_lazy("Awaiting confirmation")
        DEPLOYED = "DEPLOYED", gettext_lazy("Deployed — awaiting acceptance")
        ACCEPTED = "ACCEPTED", gettext_lazy("Available")
        FAILED = "FAILED", gettext_lazy("Failed")
        ROLLED_BACK = "ROLLED_BACK", gettext_lazy("Reverted")

    release = models.ForeignKey(
        Release,
        on_delete=models.PROTECT,
        related_name="stages",
        verbose_name=pgettext_lazy("release record", "Release"),
    )
    position = models.PositiveIntegerField(gettext_lazy("Order"))
    title = models.CharField(gettext_lazy("Step"), max_length=180)
    target = models.ForeignKey(
        DeploymentTarget,
        on_delete=models.PROTECT,
        related_name="stages",
        verbose_name=gettext_lazy("Destination"),
    )
    executor = models.ForeignKey(
        "integrations.ReleaseExecutor", on_delete=models.PROTECT, verbose_name=gettext_lazy("Executor")
    )
    change = models.ForeignKey(
        "governance.ChangeAssessment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="release_stages",
        verbose_name=gettext_lazy("Change"),
    )
    planned_start = models.DateTimeField(gettext_lazy("Authorized start"))
    planned_end = models.DateTimeField(gettext_lazy("Authorized end"))
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PLANNED, verbose_name=gettext_lazy("Status")
    )
    required = models.BooleanField(gettext_lazy("Mandatory"), default=True)
    actual_start = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Actual start"))
    actual_end = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Actual end"))
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Accepted by"),
    )
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Accepted at"))
    acceptance_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Acceptance notes"))
    blocker = models.TextField(blank=True, verbose_name=gettext_lazy("Blocker"))
    # Recipe of the blocker (core.localization.freeze_text): read in the reader's language; blocker is its English text.
    blocker_i18n = models.JSONField(default=dict, blank=True, editable=False)
    items = models.ManyToManyField(
        ReleaseItem, through="StageItem", related_name="stages", verbose_name=gettext_lazy("Items")
    )

    class Meta:
        verbose_name = gettext_lazy("Release stage")
        verbose_name_plural = gettext_lazy("Release stages")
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
            raise ValidationError(gettext("Destination, executor and release must belong to the same unit."))
        if self.change_id and self.change.unit_id != self.release.unit_id:
            raise ValidationError(gettext("The change must belong to the release unit."))
        old = type(self).objects.filter(pk=self.pk).first()
        if old and old.release_id != self.release_id:
            raise ValidationError(gettext("The link to the release is unchangeable."))
        fields = (
            "release_id",
            "acceptance_owner_id",
            "activation_required",
            "support_changed",
            "support_instructions",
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
                raise ValidationError(gettext("Replan the release before changing the stages."))
            if old and old.actual_start:
                raise ValidationError(gettext("Stages performed are immutable; add another stage."))

    def __str__(self):
        return f"{self.release.code} · {self.title}"

    @property
    def display_blocker(self):
        """Why the stage waits, in the reader's language (older rows only have the stored source text)."""
        from core.localization import render_text, stored_text

        return render_text(self.blocker_i18n, stored_text(self.blocker))


class StageItem(ValidatedRecord):
    stage = models.ForeignKey(
        ReleaseStage, on_delete=models.PROTECT, related_name="stage_items", verbose_name=gettext_lazy("Stage")
    )
    item = models.ForeignKey(ReleaseItem, on_delete=models.PROTECT, verbose_name=gettext_lazy("Item"))

    class Meta:
        verbose_name = gettext_lazy("Stage item")
        verbose_name_plural = gettext_lazy("Stage items")
        constraints = [models.UniqueConstraint(fields=["stage", "item"], name="release_stage_item_unique")]

    def __str__(self):
        return f"{self.stage} · {self.item.version}"

    def clean(self):
        if not self.stage_id or not self.item_id:
            return
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.stage_id != self.stage_id:
            raise ValidationError(gettext("The item's stage is unchangeable."))
        if self.stage.release_id != self.item.release_id:
            raise ValidationError(gettext("The item does not belong to the release of the stage."))
        if (
            Release.objects.get(pk=self.stage.release_id).state != Release.State.DRAFT
            or self.stage.actual_start
        ):
            raise ValidationError(gettext("Replan a stage not yet executed to change its items."))


class DeploymentState(VersionTarget, ValidatedRecord):
    target_environment = models.ForeignKey(
        DeploymentTarget,
        on_delete=models.PROTECT,
        related_name="deployed_items",
        verbose_name=gettext_lazy("Target environment"),
    )
    installed = models.ForeignKey(
        ItemVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="installed_at",
        verbose_name=gettext_lazy("Installed"),
    )
    available = models.ForeignKey(
        ItemVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="available_at",
        verbose_name=gettext_lazy("Available"),
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Confirmed by"),
    )
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Confirmed at"))
    confirmation_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Confirmation notes"))

    class Meta:
        verbose_name = gettext_lazy("Deployment state")
        verbose_name_plural = gettext_lazy("Deployment states")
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
                raise ValidationError(gettext("The version does not match the destination item."))


class ReleaseEvent(ValidatedRecord):
    release = models.ForeignKey(
        Release,
        on_delete=models.PROTECT,
        related_name="events",
        verbose_name=pgettext_lazy("release record", "Release"),
    )
    stage = models.ForeignKey(
        ReleaseStage, on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Stage")
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Actor"),
    )
    action = models.CharField(max_length=40, verbose_name=gettext_lazy("Action"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Release event")
        verbose_name_plural = gettext_lazy("Release events")
        ordering = ["-created_at"]

    @property
    def action_label(self):
        return {
            "APPROVED": gettext_lazy("Release approved"),
            "DEPLOY": gettext_lazy("Stage started"),
            "DEPLOYED": gettext_lazy("Deployment confirmed"),
            "FUNCTIONAL_ACCEPTANCE": gettext_lazy("Functional acceptance recorded."),
            "ACTIVATE": gettext_lazy("Activation requested."),
            "DEACTIVATE": gettext_lazy("Deactivation requested."),
            "ACCEPTED": gettext_lazy("Stage accepted and made available"),
            "COMPLETED": gettext_lazy("Release completed"),
            "REPLANNED": gettext_lazy("Release replanned"),
            "ROLLBACK": gettext_lazy("Reversion requested"),
            "ROLLED_BACK": gettext_lazy("Reversion confirmed."),
            "FAILED": gettext_lazy("Failure confirmed"),
            "BLOCKED": gettext_lazy("Stage blocked"),
            "VERIFYING": gettext_lazy("Awaiting confirmation"),
            "CANCELLED": gettext_lazy("Release cancelled"),
        }.get(self.action, self.action)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Release history is unchangeable."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Release history is unchangeable."))
