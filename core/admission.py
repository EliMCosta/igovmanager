"""Application job admission failures shared by HTML and DRF endpoints."""

import math

from django.contrib import messages
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy, ngettext
from rest_framework.exceptions import Throttled


class AdmissionLimited(Throttled):
    default_detail = gettext_lazy("Too many outstanding requests. Try again later.")

    def __init__(self, wait=None, *, in_progress=False):
        super().__init__(wait)
        # Earlier requests still running, as opposed to a frequency limit or cooldown.
        self.in_progress = in_progress


def limited_response(request, exc, fallback):
    """Warn when the user may retry and send them back to the page they submitted from."""
    minutes = max(1, math.ceil((exc.wait or 1) / 60))
    if exc.in_progress:
        text = ngettext(
            "Your previous requests are still being processed. Try again in {minutes} minute.",
            "Your previous requests are still being processed. Try again in {minutes} minutes.",
            minutes,
        )
    else:
        text = ngettext(
            "Request limit reached. Try again in {minutes} minute.",
            "Request limit reached. Try again in {minutes} minutes.",
            minutes,
        )
    messages.warning(request, text.format(minutes=minutes))
    back = request.headers.get("referer", "")
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
        back = fallback
    return redirect(back)
