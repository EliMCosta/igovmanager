from django import template

from core.semver import parse

register = template.Library()


@register.filter
def semver_order(values):
    """Order one item's history without changing current/approved selections."""
    return sorted(values, key=lambda item: parse(item.semver), reverse=True)
