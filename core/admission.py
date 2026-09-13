"""Application job admission failures shared by HTML and DRF endpoints."""

from rest_framework.exceptions import Throttled


class AdmissionLimited(Throttled):
    default_detail = "Too many outstanding requests. Try again later."


def limited_response(exc):
    from django.http import JsonResponse

    response = JsonResponse({"error": str(exc.detail)}, status=429)
    response["Retry-After"] = str(exc.wait or 1)
    return response
