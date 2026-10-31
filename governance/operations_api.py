"""Read APIs of the Operation pages: each answers to whoever reads its page, with the page's filters."""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field, extend_schema_view
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets
from rest_framework.exceptions import PermissionDenied

from core.api import navigation_read
from core.list_filters import apply_sort
from core.models import (
    AuditEvent,
    BackgroundJob,
    JobStatus,
    Notification,
    NotificationCategory,
    NotificationSeverity,
)
from governance.management_views.operations import (
    AUDIT_SORT_FIELDS,
    _can_view_job,
    _job_links,
    _sanitize_job_value,
    can_open_export,
    can_retry_jobs,
    describe_jobs,
    filter_audit_events,
    filter_exports,
    filter_jobs,
    retry_dead_job,
)
from governance.management_views.overview import (
    filter_notifications,
    mark_all_notifications_read,
    mark_notification_read,
)
from governance.management_views.publications import can_manage_pages, filter_pages
from governance.models import ExportFormat, ExportRequest, ExportStatus, InstitutionalPage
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


class JobSerializer(serializers.ModelSerializer):
    """A queue row as its page shows it; describe_jobs fills the protected error, label and can_open."""

    type_label = serializers.CharField(read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    error = serializers.CharField(source="sanitized_error", read_only=True)
    can_open = serializers.BooleanField(read_only=True)

    class Meta:
        model = BackgroundJob
        fields = [
            "id",
            "job_type",
            "type_label",
            "status",
            "status_label",
            "attempts",
            "max_attempts",
            "run_at",
            "finished_at",
            "error",
            "can_open",
        ]


class JobLinkSerializer(serializers.Serializer):
    label = serializers.CharField()
    url = serializers.CharField()


class JobDetailSerializer(JobSerializer):
    """What the job page shows: payload and result with secrets protected, its records, whether it retries."""

    payload = serializers.SerializerMethodField()
    result = serializers.SerializerMethodField()
    links = serializers.SerializerMethodField()
    can_retry = serializers.SerializerMethodField()

    class Meta(JobSerializer.Meta):
        fields = [
            *JobSerializer.Meta.fields,
            "created_at",
            "updated_at",
            "locked_at",
            "locked_by",
            "payload",
            "result",
            "links",
            "can_retry",
        ]

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_payload(self, job):
        return _sanitize_job_value(job.payload)

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_result(self, job):
        return _sanitize_job_value(job.result)

    @extend_schema_field(JobLinkSerializer(many=True))
    def get_links(self, job):
        return _job_links(job)

    def get_can_retry(self, job) -> bool:
        return job.status == JobStatus.DEAD and can_retry_jobs(self.context["request"].user)


class JobRetrySerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, help_text="Why the work runs again")


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Job type or unique key"),
            OpenApiParameter("status", str, enum=JobStatus.values),
        ]
    )
)
class JobViewSet(viewsets.ReadOnlyModelViewSet):
    """The processing queue: the list answers whoever reads the queue page, a job whoever opens its page."""

    def get_permissions(self):
        if self.action == "list":
            return [navigation_read("jobs")()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or self.action != "list":
            return BackgroundJob.objects.all()
        return filter_jobs(self.request.user, self.request.query_params)[0]

    def get_serializer_class(self):
        return JobSerializer if self.action == "list" else JobDetailSerializer

    def get_object(self):
        job = super().get_object()
        if not _can_view_job(self.request.user, job):
            raise PermissionDenied
        describe_jobs(self.request.user, [job])
        return job

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        if page is not None:
            describe_jobs(self.request.user, page)
        return page

    @extend_schema(request=JobRetrySerializer, responses=JobDetailSerializer)
    @decorators.action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        """Line a failed job up again, as the job page's retry does (the global retry grant)."""
        if not can_retry_jobs(request.user):
            raise PermissionDenied
        serializer = JobRetrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            retry_dead_job(
                pk,
                actor=request.user,
                reason=serializer.validated_data.get("reason", "").strip(),
                request_id=getattr(request, "request_id", None),
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return self.retrieve(request, pk=pk)


class ExportSerializer(serializers.ModelSerializer):
    """An export as the exports page and its page show it; the file downloads from download_url (the API's)."""

    resource_label = serializers.CharField(read_only=True)
    format_label = serializers.CharField(source="get_format_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    requested_by = serializers.SerializerMethodField()
    analysis_scope = serializers.SerializerMethodField()
    excluded_count = serializers.SerializerMethodField()
    available = serializers.BooleanField(read_only=True)
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = ExportRequest
        fields = [
            "id",
            "resource",
            "resource_label",
            "format",
            "format_label",
            "status",
            "status_label",
            "filename",
            "requested_by",
            "created_at",
            "expires_at",
            "analysis_scope",
            "excluded_count",
            "error",
            "available",
            "download_url",
        ]

    def get_requested_by(self, export) -> str:
        return export.requested_by.get_full_name() or export.requested_by.username

    def get_analysis_scope(self, export) -> str:
        return ((export.parameters or {}).get("analysis_scope") or {}).get("label", "")

    def get_excluded_count(self, export) -> int:
        return (export.parameters or {}).get("excluded_count") or 0

    def get_download_url(self, export) -> str:
        return reverse("export-download", args=[export.pk]) if export.available else ""


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="File name or requester"),
            OpenApiParameter("status", str, enum=ExportStatus.values),
            OpenApiParameter("format", str, enum=ExportFormat.values),
        ]
    )
)
class ExportViewSet(viewsets.ReadOnlyModelViewSet):
    """The exports area: whoever reads it sees their own exports; a global audit grant sees everyone's."""

    serializer_class = ExportSerializer
    permission_classes = [navigation_read("exports")]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or self.action != "list":
            return ExportRequest.objects.select_related("requested_by")
        return filter_exports(self.request.user, self.request.query_params)[0]

    def get_object(self):
        export = super().get_object()
        if not can_open_export(self.request.user, export):
            raise PermissionDenied
        return export

    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @decorators.action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        """The file, through the page's own download: the same checks, expiry and download record."""
        from governance.management_views.operations import export_download

        return export_download(request._request, pk, recovery_page=False)


class InstitutionalPageSerializer(serializers.ModelSerializer):
    class Meta:
        model = InstitutionalPage
        fields = ["id", "title", "slug", "navigation_order", "active"]


class InstitutionalPageDetailSerializer(InstitutionalPageSerializer):
    """What the page's form shows."""

    class Meta(InstitutionalPageSerializer.Meta):
        fields = [*InstitutionalPageSerializer.Meta.fields, "summary", "body", "created_at", "updated_at"]


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Title, slug or content"),
            OpenApiParameter("active", str, enum=["yes", "no"]),
        ]
    )
)
class InstitutionalPageViewSet(viewsets.ReadOnlyModelViewSet):
    """Organizational pages: the list answers whoever reads its page, a page whoever may open its form."""

    def get_permissions(self):
        if self.action == "list":
            return [navigation_read("pages")()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or self.action != "list":
            return InstitutionalPage.objects.all()
        return filter_pages(self.request.query_params)[0]

    def get_serializer_class(self):
        return InstitutionalPageSerializer if self.action == "list" else InstitutionalPageDetailSerializer

    def get_object(self):
        if not can_manage_pages(self.request.user, "update"):
            raise PermissionDenied
        return super().get_object()


class NotificationSerializer(serializers.ModelSerializer):
    title = serializers.CharField(source="display_title", read_only=True)
    message = serializers.CharField(source="display_message", read_only=True)
    severity_label = serializers.CharField(source="get_severity_display", read_only=True)
    category_label = serializers.CharField(source="get_category_display", read_only=True)

    class Meta:
        model = Notification
        fields = [
            "id",
            "title",
            "message",
            "severity",
            "severity_label",
            "category",
            "category_label",
            "link",
            "read_at",
            "created_at",
        ]


class NotificationsReadSerializer(serializers.Serializer):
    marked_read = serializers.IntegerField()


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Title or message"),
            OpenApiParameter("read", str, enum=["unread", "read"]),
            OpenApiParameter(
                "severity",
                str,
                enum=NotificationSeverity.values,
                description="ACTION also lists unread warnings that ask to act on a record",
            ),
            OpenApiParameter("category", str, enum=NotificationCategory.values),
        ]
    )
)
class NotificationViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """The person's own notifications, with the page's filters and its mark-as-read actions."""

    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Notification.objects.none()
        if self.action == "list":
            return filter_notifications(self.request.user, self.request.query_params)[0]
        return Notification.objects.filter(recipient=self.request.user)

    @extend_schema(request=None, responses=NotificationSerializer)
    @decorators.action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        notification = self.get_object()
        mark_notification_read(notification)
        return response.Response(self.get_serializer(notification).data)

    @extend_schema(request=None, responses=NotificationsReadSerializer)
    @decorators.action(detail=False, methods=["post"], url_path="read-all")
    def read_all(self, request):
        return response.Response({"marked_read": mark_all_notifications_read(request.user)})


class SearchResultSerializer(serializers.Serializer):
    label = serializers.CharField()
    url = serializers.CharField()
    section = serializers.CharField()
    icon = serializers.CharField()


class SearchResultsSerializer(serializers.Serializer):
    results = SearchResultSerializer(many=True)


class GlobalSearchViewSet(viewsets.ViewSet):
    """The quick search: records matching q that the person may open, from the lists they read."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        parameters=[OpenApiParameter("q", str, description="3 to 100 characters")],
        responses=SearchResultsSerializer,
    )
    def list(self, request, *args, **kwargs):
        from governance.services.global_search import search_records

        return response.Response({"results": search_records(request, request.query_params.get("q", ""))})
