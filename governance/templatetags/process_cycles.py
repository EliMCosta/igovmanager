from django import template

from core.module_access import availability_for_request
from governance.services import bpm

register = template.Library()


@register.inclusion_tag("management/_process_cycles.html", takes_context=True)
def process_cycles(context, record):
    if (
        not record
        or not hasattr(record, "bpm_deliveries")
        or not availability_for_request(context["request"]).enabled("processes")
    ):
        return {"cycles": []}
    return {
        "request": context.get("request"),
        "cycles": bpm.visible(context["request"].user)
        .filter(deliveries__in=record.bpm_deliveries.all())
        .distinct(),
    }
