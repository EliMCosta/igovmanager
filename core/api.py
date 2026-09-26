from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models.deletion import ProtectedError
from django.utils.translation import gettext_lazy
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.urlpatterns import format_suffix_patterns
from rest_framework.views import exception_handler as drf_exception_handler


class ProtectedDeletionConflict(APIException):
    status_code = 409
    default_detail = gettext_lazy("This record has protected links and cannot be deleted.")
    default_code = "protected_deletion"


def exception_handler(exc, context):
    from core.module_access import ModuleDisabled

    if isinstance(exc, ModuleDisabled):
        return Response({"detail": str(exc)}, status=403)
    if isinstance(exc, ProtectedError):
        exc = ProtectedDeletionConflict()
    if isinstance(exc, DjangoValidationError):
        exc = ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)
    response = drf_exception_handler(exc, context)
    if response is not None:
        request = context.get("request")
        response.data = {
            "error": {
                "status": response.status_code,
                "detail": response.data,
                "request_id": str(getattr(request, "request_id", "")),
            }
        }
    return response


class Router(DefaultRouter):
    """DefaultRouter that offers `.json` suffixes only on list/detail routes.

    Custom @action handlers don't accept the `format` kwarg, so their suffixed
    URLs could only fail with a server error.
    """

    include_format_suffixes = False

    def get_urls(self):
        urls = super().get_urls()
        standard = [url for url in urls if url.name and url.name.endswith(("-list", "-detail", "api-root"))]
        return [url for url in urls if url not in standard] + format_suffix_patterns(standard)
