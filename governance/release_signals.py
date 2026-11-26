"""Protect approved definitions across admin, API and domain write paths."""

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils.translation import gettext

from governance.models import (
    Application,
    ConfigurationItem,
    GuidingDocument,
    ITProcess,
    Product,
    Service,
    TopologyEdge,
)
from governance.release_models import (
    ItemVersion,
    Release,
    ReleaseItem,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from governance.services.releases import CATALOG_FIELDS, lock_releases, projection_write


def controlled(field, pk):
    return (
        ItemVersion.objects.filter(**{f"{field}_id": pk})
        .filter(
            Q(installed_at__confirmed_at__isnull=False)
            | Q(releaseitem__stageitem__stage__actual_start__isnull=False)
        )
        .exists()
    )


@receiver(pre_save, sender=Product)
@receiver(pre_save, sender=Service)
@receiver(pre_save, sender=Application)
@receiver(pre_save, sender=ConfigurationItem)
@receiver(pre_save, sender=TechnicalDocument)
def protect_catalog_content(sender, instance, raw=False, **kwargs):
    if raw or projection_write.get() or instance._state.adding:
        return
    field = {
        Product: "product",
        Service: "service",
        Application: "application",
        ConfigurationItem: "configuration_item",
        TechnicalDocument: "technical_document",
    }[sender]
    old = sender.objects.filter(pk=instance.pk).first()
    if (
        old
        and controlled(field, instance.pk)
        and any(getattr(old, name) != getattr(instance, name) for name in CATALOG_FIELDS[field])
    ):
        raise ValidationError(
            gettext("This content is controlled by versions. Create a new version to change it.")
        )


@receiver(post_save, sender=Product)
@receiver(post_save, sender=Service)
@receiver(post_save, sender=Application)
@receiver(post_save, sender=ConfigurationItem)
@receiver(post_save, sender=TechnicalDocument)
@receiver(post_save, sender=GuidingDocument)
@receiver(post_save, sender=ITProcess)
def sync_version_scope(sender, instance, raw=False, **kwargs):
    if raw:
        return
    field = {
        Product: "product",
        Service: "service",
        Application: "application",
        ConfigurationItem: "configuration_item",
        TechnicalDocument: "technical_document",
        GuidingDocument: "guiding_document",
        ITProcess: "process",
    }[sender]
    # Unit ownership belongs to the catalogue; version content remains unchanged.
    ItemVersion.objects.filter(**{field: instance}).exclude(unit_id=instance.unit_id).update(
        unit_id=instance.unit_id
    )


@receiver(pre_save, sender=TopologyEdge)
@receiver(pre_delete, sender=TopologyEdge)
def protect_catalog_edges(sender, instance, raw=False, **kwargs):
    if raw or projection_write.get():
        return
    controlled_relations = {"DEPENDS_ON", "COMPOSED_OF", "HOSTED_ON"}
    old = (
        TopologyEdge.objects.filter(pk=instance.pk).select_related("source").first()
        if instance.pk
        else None
    )
    if instance.relation not in controlled_relations and (
        old is None or old.relation not in controlled_relations
    ):
        return
    sources = [instance.source]
    if old:
        sources.append(old.source)
    for node in sources:
        for field in ("product", "service", "application", "configuration_item"):
            pk = getattr(node, field + "_id")
            if pk and controlled(field, pk):
                raise ValidationError(gettext("Change dependencies in a new version of the item."))


@receiver(pre_delete, sender=VersionDependency)
def protect_dependency_delete(sender, instance, **kwargs):
    if ItemVersion.objects.get(pk=instance.source_id).state != "DRAFT":
        raise ValidationError(gettext("Dependencies of an approved version are immutable."))


@receiver(pre_delete, sender=ReleaseItem)
@receiver(pre_delete, sender=StageItem)
def protect_release_item_delete(sender, instance, **kwargs):
    lock_releases()
    release = instance.release if isinstance(instance, ReleaseItem) else instance.stage.release
    if Release.objects.get(pk=release.pk).state != "DRAFT" or (
        isinstance(instance, StageItem) and instance.stage.actual_start
    ):
        raise ValidationError(gettext("Replan the release before changing your items."))


def protect_release_relations(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if reverse:
        if pk_set is not None:
            releases = Release.objects.filter(pk__in=pk_set)
        else:
            field = {
                Release.risks.through: "risks",
                Release.contracts.through: "contracts",
                Release.continuity_plans.through: "continuity_plans",
                Release.evidence.through: "evidence",
            }[sender]
            releases = Release.objects.filter(**{field: instance})
    else:
        releases = Release.objects.filter(pk=instance.pk)
    if releases.exclude(state="DRAFT").exists():
        raise ValidationError(gettext("Replan the release before altering your relationships."))


for relation in ("risks", "contracts", "continuity_plans", "evidence"):
    m2m_changed.connect(
        protect_release_relations,
        sender=getattr(Release, relation).through,
        dispatch_uid=f"release_frozen_{relation}",
    )
