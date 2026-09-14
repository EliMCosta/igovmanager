"""Health endpoints deliberately run before session/authentication middleware."""

from django.db import DatabaseError, connection
from django.http import JsonResponse


def live(request):
    return JsonResponse({"status": "ok"})


def ready(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok"})


class HealthMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path in {"/account/live/", "/account/ready/", "/account/health/"}:
            if request.method not in {"GET", "HEAD"}:
                return JsonResponse({"status": "method_not_allowed"}, status=405)
            response = live(request) if request.path == "/account/live/" else ready(request)
            response["Cache-Control"] = "no-store"
            return response
        return self.get_response(request)
