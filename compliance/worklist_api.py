"""Read APIs of the compliance worklists and the control search: each answers whoever reads its page, with the
page's filters and the rows the page lists."""

from __future__ import annotations

from django.utils.translation import gettext
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import BasePermission

from compliance.models import SCFControl
from compliance.permissions import ComplianceAccessPermission
from compliance.views import filter_effective_controls, filter_tracking_rows
from core.forms import person_label
from governance.management_views.documents import can_search_controls, search_controls

QUERY = OpenApiParameter("q", str, description="Reference, title or program code")


class TrackingRowSerializer(serializers.Serializer):
    type = serializers.CharField()
    reference = serializers.CharField()
    title = serializers.CharField()
    program = serializers.UUIDField(source="program.pk")
    program_code = serializers.CharField(source="program.code")
    owner = serializers.SerializerMethodField()
    response_due_date = serializers.DateField(allow_null=True)
    response_overdue = serializers.BooleanField()
    remediation_due_date = serializers.DateField(allow_null=True)
    remediation_overdue = serializers.BooleanField()
    status = serializers.CharField()
    url = serializers.CharField(help_text="The record's page")

    def get_owner(self, row) -> str:
        return row.get("owner_label") or person_label(row["owner"])


class _RowsViewSet(viewsets.GenericViewSet):
    """A worklist built as the page builds it, paged like every API list."""

    # compliance_access, the pages' check; the filter helpers apply the analysis scope as the pages do.
    permission_classes = [ComplianceAccessPermission]

    def rows(self, request) -> list:
        raise NotImplementedError

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.rows(request))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            QUERY,
            OpenApiParameter(
                "type",
                str,
                enum=["finding", "internal-finding", "external-finding", "external-diligence"],
            ),
            OpenApiParameter(
                "deadline", str, enum=["response-overdue", "remediation-overdue", "diligence-overdue"]
            ),
        ]
    )
)
class TrackingViewSet(_RowsViewSet):
    """Open findings and external audit requests, as the compliance pending items page lists them."""

    serializer_class = TrackingRowSerializer

    def rows(self, request):
        return filter_tracking_rows(request.user, request.query_params)[0]


@extend_schema_view(list=extend_schema(parameters=[QUERY]))
class AwaitingDecisionViewSet(_RowsViewSet):
    """The compliance decisions waiting for the reader, as the "Awaiting my decision" page lists them."""

    serializer_class = TrackingRowSerializer

    def rows(self, request):
        return filter_tracking_rows(request.user, request.query_params, decisions=True)[0]


class EffectiveControlSerializer(serializers.Serializer):
    program = serializers.UUIDField(source="program.pk")
    program_code = serializers.CharField(source="program.code")
    organizational = serializers.SerializerMethodField()
    program_control = serializers.UUIDField(source="program_control.pk")
    control = serializers.UUIDField(source="control.pk")
    control_code = serializers.CharField(source="control.code")
    title = serializers.SerializerMethodField()
    classification = serializers.CharField()
    classification_label = serializers.CharField(source="program_control.get_classification_display")
    sources = serializers.ListField(child=serializers.CharField())
    origins = serializers.ListField(child=serializers.CharField())
    execution_mode = serializers.CharField(source="program_control.execution_mode")
    execution_mode_label = serializers.CharField(source="program_control.get_execution_mode_display")
    inherited_assessment = serializers.BooleanField(help_text="Inherited central result")
    test_count = serializers.IntegerField()
    approved_test_count = serializers.IntegerField()
    active_test_count = serializers.IntegerField()
    rasci_gap = serializers.BooleanField(help_text="Absent or invalid R or A")
    exception_valid_until = serializers.SerializerMethodField()
    assessment = serializers.SerializerMethodField(help_text="The approved assessment, unless inherited")
    result = serializers.CharField()
    result_label = serializers.CharField()
    assessed_revision = serializers.IntegerField(allow_null=True)
    approved_at = serializers.SerializerMethodField()
    actual_maturity = serializers.IntegerField(allow_null=True)
    target_maturity = serializers.IntegerField(allow_null=True)
    retest_due = serializers.BooleanField()

    def get_organizational(self, row) -> bool:
        return row["program"].unit_id is None

    def get_title(self, row) -> str:
        return row["program_control"].local_title or row["control"].title

    def get_exception_valid_until(self, row) -> str | None:
        return row["exception"].valid_until.isoformat() if row["exception"] else None

    def get_assessment(self, row) -> str | None:
        shown = row["assessment"] and not row["inherited_assessment"]
        return str(row["assessment"].pk) if shown else None

    def get_approved_at(self, row) -> str | None:
        approved_at = row["assessment"].approved_at if row["assessment"] else None
        return serializers.DateTimeField().to_representation(approved_at) if approved_at else None


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Program or control code, title or source"),
            OpenApiParameter("evaluation", str, enum=["evaluated", "pending"]),
            OpenApiParameter(
                "result",
                str,
                description="A conformity result, or attention for partial or not compliant",
            ),
            OpenApiParameter("classification", str),
            OpenApiParameter("source", str, description="Reference source name"),
            OpenApiParameter(
                "issue", str, enum=["no-test", "no-approved-test", "rasci-gap", "exception", "retest-due"]
            ),
            OpenApiParameter(
                "maturity",
                str,
                description="included-in-average, measured, target-defined, below-target or a maturity level from 0 to 5",
            ),
        ]
    )
)
class EffectiveControlViewSet(_RowsViewSet):
    """The effective controls of the programs in scope, as their page lists them, with the posture it heads."""

    serializer_class = EffectiveControlSerializer

    def rows(self, request):
        rows, posture, _cleaned = filter_effective_controls(request.user, request.query_params)
        self.posture = posture
        return rows

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        posture = self.posture
        response.data["posture"] = {
            "coverage": posture["coverage"],
            "evaluated_count": posture["evaluated_count"],
            "control_count": posture["control_count"],
            "maturity": posture["maturity"],
        }
        return response


class ControlSearchRead(BasePermission):
    def has_permission(self, request, view) -> bool:
        return bool(request.user and request.user.is_authenticated and can_search_controls(request))


class ControlSearchSerializer(serializers.ModelSerializer):
    domain = serializers.StringRelatedField()

    class Meta:
        model = SCFControl
        fields = ["id", "code", "title", "domain"]


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("release", str, description="SCF catalog release id (required)"),
            OpenApiParameter("catalog_release", str, description="Same as release"),
            OpenApiParameter("q", str, description="Control code or title, or domain code or name"),
        ]
    )
)
class ControlSearchViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """The current controls of an SCF catalog release, as the control picker finds them."""

    permission_classes = [ControlSearchRead]
    serializer_class = ControlSearchSerializer
    # The catalog belongs to no unit: the page has no analysis scope.
    filter_backends = []

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return SCFControl.objects.none()
        release, _query, controls = search_controls(self.request.query_params)
        if release is None:
            raise ValidationError({"release": gettext("Choose the SCF catalog first.")})
        return controls
