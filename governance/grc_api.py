from collections.abc import Mapping

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, response, serializers, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.permissions import IsAuthenticated

from core.api import navigation_read
from core.semver_api import SemVerSerializerMixin
from governance import grc_views
from governance.api import _request_reviewer_id
from governance.models import (
    GRCReport,
    GRCReportProfile,
    RiskManagementProgram,
    RiskTreatmentReferral,
)
from governance.serializers import ValidatedModelSerializer
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks


class StrictSerializer(SemVerSerializerMixin, serializers.ModelSerializer):
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = set(data) - {k for k, f in self.fields.items() if not f.read_only}
            if unknown:
                raise ValidationError({key: gettext("Unknown field or read only.") for key in unknown})
        return super().to_internal_value(data)


class RiskProgramSerializer(StrictSerializer):
    class Meta:
        model = RiskManagementProgram
        fields = ["id", "code", "name"]
        read_only_fields = fields


class RiskProgramViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [navigation_read("risk-program")]
    serializer_class = RiskProgramSerializer
    queryset = RiskManagementProgram.objects.order_by("code", "pk")

    @decorators.action(detail=True, methods=["get"])
    def risks(self, request, pk=None):
        from governance.serializers import GovernanceRiskSerializer

        rows = risks.visible_risks(request.user).filter(program=self.get_object())
        return response.Response(GovernanceRiskSerializer(rows, many=True, context={"request": request}).data)

    @decorators.action(detail=True, methods=["post"])
    def include(self, request, pk=None):
        self.get_object()
        risk_pk = serializers.UUIDField().to_internal_value(request.data.get("risk"))
        risk = get_object_or_404(risks.visible_risks(request.user), pk=risk_pk)
        if not risks.central_manager(request.user):
            raise PermissionDenied
        item = risks.institutionalize(risk, request.user)
        return response.Response(
            {
                "risk": str(item.pk),
                "institutional_id": item.institutional_id,
                "enterprise_matrix": item.enterprise_matrix,
            }
        )


class ReferralSerializer(StrictSerializer):
    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated and "risk" in fields:
            fields["risk"].queryset = risks.visible_risks(request.user)
        return fields

    class Meta:
        model = RiskTreatmentReferral
        fields = [
            "id",
            "risk",
            "authority",
            "reference",
            "sent_on",
            "expected_on",
            "sent_document",
            "outcome",
            "decided_on",
            "notes",
        ]
        read_only_fields = ["id", "outcome", "decided_on", "notes"]
        extra_kwargs = {"sent_document": {"write_only": True}}


class RiskReferralViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = ReferralSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return RiskTreatmentReferral.objects.none()
        from governance.services.risks import can_manage_risk

        return (
            RiskTreatmentReferral.objects.filter(risk__in=risks.visible_risks(self.request.user))
            .filter(
                risk_id__in=[
                    r.pk
                    for r in risks.visible_risks(self.request.user)
                    if can_manage_risk(self.request.user, r)
                ]
            )
            .order_by("-sent_on", "-created_at", "pk")
        )

    def perform_create(self, serializer):
        values = dict(serializer.validated_data)
        risk = get_object_or_404(risks.visible_risks(self.request.user), pk=values.pop("risk").pk)
        risks._ensure_risk_manager(self.request.user, risk)
        try:
            serializer.instance = risks.send_treatment(risk, self.request.user, **values)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        from governance.grc_forms import ReturnForm

        form = ReturnForm(request.data, request.FILES)
        if not form.is_valid():
            raise ValidationError(form.errors)
        try:
            item = risks.return_treatment(self.get_object(), request.user, **form.cleaned_data)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["get"])
    def document(self, request, pk=None):
        return grc_views.referral_download(request._request, self.get_object().pk)


class GRCReportSerializer(StrictSerializer, ValidatedModelSerializer):
    class Meta:
        model = GRCReport
        fields = [
            "semver",
            "version_series",
            "id",
            "program",
            "unit",
            "profile",
            "kind",
            "cadence",
            "period_start",
            "period_end",
            "as_of",
            "due_date",
            "recipients",
            "columns",
            "filters",
            "layout",
            "state",
            "created_by",
            "reviewer",
            "review_notes",
            "version",
            "predecessor",
            "generation_state",
            "error",
            "content_hash",
        ]
        read_only_fields = [
            "version_series",
            "id",
            "state",
            "created_by",
            "reviewer",
            "review_notes",
            "version",
            "predecessor",
            "generation_state",
            "error",
            "content_hash",
        ]

    def validate(self, attrs):
        user = self.context["request"].user
        obj = GRCReport(created_by=user) if not self.instance else GRCReport.objects.get(pk=self.instance.pk)
        for k, v in attrs.items():
            setattr(obj, k, v)
        if not reports.can_report(user, kind=obj.kind, unit_id=obj.unit_id):
            raise PermissionDenied
        try:
            reports.validate_parameters(obj)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        if obj.profile_id and (
            obj.profile.kind != obj.kind
            or obj.profile.program_id != obj.program_id
            or obj.profile.unit_id != obj.unit_id
        ):
            raise ValidationError(gettext("Model out of scope."))
        if (
            obj.profile_id is not None
            and obj.period_start is not None
            and GRCReport.objects.filter(
                profile_id=obj.profile_id,
                period_start=obj.period_start,
                version=obj.version,
            )
            .exclude(pk=obj.pk)
            .exists()
        ):
            raise ValidationError(gettext("A scheduled report already exists for this profile and period."))
        try:
            obj.full_clean(validate_unique=False)
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages) from exc
        return attrs


class ReportFileNegotiation(DefaultContentNegotiation):
    """The file action's format selects a download, not a DRF response renderer."""

    def filter_renderers(self, renderers, format):
        if format in {"PDF", "CSV"}:
            return renderers
        return super().filter_renderers(renderers, format)


class GRCReportViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = GRCReportSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return GRCReport.objects.none()
        return reports.accessible_reports(
            self.request.user, read=self.action in {"list", "retrieve", "preview", "file"}
        ).order_by("-period_end", "-created_at", "pk")

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        if (
            serializer.instance.state not in {"DRAFT", "RETURNED"}
            or serializer.instance.created_by_id != self.request.user.pk
        ):
            raise PermissionDenied
        serializer.save()

    @extend_schema(parameters=[OpenApiParameter("kind", str, description="Report kind; RISKS by default")])
    @decorators.action(detail=False, methods=["get"])
    def columns(self, request):
        try:
            return response.Response(reports.columns_for(request.query_params.get("kind", "RISKS")))
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc

    @decorators.action(detail=True, methods=["get"])
    def preview(self, request, pk=None):
        item = self.get_object()
        try:
            data = item.snapshot if item.state in {"REVIEW", "VALIDATED"} else reports.build_snapshot(item)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(reports.rendered(data))

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        reviewer = get_object_or_404(get_user_model(), pk=_request_reviewer_id(request))
        try:
            item = reports.submit_report(self.get_object(), request.user, reviewer)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        if request.data.get("outcome") not in {"VALIDATED", "RETURNED"}:
            raise ValidationError(gettext("Select VALIDATED or RETURNED."))
        try:
            item = reports.review_report(
                self.get_object(),
                request.user,
                approve=request.data["outcome"] == "VALIDATED",
                notes=request.data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="new-version")
    def new_version(self, request, pk=None):
        try:
            from core.semver_api import require_semver

            item = reports.revise_report(self.get_object(), request.user, semver=require_semver(request.data))
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data, status=201)

    @extend_schema(parameters=[OpenApiParameter("format", str, description="PDF by default")])
    @decorators.action(detail=True, methods=["get"], content_negotiation_class=ReportFileNegotiation)
    def file(self, request, pk=None):
        return grc_views.report_download(
            request._request, self.get_object().pk, request.query_params.get("format", "PDF")
        )

    @decorators.action(detail=True, methods=["post"])
    def communication(self, request, pk=None):
        from governance.grc_forms import CorrespondenceForm

        form = CorrespondenceForm(request.data, request.FILES, actor=request.user)
        if not form.is_valid():
            raise ValidationError(form.errors)
        try:
            item = reports.record_correspondence(self.get_object(), request.user, **form.cleaned_data)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response({"id": str(item.pk)}, status=201)


class ProfileSerializer(StrictSerializer):
    class Meta:
        model = GRCReportProfile
        fields = [
            "id",
            "program",
            "unit",
            "kind",
            "name",
            "cadence",
            "recipients",
            "columns",
            "filters",
            "active",
            "owner",
        ]
        read_only_fields = ["id", "owner"]

    def validate(self, attrs):
        values = {
            f: attrs.get(f, getattr(self.instance or GRCReportProfile(), f))
            for f in ("program", "unit", "kind", "cadence", "columns", "filters")
        }
        dummy = GRCReport(**values, period_start=timezone.localdate(), period_end=timezone.localdate())
        try:
            reports.ensure_report_access(self.context["request"].user, dummy)
            reports.validate_parameters(dummy)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return attrs


class GRCReportProfileViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = ProfileSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return GRCReportProfile.objects.none()
        return GRCReportProfile.objects.filter(
            pk__in=[
                p.pk
                for p in GRCReportProfile.objects.all()
                if reports.can_report(self.request.user, kind=p.kind, unit_id=p.unit_id)
            ]
        ).order_by("name", "pk")

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.owner_id != self.request.user.pk:
            raise PermissionDenied
        serializer.save()
