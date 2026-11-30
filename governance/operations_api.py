"""Read APIs of the Operation pages: each answers to whoever reads its page, with the page's filters."""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field, extend_schema_view
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets
from rest_framework.exceptions import PermissionDenied

from core.api import navigation_read
from core.email_transport import EmailDeliveryError, send_test_email
from core.list_filters import apply_sort
from core.models import (
    DEFAULT_TASK_DUE_SOON_DAYS,
    MAX_TASK_DUE_SOON_DAYS,
    MIN_TASK_DUE_SOON_DAYS,
    NOTIFICATION_EVENT_METADATA,
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
    EmailDelivery,
    EmailServiceConfiguration,
    EmailTransport,
    JobStatus,
    Notification,
    NotificationCategory,
    NotificationEventPreference,
    NotificationEventType,
    NotificationPreference,
    NotificationSeverity,
    NotificationUserSettings,
    event_delivery_by_category,
)
from core.permissions import has_action_capability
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
        from django.db.models import BooleanField, Case, Q, Value, When

        if getattr(self, "swagger_fake_view", False) or self.action != "list":
            return (
                ExportRequest.objects.select_related("requested_by")
                .defer("legacy_content")
                .annotate(
                    _has_content=Case(
                        When(
                            Q(file__gt="") | (Q(legacy_content__isnull=False) & ~Q(legacy_content=b"")),
                            then=Value(True),
                        ),
                        default=Value(False),
                        output_field=BooleanField(),
                    )
                )
            )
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
    event_type_label = serializers.CharField(source="get_event_type_display", read_only=True)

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
            "event_type",
            "event_type_label",
            "link",
            "read_at",
            "created_at",
        ]


class NotificationsReadSerializer(serializers.Serializer):
    marked_read = serializers.IntegerField()


class CategoryPreferenceSerializer(serializers.Serializer):
    category = serializers.ChoiceField(choices=NotificationCategory.choices)
    label = serializers.CharField(read_only=True)
    delivery = serializers.ChoiceField(choices=EmailDelivery.choices)


class EventPreferenceSerializer(serializers.Serializer):
    event_type = serializers.ChoiceField(choices=NotificationEventType.choices)
    category = serializers.ChoiceField(choices=NotificationCategory.choices, read_only=True, allow_null=True)
    label = serializers.CharField(read_only=True)
    description = serializers.CharField(read_only=True)
    delivery = serializers.CharField()
    effective_delivery = serializers.ChoiceField(
        choices=EmailDelivery.choices, read_only=True, allow_null=True
    )
    effective_delivery_by_category = serializers.DictField(
        child=serializers.ChoiceField(choices=EmailDelivery.choices), read_only=True
    )


class NotificationPreferencesSerializer(serializers.Serializer):
    task_due_soon_days = serializers.IntegerField(
        min_value=MIN_TASK_DUE_SOON_DAYS, max_value=MAX_TASK_DUE_SOON_DAYS
    )
    email_service_enabled = serializers.BooleanField(read_only=True)
    categories = CategoryPreferenceSerializer(many=True, read_only=True)
    events = EventPreferenceSerializer(many=True, read_only=True)


class NotificationPreferencesUpdateSerializer(serializers.Serializer):
    task_due_soon_days = serializers.IntegerField(
        min_value=MIN_TASK_DUE_SOON_DAYS, max_value=MAX_TASK_DUE_SOON_DAYS, required=False
    )
    categories = serializers.DictField(
        child=serializers.ChoiceField(choices=EmailDelivery.choices),
        required=False,
    )
    events = serializers.DictField(
        child=serializers.ChoiceField(choices=[*EmailDelivery.values, "INHERIT", ""]),
        required=False,
    )

    def validate_categories(self, value):
        invalid = set(value) - set(NotificationCategory.values)
        if invalid:
            raise serializers.ValidationError(
                gettext("Unsupported notification categories: %(items)s.")
                % {"items": ", ".join(sorted(invalid))}
            )
        return value

    def validate_events(self, value):
        invalid = set(value) - set(NotificationEventType.values)
        if invalid:
            raise serializers.ValidationError(
                gettext("Unsupported notification event types: %(items)s.")
                % {"items": ", ".join(sorted(invalid))}
            )
        return value


def _serialize_user_notification_preferences(user) -> dict:
    stored_categories = dict(
        NotificationPreference.objects.filter(user=user).values_list("category", "delivery")
    )
    stored_events = dict(
        NotificationEventPreference.objects.filter(user=user).values_list("event_type", "delivery")
    )
    user_settings = NotificationUserSettings.objects.filter(user=user).first()
    due_soon_days = user_settings.task_due_soon_days if user_settings else DEFAULT_TASK_DUE_SOON_DAYS
    config = EmailServiceConfiguration.load()

    categories = [
        {
            "category": value,
            "label": str(label),
            "delivery": stored_categories.get(value, EmailDelivery.IMMEDIATE),
        }
        for value, label in NotificationCategory.choices
    ]
    events = []
    for event_value, event_label in NotificationEventType.choices:
        group_category, description = NOTIFICATION_EVENT_METADATA[event_value]
        override = stored_events.get(event_value, "")
        by_category = event_delivery_by_category(event_value, stored_categories, override)
        distinct = set(by_category.values())
        events.append(
            {
                "event_type": event_value,
                "category": group_category,
                "label": str(event_label),
                "description": str(description),
                "delivery": override or "INHERIT",
                "effective_delivery": distinct.pop() if len(distinct) == 1 else None,
                "effective_delivery_by_category": by_category,
            }
        )
    return {
        "task_due_soon_days": due_soon_days,
        "email_service_enabled": config.transport != EmailTransport.DISABLED,
        "categories": categories,
        "events": events,
    }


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
            OpenApiParameter("event_type", str, enum=NotificationEventType.values),
        ]
    )
)
class NotificationViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """The person's own notifications, with the page's filters, mark-as-read actions and e-mail preferences."""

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

    @extend_schema(
        methods=["get"],
        responses=NotificationPreferencesSerializer,
    )
    @extend_schema(
        methods=["put", "patch"],
        request=NotificationPreferencesUpdateSerializer,
        responses=NotificationPreferencesSerializer,
    )
    @decorators.action(detail=False, methods=["get", "put", "patch"], url_path="preferences")
    def preferences(self, request):
        if request.method in {"PUT", "PATCH"}:
            serializer = NotificationPreferencesUpdateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            with transaction.atomic():
                if "task_due_soon_days" in data:
                    NotificationUserSettings.objects.update_or_create(
                        user=request.user,
                        defaults={"task_due_soon_days": data["task_due_soon_days"]},
                    )
                for category, delivery in data.get("categories", {}).items():
                    NotificationPreference.objects.update_or_create(
                        user=request.user,
                        category=category,
                        defaults={"delivery": delivery},
                    )
                for event_type, delivery in data.get("events", {}).items():
                    if delivery in {"", "INHERIT"}:
                        NotificationEventPreference.objects.filter(
                            user=request.user, event_type=event_type
                        ).delete()
                    else:
                        NotificationEventPreference.objects.update_or_create(
                            user=request.user,
                            event_type=event_type,
                            defaults={"delivery": delivery},
                        )
        return response.Response(_serialize_user_notification_preferences(request.user))


class EmailServiceSettingsSerializer(serializers.ModelSerializer):
    transport_label = serializers.CharField(source="get_transport_display", read_only=True)
    effective_from_email = serializers.CharField(read_only=True)
    effective_api_endpoint = serializers.CharField(read_only=True)
    has_smtp_password = serializers.SerializerMethodField()
    has_api_secret = serializers.SerializerMethodField()
    smtp_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    api_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    clear_smtp_password = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = EmailServiceConfiguration
        fields = [
            "transport",
            "transport_label",
            "from_email",
            "from_name",
            "reply_to_email",
            "effective_from_email",
            "timeout_seconds",
            "smtp_host",
            "smtp_port",
            "smtp_security",
            "smtp_username",
            "smtp_password",
            "clear_smtp_password",
            "has_smtp_password",
            "api_provider",
            "api_endpoint",
            "effective_api_endpoint",
            "api_domain",
            "api_auth_type",
            "api_auth_header",
            "api_username",
            "api_secret",
            "has_api_secret",
            "api_extra_headers",
            "last_tested_at",
            "last_test_ok",
            "last_test_error",
            "updated_at",
        ]
        read_only_fields = [
            "last_tested_at",
            "last_test_ok",
            "last_test_error",
            "updated_at",
        ]

    def get_has_smtp_password(self, obj) -> bool:
        return bool(not obj._state.adding and obj.smtp_password)

    def get_has_api_secret(self, obj) -> bool:
        return bool(not obj._state.adding and obj.api_secret)

    def validate(self, attrs):
        self.instance.prepare_update(attrs)
        return attrs


class EmailServiceTestSerializer(serializers.Serializer):
    recipient_email = serializers.EmailField()


class EmailServiceTestResultSerializer(serializers.Serializer):
    sent = serializers.IntegerField()
    recipient_email = serializers.EmailField()
    provider_message_id = serializers.CharField(allow_blank=True)


class EmailServiceSettingsViewSet(viewsets.ViewSet):
    """Singleton transactional e-mail configuration for global integration administrators."""

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = EmailServiceSettingsSerializer

    def _require_read(self, user):
        if not (
            has_action_capability(user, CapabilityCode.SETTINGS_INTEGRATIONS_VIEW, "read", unit_id="")
            or has_action_capability(user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "read", unit_id="")
        ):
            raise PermissionDenied

    def _require_update(self, user):
        if not has_action_capability(user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "update", unit_id=""):
            raise PermissionDenied

    def _require_execute(self, user):
        if not has_action_capability(
            user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "execute", unit_id=""
        ):
            raise PermissionDenied

    @extend_schema(responses=EmailServiceSettingsSerializer)
    def list(self, request, *args, **kwargs):
        self._require_read(request.user)
        config = EmailServiceConfiguration.load()
        return response.Response(EmailServiceSettingsSerializer(config).data)

    @extend_schema(request=EmailServiceSettingsSerializer, responses=EmailServiceSettingsSerializer)
    def create(self, request, *args, **kwargs):
        self._require_update(request.user)
        return self._save(request, partial=True)

    @extend_schema(
        parameters=[OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH)],
        responses=EmailServiceSettingsSerializer,
    )
    def retrieve(self, request, pk=None, *args, **kwargs):
        self._require_read(request.user)
        config = EmailServiceConfiguration.load()
        return response.Response(EmailServiceSettingsSerializer(config).data)

    @extend_schema(
        parameters=[OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH)],
        request=EmailServiceSettingsSerializer,
        responses=EmailServiceSettingsSerializer,
    )
    def update(self, request, pk=None, *args, **kwargs):
        self._require_update(request.user)
        return self._save(request, partial=False)

    @extend_schema(
        parameters=[OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH)],
        request=EmailServiceSettingsSerializer,
        responses=EmailServiceSettingsSerializer,
    )
    def partial_update(self, request, pk=None, *args, **kwargs):
        self._require_update(request.user)
        return self._save(request, partial=True)

    @transaction.atomic
    def _save(self, request, *, partial: bool):
        config = EmailServiceConfiguration.load(for_update=True)
        serializer = EmailServiceSettingsSerializer(config, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save(updated_by=request.user)
        return response.Response(EmailServiceSettingsSerializer(instance).data)

    @extend_schema(request=EmailServiceTestSerializer, responses=EmailServiceTestResultSerializer)
    @decorators.action(detail=False, methods=["post"], url_path="test")
    def test(self, request):
        self._require_execute(request.user)
        serializer = EmailServiceTestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recipient_email = serializer.validated_data["recipient_email"]
        try:
            result = send_test_email(recipient_email=recipient_email, actor=request.user)
        except (EmailDeliveryError, DjangoValidationError, OSError) as exc:
            detail = exc.messages if isinstance(exc, DjangoValidationError) else [str(exc)]
            raise serializers.ValidationError({"detail": detail}) from exc
        return response.Response(
            {
                "sent": result.sent,
                "recipient_email": recipient_email,
                "provider_message_id": result.provider_message_id,
            }
        )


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
