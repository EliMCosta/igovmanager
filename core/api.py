from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError
from rest_framework.views import exception_handler as drf_exception_handler


def exception_handler(exc, context):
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
