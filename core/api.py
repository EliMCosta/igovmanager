from __future__ import annotations

import re

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models.deletion import ProtectedError
from django.http import Http404
from django.utils.translation import gettext_lazy
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.urlpatterns import format_suffix_patterns
from rest_framework.views import exception_handler as drf_exception_handler


def navigation_read(key: str) -> type[BasePermission]:
    """The read rule of a management page (core.navigation.READ_RULES), for the API that mirrors it."""
    from core.navigation import READ_RULES

    if key not in READ_RULES:
        raise KeyError(key)

    class NavigationRead(BasePermission):
        def has_permission(self, request, view):
            from core.navigation import can_read_navigation

            return bool(
                request.user and request.user.is_authenticated and can_read_navigation(request.user, key)
            )

    NavigationRead.__name__ = f"NavigationRead[{key}]"
    return NavigationRead


GENERIC_NOT_FOUND = re.compile(r"No .+ matches the given query\.")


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
    if isinstance(exc, Http404) and GENERIC_NOT_FOUND.fullmatch(str(exc)):
        # get_object_or_404's English "No <Model> matches the given query.": the reader's language instead.
        exc = NotFound()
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


def _organization_unit_fk(model) -> bool:
    from core.models import OrganizationUnit

    field = next((field for field in model._meta.fields if field.name == "unit"), None)
    return field is not None and field.related_model is OrganizationUnit


class AnalysisScopeFilter(BaseFilterBackend):
    """Optional organizational filtering after a view has authorized its collection.

    Views whose queryset already applies the analysis scope by their own unit rule set
    ``analysis_scoped = True``; filtering them again by a generic field would drop records
    whose unit comes from elsewhere (an appropriation, a parent record).
    """

    def filter_queryset(self, request, queryset, view):
        from core.permissions import apply_active_unit_scope
        from core.unit_scope import active_unit_scope

        if (
            active_unit_scope(request.user) is None
            or getattr(view, "detail", False)
            or getattr(view, "analysis_scoped", False)
        ):
            return queryset
        model = queryset.model
        if _organization_unit_fk(model):
            return apply_active_unit_scope(queryset, request.user)
        names = {field.name for field in model._meta.fields}
        # Derived records use their owning resource, not a generic NULL rule.
        for relation in (
            "contract",
            "indicator",
            "program",
            "project",
            "document",
            "service",
            "process",
            "plan",
        ):
            if relation in names:
                related = model._meta.get_field(relation).related_model
                if related is not None and _organization_unit_fk(related):
                    return apply_active_unit_scope(queryset, request.user, f"{relation}__unit_id")
        return queryset

    def get_schema_operation_parameters(self, view):
        if getattr(view, "detail", False):
            return []
        return [
            {
                "name": "scope_unit",
                "in": "query",
                "required": False,
                "description": "Optional authorized organizational analysis: all or a unit UUID. Never grants access.",
                "schema": {"type": "string"},
            },
            {
                "name": "scope_mode",
                "in": "query",
                "required": False,
                "description": "Selected unit only, or its subtree.",
                "schema": {"type": "string", "enum": ["own", "subtree"]},
            },
            {
                "name": "scope_content",
                "in": "query",
                "required": False,
                "description": "Coverage for resources that support it: units and organizational records, units only (default) or organizational records only.",
                "schema": {"type": "string", "enum": ["all", "local", "institutional"]},
            },
        ]


class QueryFilter:
    """A list filter a view declares in ``query_filters``: ``field`` parses the value, ``apply(queryset,
    value)`` filters by it."""

    def __init__(self, field, apply, description: str):
        self.field, self.apply, self.description = field, apply, description


def _query_filter_schema(field) -> dict:
    if isinstance(field, serializers.BooleanField):
        return {"type": "boolean"}
    if isinstance(field, serializers.UUIDField):
        return {"type": "string", "format": "uuid"}
    if isinstance(field, serializers.IntegerField):
        return {"type": "integer", **({"minimum": field.min_value} if field.min_value is not None else {})}
    if isinstance(field, serializers.ChoiceField):
        return {"type": "string", "enum": [str(value) for value in field.choices]}
    return {"type": "string"}


class DeclaredQueryFilter(BaseFilterBackend):
    """The list filters a view declares in ``query_filters``: validated (a bad value answers 400 naming the
    parameter) and declared in OpenAPI, so MCP reports any other parameter as ignored."""

    def filter_queryset(self, request, queryset, view):
        if getattr(view, "action", None) != "list":
            return queryset
        for name, spec in getattr(view, "query_filters", {}).items():
            raw = request.query_params.get(name, "").strip()
            if not raw:
                continue
            try:
                value = spec.field.run_validation(raw)
            except ValidationError as exc:
                raise ValidationError({name: exc.detail}) from exc
            queryset = spec.apply(queryset, value)
        return queryset

    def get_schema_operation_parameters(self, view):
        if getattr(view, "action", None) != "list":
            return []
        return [
            {
                "name": name,
                "in": "query",
                "required": False,
                "description": spec.description,
                "schema": _query_filter_schema(spec.field),
            }
            for name, spec in getattr(view, "query_filters", {}).items()
        ]
