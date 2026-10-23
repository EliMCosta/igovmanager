from django import template
from django.utils.translation import gettext

from compliance.lifecycle import archived, owning_program

register = template.Library()


@register.inclusion_tag("compliance/_archive_notice.html")
def archive_notice(record):
    return {"program": owning_program(record)}


@register.filter
def archive_status(record, label):
    if record._meta.model_name not in {"complianceprogram", "compliancereport"} and archived(record):
        return gettext("Status at archiving: %(status)s") % {"status": label}
    return label


@register.filter
def program_archived(record):
    return archived(record)
