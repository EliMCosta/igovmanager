"""Keep delivery history intact for direct ORM/admin relationship removals too."""

from django.core.exceptions import ValidationError
from django.db.models.signals import m2m_changed, pre_delete
from django.dispatch import receiver
from django.utils.translation import gettext

from work.catalog_links import lock_catalog_links
from work.models import Project
from work.release_models import ProjectReleaseLink, VersionProject


@receiver(pre_delete, sender=ProjectReleaseLink)
def protect_project_delivery_links(sender, instance, **kwargs):
    lock_catalog_links()
    if instance.contribution.deliveries.filter(stage__release_id=instance.item.release_id).exists():
        raise ValidationError(gettext("A release with project deliveries cannot be unlinked."))


@receiver(m2m_changed, sender=Project.products.through)
@receiver(m2m_changed, sender=Project.services.through)
def protect_contribution_parent(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in {"pre_remove", "pre_clear"}:
        return
    lock_catalog_links()
    field = "product" if sender is Project.products.through else "service"
    if reverse:
        contributions = VersionProject.objects.filter(**{f"version__{field}_id": instance.pk})
        if action == "pre_remove":
            contributions = contributions.filter(project_id__in=pk_set)
    else:
        contributions = VersionProject.objects.filter(
            project=instance, **{f"version__{field}__isnull": False}
        )
        if action == "pre_remove":
            contributions = contributions.filter(**{f"version__{field}_id__in": pk_set})
    if contributions.exists():
        raise ValidationError(
            {field + "s": gettext("Remove the item's version contributions before unlinking the item.")}
        )
