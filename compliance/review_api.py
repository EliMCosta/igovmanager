from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view, inline_serializer
from rest_framework import decorators, response, serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated

from compliance.archive_api import ProgramArchiveAPIMixin, ProgramArchiveSerializerMixin
from compliance.lifecycle import archived
from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import scoped_findings, scoped_programs
from compliance.services import dispositions, procedures


class RevisionSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = ControlTestRevision
        fields = [
            "id",
            "test",
            "version",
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


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("test", OpenApiTypes.UUID)]))
class ProcedureRevisionViewSet(ProgramArchiveAPIMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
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

    @decorators.action(detail=False, methods=["post"])
    def draft(self, request):
        test = get_object_or_404(
            ControlTest,
            pk=request.data.get("test"),
            program_control__baseline__program__in=scoped_programs(request.user),
        )
        unknown = set(request.data) - {"test", *procedures.CONTENT}
        if unknown:
            raise ValidationError(gettext("Fields of procedure unknown."))
        try:
            item = procedures.draft_revision(
                test, request.user, **{k: v for k, v in request.data.items() if k != "test"}
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data, status=201)

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            reviewer = get_object_or_404(get_user_model(), pk=request.data.get("reviewer"))
        except (TypeError, ValueError) as exc:  # not a user id at all
            raise ValidationError({"reviewer": gettext("Select the reviewer.")}) from exc
        try:
            item = procedures.submit_revision(self.get_object(), request.user, reviewer)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        if request.data.get("outcome") not in {"APPROVED", "RETURNED"}:
            raise ValidationError(gettext("Invalid result."))
        try:
            item = procedures.review_revision(
                self.get_object(),
                request.user,
                approve=request.data["outcome"] == "APPROVED",
                notes=request.data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)


@extend_schema(parameters=[OpenApiParameter("id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
class FindingDispositionViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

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
        request=inline_serializer(
            "FindingDispositionInput",
            fields={
                "decision": serializers.ChoiceField(choices=["CORRECT", "REPLAN", "KEEP"]),
                "rationale": serializers.CharField(),
                "title": serializers.CharField(required=False, allow_blank=True),
                "action": serializers.UUIDField(required=False, allow_null=True),
                "owner": serializers.IntegerField(required=False, allow_null=True),
                "due_date": serializers.DateField(required=False, allow_null=True),
            },
        ),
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
        form = DispositionForm(request.data, actor=request.user, finding=finding)
        if not form.is_valid():
            raise ValidationError(form.errors)
        if form.cleaned_data["decision"] == "REPLAN":
            require_modules(request, "compliance-programs")
        try:
            item = dispositions.decide_disposition(finding, request.user, **form.cleaned_data)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(
            {"decision": item.decision, "action": item.action_id, "baseline": item.baseline_id}
        )
