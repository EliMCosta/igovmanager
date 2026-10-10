"""Explicit, tab-local return context while regularizing a risk in planning."""

from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from django.http import QueryDict
from django.urls import Resolver404, resolve, reverse

PARAMETER = "grc_risk"


def planning_route(match):
    return bool(match and match.namespace == "management" and match.url_name.startswith("planning-"))


def bind_journey(request):
    """Recheck risk visibility on every planning request; a query parameter grants no access."""
    if not planning_route(request.resolver_match) or not request.user.is_authenticated:
        return
    value = request.GET.get(PARAMETER)
    if not value:
        return
    try:
        pk = UUID(value)
    except (ValueError, TypeError, AttributeError):
        return
    from governance.services.institutional_risks import visible_risks

    risk = visible_risks(request.user).filter(pk=pk).only("pk", "code").first()
    if risk:
        request.grc_journey = {
            "pk": str(risk.pk),
            "code": risk.code,
            "url": reverse("management:risk-detail", args=[risk.pk]) + "#risk-planning",
        }


def start_journey(request, planning):
    """A risk page starts the journey on its planning links while the risk still needs coverage."""
    if planning and planning["regularizing"]:
        request.grc_journey_origin = str(planning["risk"].pk)


def _with_risk(parts, risk_id):
    query = QueryDict(parts.query, mutable=True)
    query[PARAMETER] = str(risk_id)
    return urlunsplit(("", "", parts.path, query.urlencode(), parts.fragment))


def planning_url(url, risk_id):
    """Only local planning destinations carry the context, preserving query and fragment."""
    if not url or not risk_id:
        return url
    parts = urlsplit(str(url))
    if parts.scheme or parts.netloc or not parts.path.startswith("/"):
        return url
    # ponytail: one resolve() per local link (~40 µs) while a journey is active or starting;
    # cache by path or prefix-match the planning routes if such pages grow past a few hundred links.
    try:
        if not planning_route(resolve(parts.path)):
            return url
    except Resolver404:
        return url
    return _with_risk(parts, risk_id)


def journey_url(request, url):
    """Planning links keep the journey on planning pages and start it on a risk page."""
    journey = getattr(request, "grc_journey", None)
    if journey and str(url or "").startswith("?"):
        # Only planning pages bind a journey, so a query-only link reloads one (as scope_url reads it).
        return _with_risk(urlsplit(str(url)), journey["pk"])
    return planning_url(url, journey["pk"] if journey else getattr(request, "grc_journey_origin", None))
