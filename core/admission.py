"""Application job admission failures shared by HTML and DRF endpoints."""

import math

from django.utils.translation import gettext_lazy
from rest_framework.exceptions import Throttled


class AdmissionLimited(Throttled):
    default_detail = gettext_lazy("Too many outstanding requests. Try again later.")


def limited_response(request, exc, fallback):
    """Warn when the user may retry and send them back to the page they submitted from."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.utils.http import url_has_allowed_host_and_scheme
    from django.utils.translation import ngettext

    minutes = max(1, math.ceil((exc.wait or 1) / 60))
    messages.warning(
        request,
        ngettext(
            "Too many requests in progress. Try again in {minutes} minute.",
            "Too many requests in progress. Try again in {minutes} minutes.",
            minutes,
        ).format(minutes=minutes),
    )
    back = request.headers.get("referer", "")
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
        back = fallback
    return redirect(back)
