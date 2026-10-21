"""Read APIs of the Operation pages: each answers to whoever reads its page, with the page's filters."""

from __future__ import annotations

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, viewsets

from core.api import navigation_read
from core.list_filters import apply_sort
from core.models import AuditEvent
from governance.management_views.operations import AUDIT_SORT_FIELDS, filter_audit_events
from governance.services.audit_presentation import (
    event_action_label,
    event_changes,
    metadata_rows,
    object_label,
    object_names,
    record_url,
)


class AuditEventSerializer(serializers.ModelSerializer):
    actor = serializers.CharField(source="actor_identifier", read_only=True)
    action_label = serializers.SerializerMethodField()
    object_label = serializers.SerializerMethodField()
    object_name = serializers.SerializerMethodField()

    class Meta:
        model = AuditEvent
        fields = [
            "id",
            "occurred_at",
            "actor",
            "source",
            "action",
            "action_label",
            "object_type",
            "object_label",
            "object_id",
            "object_name",
            "request_id",
        ]

    def get_action_label(self, event) -> str:
        return event_action_label(event)

    def get_object_label(self, event) -> str:
        return str(object_label(event.object_type))

    def get_object_name(self, event) -> str:
        return self.context.get("names", {}).get((event.object_type, event.object_id), "")


class AuditEventDetailSerializer(AuditEventSerializer):
    """What the event page shows: the field changes and the metadata, as the page labels them."""

    changes = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()
    is_creation = serializers.SerializerMethodField()
    record_url = serializers.SerializerMethodField()

    class Meta(AuditEventSerializer.Meta):
        fields = [*AuditEventSerializer.Meta.fields, "changes", "metadata", "is_creation", "record_url"]

    def get_changes(self, event) -> list[dict]:
        return [{**row, "field": str(row["field"])} for row in event_changes(event)]

    def get_metadata(self, event) -> dict:
        return {str(label): value for label, value in metadata_rows(event.metadata)}

    def get_is_creation(self, event) -> bool:
        return not event.before and bool(event.after)

    def get_record_url(self, event) -> str:
        return record_url(event)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Action, object, user or request ID"),
            OpenApiParameter("source", str, description="Origin, e.g. WEB, API, MCP"),
            OpenApiParameter("date_from", OpenApiTypes.DATE),
            OpenApiParameter("date_to", OpenApiTypes.DATE),
            OpenApiParameter("object", str, description="Record id; repeat for a record and its children"),
            OpenApiParameter("type", str, description="Record type of a single object, e.g. work.task"),
            OpenApiParameter("sort", str, description="date, actor or action; prefix - for descending"),
        ]
    )
)
class AuditEventViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [navigation_read("audit")]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AuditEvent.objects.none()
        if self.action != "list":
            return AuditEvent.objects.select_related("actor")
        queryset, _cleaned = filter_audit_events(self.request.query_params)
        return apply_sort(queryset, self.request, AUDIT_SORT_FIELDS)

    def get_serializer_class(self):
        return AuditEventSerializer if self.action == "list" else AuditEventDetailSerializer

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        self._names = object_names(page) if page is not None else {}
        return page

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action == "list":
            context["names"] = getattr(self, "_names", {})
        elif self.kwargs.get("pk"):
            event = AuditEvent.objects.filter(pk=self.kwargs["pk"]).first()
            context["names"] = object_names([event]) if event else {}
        return context
