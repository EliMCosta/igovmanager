from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from compliance.archive_api import ProgramArchiveAPIMixin
from compliance.journey_serializers import ProgramJourneySerializer
from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    ControlTest,
    EvidenceArtifact,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineExtension,
    FindingResponse,
    FindingSeverity,
    ProgramControl,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFCatalogTranslationKind,
    SCFControl,
    SCFDomain,
    SCFReferenceSource,
    TestExecution,
)
from compliance.permissions import (
    ComplianceAccessPermission,
    can_download_evidence,
    can_edit_finding,
    can_execute_assessment,
    can_export_program,
    can_handle_diligence,
    can_handle_finding_action,
    can_manage_external_audit,
    can_manage_program,
    can_register_external_report,
    can_review_program,
    can_view_campaign,
    can_view_catalog_imports,
    hidden_campaigns,
    scoped_assessments,
    scoped_campaigns,
    scoped_evidence,
    scoped_external_audit_diligences,
    scoped_external_audit_engagements,
    scoped_findings,
    scoped_programs,
)
from compliance.serializers import (
    AssessmentSerializer,
    AssessmentTestSerializer,
    BaselineRequirementSerializer,
    BaselineSerializer,
    CampaignSerializer,
    CampaignVisibilitySerializer,
    CatalogImportSerializer,
    CatalogReleaseSerializer,
    ControlResponsibilitySerializer,
    ControlSerializer,
    ControlTestSerializer,
    DirectControlSerializer,
    DomainSerializer,
    EvidenceSerializer,
    ExceptionSerializer,
    ExternalAuditDiligenceArtifactSerializer,
    ExternalAuditDiligenceExtensionSerializer,
    ExternalAuditDiligenceResponseSerializer,
    ExternalAuditDiligenceSerializer,
    ExternalAuditEngagementSerializer,
    ExternalAuditReportSerializer,
    ExternalFindingInputSerializer,
    FindingActionSerializer,
    FindingActionTransitionSerializer,
    FindingDeadlineExtensionSerializer,
    FindingResponseInputSerializer,
    FindingResponseSendSerializer,
    FindingResponseSerializer,
    FindingSerializer,
    ProgramControlSerializer,
    ProgramSerializer,
    ReferenceSourceSerializer,
    ReportSerializer,
    ReviewSerializer,
    TestExecutionSerializer,
)
from compliance.services.dashboard import FindingStatus, with_finding_status
from compliance.services.diligences import (
    close_diligence,
    close_external_audit_engagement,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.dispositions import refresh_pending
from compliance.services.evidence import create_action_evidence, create_evidence, delete_evidence
from compliance.services.findings import (
    announce_finding_owner,
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    finding_search_q,
    finding_settled,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    set_finding_risks,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.programs import (
    _validate_link_scope,
    activate_baseline,
    add_normative_requirement,
    archive_program,
    baseline_diff,
    baseline_readiness,
    create_next_baseline,
    discard_baseline,
    rebuild_baseline_controls,
)
from compliance.services.scf_translations import (
    attach_control_translations,
    attach_translations,
    matching_translated_hashes,
)
from compliance.services.workflow import (
    add_assessment_test,
    approve_assessment,
    cancel_campaign,
    decide_exception,
    request_exception,
    return_assessment,
    revoke_exception,
    start_campaign,
    submit_assessment,
)
from core.api import QueryFilter
from core.holder_api import set_value
from core.holder_forms import VISIBILITY_FIELDS
from core.holders import assignee_ref, holds
from core.models import AuditEvent, BackgroundJob, CapabilityCode
from core.permissions import has_action_capability
from core.semver_api import require_semver
from core.visibility import visibility_payload


def _translate_validation(exc):
    if hasattr(exc, "message_dict"):
        raise ValidationError(exc.message_dict) from exc
    raise ValidationError(exc.messages) from exc


class ComplianceViewSetMixin(ProgramArchiveAPIMixin):
    permission_classes = [ComplianceAccessPermission]


class CatalogReleaseViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFCatalogRelease.objects.all()
    serializer_class = CatalogReleaseSerializer


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("release", OpenApiTypes.UUID)]))
class DomainViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFDomain.objects.all()
    serializer_class = DomainSerializer

    def get_queryset(self):
        queryset = SCFDomain.objects.select_related("release")
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=serializers.UUIDField().run_validation(release))
        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            attach_translations(page, SCFCatalogTranslationKind.DOMAIN)
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        items = list(queryset)
        attach_translations(items, SCFCatalogTranslationKind.DOMAIN)
        return Response(self.get_serializer(items, many=True).data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        attach_translations([instance], SCFCatalogTranslationKind.DOMAIN)
        return Response(self.get_serializer(instance).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("release", OpenApiTypes.UUID),
            OpenApiParameter("domain", str),
            OpenApiParameter("q", str, description="Code or title contains"),
        ]
    )
)
class ControlViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFControl.objects.all()
    serializer_class = ControlSerializer

    def get_queryset(self):
        queryset = SCFControl.objects.select_related("domain", "parent", "release").prefetch_related(
            "reference_mappings__reference__source",
            "evidence_requests",
            "risk_references",
            "threat_references",
            "assessment_objectives",
        )
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=serializers.UUIDField().run_validation(release))
        if domain := self.request.query_params.get("domain"):
            queryset = queryset.filter(domain__code=domain)
        if query := self.request.query_params.get("q"):
            matched_hashes = matching_translated_hashes(SCFCatalogTranslationKind.CONTROL, query)
            q_filter = Q(code__icontains=query) | Q(title__icontains=query)
            if matched_hashes:
                q_filter |= Q(translation_hash__in=matched_hashes)
            queryset = queryset.filter(q_filter)
        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            attach_control_translations(page, include_domains=True, include_objectives=True)
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        items = list(queryset)
        attach_control_translations(items, include_domains=True, include_objectives=True)
        return Response(self.get_serializer(items, many=True).data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        attach_control_translations([instance], include_domains=True, include_objectives=True)
        return Response(self.get_serializer(instance).data)


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("release", OpenApiTypes.UUID)]))
class ReferenceSourceViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = SCFReferenceSource.objects.all()
    serializer_class = ReferenceSourceSerializer

    def get_queryset(self):
        queryset = SCFReferenceSource.objects.all()
        if release := self.request.query_params.get("release"):
            queryset = queryset.filter(release_id=serializers.UUIDField().run_validation(release))
        return queryset


class ProgramViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    @extend_schema(responses=ProgramJourneySerializer)
    @action(detail=True, methods=["get"])
    def journey(self, request, pk=None):
        from compliance.services.journey import program_journey

        return Response(program_journey(self.get_object(), request.user))

    queryset = ComplianceProgram.objects.all()
    serializer_class = ProgramSerializer

    def get_queryset(self):
        return scoped_programs(self.request.user)

    def perform_create(self, serializer):
        unit = serializer.validated_data.get("unit")
        unit_id = str(unit.pk) if unit else ""
        if not has_action_capability(
            self.request.user,
            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            "create",
            unit_id=unit_id,
        ):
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
            if field not in {
                "services",
                "products",
                "applications",
                "configuration_items",
                "processes",
                "contracts",
            }:
                set_value(item, field, value)
        if not can_manage_program(self.request.user, item):
            raise PermissionDenied
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_destroy(self, instance):
        if not can_manage_program(self.request.user, instance, action="delete"):
            raise PermissionDenied
        instance.delete()

    @extend_schema(
        request=inline_serializer(
            "BaselineAdoptInput",
            {
                "release": serializers.UUIDField(),
                "parent_revision": serializers.UUIDField(required=False),
                "notes": serializers.CharField(required=False),
                "semver": serializers.CharField(max_length=80),
            },
        )
    )
    @action(detail=True, methods=["post"])
    def adopt(self, request, pk=None):
        program = self.get_object()
        if not can_manage_program(request.user, program, action="create"):
            raise PermissionDenied
        release_id = request.data.get("release")
        if not release_id:
            raise ValidationError({"release": gettext("Enter the SCF version.")})
        release = get_object_or_404(SCFCatalogRelease, pk=serializers.UUIDField().run_validation(release_id))
        parent = None
        if request.data.get("parent_revision"):
            parent = get_object_or_404(
                BaselineRevision, pk=serializers.UUIDField().run_validation(request.data["parent_revision"])
            )
        try:
            baseline, warnings = create_next_baseline(
                program,
                release,
                request.user,
                parent_revision=parent,
                notes=request.data.get("notes", ""),
                semver=require_semver(request.data),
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

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        try:
            program = archive_program(
                self.get_object(),
                request.user,
                reason=serializers.CharField().run_validation(request.data.get("reason")),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(program).data)


class BaselineViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = BaselineRevision.objects.all()
    serializer_class = BaselineSerializer

    def get_queryset(self):
        return BaselineRevision.objects.filter(program__in=scoped_programs(self.request.user)).select_related(
            "program", "release", "parent_revision"
        )

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        baseline = self.get_object()
        if not can_manage_program(request.user, baseline.program, action="execute"):
            raise PermissionDenied
        try:
            baseline = activate_baseline(baseline, request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(baseline).data)

    @action(detail=True, methods=["post"])
    def discard(self, request, pk=None):
        baseline = self.get_object()
        if not can_manage_program(request.user, baseline.program, action="delete"):
            raise PermissionDenied
        try:
            baseline = discard_baseline(baseline, request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(baseline).data)

    @action(detail=True, methods=["get"])
    def readiness(self, request, pk=None):
        items = baseline_readiness(self.get_object())
        return Response(
            {
                "ready": bool(items) and all(item["ready"] for item in items),
                "items": items,
            }
        )


class DraftRelatedViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    baseline_field = "baseline"

    def _baseline(self, validated_data=None):
        if validated_data:
            return validated_data[self.baseline_field]
        return getattr(self.get_object(), self.baseline_field)

    def _ensure_draft(self, baseline, *, action):
        if not can_manage_program(self.request.user, baseline.program, action=action):
            raise PermissionDenied
        if baseline.state != BaselineState.DRAFT:
            raise ValidationError(gettext("The active baseline is unchangeable."))

    def perform_create(self, serializer):
        baseline = self._baseline(serializer.validated_data)
        self._ensure_draft(baseline, action="create")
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
        self._ensure_draft(baseline, action="update")
        requested_baseline = serializer.validated_data.get("baseline")
        if requested_baseline and requested_baseline.pk != baseline.pk:
            raise ValidationError({"baseline": gettext("A component cannot be moved between baselines.")})
        with transaction.atomic():
            instance = serializer.instance
            for field, value in serializer.validated_data.items():
                if not instance._meta.get_field(field).many_to_many:
                    set_value(instance, field, value)
            try:
                instance.full_clean()
            except DjangoValidationError as exc:
                _translate_validation(exc)
            serializer.save()
            rebuild_baseline_controls(baseline)

    def perform_destroy(self, instance):
        baseline = getattr(instance, self.baseline_field)
        self._ensure_draft(baseline, action="delete")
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
        if not can_manage_program(self.request.user, baseline.program, action="create"):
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
        if not can_manage_program(
            self.request.user,
            instance.baseline.program,
            action="delete",
        ):
            raise PermissionDenied
        if instance.baseline.state != BaselineState.DRAFT:
            raise ValidationError(gettext("The active baseline is unchangeable."))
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

    def _validate_link_scope(self, item):
        try:
            _validate_link_scope(item)
        except DjangoValidationError as exc:
            _translate_validation(exc)

    def perform_update(self, serializer):
        item = self.get_object()
        if not can_manage_program(self.request.user, item.baseline.program):
            raise PermissionDenied
        if item.baseline.state != BaselineState.DRAFT:
            raise ValidationError(gettext("The active baseline is unchangeable."))
        with transaction.atomic():
            for field, value in serializer.validated_data.items():
                if field not in {
                    "services",
                    "products",
                    "applications",
                    "configuration_items",
                    "processes",
                    "contracts",
                }:
                    set_value(item, field, value)
            try:
                item.full_clean(exclude=["services", "processes", "contracts"])
            except DjangoValidationError as exc:
                _translate_validation(exc)
            item = serializer.save()
            self._validate_link_scope(item)


class ControlResponsibilityViewSet(ComplianceViewSetMixin, viewsets.ModelViewSet):
    queryset = ControlResponsibility.objects.all()
    serializer_class = ControlResponsibilitySerializer

    def get_queryset(self):
        return ControlResponsibility.objects.filter(
            program_control__baseline__program__in=scoped_programs(self.request.user)
        ).select_related("program_control__baseline__program", "user")

    def _ensure_manageable(self, program_control, *, action):
        if not can_manage_program(
            self.request.user,
            program_control.baseline.program,
            action=action,
        ):
            raise PermissionDenied
        if program_control.baseline.state != BaselineState.DRAFT:
            raise ValidationError(gettext("The RASCI matrix of an active baseline is unchangeable."))

    def perform_create(self, serializer):
        control = serializer.validated_data["program_control"]
        self._ensure_manageable(control, action="assign")
        item = ControlResponsibility(**serializer.validated_data)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_update(self, serializer):
        item = self.get_object()
        self._ensure_manageable(item.program_control, action="assign")
        target = serializer.validated_data.get("program_control", item.program_control)
        if target.pk != item.program_control_id:
            raise ValidationError({"program_control": gettext("The assignment can't change control.")})
        for field, value in serializer.validated_data.items():
            set_value(item, field, value)
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_manageable(instance.program_control, action="assign")
        if (
            instance.responsibility == ResponsibilityKind.RESPONSIBLE
            and instance.user_id == instance.program_control.owner_id
        ):
            raise ValidationError(gettext("The operational manager shall remain with role R."))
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

    @transaction.atomic
    def perform_create(self, serializer):
        baseline = serializer.validated_data["program_control"].baseline
        program = baseline.program
        if not can_manage_program(self.request.user, program, action="create"):
            raise PermissionDenied
        if baseline.state == BaselineState.SUPERSEDED:
            raise ValidationError(gettext("Superseded baselines are immutable."))
        candidate = ControlTest()
        for key, value in serializer.validated_data.items():
            set_value(candidate, key, value)  # the default executor may be a position or a role
        try:
            candidate.full_clean()
        except DjangoValidationError as exc:
            _translate_validation(exc)
        test = serializer.save()
        from compliance.services.procedures import draft_revision

        try:
            draft_revision(test, self.request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)

    @transaction.atomic
    def perform_update(self, serializer):
        item = self.get_object()
        if not can_manage_program(self.request.user, item.program_control.baseline.program):
            raise PermissionDenied
        if item.program_control.baseline.state == BaselineState.SUPERSEDED:
            raise ValidationError(gettext("Superseded baselines are immutable."))
        target = serializer.validated_data.get("program_control")
        if target and target.pk != item.program_control_id:
            raise ValidationError(
                {"program_control": gettext("One test cannot be moved to another control.")}
            )
        from compliance.services.procedures import CONTENT, draft_revision

        changes = {k: v for k, v in serializer.validated_data.items() if k in CONTENT}
        if changes:
            try:
                draft_revision(item, self.request.user, **changes)
            except DjangoValidationError as exc:
                _translate_validation(exc)
        metadata = {
            k: v for k, v in serializer.validated_data.items() if k not in CONTENT and k != "program_control"
        }
        if metadata:
            for field, value in metadata.items():
                set_value(item, field, value)
            try:
                item.full_clean()
            except DjangoValidationError as exc:
                _translate_validation(exc)
            item.save()
        serializer.instance = item


class CampaignViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = AssessmentCampaign.objects.all()
    serializer_class = CampaignSerializer

    def get_queryset(self):
        return scoped_campaigns(self.request.user).select_related("program", "baseline")

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        program = serializer.validated_data["program"]
        if not can_manage_program(request.user, program, action="create"):
            raise PermissionDenied
        try:
            assignments = serializer.validated_data.get("control_assignments") or []
            control_executors = {
                row["control"].pk: row["executor"] for row in assignments if row.get("executor") is not None
            }
            control_reviewers = {
                row["control"].pk: row["reviewer"] for row in assignments if row.get("reviewer") is not None
            }
            campaign = start_campaign(
                program=program,
                name=serializer.validated_data["name"],
                starts_on=serializer.validated_data["starts_on"],
                due_date=serializer.validated_data["due_date"],
                actor=request.user,
                controls=serializer.validated_data.get("controls"),
                reviewer=serializer.validated_data.get("reviewer"),
                control_executors=control_executors or None,
                control_reviewers=control_reviewers or None,
                finding=serializer.validated_data.get("finding"),
                visibility={name: serializer.validated_data.get(name) for name in VISIBILITY_FIELDS},
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(campaign).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=CampaignVisibilitySerializer, responses=CampaignSerializer)
    @action(detail=True, methods=["post"])
    def visibility(self, request, pk=None):
        """Who sees the campaign (visibility, visible_units, team_users, team_holders); its program's managers
        change it."""
        campaign = self.get_object()
        if not can_manage_program(request.user, campaign.program, action="update"):
            raise PermissionDenied
        serializer = CampaignVisibilitySerializer(
            campaign, data=request.data, partial=True, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        before = visibility_payload(campaign)
        with transaction.atomic():
            campaign.visibility = serializer.validated_data.get("visibility", campaign.visibility)
            campaign.save(update_fields=["visibility", "updated_at"])
            for name in ("visible_units", "team_users", "team_holders"):
                if name in serializer.validated_data:
                    getattr(campaign, name).set(serializer.validated_data[name])
            AuditEvent.append(
                action="COMPLIANCE_CAMPAIGN_VISIBILITY_CHANGED",
                object_type="compliance.assessmentcampaign",
                object_id=str(campaign.pk),
                actor=request.user,
                before=before,
                after=visibility_payload(campaign),
            )
        return Response(self.get_serializer(campaign).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        try:
            campaign = cancel_campaign(
                self.get_object(),
                request.user,
                reason=serializers.CharField().run_validation(request.data.get("reason")),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(campaign).data)


class AssessmentViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ControlAssessment.objects.all()
    serializer_class = AssessmentSerializer

    @action(detail=True, methods=["post"])
    def rta(self, request, pk=None):
        from compliance.services.reports import create_rta

        assessment = self.get_object()
        if not can_export_program(request.user, assessment.campaign.program):
            raise PermissionDenied
        try:
            report = create_rta(assessment, request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response({"report": str(report.pk)}, status=201)

    def get_queryset(self):
        return (
            scoped_assessments(self.request.user)
            .select_related("finding_retest")
            .prefetch_related("test_runs")
        )

    @transaction.atomic
    def perform_update(self, serializer):
        from work.project_services import lock_graph

        lock_graph()
        assessment = (
            ControlAssessment.objects.select_for_update(of=("self", "campaign"))
            .select_related("campaign")
            .get(pk=serializer.instance.pk)
        )
        if assessment.campaign.status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("The campaign is not running."))
        if not can_execute_assessment(self.request.user, assessment):
            raise PermissionDenied
        if not holds(self.request.user, assessment, "executor") or assessment.state in {
            AssessmentState.SUBMITTED,
            AssessmentState.APPROVED,
        }:
            raise PermissionDenied
        serializer.instance = assessment
        try:
            serializer.save(state=AssessmentState.IN_PROGRESS)
        except DjangoValidationError as exc:
            _translate_validation(exc)

    @extend_schema(request=AssessmentTestSerializer, responses={201: TestExecutionSerializer})
    @action(detail=True, methods=["post"], url_path="add-test")
    def add_test(self, request, pk=None):
        assessment = self.get_object()
        serializer = AssessmentTestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            run = add_assessment_test(assessment, request.user, serializer.validated_data["test"])
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(TestExecutionSerializer(run).data, status=201)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            item = submit_assessment(self.get_object(), request.user)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    def _review(self, request, approve):
        item = self.get_object()
        if not can_review_program(
            request.user,
            item.campaign.program,
            action="approve" if approve else "review",
        ):
            raise PermissionDenied
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            if approve:
                item = approve_assessment(item, request.user, serializer.validated_data.get("notes", ""))
            else:
                notes = serializer.validated_data.get("notes", "")
                if not notes:
                    raise ValidationError({"notes": gettext("Provide a reason for returning this item.")})
                item = return_assessment(item, request.user, notes)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._review(request, True)

    @action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        return self._review(request, False)


class TestExecutionViewSet(
    ComplianceViewSetMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    queryset = TestExecution.objects.all()
    serializer_class = TestExecutionSerializer

    def get_queryset(self):
        return TestExecution.objects.filter(
            assessment__in=scoped_assessments(self.request.user)
        ).select_related("assessment__campaign")

    @transaction.atomic
    def perform_update(self, serializer):
        assessment = (
            ControlAssessment.objects.select_for_update(of=("self", "campaign"))
            .select_related("campaign")
            .get(pk=serializer.instance.assessment_id)
        )
        if assessment.campaign.status != CampaignStatus.ACTIVE:
            raise ValidationError(gettext("The campaign is not running."))
        if not can_execute_assessment(self.request.user, assessment):
            raise PermissionDenied
        if not holds(self.request.user, assessment, "executor") or assessment.state in {
            AssessmentState.SUBMITTED,
            AssessmentState.APPROVED,
        }:
            raise PermissionDenied
        serializer.instance = TestExecution.objects.get(pk=serializer.instance.pk)
        serializer.save()


@extend_schema_view(create=extend_schema(request={"multipart/form-data": EvidenceSerializer}))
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
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get_queryset(self):
        return scoped_evidence(self.request.user)

    def perform_create(self, serializer):
        assessment = serializer.validated_data.get("assessment")
        action_item = serializer.validated_data.get("finding_action")
        if bool(assessment) == bool(action_item):
            raise ValidationError(gettext("Report exactly an assessment or action."))
        try:
            if assessment:
                if assessment.campaign.status != CampaignStatus.ACTIVE:
                    raise ValidationError(gettext("The campaign is not running."))
                if not holds(self.request.user, assessment, "executor") or assessment.state not in {
                    AssessmentState.DRAFT,
                    AssessmentState.IN_PROGRESS,
                    AssessmentState.RETURNED,
                }:
                    raise PermissionDenied
                item = create_evidence(
                    actor=self.request.user,
                    program=assessment.campaign.program,
                    assessment=assessment,
                    title=serializer.validated_data["title"],
                    description=serializer.validated_data.get("description", ""),
                    upload=serializer.validated_data.get("file"),
                    erl_code=serializer.validated_data.get("erl_code", ""),
                    shared=serializer.validated_data.get("shared_with_descendants", False),
                    test_execution=serializer.validated_data.get("test_execution"),
                    supersedes=serializer.validated_data.get("supersedes"),
                    valid_until=serializer.validated_data.get("valid_until"),
                )
            else:
                item = create_action_evidence(
                    actor=self.request.user,
                    action=action_item,
                    title=serializer.validated_data["title"],
                    description=serializer.validated_data.get("description", ""),
                    upload=serializer.validated_data.get("file"),
                )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.instance = item

    def perform_destroy(self, instance):
        if instance.assessment_id and not holds(self.request.user, instance.assessment, "executor"):
            raise PermissionDenied
        if instance.finding_action_id and not can_handle_finding_action(
            self.request.user,
            instance.finding_action,
            permission_action="delete",
        ):
            raise PermissionDenied
        if not instance.assessment_id and not instance.finding_action_id:
            raise PermissionDenied
        try:
            delete_evidence(actor=self.request.user, evidence=instance)
        except DjangoValidationError as exc:
            _translate_validation(exc)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        evidence = get_object_or_404(
            EvidenceArtifact.objects.select_related(
                "program",
                "assessment__executor",
                "assessment__reviewer",
                "finding_action__finding__owner",
                "finding_action__owner",
            ),
            pk=pk,
        )
        if not can_download_evidence(request.user, evidence) or not evidence.file:
            raise PermissionDenied
        AuditEvent.append(
            action="DOWNLOAD",
            object_type="compliance.evidenceartifact",
            object_id=str(evidence.pk),
            actor=request.user,
            source="API",
            metadata={"filename": evidence.original_name, "sha256": evidence.sha256},
        )
        response = FileResponse(
            evidence.file.open("rb"),
            content_type=evidence.mime_type or "application/octet-stream",
        )
        response["Content-Disposition"] = content_disposition_header(True, evidence.original_name)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response


class ExternalAuditEngagementViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditEngagement.objects.all()
    serializer_class = ExternalAuditEngagementSerializer

    def get_queryset(self):
        return scoped_external_audit_engagements(self.request.user)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        program = serializer.validated_data["program"]
        if not can_manage_external_audit(request.user, program, action="create"):
            raise PermissionDenied
        try:
            engagement = create_external_audit_engagement(
                actor=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(engagement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        try:
            engagement = close_external_audit_engagement(
                self.get_object(),
                request.user,
                justification=str(request.data.get("justification", "")),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(engagement).data)


class ExternalAuditDiligenceViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditDiligence.objects.all()
    serializer_class = ExternalAuditDiligenceSerializer

    def get_queryset(self):
        return scoped_external_audit_diligences(self.request.user)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        engagement = serializer.validated_data["engagement"]
        if not can_manage_external_audit(request.user, engagement.program, action="create"):
            raise PermissionDenied
        try:
            diligence = create_external_audit_diligence(
                actor=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(diligence).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=FindingResponseInputSerializer)
    @action(detail=True, methods=["post"])
    def respond(self, request, pk=None):
        serializer = FindingResponseInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            response = submit_diligence_response(
                self.get_object(),
                request.user,
                response_text=serializer.validated_data["response_text"],
                semver=require_semver(request.data),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(
            ExternalAuditDiligenceResponseSerializer(response).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=ReviewSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            diligence = close_diligence(
                self.get_object(),
                request.user,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(diligence).data)


class ExternalAuditDiligenceArtifactViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditDiligenceArtifact.objects.all()
    serializer_class = ExternalAuditDiligenceArtifactSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return ExternalAuditDiligenceArtifact.objects.filter(
            diligence__in=scoped_external_audit_diligences(self.request.user)
        ).select_related("diligence__engagement__program", "uploaded_by")

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        diligence = serializer.validated_data["diligence"]
        if not can_handle_diligence(request.user, diligence, action="create"):
            raise PermissionDenied
        try:
            artifact = create_diligence_artifact(
                actor=request.user,
                diligence=diligence,
                direction=serializer.validated_data["direction"],
                title=serializer.validated_data["title"],
                description=serializer.validated_data.get("description", ""),
                upload=serializer.validated_data.get("file"),
                url=serializer.validated_data.get("url", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(artifact).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        artifact = self.get_object()
        program = artifact.diligence.engagement.program
        if not artifact.file or not can_export_program(request.user, program):
            raise PermissionDenied
        AuditEvent.append(
            action="DOWNLOAD",
            object_type="compliance.externalauditdiligenceartifact",
            object_id=str(artifact.pk),
            actor=request.user,
            source="API",
            metadata={"filename": artifact.original_name, "sha256": artifact.sha256},
        )
        response = FileResponse(
            artifact.file.open("rb"),
            content_type=artifact.mime_type or "application/octet-stream",
        )
        response["Content-Disposition"] = content_disposition_header(True, artifact.original_name)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response


class ExternalAuditDiligenceResponseViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditDiligenceResponse.objects.all()
    serializer_class = ExternalAuditDiligenceResponseSerializer

    def get_queryset(self):
        return ExternalAuditDiligenceResponse.objects.filter(
            diligence__in=scoped_external_audit_diligences(self.request.user)
        ).select_related("diligence__engagement__program", "prepared_by", "reviewed_by", "sent_by")

    def _review(self, request, approve):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            response = review_diligence_response(
                self.get_object(),
                request.user,
                approve=approve,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(response).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._review(request, True)

    @action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        return self._review(request, False)

    @extend_schema(request=FindingResponseSendSerializer)
    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        serializer = FindingResponseSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            response = send_diligence_response(
                self.get_object(),
                request.user,
                delivery_reference=serializer.validated_data["delivery_reference"],
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(response).data)


class ExternalAuditDiligenceExtensionViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditDiligenceExtension.objects.all()
    serializer_class = ExternalAuditDiligenceExtensionSerializer

    def get_queryset(self):
        return ExternalAuditDiligenceExtension.objects.filter(
            diligence__in=scoped_external_audit_diligences(self.request.user)
        ).select_related("diligence__engagement__program", "requested_by", "decided_by")

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            extension = request_diligence_extension(
                actor=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(extension).data, status=status.HTTP_201_CREATED)

    def _decide(self, request, approve):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            extension = decide_diligence_extension(
                self.get_object(),
                request.user,
                approve=approve,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(extension).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, False)


class ExternalAuditReportViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ExternalAuditReport.objects.all()
    serializer_class = ExternalAuditReportSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return (
            ExternalAuditReport.objects.filter(
                Q(program__in=scoped_programs(self.request.user))
                | Q(findings__in=scoped_findings(self.request.user))
            )
            .select_related("engagement", "program", "registered_by")
            .distinct()
        )

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        engagement = serializer.validated_data["engagement"]
        if not can_register_external_report(request.user, engagement.program, action="create"):
            raise PermissionDenied
        try:
            report = create_external_audit_report(
                engagement=engagement,
                actor=request.user,
                reference=serializer.validated_data["reference"],
                title=serializer.validated_data["title"],
                issued_on=serializer.validated_data["issued_on"],
                received_on=serializer.validated_data["received_on"],
                response_due_date=serializer.validated_data["response_due_date"],
                upload=serializer.validated_data["file"],
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(report).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=ExternalFindingInputSerializer)
    @action(detail=True, methods=["get", "post"])
    def findings(self, request, pk=None):
        report = self.get_object()
        if request.method == "GET":
            visible_findings = with_finding_status(
                report.findings.filter(pk__in=scoped_findings(request.user).values("pk"))
            )
            return Response(
                FindingSerializer(visible_findings, many=True, context=self.get_serializer_context()).data
            )
        if not can_register_external_report(request.user, report.program, action="create"):
            raise PermissionDenied
        serializer = ExternalFindingInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            finding = create_external_finding(
                report=report,
                actor=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(
            FindingSerializer(finding, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        report = self.get_object()
        if not can_export_program(request.user, report.program):
            raise PermissionDenied
        if not report.file:
            raise Http404
        AuditEvent.append(
            action="DOWNLOAD",
            object_type="compliance.externalauditreport",
            object_id=str(report.pk),
            actor=request.user,
            source="API",
            metadata={"filename": report.original_name, "sha256": report.sha256},
        )
        response = FileResponse(report.file.open("rb"), content_type=report.mime_type)
        response["Content-Disposition"] = content_disposition_header(True, report.original_name)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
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
    query_filters = {
        "q": QueryFilter(
            serializers.CharField(),
            lambda queryset, value: queryset.filter(finding_search_q(value)),
            "Reference, text, program, control, report or person responsible contains, as the finding "
            "list's search.",
        ),
        "severity": QueryFilter(
            serializers.ChoiceField(choices=FindingSeverity.choices),
            lambda queryset, value: queryset.filter(severity=value),
            "Findings of this severity.",
        ),
        "program": QueryFilter(
            serializers.UUIDField(),
            lambda queryset, value: queryset.filter(program_id=value),
            "Findings of this compliance program.",
        ),
        "status": QueryFilter(
            serializers.ChoiceField(choices=FindingStatus.choices),
            lambda queryset, value: queryset.filter(finding_status=value),
            "Follow-up status (the status field): CLOSED once the tracking page no longer lists it.",
        ),
    }

    def get_queryset(self):
        return with_finding_status(scoped_findings(self.request.user))

    @transaction.atomic
    def perform_update(self, serializer):
        from work.project_services import lock_graph

        # Graph before the finding row, as the response and extension decisions take them.
        lock_graph()
        item = ComplianceFinding.objects.select_for_update().get(pk=self.get_object().pk)
        serializer.instance = item
        if not can_edit_finding(self.request.user, item):
            raise PermissionDenied
        for field in ("response_due_date", "remediation_due_date"):
            current = getattr(item, field)
            requested = serializer.validated_data.get(field, current)
            if current and requested != current:
                raise ValidationError({field: gettext("Use an extension request to change this deadline.")})
        # Nor is an action deadline set once the correction is verified (FindingForm freezes it too).
        requested = serializer.validated_data.get("remediation_due_date", item.remediation_due_date)
        if requested != item.remediation_due_date and (settled := finding_settled(item)):
            raise ValidationError({"remediation_due_date": settled})
        risks = serializer.validated_data.get("risks")
        unit_id = item.program.unit_id
        from governance.services.institutional_risks import central_manager

        if (
            unit_id is not None
            and not central_manager(self.request.user)
            and risks is not None
            and any(risk.unit_id != unit_id for risk in risks)
        ):
            raise ValidationError(
                {"risks": gettext("The risks must belong to the same scope as the program.")}
            )
        disposition = serializer.validated_data.get(
            "risk_disposition", "LINKED" if risks else item.risk_disposition
        )
        has_risks = bool(risks) if risks is not None else item.risks.exists()
        if disposition == "LINKED" and not has_risks:
            raise ValidationError({"risks": gettext("Link at least one risk to the finding.")})
        if disposition != "LINKED" and has_risks:
            raise ValidationError(
                {"risk_disposition": gettext("Findings with linked risks should use the LINKED layout.")}
            )
        if disposition == "NOT_APPLICABLE":
            raise ValidationError(
                {"risk_disposition": gettext("Create or link at least one risk in the central risk record.")}
            )
        if risks is not None and not risks and item.risks.exists():
            raise ValidationError({"risks": gettext("The finding should maintain at least one linked risk.")})
        previous_owner_id = assignee_ref(item.owner_holder or item.owner)
        for field, value in serializer.validated_data.items():
            if field != "risks":
                set_value(item, field, value)
        item.risk_disposition = disposition
        try:
            item.full_clean(exclude=["risks"])
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.validated_data.pop("risks", None)
        if risks:
            serializer.validated_data["risk_disposition"] = "LINKED"
        serializer.save()
        if risks:
            try:
                serializer.instance = set_finding_risks(item, self.request.user, risks)
            except DjangoValidationError as exc:
                _translate_validation(exc)
        refresh_pending(serializer.instance)
        announce_finding_owner(
            serializer.instance,
            self.request.user,
            previous_owner_id,
            reason=gettext("Responsible and deadlines of the updated finding."),
        )

    @extend_schema(request=FindingResponseInputSerializer)
    @action(detail=True, methods=["post"])
    def respond(self, request, pk=None):
        serializer = FindingResponseInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            response = submit_finding_response(
                self.get_object(),
                request.user,
                response_text=serializer.validated_data["response_text"],
                semver=require_semver(request.data),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(FindingResponseSerializer(response).data, status=status.HTTP_201_CREATED)


class FindingActionViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = FindingAction.objects.all()
    serializer_class = FindingActionSerializer

    def get_queryset(self):
        return FindingAction.objects.filter(finding__in=scoped_findings(self.request.user)).select_related(
            "finding__program", "owner"
        )

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = create_finding_action(actor=request.user, **serializer.validated_data)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    def _transition(self, request, target):
        serializer = FindingActionTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = transition_finding_action(
                self.get_object(),
                request.user,
                target,
                completion_notes=serializer.validated_data.get("completion_notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        return self._transition(request, FindingActionStatus.IN_PROGRESS)

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        return self._transition(request, FindingActionStatus.COMPLETED)


class FindingResponseViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = FindingResponse.objects.all()
    serializer_class = FindingResponseSerializer

    def get_queryset(self):
        return FindingResponse.objects.filter(finding__in=scoped_findings(self.request.user)).select_related(
            "finding__program", "prepared_by", "reviewed_by", "sent_by"
        )

    def _review(self, request, approve):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = review_finding_response(
                self.get_object(),
                request.user,
                approve=approve,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._review(request, True)

    @action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        return self._review(request, False)

    @extend_schema(request=FindingResponseSendSerializer)
    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        serializer = FindingResponseSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = send_finding_response(
                self.get_object(),
                request.user,
                delivery_reference=serializer.validated_data["delivery_reference"],
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)


class FindingDeadlineExtensionViewSet(
    ComplianceViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = FindingDeadlineExtension.objects.all()
    serializer_class = FindingDeadlineExtensionSerializer

    def get_queryset(self):
        return FindingDeadlineExtension.objects.filter(
            finding__in=scoped_findings(self.request.user)
        ).select_related("finding__program", "requested_by", "decided_by")

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = request_deadline_extension(actor=request.user, **serializer.validated_data)
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    def _decide(self, request, approve):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = decide_deadline_extension(
                self.get_object(),
                request.user,
                approve=approve,
                notes=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, False)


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

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            exception = request_exception(
                serializer.validated_data["program_control"],
                request.user,
                justification=serializer.validated_data["justification"],
                compensating_controls=serializer.validated_data["compensating_controls"],
                valid_until=serializer.validated_data["valid_until"],
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(exception).data, status=status.HTTP_201_CREATED)

    def _decide(self, request, approve):
        # Global capability, matching decide_exception's own check: exceptions are always decided
        # by another global governance manager, regardless of the program's unit.
        if not has_action_capability(
            request.user,
            CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
            "approve",
            unit_id="",
        ):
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
    def approve(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, False)

    @extend_schema(request=ReviewSerializer)
    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = revoke_exception(
                self.get_object(),
                request.user,
                reason=serializer.validated_data.get("notes", ""),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(self.get_serializer(item).data)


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
        return (
            ComplianceReport.objects.filter(program__in=scoped_programs(self.request.user))
            .exclude(campaign__in=hidden_campaigns(self.request.user))
            .select_related("program", "campaign")
        )

    def perform_create(self, serializer):
        program = serializer.validated_data["program"]
        if not can_export_program(self.request.user, program):
            raise PermissionDenied
        campaign = serializer.validated_data.get("campaign")
        if campaign and (
            campaign.program_id != program.pk or not can_view_campaign(self.request.user, campaign)
        ):
            raise ValidationError({"campaign": gettext("The campaign must belong to the program.")})
        if not campaign and not program.current_baseline_id:
            raise ValidationError(gettext("The program needs to have an active baseline to generate report."))
        from compliance.services.reports import report_quota_exceeded
        from core.models import lock_user

        with transaction.atomic():
            lock_user(self.request.user.pk)
            if report_quota_exceeded(self.request.user):
                raise ValidationError(
                    gettext(
                        "Too many compliance reports are already queued or recently requested. Try again shortly."
                    )
                )
            report = serializer.save(requested_by=self.request.user)
            BackgroundJob.enqueue(
                "compliance.report.generate",
                {"report_id": str(report.pk)},
                unique_key=f"compliance-report:{report.pk}",
            )

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        report = self.get_object()
        if (
            report.status != "READY"
            or not report.file
            or not can_export_program(request.user, report.program)
        ):
            raise ValidationError(gettext("The report is not yet available."))
        AuditEvent.append(
            action="DOWNLOAD",
            object_type="compliance.compliancereport",
            object_id=str(report.pk),
            actor=request.user,
            source="API",
            metadata={"filename": report.filename, "sha256": report.sha256},
        )
        content_type = "application/pdf" if report.format == "PDF" else "text/csv; charset=utf-8"
        response = FileResponse(report.file.open("rb"), content_type=content_type)
        response["Content-Disposition"] = content_disposition_header(True, report.filename)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response


class CatalogImportViewSet(ComplianceViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = CatalogImportSerializer
    queryset = SCFCatalogImport.objects.all()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not can_view_catalog_imports(request.user):
            raise PermissionDenied
