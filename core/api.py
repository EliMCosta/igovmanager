from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models.deletion import ProtectedError
from django.utils.translation import gettext_lazy
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler


class ProtectedDeletionConflict(APIException):
    status_code = 409
    default_detail = gettext_lazy("This record has protected bonds and cannot be excluded.")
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
