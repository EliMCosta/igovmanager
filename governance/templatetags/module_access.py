"""Availability-aware links preserve reference labels when their target is disabled."""

import re

from django import template
from django.template import TemplateSyntaxError
from django.utils.translation import gettext

register = template.Library()

_ANCHOR_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", flags=re.IGNORECASE | re.DOTALL)


class ModuleLinkNode(template.Node):
    def __init__(self, destination, nodelist, hide):
        self.destination = destination
        self.nodelist = nodelist
        self.hide = hide

    def render(self, context):
        request = context.get("request")
        # Standalone fragments without a request retain their normal rendering.
        if request is None:
            return self.nodelist.render(context)
        availability = getattr(request, "module_availability", None)
        if availability is None:
            # Real requests are bound by the navigation context processor or middleware.
            # Template-only consumers may provide availability explicitly.
            return self.nodelist.render(context)
        destination = str(self.destination.resolve(context) or "")
        enabled = (
            availability.route_enabled(destination)
            if destination.startswith(("management:", "compliance:"))
            else availability.url_enabled(destination)
        )
        if enabled:
            return self.nodelist.render(context)
        if self.hide:
            return ""
        rendered = self.nodelist.render(context).strip()
        if not rendered:
            return ""
        # Unwrap the first anchor cleanly even when surrounded by wrapper elements.
        return _ANCHOR_RE.sub(r"\1", rendered, count=1)


@register.simple_tag(takes_context=True)
def module_enabled(context, key: str) -> bool:
    request = context.get("request")
    if request is None:
        return True
    availability = getattr(request, "module_availability", None)
    if availability is None:
        return True
    return availability.enabled(key)


@register.tag
def module_link(parser, token):
    bits = token.split_contents()
    if len(bits) not in {2, 3} or (len(bits) == 3 and bits[2] != "hide"):
        raise TemplateSyntaxError(gettext("module_link expects a destination and optionally hide."))
    nodelist = parser.parse(("endmodule_link",))
    parser.delete_first_token()
    return ModuleLinkNode(parser.compile_filter(bits[1]), nodelist, len(bits) == 3)
