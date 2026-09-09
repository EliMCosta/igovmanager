from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from rest_framework import decorators, response, serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated

from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import scoped_findings, scoped_programs
from compliance.services import dispositions, procedures


class RevisionSerializer(serializers.ModelSerializer):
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
            "notes",
        ]
        read_only_fields = fields


class ProcedureRevisionViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = RevisionSerializer

    def get_queryset(self):
        queryset = ControlTestRevision.objects.filter(
            test__program_control__baseline__program__in=scoped_programs(self.request.user)
        )
        if self.request.query_params.get("test"):
            queryset = queryset.filter(test_id=serializers.UUIDField().run_validation(self.request.query_params["test"]))
        return queryset

    @decorators.action(detail=False, methods=["post"])
    def rascunho(self, request):
        test = get_object_or_404(
            ControlTest,
            pk=request.data.get("test"),
            program_control__baseline__program__in=scoped_programs(request.user),
        )
        unknown = set(request.data) - {"test", *procedures.CONTENT}
        if unknown:
            raise ValidationError("Campos de procedimento desconhecidos.")
        try:
            item = procedures.draft_revision(
                test, request.user, **{k: v for k, v in request.data.items() if k != "test"}
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data, status=201)

    @decorators.action(detail=True, methods=["post"])
    def submeter(self, request, pk=None):
        reviewer = get_object_or_404(get_user_model(), pk=request.data.get("reviewer"))
        try:
            item = procedures.submit_revision(self.get_object(), request.user, reviewer)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def revisar(self, request, pk=None):
        if request.data.get("outcome") not in {"APPROVED", "RETURNED"}:
            raise ValidationError("Resultado inválido.")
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


class FindingDispositionViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def retrieve(self, request, pk=None):
        finding = get_object_or_404(scoped_findings(request.user), pk=pk)
        item = getattr(finding, "disposition", None)
        return response.Response(
            {"decision": item.decision if item else "PENDING", "rationale": item.rationale if item else ""}
        )

    @decorators.action(detail=True, methods=["post"])
    def decidir(self, request, pk=None):
        from compliance.review_views import DispositionForm

        finding = get_object_or_404(scoped_findings(request.user), pk=pk)
        form = DispositionForm(request.data, actor=request.user, finding=finding)
        if not form.is_valid():
            raise ValidationError(form.errors)
        try:
            item = dispositions.decide_disposition(finding, request.user, **form.cleaned_data)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return response.Response(
            {"decision": item.decision, "action": item.action_id, "baseline": item.baseline_id}
        )
