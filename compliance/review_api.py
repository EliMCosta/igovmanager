from collections.abc import Mapping

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_serializer,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import decorators, response, serializers, viewsets
from rest_framework.exceptions import ValidationError

from compliance.api import ComplianceViewSetMixin, _translate_validation
from compliance.archive_api import ProgramArchiveSerializerMixin
from compliance.lifecycle import archived
from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import scoped_findings, scoped_programs
from compliance.services import dispositions, procedures
from core.semver import validate as validate_semver
from core.semver_api import SemVerSerializerMixin


class _NoListDescriptor:
    def __get__(self, instance, owner=None):
        raise AttributeError("list")


class _StrictCharField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class RevisionSerializer(SemVerSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = ControlTestRevision
        fields = [
            "id",
            "test",
            "version",
            "semver",
            "name",
            "objective",
            "procedure",
            "expected_result",
            "state",
            "author",
            "reviewer",
            "approved_at",
            "approval_context",
            "notes",
        ]
        read_only_fields = fields


class ProcedureRevisionDraftInputSerializer(serializers.Serializer):
    test = serializers.UUIDField()
    semver = _StrictCharField(max_length=80, required=False, allow_blank=True, trim_whitespace=False)
    name = _StrictCharField(max_length=240, required=False, trim_whitespace=False)
    objective = _StrictCharField(required=False, trim_whitespace=False)
    procedure = _StrictCharField(required=False, trim_whitespace=False)
    expected_result = _StrictCharField(required=False, trim_whitespace=False)

    def validate_semver(self, value: str) -> str:
        if value != "":
            try:
                validate_semver(value)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.messages) from exc
        return value


class ProcedureRevisionSubmitInputSerializer(serializers.Serializer):
    reviewer = serializers.IntegerField(min_value=1)


class ProcedureRevisionReviewInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=["APPROVED", "RETURNED"])
    notes = _StrictCharField(required=False, allow_blank=True, default="", trim_whitespace=False)


@extend_schema_serializer(component_name="FindingDispositionInput")
class FindingDispositionInputSerializer(serializers.Serializer):
    severity = serializers.ChoiceField(choices=["LOW", "MEDIUM", "HIGH", "CRITICAL"], required=False)
    decision = serializers.ChoiceField(choices=["CORRECT", "REPLAN", "KEEP"])
    rationale = _StrictCharField(trim_whitespace=False)
    title = _StrictCharField(required=False, allow_blank=True, trim_whitespace=False)
    description = _StrictCharField(required=False, allow_blank=True, trim_whitespace=False)
    action = serializers.UUIDField(required=False, allow_null=True)
    owner = serializers.IntegerField(required=False, allow_null=True)
    due_date = serializers.DateField(required=False, allow_null=True)


def _require_mapping_payload(data, allowed_fields=None):
    if not isinstance(data, Mapping):
        raise ValidationError(gettext("Invalid payload."))
    if allowed_fields is not None:
        unknown = set(data) - set(allowed_fields)
        if unknown:
            raise ValidationError(gettext("Fields of procedure unknown."))
    return data


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("test", OpenApiTypes.UUID)]))
class ProcedureRevisionViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = RevisionSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ControlTestRevision.objects.none()
        queryset = ControlTestRevision.objects.filter(
            test__program_control__baseline__program__in=scoped_programs(self.request.user)
        )
        if self.request.query_params.get("test"):
            queryset = queryset.filter(
                test_id=serializers.UUIDField().run_validation(self.request.query_params["test"])
            )
        return queryset

    @extend_schema(request=ProcedureRevisionDraftInputSerializer, responses={201: RevisionSerializer})
    @decorators.action(detail=False, methods=["post"])
    def draft(self, request):
        raw = _require_mapping_payload(request.data, {"test", "semver", *procedures.CONTENT})
        serializer = ProcedureRevisionDraftInputSerializer(data=raw)
        serializer.is_valid(raise_exception=True)
        payload = dict(serializer.validated_data)
        test = get_object_or_404(
            ControlTest,
            pk=payload.pop("test"),
            program_control__baseline__program__in=scoped_programs(request.user),
        )
        try:
            item = procedures.draft_revision(test, request.user, **payload)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return response.Response(self.get_serializer(item).data, status=201)

    @extend_schema(request=ProcedureRevisionSubmitInputSerializer, responses=RevisionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        raw = _require_mapping_payload(request.data, {"reviewer"})
        serializer = ProcedureRevisionSubmitInputSerializer(data=raw)
        if not serializer.is_valid():
            raise ValidationError({"reviewer": gettext("Select the reviewer.")})
        reviewer = get_object_or_404(get_user_model(), pk=serializer.validated_data["reviewer"])
        try:
            item = procedures.submit_revision(self.get_object(), request.user, reviewer)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return response.Response(self.get_serializer(item).data)

    @extend_schema(request=ProcedureRevisionReviewInputSerializer, responses=RevisionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        raw = _require_mapping_payload(request.data, {"outcome", "notes"})
        serializer = ProcedureRevisionReviewInputSerializer(data=raw)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        try:
            item = procedures.review_revision(
                self.get_object(),
                request.user,
                approve=payload["outcome"] == "APPROVED",
                notes=payload["notes"],
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return response.Response(self.get_serializer(item).data)


@extend_schema(parameters=[OpenApiParameter("id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
class FindingDispositionViewSet(ComplianceViewSetMixin, viewsets.ViewSet):
    list = _NoListDescriptor()

    @extend_schema(
        responses=inline_serializer(
            "FindingDisposition",
            fields={
                "decision": serializers.ChoiceField(choices=["PENDING", "CORRECT", "REPLAN", "KEEP"]),
                "rationale": serializers.CharField(allow_blank=True),
                "program_archived": serializers.BooleanField(read_only=True),
            },
        )
    )
    def retrieve(self, request, pk=None, **kwargs):
        finding = get_object_or_404(scoped_findings(request.user), pk=pk)
        item = getattr(finding, "disposition", None)
        return response.Response(
            {
                "decision": item.decision if item else "PENDING",
                "rationale": item.rationale if item else "",
                "program_archived": archived(finding),
            }
        )

    @extend_schema(
        request=FindingDispositionInputSerializer,
        responses=inline_serializer(
            "FindingDispositionResult",
            fields={
                "decision": serializers.ChoiceField(choices=["CORRECT", "REPLAN", "KEEP"]),
                "action": serializers.UUIDField(allow_null=True),
                "baseline": serializers.UUIDField(allow_null=True),
            },
        ),
    )
    @decorators.action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        from compliance.review_views import DispositionForm
        from core.module_access import require_modules

        finding = get_object_or_404(scoped_findings(request.user), pk=pk)
        raw = _require_mapping_payload(request.data)
        serializer = FindingDispositionInputSerializer(data=raw)
        serializer.is_valid(raise_exception=True)
        form = DispositionForm(raw, actor=request.user, finding=finding)
        # Older API clients may omit the new field; an unclassified finding
        # remains pending in every follow-up projection until classified.
        form.fields["severity"].required = False
        if not form.is_valid():
            raise ValidationError(form.errors)
        form.cleaned_data["severity"] = form.cleaned_data["severity"] or None
        if form.cleaned_data["decision"] == "REPLAN":
            require_modules(request, "compliance-programs")
        try:
            item = dispositions.decide_disposition(finding, request.user, **form.cleaned_data)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return response.Response(
            {"decision": item.decision, "action": item.action_id, "baseline": item.baseline_id}
        )
