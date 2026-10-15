"""Task templates: global task types with their own custom fields and task defaults."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import has_action_capability

from .models import TaskTemplate


def can_manage_templates(actor) -> bool:
    """Templates are global task configuration, kept with flows, the calendar and pools."""
    return has_action_capability(actor, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id="")


def visible_templates(actor):
    templates = TaskTemplate.objects.prefetch_related("task_fields")
    return templates if can_manage_templates(actor) else templates.filter(active=True)


@transaction.atomic
def save_template(*, actor, template: TaskTemplate, fields=()) -> TaskTemplate:
    """Save the template and its field definitions (new or changed TaskFieldDefinition instances).

    Fields are never deleted: deactivating one keeps the values tasks already hold."""
    if not can_manage_templates(actor):
        raise PermissionDenied(gettext("You can't manage task templates."))
    template.full_clean()
    template.save()
    for field in fields:
        field.template, field.project = template, None
        field.full_clean()
        field.save()
    return template
