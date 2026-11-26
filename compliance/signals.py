from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import connections, router
from django.db.migrations.recorder import MigrationRecorder
from django.db.models.signals import m2m_changed, post_migrate, pre_delete
from django.dispatch import receiver
from django.utils.translation import gettext

from compliance.models import (
    AssessmentState,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ControlAssessment,
    ProgramControl,
    SCFEvidenceRequest,
    SCFRiskReference,
    SCFThreatReference,
)


def protect_archived_deletion(sender, instance, **kwargs):
    from compliance.lifecycle import program_path, writable_programs

    if program_path(sender) is not None and sender._meta.model_name != "compliancereport":
        with writable_programs(instance):
            pass


@receiver(m2m_changed)
def protect_archived_relations(sender, instance, action, reverse, model, pk_set, **kwargs):
    from compliance.lifecycle import program_path, writable_programs

    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if program_path(type(instance)) is not None:
        with writable_programs(instance):
            pass
    if program_path(model) is not None:
        related = (
            model.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else model.objects.filter(
                pk__in=sender.objects.filter(
                    **{
                        field.name: instance
                        for field in sender._meta.fields
                        if field.is_relation and field.related_model is type(instance)
                    }
                ).values(
                    next(
                        field.attname
                        for field in sender._meta.fields
                        if field.is_relation and field.related_model is model
                    )
                )
            )
        )
        with writable_programs(*related):
            pass


def _ensure_draft(instance) -> None:
    baseline_id = instance.baseline_id
    state = BaselineRevision.objects.select_for_update().values_list("state", flat=True).get(pk=baseline_id)
    if state != BaselineState.DRAFT:
        raise ValidationError(gettext("The relationships of an active baseline are immutable."))


@receiver(m2m_changed, sender=BaselineRequirementSnapshot.controls.through)
@receiver(m2m_changed, sender=ProgramControl.services.through)
@receiver(m2m_changed, sender=ProgramControl.processes.through)
@receiver(m2m_changed, sender=ProgramControl.contracts.through)
def protect_active_baseline_relations(sender, instance, action, reverse, pk_set, **kwargs) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if not reverse:
        _ensure_draft(instance)
        return
    if sender is BaselineRequirementSnapshot.controls.through:
        owners = (
            BaselineRequirementSnapshot.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else BaselineRequirementSnapshot.objects.filter(controls=instance)
        )
    else:
        field = {
            ProgramControl.services.through: "services",
            ProgramControl.processes.through: "processes",
            ProgramControl.contracts.through: "contracts",
        }[sender]
        owners = (
            ProgramControl.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else ProgramControl.objects.filter(**{field: instance})
        )
    for owner in owners:
        _ensure_draft(owner)


@receiver(m2m_changed, sender=SCFEvidenceRequest.controls.through)
@receiver(m2m_changed, sender=SCFRiskReference.controls.through)
@receiver(m2m_changed, sender=SCFThreatReference.controls.through)
def protect_catalog_relations(sender, action, **kwargs) -> None:
    if action in {"pre_add", "pre_remove", "pre_clear"}:
        raise ValidationError(gettext("The relationships of the imported SCF catalog are unchangeable."))


@receiver(m2m_changed, sender=ControlAssessment.risks.through)
def protect_assessment_risks(sender, instance, action, reverse, pk_set, **kwargs) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    assessments = ControlAssessment.objects.select_for_update(of=("self",))
    if reverse:
        assessments = (
            assessments.filter(pk__in=pk_set) if pk_set is not None else assessments.filter(risks=instance)
        )
    else:
        assessments = assessments.filter(pk=instance.pk)
    if any(
        state not in {AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED}
        or campaign_status != CampaignStatus.ACTIVE
        for state, campaign_status in assessments.values_list("state", "campaign__status")
    ):
        raise ValidationError(
            gettext("Risks of a submitted or approved assessment in a closed campaign cannot change.")
        )


@receiver(m2m_changed, sender=ProgramControl.products.through)
@receiver(m2m_changed, sender=ProgramControl.applications.through)
@receiver(m2m_changed, sender=ProgramControl.configuration_items.through)
def protect_portfolio_baseline_relations(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if not reverse:
        _ensure_draft(instance)
        return
    controls = ProgramControl.objects.all()
    if pk_set is not None:
        controls = controls.filter(pk__in=pk_set)
    else:
        field = {
            "product": "products",
            "application": "applications",
            "configurationitem": "configuration_items",
        }[instance._meta.model_name]
        controls = controls.filter(**{field: instance})
    for control in controls:
        _ensure_draft(control)


# Scope delete listeners to this domain: a global pre_delete listener would disable
# Django's fast-delete optimization for unrelated applications as well.
def connect_archive_deletion_guards():
    from django.apps import apps

    from compliance.lifecycle import program_path

    for model in apps.get_app_config("compliance").get_models():
        if program_path(model) is not None and model._meta.model_name != "compliancereport":
            pre_delete.connect(protect_archived_deletion, sender=model)


connect_archive_deletion_guards()


@receiver(post_migrate)
def ensure_latest_scf_catalog(sender, using, plan=None, **kwargs):
    """Ensure the latest bundled SCF edition is installed on fresh installs and upgrades."""
    if sender.name != "compliance" or any(backwards for _migration, backwards in plan or ()):
        return
    from compliance.models import SCFCatalogRelease

    if not router.allow_migrate_model(using, SCFCatalogRelease):
        return
    applied = MigrationRecorder(connections[using]).applied_migrations()
    if ("compliance", "0021_scf_catalog_translations") not in applied:
        return
    from compliance.services.scf_loader import latest_bundled_version, sync_scf_edition

    if latest_bundled_version() is None:
        return
    sync_scf_edition(using=using)
