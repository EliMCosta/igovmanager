"""Availability-aware links preserve reference labels when their target is disabled."""

from django import template
from django.template import TemplateSyntaxError
from django.utils.translation import gettext

register = template.Library()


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
        # This tag wraps one anchor; keep its text/markup as a non-clickable reference.
        return rendered.split(">", 1)[1].rsplit("</a>", 1)[0]


@register.tag
def module_link(parser, token):
    bits = token.split_contents()
    if len(bits) not in {2, 3} or (len(bits) == 3 and bits[2] != "hide"):
        raise TemplateSyntaxError(gettext("module_link expects a destination and optionally hide."))
    nodelist = parser.parse(("endmodule_link",))
    parser.delete_first_token()
    return ModuleLinkNode(parser.compile_filter(bits[1]), nodelist, len(bits) == 3)
