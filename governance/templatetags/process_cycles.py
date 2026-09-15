from django import template

from core.models import ModuleConfiguration
from core.module_access import ModuleAvailability
from governance.services import bpm

register = template.Library()


@register.inclusion_tag("management/_process_cycles.html", takes_context=True)
def process_cycles(context, record):
    disabled = ModuleConfiguration.objects.filter(pk=1).values_list("disabled_keys", flat=True).first()
    if (
        not record
        or not hasattr(record, "bpm_deliveries")
        or not ModuleAvailability(disabled or ()).enabled("processes")
    ):
        return {"cycles": []}
    return {
        "cycles": bpm.visible(context["request"].user)
        .filter(deliveries__in=record.bpm_deliveries.all())
        .distinct()
    }
