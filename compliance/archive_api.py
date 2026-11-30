from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from compliance.lifecycle import archive_filter, archived, program_path
from work.project_services import lock_graph


class ProgramArchiveSerializerMixin:
    def get_fields(self):
        fields = super().get_fields()
        if program_path(self.Meta.model) is not None:
            fields["program_archived"] = serializers.SerializerMethodField()
        return fields

    def get_program_archived(self, obj) -> bool:
        return archived(obj)


@extend_schema(
    parameters=[
        OpenApiParameter(
            "program_archived",
            bool,
            description="Filter by the owning program's archive state. Omit to include both.",
        )
    ]
)
def _program_archive_list(self, request, *args, **kwargs):
    return super(ProgramArchiveAPIMixin, self).list(request, *args, **kwargs)


class _ProgramArchiveListDescriptor:
    """Expose ``list`` only on viewsets whose MRO actually provides a list implementation."""

    def __get__(self, instance, owner=None):
        cls = type(instance) if instance is not None else owner
        if cls is None or not hasattr(super(ProgramArchiveAPIMixin, cls), "list"):
            raise AttributeError("list")
        if instance is None:
            return _program_archive_list
        return _program_archive_list.__get__(instance, cls)


class ProgramArchiveAPIMixin:
    def dispatch(self, request, *args, **kwargs):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            with transaction.atomic():
                lock_graph()
                response = super().dispatch(request, *args, **kwargs)
                if response.status_code >= 400:
                    transaction.set_rollback(True)
                return response
        return super().dispatch(request, *args, **kwargs)

    list = _ProgramArchiveListDescriptor()

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        path = program_path(queryset.model)
        if path is not None:
            if self.request.query_params.get("program_archived") not in (None, "", "true", "false"):
                raise ValidationError({"program_archived": "Use true or false."})
            queryset = archive_filter(queryset, self.request.query_params, default="")
            if path:
                queryset = queryset.select_related(path)
        return queryset

    def handle_exception(self, exc):
        if isinstance(exc, DjangoValidationError):
            exc = ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)
        return super().handle_exception(exc)
