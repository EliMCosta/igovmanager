from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    ControlTest,
    EvidenceArtifact,
    FindingStatus,
    ProgramControl,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
    SCFReferenceSource,
    TestExecution,
)
from compliance.permissions import (
    ComplianceAccessPermission,
    can_download_evidence,
    can_import_catalog,
    can_manage_program,
    can_review_program,
    can_view_program,
    scoped_assessments,
    scoped_evidence,
    scoped_programs,
)
from compliance.serializers import (
    AssessmentSerializer,
    BaselineRequirementSerializer,
    BaselineSerializer,
    CampaignSerializer,
    CatalogImportSerializer,
    CatalogReleaseSerializer,
    CatalogUploadSerializer,
    ControlResponsibilitySerializer,
    ControlSerializer,
    ControlTestSerializer,
    DirectControlSerializer,
    DomainSerializer,
    EvidenceSerializer,
    ExceptionSerializer,
    FindingSerializer,
    FindingTransitionSerializer,
    ProgramControlSerializer,
    ProgramSerializer,
    ReferenceSourceSerializer,
    ReportSerializer,
    ReviewSerializer,
    TestExecutionSerializer,
)
from compliance.services.catalog import create_catalog_import
from compliance.services.evidence import create_evidence, delete_evidence
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    baseline_diff,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    move_finding,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.models import BackgroundJob, Role
from core.permissions import has_role


def _translate_validation(exc):
    if hasattr(exc, "message_dict"):
        raise ValidationError(exc.message_dict) from exc
    raise ValidationError(exc.messages) from exc


class ComplianceViewSetMixin:
    permission_classes = [ComplianceAccessPermission]


class CatalogReleaseViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFCatalogRelease.objects.all()
    serializer_class = CatalogReleaseSerializer


class DomainViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFDomain.objects.all()
    serializer_class = DomainSerializer

    def get_queryset(self):
        queryset = SCFDomain.objects.select_related("release")
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=release)
        return queryset


class ControlViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFControl.objects.all()
    serializer_class = ControlSerializer

    def get_queryset(self):
        queryset = SCFControl.objects.select_related("domain", "parent", "release").prefetch_related(
            "reference_mappings__reference__source",
            "evidence_requests",
            "risk_references",
            "threat_references",
        )
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=release)
        if domain := self.request.query_params.get("domain"):
            queryset = queryset.filter(domain__code=domain)
        if query := self.request.query_params.get("q"):
            queryset = queryset.filter(Q(code__icontains=query) | Q(title__icontains=query))
        return queryset


class ReferenceSourceViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFReferenceSource.objects.all()
    serializer_class = ReferenceSourceSerializer

    def get_queryset(self):
        queryset = SCFReferenceSource.objects.all()
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=release)
        return queryset


class ProgramViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    queryset = ComplianceProgram.objects.all()
    serializer_class = ProgramSerializer

    def get_queryset(self):
        return scoped_programs(self.request.user)

    def perform_create(self, serializer):
        unit = serializer.validated_data.get("unit")
        unit_id = str(unit.pk) if unit else ""
        if not has_role(self.request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=unit_id):
            raise PermissionDenied
        item = ComplianceProgram(**serializer.validated_data)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_update(self, serializer):
        if not can_manage_program(self.request.user, self.get_object()):
            raise PermissionDenied
        item = serializer.instance
        for field, value in serializer.validated_data.items():
            if field not in {"services", "processes", "contracts"}:
                setattr(item, field, value)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_destroy(self, instance):
        if not can_manage_program(self.request.user, instance):
            raise PermissionDenied
        instance.delete()

    @action(detail=True, methods=["post"])
    def adotar(self, request, pk=None):
        program = self.get_object()
        if not can_manage_program(request.user, program):
            raise PermissionDenied
        release_id = request.data.get("release")
        if not release_id:
            raise ValidationError({"release": "Informe a versão SCF."})
        release = get_object_or_404(SCFCatalogRelease, pk=release_id)
        parent = None
        if request.data.get("parent_revision"):
            parent = get_object_or_404(BaselineRevision, pk=request.data["parent_revision"])
        try:
            baseline, warnings = create_next_baseline(
                program, release, request.user, parent_revision=parent, notes=request.data.get("notes", "")
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(
            {
                "baseline": BaselineSerializer(baseline).data,
                "diff": baseline_diff(baseline),
                "warnings": warnings,
            },
            status=status.HTTP_201_CREATED,
        )


class BaselineViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = BaselineRevision.objects.all()
    serializer_class = BaselineSerializer

    def get_queryset(self):
        return BaselineRevision.objects.filter(program__in=scoped_programs(self.request.user)).select_related(
            "program", "release", "parent_revision"
        )

    @action(detail=True, methods=["post"])
    def ativar(self, request, pk=None):
        baseline = self.get_object()
        if not can_manage_program(request.user, baseline.program):
            raise PermissionDenied
        try:
            baseline = activate_baseline(baseline, request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(baseline).data)


class DraftRelatedViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    baseline_field = "baseline"

    def _baseline(self, validated_data=None):
        if validated_data:
            return validated_data[self.baseline_field]
        return getattr(self.get_object(), self.baseline_field)

    def _ensure_draft(self, baseline):
        if not can_manage_program(self.request.user, baseline.program):
            raise PermissionDenied
        if baseline.state != BaselineState.DRAFT:
            raise ValidationError("O baseline ativo é imutável.")

    def perform_create(self, serializer):
        baseline = self._baseline(serializer.validated_data)
        self._ensure_draft(baseline)
        with transaction.atomic():
            values = dict(serializer.validated_data)
            instance = serializer.Meta.model(**values)
            try:
                instance.full_clean()
            except DjangoValidationError as exc:
                _translate_validation(exc)
            serializer.save()
            rebuild_baseline_controls(baseline)

    def perform_update(self, serializer):
        baseline = self._baseline()
        self._ensure_draft(baseline)
        requested_baseline = serializer.validated_data.get("baseline")
        if requested_baseline and requested_baseline.pk != baseline.pk:
            raise ValidationError({"baseline": "Um componente não pode ser movido entre baselines."})
        with transaction.atomic():
            serializer.save()
            rebuild_baseline_controls(baseline)

    def perform_destroy(self, instance):
        baseline = getattr(instance, self.baseline_field)
        self._ensure_draft(baseline)
        with transaction.atomic():
            instance.delete()
            rebuild_baseline_controls(baseline)


class BaselineRequirementViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    queryset = BaselineRequirementSnapshot.objects.all()
    serializer_class = BaselineRequirementSerializer

    def get_queryset(self):
        return BaselineRequirementSnapshot.objects.filter(
            baseline__program__in=scoped_programs(self.request.user)
        ).select_related("baseline__program", "source_revision")

    def perform_create(self, serializer):
        data = serializer.validated_data
        baseline = data["baseline"]
        if not can_manage_program(self.request.user, baseline.program):
            raise PermissionDenied
        try:
            self.instance = add_normative_requirement(
                baseline,
                data["source_revision"],
                classification=data["classification"],
                rationale=data.get("rationale", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(self.get_serializer(self.instance).data, status=status.HTTP_201_CREATED)

    def perform_destroy(self, instance):
        if not can_manage_program(self.request.user, instance.baseline.program):
            raise PermissionDenied
        if instance.baseline.state != BaselineState.DRAFT:
            raise ValidationError("O baseline ativo é imutável.")
        baseline = instance.baseline
        with transaction.atomic():
            instance.delete()
            rebuild_baseline_controls(baseline)


class DirectControlViewSet(DraftRelatedViewSet):
    queryset = BaselineDirectControl.objects.all()
    serializer_class = DirectControlSerializer

    def get_queryset(self):
        return BaselineDirectControl.objects.filter(
            baseline__program__in=scoped_programs(self.request.user)
        ).select_related("baseline__program", "control")


class ProgramControlViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ProgramControl.objects.all()
    serializer_class = ProgramControlSerializer

    def get_queryset(self):
        return (
            ProgramControl.objects.filter(baseline__program__in=scoped_programs(self.request.user))
            .select_related("baseline__program", "control", "owner")
            .prefetch_related("responsibilities__user")
        )

    def perform_update(self, serializer):
        item = self.get_object()
        if not can_manage_program(self.request.user, item.baseline.program):
            raise PermissionDenied
        if item.baseline.state != BaselineState.DRAFT:
            raise ValidationError("O baseline ativo é imutável.")
        for field, value in serializer.validated_data.items():
            if field not in {"services", "processes", "contracts"}:
                setattr(item, field, value)
        try:
            item.full_clean(exclude=["services", "processes", "contracts"])
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()


class ControlResponsibilityViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    queryset = ControlResponsibility.objects.all()
    serializer_class = ControlResponsibilitySerializer

    def get_queryset(self):
        return ControlResponsibility.objects.filter(
            program_control__baseline__program__in=scoped_programs(self.request.user)
        ).select_related("program_control__baseline__program", "user")

    def _ensure_manageable(self, program_control):
        if not can_manage_program(self.request.user, program_control.baseline.program):
            raise PermissionDenied
        if program_control.baseline.state != BaselineState.DRAFT:
            raise ValidationError("A matriz RASCI de um baseline ativo é imutável.")

    def perform_create(self, serializer):
        control = serializer.validated_data["program_control"]
        self._ensure_manageable(control)
        item = ControlResponsibility(**serializer.validated_data)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_update(self, serializer):
        item = self.get_object()
        self._ensure_manageable(item.program_control)
        target = serializer.validated_data.get("program_control", item.program_control)
        if target.pk != item.program_control_id:
            raise ValidationError({"program_control": "A atribuição não pode mudar de controle."})
        for field, value in serializer.validated_data.items():
            setattr(item, field, value)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_manageable(instance.program_control)
        if instance.responsibility == "R" and instance.user_id == instance.program_control.owner_id:
            raise ValidationError("O responsável operacional deve permanecer com o papel R.")
        instance.delete()


class TestViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ControlTest.objects.all()
    serializer_class = ControlTestSerializer

    def get_queryset(self):
        return ControlTest.objects.filter(
            program_control__baseline__program__in=scoped_programs(self.request.user)
        ).select_related("program_control__baseline__program")

    def perform_create(self, serializer):
        program = serializer.validated_data["program_control"].baseline.program
        if not can_manage_program(self.request.user, program):
            raise PermissionDenied
        serializer.save()

    def perform_update(self, serializer):
        item = self.get_object()
        if not can_manage_program(self.request.user, item.program_control.baseline.program):
            raise PermissionDenied
        target = serializer.validated_data.get("program_control")
        if target and target.pk != item.program_control_id:
            raise ValidationError({"program_control": "Um teste não pode ser movido para outro controle."})
        serializer.save()


class CampaignViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = AssessmentCampaign.objects.all()
    serializer_class = CampaignSerializer

    def get_queryset(self):
        return AssessmentCampaign.objects.filter(
            program__in=scoped_programs(self.request.user)
        ).select_related("program", "baseline")

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        program = serializer.validated_data["program"]
        if not can_manage_program(request.user, program):
            raise PermissionDenied
        try:
            campaign = start_campaign(
                program=program,
                name=serializer.validated_data["name"],
                starts_on=serializer.validated_data["starts_on"],
                due_date=serializer.validated_data["due_date"],
                actor=request.user,
                controls=serializer.validated_data.get("controls"),
                reviewer=serializer.validated_data.get("reviewer"),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(campaign).data, status=status.HTTP_201_CREATED)


class AssessmentViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ControlAssessment.objects.all()
    serializer_class = AssessmentSerializer

    def get_queryset(self):
        return scoped_assessments(self.request.user)

    def perform_update(self, serializer):
        assessment = self.get_object()
        if assessment.executor_id != self.request.user.pk or assessment.state in {
            AssessmentState.SUBMITTED,
            AssessmentState.APPROVED,
        }:
            raise PermissionDenied
        serializer.save(state=AssessmentState.IN_PROGRESS)

    @action(detail=True, methods=["post"])
    def submeter(self, request, pk=None):
        try:
            item = submit_assessment(self.get_object(), request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    def _review(self, request, approve):
        item = self.get_object()
        if not can_review_program(request.user, item.campaign.program):
            raise PermissionDenied
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            if approve:
                item = approve_assessment(item, request.user, serializer.validated_data.get("notes", ""))
            else:
                notes = serializer.validated_data.get("notes", "")
                if not notes:
                    raise ValidationError({"notes": "Informe o motivo da devolução."})
                item = return_assessment(item, request.user, notes)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def aprovar(self, request, pk=None):
        return self._review(request, True)

    @action(detail=True, methods=["post"])
    def devolver(self, request, pk=None):
        return self._review(request, False)


class TestExecutionViewSet(
    ComplianceViewSetMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    queryset = TestExecution.objects.all()
    serializer_class = TestExecutionSerializer

    def get_queryset(self):
        return TestExecution.objects.filter(
            assessment__in=scoped_assessments(self.request.user)
        ).select_related("assessment")

    def perform_update(self, serializer):
        item = self.get_object()
        if item.assessment.executor_id != self.request.user.pk or item.assessment.state in {
            AssessmentState.SUBMITTED,
            AssessmentState.APPROVED,
        }:
            raise PermissionDenied
        serializer.save()


class EvidenceViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    queryset = EvidenceArtifact.objects.all()
    serializer_class = EvidenceSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return scoped_evidence(self.request.user)

    def perform_create(self, serializer):
        assessment = serializer.validated_data["assessment"]
        if assessment.executor_id != self.request.user.pk or assessment.state not in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }:
            raise PermissionDenied
        try:
            item = create_evidence(
                actor=self.request.user,
                program=assessment.campaign.program,
                assessment=assessment,
                title=serializer.validated_data["title"],
                description=serializer.validated_data.get("description", ""),
                upload=serializer.validated_data.get("file"),
                url=serializer.validated_data.get("url", ""),
                erl_code=serializer.validated_data.get("erl_code", ""),
                shared=serializer.validated_data.get("shared_with_descendants", False),
                test_execution=serializer.validated_data.get("test_execution"),
                supersedes=serializer.validated_data.get("supersedes"),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.instance = item

    def perform_destroy(self, instance):
        if not instance.assessment_id or instance.assessment.executor_id != self.request.user.pk:
            raise PermissionDenied
        try:
            delete_evidence(actor=self.request.user, evidence=instance)
        except DjangoValidationError as exc:
            _translate_validation(exc)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        evidence = get_object_or_404(
            EvidenceArtifact.objects.select_related(
                "program", "assessment__executor", "assessment__reviewer"
            ),
            pk=pk,
        )
        if not can_download_evidence(request.user, evidence) or not evidence.file:
            raise PermissionDenied
        response = FileResponse(
            evidence.file.open("rb"),
            content_type=evidence.mime_type or "application/octet-stream",
        )
        response["Content-Disposition"] = content_disposition_header(True, evidence.original_name)
        response["X-Content-Type-Options"] = "nosniff"
        return response


class FindingViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ComplianceFinding.objects.all()
    serializer_class = FindingSerializer

    def get_queryset(self):
        return ComplianceFinding.objects.filter(
            assessment__campaign__program__in=scoped_programs(self.request.user)
        ).select_related("assessment__campaign__program")

    def perform_update(self, serializer):
        item = self.get_object()
        if not can_manage_program(self.request.user, item.assessment.campaign.program):
            raise PermissionDenied
        risks = serializer.validated_data.get("risks")
        unit_id = item.assessment.campaign.program.unit_id
        if unit_id is not None and risks is not None and any(risk.unit_id != unit_id for risk in risks):
            raise ValidationError({"risks": "Os riscos devem pertencer ao mesmo escopo do programa."})
        serializer.save()

    def _transition(self, request, target):
        item = self.get_object()
        program = item.assessment.campaign.program
        if target == FindingStatus.CLOSED:
            if not can_review_program(request.user, program):
                raise PermissionDenied
        elif not can_manage_program(request.user, program):
            raise PermissionDenied
        serializer = FindingTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = move_finding(item, request.user, target, notes=serializer.validated_data.get("notes", ""))
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def verificar(self, request, pk=None):
        return self._transition(request, FindingStatus.VERIFYING)

    @action(detail=True, methods=["post"])
    def encerrar(self, request, pk=None):
        return self._transition(request, FindingStatus.CLOSED)


class ExceptionViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ControlException.objects.all()
    serializer_class = ExceptionSerializer

    def get_queryset(self):
        return ControlException.objects.filter(
            program_control__baseline__program__in=scoped_programs(self.request.user)
        ).select_related("program_control__baseline__program")

    def perform_create(self, serializer):
        item = serializer.validated_data["program_control"]
        if not can_manage_program(self.request.user, item.baseline.program):
            raise PermissionDenied
        exception = ControlException(**serializer.validated_data, requested_by=self.request.user)
        try:
            exception.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save(requested_by=self.request.user)

    def _decide(self, request, approve):
        if not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=""):
            raise PermissionDenied
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = decide_exception(
                self.get_object(),
                request.user,
                approve=approve,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def aprovar(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def rejeitar(self, request, pk=None):
        return self._decide(request, False)


class ReportViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ComplianceReport.objects.all()
    serializer_class = ReportSerializer

    def get_queryset(self):
        return ComplianceReport.objects.filter(program__in=scoped_programs(self.request.user)).select_related(
            "program", "campaign"
        )

    def perform_create(self, serializer):
        program = serializer.validated_data["program"]
        if not can_view_program(self.request.user, program):
            raise PermissionDenied
        campaign = serializer.validated_data.get("campaign")
        if campaign and campaign.program_id != program.pk:
            raise ValidationError({"campaign": "A campanha deve pertencer ao programa."})
        if not campaign and not program.current_baseline_id:
            raise ValidationError("O programa precisa possuir um baseline ativo para gerar relatório.")
        report = serializer.save(requested_by=self.request.user)
        BackgroundJob.enqueue(
            "compliance.report.generate",
            {"report_id": str(report.pk)},
            unique_key=f"compliance-report:{report.pk}",
        )

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        report = self.get_object()
        if report.status != "READY" or not report.file:
            raise ValidationError("O relatório ainda não está disponível.")
        content_type = "application/pdf" if report.format == "PDF" else "text/csv; charset=utf-8"
        response = FileResponse(report.file.open("rb"), content_type=content_type)
        response["Content-Disposition"] = content_disposition_header(True, report.filename)
        response["X-Content-Type-Options"] = "nosniff"
        return response


class CatalogImportViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = CatalogImportSerializer
    queryset = SCFCatalogImport.objects.all()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not can_import_catalog(request.user):
            raise PermissionDenied

    @action(detail=False, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def upload(self, request):
        serializer = CatalogUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        upload = serializer.validated_data["file"]
        if upload.size > 20 * 1024 * 1024:
            raise ValidationError({"file": "O CSV excede o limite de 20 MiB."})
        if not upload.name.casefold().endswith(".csv"):
            raise ValidationError({"file": "Selecione um arquivo CSV."})
        try:
            batch = create_catalog_import(upload.read(), upload.name, request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        BackgroundJob.enqueue(
            "compliance.catalog.validate",
            {"batch_id": str(batch.pk)},
            unique_key=f"compliance-catalog-validate:{batch.pk}",
        )
        return Response(self.get_serializer(batch).data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["post"])
    def confirmar(self, request, pk=None):
        batch = self.get_object()
        if batch.status != CatalogImportStatus.VALIDATED:
            raise ValidationError("A importação ainda não está validada.")
        job, _ = BackgroundJob.enqueue(
            "compliance.catalog.import",
            {"batch_id": str(batch.pk)},
            unique_key=f"compliance-catalog-import:{batch.pk}",
        )
        return Response({"job_id": str(job.pk)}, status=status.HTTP_202_ACCEPTED)
