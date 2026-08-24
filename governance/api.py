from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from rest_framework import decorators, permissions, response, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    globally_scoped,
    has_role,
    is_access_administrator,
    permitted_unit_ids,
    scope_queryset,
)
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    EvaluationState,
    ExerciseOutcome,
    FinancialEntry,
    GovernanceBody,
    GovernanceDecision,
    GovernanceObjective,
    GovernanceRisk,
    ImportBatch,
    ImportStatus,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    PerformanceIndicator,
    Publication,
    ReferenceValue,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)
from governance.serializers import (
    AccessRoleSerializer,
    CapabilitySerializer,
    ChangeAssessmentSerializer,
    ContinuityExerciseSerializer,
    ContinuityPlanSerializer,
    ContractAssignmentSerializer,
    ContractInstrumentSerializer,
    ContractObligationSerializer,
    ContractPerformanceReviewSerializer,
    ContractSerializer,
    FinancialEntrySerializer,
    GovernanceBodySerializer,
    GovernanceDecisionSerializer,
    GovernanceObjectiveSerializer,
    GovernanceRiskSerializer,
    ImportBatchSerializer,
    IndicatorMeasurementSerializer,
    ITProcessSerializer,
    NormativeInstrumentSerializer,
    NormativeRevisionSerializer,
    OrganizationUnitSerializer,
    PerformanceIndicatorSerializer,
    PublicationSerializer,
    ReferenceValueSerializer,
    ResponsibleSerializer,
    RoleAssignmentSerializer,
    ServiceSerializer,
    SupplierEvaluationSerializer,
    SupplierSerializer,
    TopologyEdgeSerializer,
    TopologyNodeSerializer,
)
from governance.services.contracts import scoped_suppliers
from governance.services.imports import create_import_upload
from governance.services.normatives import (
    approve_revision,
    inspect_normative_pdf,
    reassign_revision,
    return_revision,
    revoke_revision,
    submit_revision,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    complete_supplier_action,
    decide_change,
    reassign_change,
    reassign_continuity_plan,
    reassign_contract_review,
    reassign_measurement,
    reassign_supplier_evaluation,
    retire_continuity_plan,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.publication import (
    approve,
    prepare_draft,
    publication_unit_id,
    reassign_publication,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.review_support import reviewer_queryset
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    scoped_topology_nodes,
)


def _required_write_roles(view) -> tuple[str, ...]:
    action_roles = getattr(view, "action_write_roles", {})
    return action_roles.get(getattr(view, "action", None), getattr(view, "write_roles", ()))


class RolePermission(permissions.BasePermission):
    write_roles: tuple[str, ...] = ()

    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user.is_authenticated
        return has_role(request.user, *_required_write_roles(view))


def _request_reviewer(request, *, roles, unit_id=None, exclude_user_ids=()):
    reviewer_id = request.data.get("reviewer")
    if not reviewer_id:
        raise serializers.ValidationError({"reviewer": "Selecione um revisor responsável."})
    reviewer = reviewer_queryset(
        roles=roles,
        unit_id=unit_id,
        exclude_user_ids=exclude_user_ids,
    ).filter(pk=reviewer_id).first()
    if reviewer is None:
        raise serializers.ValidationError({"reviewer": "O revisor não é elegível neste escopo."})
    return reviewer


def _request_reason(request, field="reason") -> str:
    reason = str(request.data.get(field) or "").strip()
    if not reason:
        raise serializers.ValidationError({field: "Informe uma justificativa."})
    return reason


class ContinuityExerciseCompletionInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(
        choices=[
            ExerciseOutcome.SUCCESS,
            ExerciseOutcome.PARTIAL,
            ExerciseOutcome.FAILED,
        ]
    )
    occurred_on = serializers.DateField()
    achieved_rto_hours = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    achieved_rpo_hours = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    findings = serializers.CharField(required=False, allow_blank=True)
    corrective_actions = serializers.CharField(required=False, allow_blank=True)
    action_due = serializers.DateField(required=False, allow_null=True)


class SupplierActionCompletionInputSerializer(serializers.Serializer):
    responsible = serializers.IntegerField(min_value=1)
    notes = serializers.CharField(trim_whitespace=True)
    evidence_url = serializers.URLField()


class ScopedModelViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    unit_field = "unit_id"

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        return scope_queryset(super().get_queryset(), self.request.user, self.unit_field, roles=roles)

    def _validated_unit_id(self, serializer):
        field_name = self.unit_field.removesuffix("_id").split("__")[0]
        if field_name in serializer.validated_data:
            value = serializer.validated_data[field_name]
            return str(value.pk) if value is not None else ""
        if serializer.instance is not None:
            return str(getattr(serializer.instance, f"{field_name}_id", "") or "")
        return ""

    def _check_write_scope(self, serializer):
        unit_id = self._validated_unit_id(serializer)
        if not has_role(self.request.user, *self.write_roles, unit_id=unit_id):
            raise PermissionDenied("O registro está fora do seu escopo de unidade.")

    def perform_create(self, serializer):
        self._check_write_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._check_write_scope(serializer)
        serializer.save()


class ServiceViewSet(ScopedModelViewSet):
    queryset = Service.objects.select_related("unit", "owner")
    serializer_class = ServiceSerializer
    write_roles = (CapabilityCode.SERVICES_MANAGE,)


class ITProcessViewSet(ScopedModelViewSet):
    queryset = ITProcess.objects.select_related("unit", "owner", "category", "parent")
    serializer_class = ITProcessSerializer
    write_roles = (CapabilityCode.PROCESSES_MANAGE,)

    def _check_services(self, serializer):
        allowed = scope_queryset(
            Service.objects.all(),
            self.request.user,
            roles=self.write_roles,
        )
        serializer.editable_services = allowed
        services = getattr(serializer, "validated_services", serializers.empty)
        if services is serializers.empty:
            return
        if any(not allowed.filter(pk=item.pk).exists() for item in services):
            raise PermissionDenied("Um serviço vinculado está fora do seu escopo de unidade.")

    def perform_create(self, serializer):
        self._check_services(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_services(serializer)
        super().perform_update(serializer)


class SupplierViewSet(viewsets.ModelViewSet):
    queryset = Supplier.objects.all()
    serializer_class = SupplierSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.SUPPLIERS_MANAGE,)

    def get_queryset(self):
        return scoped_suppliers(self.request.user)

    def _check_global_write(self):
        if not has_role(self.request.user, CapabilityCode.SUPPLIERS_MANAGE, unit_id=""):
            raise PermissionDenied("Fornecedores exigem escopo global.")

    def perform_create(self, serializer):
        self._check_global_write()
        serializer.save()

    def perform_update(self, serializer):
        self._check_global_write()
        serializer.save()

    def perform_destroy(self, instance):
        self._check_global_write()
        instance.delete()


class ContractViewSet(ScopedModelViewSet):
    queryset = Contract.objects.select_related("supplier", "unit").prefetch_related("assignments")
    serializer_class = ContractSerializer
    write_roles = (CapabilityCode.CONTRACTS_MANAGE,)


class ContractChildViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.CONTRACTS_INSPECT,)
    contract_field = "contract__unit_id"

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        return scope_queryset(super().get_queryset(), self.request.user, self.contract_field, roles=roles)

    def _check_contract_scope(self, serializer):
        contract = serializer.validated_data.get("contract")
        if contract is None and serializer.instance is not None:
            contract = serializer.instance.contract
        if not contract or not has_role(
            self.request.user,
            *self.write_roles,
            unit_id=str(contract.unit_id),
        ):
            raise PermissionDenied("O contrato está fora do seu escopo de unidade.")

    def perform_create(self, serializer):
        self._check_contract_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._check_contract_scope(serializer)
        serializer.save()


class InstrumentViewSet(ContractChildViewSet):
    queryset = ContractInstrument.objects.select_related("contract")
    serializer_class = ContractInstrumentSerializer


class AssignmentViewSet(ContractChildViewSet):
    queryset = ContractAssignment.objects.select_related("contract", "user")
    serializer_class = ContractAssignmentSerializer


class FinancialEntryViewSet(ContractChildViewSet):
    queryset = FinancialEntry.objects.select_related("contract")
    serializer_class = FinancialEntrySerializer


class ContractObligationViewSet(ContractChildViewSet):
    queryset = ContractObligation.objects.select_related("contract", "owner", "frequency")
    serializer_class = ContractObligationSerializer


class ContractPerformanceReviewViewSet(ContractChildViewSet):
    queryset = ContractPerformanceReview.objects.select_related(
        "contract", "prepared_by", "reviewer", "approved_by"
    ).prefetch_related("measurements")
    serializer_class = ContractPerformanceReviewSerializer
    write_roles = (CapabilityCode.CONTRACTS_INSPECT,)
    action_write_roles = {
        "return_item": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
        "approve": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
        "reassign": (Role.ADMIN,),
    }

    def perform_create(self, serializer):
        self._check_contract_scope(serializer)
        serializer.save(prepared_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente fiscalizações editáveis podem ser alteradas.")
        if serializer.instance.prepared_by_id != self.request.user.pk:
            raise PermissionDenied("Somente quem preparou a fiscalização pode alterá-la.")
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente fiscalizações editáveis podem ser excluídas.")
        if instance.prepared_by_id != self.request.user.pk:
            raise PermissionDenied("Somente quem preparou a fiscalização pode excluí-la.")
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        review = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        try:
            review = submit_contract_review(review, request.user, reviewer)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            review = return_contract_review(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        review = self.get_object()
        try:
            review = approve_contract_review(review, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(review).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        review = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        try:
            review = reassign_contract_review(
                review, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)


class GovernanceObjectiveViewSet(ScopedModelViewSet):
    queryset = GovernanceObjective.objects.select_related("unit", "owner").prefetch_related(
        "services", "processes"
    )
    serializer_class = GovernanceObjectiveSerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)

    def _check_relations(self, serializer):
        role_scope = self.write_roles
        for field, model in (("services", Service), ("processes", ITProcess)):
            values = serializer.validated_data.get(field)
            if values is None:
                continue
            allowed = scope_queryset(model.objects.all(), self.request.user, roles=role_scope)
            if any(not allowed.filter(pk=item.pk).exists() for item in values):
                raise PermissionDenied("Um objeto relacionado está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_relations(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_relations(serializer)
        super().perform_update(serializer)


class GovernanceDecisionViewSet(ScopedModelViewSet):
    queryset = GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective")
    serializer_class = GovernanceDecisionSerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)


def _scoped_governance_queryset(queryset, user):
    if globally_scoped(user, GOVERNANCE_READ_CAPABILITIES):
        return queryset
    unit_ids = permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    return queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))


def _scoped_normative_queryset(queryset, user):
    scoped = _scoped_governance_queryset(queryset, user)
    return queryset.filter(Q(pk__in=scoped.values("pk")) | Q(owner=user)).distinct()


class GovernanceBodyViewSet(ScopedModelViewSet):
    queryset = GovernanceBody.objects.select_related("unit", "chair").prefetch_related("members")
    serializer_class = GovernanceBodySerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)

    def get_queryset(self):
        queryset = self.queryset.all()
        if self.request.method in permissions.SAFE_METHODS:
            return _scoped_governance_queryset(queryset, self.request.user)
        return super().get_queryset()

    def perform_destroy(self, instance):
        try:
            instance.delete()
        except ProtectedError as exc:
            raise serializers.ValidationError(
                "Instâncias vinculadas a decisões ou revisões normativas não podem ser excluídas."
            ) from exc


class NormativeInstrumentViewSet(ScopedModelViewSet):
    queryset = NormativeInstrument.objects.select_related("unit", "owner", "current_revision")
    serializer_class = NormativeInstrumentSerializer
    write_roles = (CapabilityCode.NORMATIVES_MANAGE,)

    def get_queryset(self):
        queryset = self.queryset.all()
        if self.request.method in permissions.SAFE_METHODS:
            return _scoped_normative_queryset(queryset, self.request.user)
        return super().get_queryset()

    def perform_destroy(self, instance):
        if instance.revisions.exists():
            raise PermissionDenied("Normativos com histórico não podem ser excluídos.")
        super().perform_destroy(instance)


class NormativeRevisionViewSet(viewsets.ModelViewSet):
    queryset = NormativeRevision.objects.select_related(
        "instrument__unit",
        "instrument__owner",
        "catalog_release",
        "approval_body",
        "created_by",
        "submitted_by",
        "reviewer",
        "returned_by",
        "approved_by",
    ).prefetch_related("controls")
    serializer_class = NormativeRevisionSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get_queryset(self):
        instruments = _scoped_normative_queryset(
            NormativeInstrument.objects.all(), self.request.user
        )
        return self.queryset.filter(instrument__in=instruments)

    def _ensure_manageable(self, instrument):
        unit_id = "" if instrument.unit_id is None else str(instrument.unit_id)
        if not has_role(
            self.request.user,
            CapabilityCode.NORMATIVES_MANAGE,
            unit_id=unit_id,
        ):
            raise PermissionDenied("A revisão normativa está fora do seu escopo.")

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        instrument = data.pop("instrument")
        controls = data.pop("controls", [])
        upload = data.pop("file", None)
        url = data.pop("url", "")
        source_kind = data.pop("source_kind")
        self._ensure_manageable(instrument)
        with transaction.atomic():
            instrument = NormativeInstrument.objects.select_for_update().get(pk=instrument.pk)
            if instrument.revisions.filter(
                state__in=[
                    NormativeRevisionState.DRAFT,
                    NormativeRevisionState.REVIEW,
                    NormativeRevisionState.RETURNED,
                ]
            ).exists():
                raise serializers.ValidationError("O normativo já possui uma revisão em andamento.")
            revision = NormativeRevision(
                instrument=instrument,
                revision=(
                    instrument.revisions.order_by("-revision").values_list("revision", flat=True).first() or 0
                )
                + 1,
                created_by=request.user,
                **data,
            )
            if source_kind == "FILE" and upload and not url:
                try:
                    name, size, mime, digest = inspect_normative_pdf(upload)
                except DjangoValidationError as exc:
                    raise serializers.ValidationError(exc.messages) from exc
                revision.source_kind = "FILE"
                revision.file = upload
                revision.original_name = name
                revision.size = size
                revision.mime_type = mime
                revision.source_sha256 = digest
            elif source_kind == "LINK" and url and not upload:
                import hashlib

                revision.source_kind = "LINK"
                revision.url = url
                revision.mime_type = "text/uri-list"
                revision.source_sha256 = hashlib.sha256(url.encode()).hexdigest()
            else:
                raise serializers.ValidationError(
                    "Informe exatamente uma fonte coerente com o tipo: PDF ou link oficial."
                )
            try:
                revision.full_clean(exclude=["content_hash", "controls"])
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc
            revision.save()
            revision.controls.set(controls)
        return response.Response(
            self.get_serializer(revision).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_update(self, serializer):
        with transaction.atomic():
            revision = (
                NormativeRevision.objects.select_for_update()
                .select_related("instrument")
                .get(pk=serializer.instance.pk)
            )
            serializer.instance = revision
            self._ensure_manageable(revision.instrument)
            if revision.state not in {
                NormativeRevisionState.DRAFT,
                NormativeRevisionState.RETURNED,
            }:
                raise serializers.ValidationError("Somente revisões editáveis podem ser alteradas.")
            data = dict(serializer.validated_data)
            instrument = data.pop("instrument", revision.instrument)
            if instrument.pk != revision.instrument_id:
                raise serializers.ValidationError(
                    {"instrument": "Uma revisão não pode ser movida para outro normativo."}
                )
            controls = data.pop("controls", None)
            upload = data.pop("file", None)
            source_kind = data.pop("source_kind", revision.source_kind)
            url = data.pop("url", revision.url if source_kind == "LINK" else "")
            previous_file = revision.file.name if revision.file else ""
            previous_storage = revision.file.storage if previous_file else None
            for field, value in data.items():
                setattr(revision, field, value)
            revision.source_kind = source_kind
            if source_kind == "FILE":
                if url:
                    raise serializers.ValidationError(
                        "Uma revisão em arquivo não pode possuir link oficial."
                    )
                if upload:
                    try:
                        name, size, mime, digest = inspect_normative_pdf(upload)
                    except DjangoValidationError as exc:
                        raise serializers.ValidationError(exc.messages) from exc
                    revision.file = upload
                    revision.original_name = name
                    revision.size = size
                    revision.mime_type = mime
                    revision.source_sha256 = digest
                if not revision.file:
                    raise serializers.ValidationError("Envie o arquivo PDF.")
                revision.url = ""
            elif source_kind == "LINK":
                if upload or not url:
                    raise serializers.ValidationError("Informe somente o link oficial.")
                import hashlib

                revision.file = ""
                revision.url = url
                revision.original_name = ""
                revision.size = 0
                revision.mime_type = "text/uri-list"
                revision.source_sha256 = hashlib.sha256(url.encode()).hexdigest()
            else:
                raise serializers.ValidationError("Tipo de fonte inválido.")
            revision.content_hash = ""
            try:
                revision.full_clean(exclude=["content_hash", "controls"])
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc
            revision.save()
            if controls is not None:
                revision.controls.set(controls)
            if previous_file and revision.file.name != previous_file:
                transaction.on_commit(lambda: previous_storage.delete(previous_file))

    def perform_destroy(self, instance):
        with transaction.atomic():
            revision = (
                NormativeRevision.objects.select_for_update()
                .select_related("instrument")
                .get(pk=instance.pk)
            )
            self._ensure_manageable(revision.instrument)
            if revision.state not in {
                NormativeRevisionState.DRAFT,
                NormativeRevisionState.RETURNED,
            }:
                raise serializers.ValidationError("Somente revisões editáveis podem ser excluídas.")
            file_name = revision.file.name if revision.file else ""
            storage = revision.file.storage if file_name else None
            revision.delete()
            if file_name:
                transaction.on_commit(lambda: storage.delete(file_name))

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        revision = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.NORMATIVES_REVIEW,),
            unit_id=revision.instrument.unit_id,
            exclude_user_ids={request.user.pk, revision.created_by_id},
        )
        try:
            item = submit_revision(revision, request.user, reviewer)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            item = approve_revision(self.get_object(), request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            item = return_revision(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        revision = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.NORMATIVES_REVIEW,),
            unit_id=revision.instrument.unit_id,
            exclude_user_ids={revision.created_by_id, revision.submitted_by_id},
        )
        try:
            item = reassign_revision(
                revision, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        try:
            item = revoke_revision(
                self.get_object(),
                request.user,
                reason=_request_reason(request),
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        item = self.get_object()
        if not item.file:
            raise serializers.ValidationError("A revisão utiliza um link oficial.")
        response_file = FileResponse(item.file.open("rb"), content_type="application/pdf")
        response_file["Content-Disposition"] = content_disposition_header(
            True, item.original_name or f"{item.instrument.code}.pdf"
        )
        response_file["X-Content-Type-Options"] = "nosniff"
        return response_file


class GovernanceRiskViewSet(ScopedModelViewSet):
    queryset = GovernanceRisk.objects.select_related("unit", "owner", "category").prefetch_related(
        "services", "processes", "contracts"
    )
    serializer_class = GovernanceRiskSerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)

    def _check_relations(self, serializer):
        role_scope = self.write_roles
        for field, model in (
            ("services", Service),
            ("processes", ITProcess),
            ("contracts", Contract),
        ):
            values = serializer.validated_data.get(field)
            if values is None:
                continue
            allowed = scope_queryset(model.objects.all(), self.request.user, roles=role_scope)
            if any(not allowed.filter(pk=item.pk).exists() for item in values):
                raise PermissionDenied("Um objeto relacionado está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_relations(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_relations(serializer)
        super().perform_update(serializer)


class PerformanceIndicatorViewSet(ScopedModelViewSet):
    queryset = PerformanceIndicator.objects.select_related(
        "unit", "owner", "service", "process", "contract", "objective", "unit_of_measure"
    )
    serializer_class = PerformanceIndicatorSerializer
    write_roles = (CapabilityCode.INDICATORS_MANAGE,)

    def perform_update(self, serializer):
        protected = {"direction", "target_value", "warning_value", "unit_of_measure", "periodicity"}
        if self.get_object().measurements.filter(
            state=MeasurementState.APPROVED
        ).exists() and protected & set(serializer.validated_data):
            changed = {
                name
                for name in protected & set(serializer.validated_data)
                if serializer.validated_data[name] != getattr(serializer.instance, name)
            }
            if changed:
                raise PermissionDenied("A definição de um indicador medido é imutável; crie uma nova versão.")
        super().perform_update(serializer)


class IndicatorMeasurementViewSet(viewsets.ModelViewSet):
    queryset = IndicatorMeasurement.objects.select_related(
        "indicator", "measured_by", "reviewer", "approved_by"
    )
    serializer_class = IndicatorMeasurementSerializer
    permission_classes = [RolePermission]
    write_roles = PerformanceIndicatorViewSet.write_roles
    action_write_roles = {
        "return_item": (CapabilityCode.INDICATORS_REVIEW,),
        "approve": (CapabilityCode.INDICATORS_REVIEW,),
        "reassign": (Role.ADMIN,),
    }

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        return scope_queryset(super().get_queryset(), self.request.user, "indicator__unit_id", roles=roles)

    def _check_indicator(self, serializer):
        indicator = serializer.validated_data.get("indicator")
        if indicator is None and serializer.instance is not None:
            indicator = serializer.instance.indicator
        if not indicator or not has_role(
            self.request.user, *self.write_roles, unit_id=str(indicator.unit_id)
        ):
            raise PermissionDenied("O indicador está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_indicator(serializer)
        serializer.save(measured_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente medições editáveis podem ser alteradas.")
        if serializer.instance.measured_by_id != self.request.user.pk:
            raise PermissionDenied("Somente quem registrou a medição pode alterá-la.")
        self._check_indicator(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        if instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente medições editáveis podem ser excluídas.")
        if instance.measured_by_id != self.request.user.pk:
            raise PermissionDenied("Somente quem registrou a medição pode excluí-la.")
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        measurement = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.INDICATORS_REVIEW,),
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        try:
            measurement = submit_measurement(measurement, request.user, reviewer)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(measurement).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            measurement = return_measurement(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(measurement).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        measurement = self.get_object()
        try:
            measurement = approve_measurement(measurement, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(measurement).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        measurement = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.INDICATORS_REVIEW,),
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        try:
            measurement = reassign_measurement(
                measurement, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(measurement).data)


class ChangeAssessmentViewSet(ScopedModelViewSet):
    queryset = ChangeAssessment.objects.select_related(
        "unit",
        "owner",
        "requester",
        "change_type",
        "assessed_by",
        "decision_reviewer",
        "decision_by",
    ).prefetch_related("target_nodes")
    serializer_class = ChangeAssessmentSerializer
    write_roles = (CapabilityCode.CHANGES_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.CHANGES_REVIEW,),
        "approve": (CapabilityCode.CHANGES_REVIEW,),
        "reject": (CapabilityCode.CHANGES_REVIEW,),
        "reassign": (Role.ADMIN,),
    }

    def _check_targets(self, serializer):
        targets = serializer.validated_data.get("target_nodes")
        if targets is None:
            return
        visible = scoped_topology_nodes(self.request.user, roles=self.write_roles)
        if any(not visible.filter(pk=item.pk).exists() for item in targets):
            raise PermissionDenied("Um alvo da mudança está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_targets(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        if serializer.instance.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
            raise PermissionDenied("A mudança avaliada não pode ter seu escopo alterado.")
        self._check_targets(serializer)
        super().perform_update(serializer)

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        change = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CHANGES_REVIEW,),
            unit_id=change.unit_id,
            exclude_user_ids={request.user.pk, change.requester_id, change.owner_id},
        )
        try:
            change = assess_change(change, request.user, reviewer)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(change).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            change = return_change(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)

    def _decide(self, request, *, approve: bool):
        change = self.get_object()
        if not has_role(
            request.user, CapabilityCode.CHANGES_REVIEW, unit_id=str(change.unit_id)
        ):
            raise PermissionDenied("A decisão exige o papel de gestor de governança.")
        try:
            change = decide_change(
                change,
                request.user,
                approve=approve,
                notes=str(request.data.get("notes") or ""),
            )
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(change).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, approve=True)

    @decorators.action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, approve=False)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        change = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CHANGES_REVIEW,),
            unit_id=change.unit_id,
            exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
        )
        try:
            change = reassign_change(
                change, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)


class ContinuityPlanViewSet(ScopedModelViewSet):
    queryset = ContinuityPlan.objects.select_related(
        "unit", "service", "process", "owner", "strategy", "reviewer", "approved_by"
    )
    serializer_class = ContinuityPlanSerializer
    write_roles = (CapabilityCode.CONTINUITY_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.CONTINUITY_REVIEW,),
        "approve": (CapabilityCode.CONTINUITY_REVIEW,),
        "reassign": (Role.ADMIN,),
    }

    def perform_update(self, serializer):
        if serializer.instance.status not in {
            ContinuityPlanStatus.DRAFT,
            ContinuityPlanStatus.RETURNED,
            ContinuityPlanStatus.REVIEW_REQUIRED,
            ContinuityPlanStatus.APPROVED,
        }:
            raise PermissionDenied("O plano não está disponível para alteração.")
        if serializer.instance.status == "APPROVED" and serializer.validated_data:
            serializer.save(status="REVIEW_REQUIRED", approved_by=None, approved_at=None)
            return
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        raise PermissionDenied("Retire o plano para preservar seu histórico.")

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        plan = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CONTINUITY_REVIEW,),
            unit_id=plan.unit_id,
            exclude_user_ids={request.user.pk, plan.owner_id},
        )
        try:
            plan = submit_continuity_plan(plan, request.user, reviewer)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)

    @decorators.action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        try:
            plan = retire_continuity_plan(
                self.get_object(),
                request.user,
                reason=_request_reason(request),
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            plan = return_continuity_plan(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        plan = self.get_object()
        if not has_role(
            request.user, CapabilityCode.CONTINUITY_REVIEW, unit_id=str(plan.unit_id)
        ):
            raise PermissionDenied("A aprovação exige o papel de gestor de governança.")
        try:
            plan = approve_continuity_plan(plan, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(plan).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        plan = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.CONTINUITY_REVIEW,),
            unit_id=plan.unit_id,
            exclude_user_ids={plan.owner_id, plan.submitted_by_id},
        )
        try:
            plan = reassign_continuity_plan(
                plan, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)


class ContinuityExerciseViewSet(viewsets.ModelViewSet):
    queryset = ContinuityExercise.objects.select_related(
        "plan", "plan__service", "plan__process", "exercise_type", "led_by"
    )
    serializer_class = ContinuityExerciseSerializer
    permission_classes = [RolePermission]
    write_roles = ContinuityPlanViewSet.write_roles

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        return scope_queryset(super().get_queryset(), self.request.user, "plan__unit_id", roles=roles)

    def _check_plan(self, serializer):
        plan = serializer.validated_data.get("plan") or getattr(serializer.instance, "plan", None)
        if not plan or not has_role(
            self.request.user, *self.write_roles, unit_id=str(plan.unit_id)
        ):
            raise PermissionDenied("O plano está fora do seu escopo.")
        if plan.status == ContinuityPlanStatus.RETIRED:
            raise PermissionDenied("Planos retirados não recebem exercícios.")
        if (
            serializer.instance is not None
            and "plan" in serializer.validated_data
            and serializer.instance.plan_id != plan.pk
        ):
            raise PermissionDenied("Um exercício não pode ser movido para outro plano.")

    def perform_create(self, serializer):
        self._check_plan(serializer)
        serializer.save()

    def perform_update(self, serializer):
        if serializer.instance.outcome != ExerciseOutcome.PLANNED:
            raise PermissionDenied("Somente exercícios planejados podem ser alterados.")
        self._check_plan(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        raise PermissionDenied("Conclua ou cancele o exercício para preservar seu histórico.")

    @decorators.action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        input_serializer = ContinuityExerciseCompletionInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        try:
            exercise = complete_continuity_exercise(
                self.get_object(),
                request.user,
                **input_serializer.validated_data,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(exercise).data)

    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        try:
            exercise = cancel_continuity_exercise(
                self.get_object(),
                request.user,
                reason=_request_reason(request),
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(exercise).data)


class SupplierEvaluationViewSet(ScopedModelViewSet):
    queryset = SupplierEvaluation.objects.select_related(
        "unit", "supplier", "evaluator", "reviewer", "approved_by"
    )
    serializer_class = SupplierEvaluationSerializer
    write_roles = (CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
        "approve": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
        "reassign": (Role.ADMIN,),
        "complete": (
            CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
            CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
        ),
    }

    def _check_supplier(self, serializer):
        supplier = serializer.validated_data.get("supplier") or getattr(serializer.instance, "supplier", None)
        if not supplier or not scoped_suppliers(self.request.user).filter(pk=supplier.pk).exists():
            raise PermissionDenied("O fornecedor está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_supplier(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        if serializer.instance.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
            raise PermissionDenied("Somente avaliações editáveis podem ser alteradas.")
        if serializer.instance.evaluator_id != self.request.user.pk and not has_role(
            self.request.user,
            Role.ADMIN,
            unit_id=str(serializer.instance.unit_id),
        ):
            raise PermissionDenied("Somente o avaliador responsável pode alterar a avaliação.")
        self._check_supplier(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
            raise PermissionDenied("Somente avaliações editáveis podem ser excluídas.")
        if instance.evaluator_id != self.request.user.pk and not has_role(
            self.request.user,
            Role.ADMIN,
            unit_id=str(instance.unit_id),
        ):
            raise PermissionDenied("Somente o avaliador responsável pode excluir a avaliação.")
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        evaluation = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        try:
            evaluation = submit_supplier_evaluation(evaluation, request.user, reviewer)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(evaluation).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            evaluation = return_supplier_evaluation(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(evaluation).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        evaluation = self.get_object()
        try:
            evaluation = approve_supplier_evaluation(evaluation, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(evaluation).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        evaluation = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        try:
            evaluation = reassign_supplier_evaluation(
                evaluation, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(evaluation).data)

    @decorators.action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        input_serializer = SupplierActionCompletionInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        evaluation = self.get_object()
        responsible = reviewer_queryset(
            roles=(CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
            unit_id=evaluation.unit_id,
        ).filter(pk=input_serializer.validated_data["responsible"]).first()
        if responsible is None:
            raise serializers.ValidationError(
                {"responsible": "O responsável não é elegível neste escopo."}
            )
        try:
            evaluation = complete_supplier_action(
                evaluation,
                request.user,
                responsible=responsible,
                notes=input_serializer.validated_data["notes"],
                evidence_url=input_serializer.validated_data["evidence_url"],
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(evaluation).data)


class ReferenceDataPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_role(
            request.user, CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE, unit_id=""
        )


class UnitSettingsPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, unit_id="")


class AdminReferencePermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return is_access_administrator(request.user)


class OrganizationUnitViewSet(viewsets.ModelViewSet):
    queryset = OrganizationUnit.objects.select_related("parent")
    serializer_class = OrganizationUnitSerializer
    permission_classes = [UnitSettingsPermission]

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.unit.created",
            object_type="OrganizationUnit",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.unit.updated",
            object_type="OrganizationUnit",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative a unidade para preservar o histórico.")


class ResponsibleViewSet(viewsets.ModelViewSet):
    queryset = get_user_model().objects.all().order_by("first_name", "last_name", "username")
    serializer_class = ResponsibleSerializer
    permission_classes = [AdminReferencePermission]

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.user.created",
            object_type="User",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        if serializer.instance.is_superuser:
            raise PermissionDenied("A conta administrativa de contingência não pode ser alterada aqui.")
        item = serializer.save()
        AuditEvent.append(
            action="settings.user.updated",
            object_type="User",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative o responsável para preservar o histórico.")


class RoleAssignmentViewSet(viewsets.ModelViewSet):
    queryset = RoleAssignment.objects.select_related("user", "unit")
    serializer_class = RoleAssignmentSerializer
    permission_classes = [AdminReferencePermission]

    def get_queryset(self):
        return super().get_queryset()

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save(source=AssignmentSource.LOCAL)
        AuditEvent.append(
            action="settings.role-assignment.created",
            object_type="RoleAssignment",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        if serializer.instance.source == AssignmentSource.LDAP:
            raise PermissionDenied("Atribuições LDAP devem ser alteradas no diretório.")
        item = serializer.save(source=AssignmentSource.LOCAL)
        AuditEvent.append(
            action="settings.role-assignment.updated",
            object_type="RoleAssignment",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        if instance.source == AssignmentSource.LDAP:
            raise PermissionDenied("Atribuições LDAP devem ser alteradas no diretório.")
        object_id = str(instance.pk)
        instance.delete()
        AuditEvent.append(
            action="settings.role-assignment.removed",
            object_type="RoleAssignment",
            object_id=object_id,
            actor=self.request.user,
        )


class CapabilityViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Capability.objects.all()
    serializer_class = CapabilitySerializer
    permission_classes = [AdminReferencePermission]


class AccessRoleViewSet(viewsets.ModelViewSet):
    queryset = AccessRole.objects.annotate(assignment_count=Count("assignments")).prefetch_related(
        "capabilities"
    ).order_by("name", "code")
    serializer_class = AccessRoleSerializer
    permission_classes = [AdminReferencePermission]

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.role.created",
            object_type="AccessRole",
            object_id=item.code,
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.role.updated",
            object_type="AccessRole",
            object_id=item.code,
            actor=self.request.user,
        )

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative o papel para preservar atribuições e histórico.")


class ReferenceValueViewSet(viewsets.ModelViewSet):
    queryset = ReferenceValue.objects.all()
    serializer_class = ReferenceValueSerializer
    permission_classes = [ReferenceDataPermission]

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.reference-value.created",
            object_type="ReferenceValue",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.reference-value.updated",
            object_type="ReferenceValue",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative o valor para preservar o histórico.")


class TopologyNodeViewSet(ScopedModelViewSet):
    queryset = TopologyNode.objects.select_related("unit", "service", "process", "contract", "supplier")
    serializer_class = TopologyNodeSerializer
    write_roles = (CapabilityCode.TOPOLOGY_MANAGE,)

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        return scoped_topology_nodes(self.request.user, self.queryset.all(), roles=roles)

    @decorators.action(detail=True, methods=["get"])
    def graph(self, request, pk=None):
        node = self.get_object()
        try:
            max_depth = min(max(int(request.query_params.get("depth", 2)), 1), 6)
        except (TypeError, ValueError):
            return response.Response(
                {"detail": "depth deve ser um número entre 1 e 6."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return response.Response(graph_payload(node, max_depth=max_depth, visible_nodes=self.get_queryset()))

    @decorators.action(detail=True, methods=["get"])
    def impact(self, request, pk=None):
        node = self.get_object()
        visible = self.get_queryset()
        services = impacted_business_services(node, visible_nodes=visible)
        processes = impacted_it_processes(node, visible_nodes=visible)
        return response.Response(
            {
                "processes": [
                    {"id": str(item.pk), "label": item.label, "kind": item.kind} for item in processes
                ],
                "services": [
                    {"id": str(item.pk), "label": item.label, "kind": item.kind} for item in services
                ],
            }
        )

    @decorators.action(detail=False, methods=["get"], url_path="matriz")
    def matrix(self, request):
        matrix = dependency_matrix(self.get_queryset())
        return response.Response(
            {
                "dependencies": [
                    {"id": str(item.pk), "label": item.label, "kind": item.kind}
                    for item in matrix["dependencies"]
                ],
                "services": [
                    {
                        "id": str(row["node"].pk),
                        "label": row["node"].label,
                        "dependencies": [
                            str(item.pk)
                            for item, linked in zip(matrix["dependencies"], row["cells"], strict=True)
                            if linked
                        ],
                    }
                    for row in matrix["services"]
                ],
                "processes": [
                    {
                        "id": str(row["node"].pk),
                        "label": row["node"].label,
                        "dependencies": [
                            str(item.pk)
                            for item, linked in zip(matrix["dependencies"], row["cells"], strict=True)
                            if linked
                        ],
                    }
                    for row in matrix["processes"]
                ],
                "truncated": matrix["truncated"],
            }
        )


class TopologyEdgeViewSet(viewsets.ModelViewSet):
    queryset = TopologyEdge.objects.select_related("source", "target")
    serializer_class = TopologyEdgeSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.TOPOLOGY_MANAGE,)

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = _required_write_roles(self)
        visible_ids = scoped_topology_nodes(self.request.user, roles=roles).values("id")
        return (
            super()
            .get_queryset()
            .filter(
                source_id__in=visible_ids,
                target_id__in=visible_ids,
            )
        )

    def _check_node_scope(self, serializer):
        visible_nodes = scoped_topology_nodes(
            self.request.user,
            roles=self.write_roles,
        )
        for field in ("source", "target"):
            node = serializer.validated_data.get(field) or getattr(serializer.instance, field, None)
            if not node or not visible_nodes.filter(pk=node.pk).exists():
                raise PermissionDenied("Um dos nós está fora do seu escopo de unidade.")

    def perform_create(self, serializer):
        self._check_node_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._check_node_scope(serializer)
        serializer.save()


class PublicationViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Publication.objects.select_related(
        "created_by", "updated_by", "submitted_by", "reviewer", "returned_by"
    ).prefetch_related("snapshots")
    serializer_class = PublicationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            scoped_publications(self.request.user)
            .select_related("created_by", "updated_by", "submitted_by", "reviewer", "returned_by")
            .prefetch_related("snapshots")
        )

    @decorators.action(detail=False, methods=["post"])
    def prepare(self, request):
        resource_type = request.data.get("resource_type")
        resource_id = request.data.get("resource_id")
        models = {
            "SERVICE": Service,
            "PROCESS": ITProcess,
            "SUPPLIER": Supplier,
            "CONTRACT": Contract,
            "PAGE": InstitutionalPage,
            "NORMATIVE": NormativeInstrument,
            "INDICATOR": PerformanceIndicator,
        }
        model = models.get(resource_type)
        if not model:
            return response.Response(
                {"detail": "Tipo de recurso inválido."}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            publication = prepare_draft(get_object_or_404(model, pk=resource_id), request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(publication).data, status=status.HTTP_201_CREATED)

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        publication = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
            unit_id=publication_unit_id(publication),
            exclude_user_ids={request.user.pk},
        )
        try:
            publication = submit_for_review(publication, request.user, reviewer)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(publication).data)

    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_item(self, request, pk=None):
        try:
            publication = return_for_revision(
                self.get_object(), request.user, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(publication).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            snapshot = approve(self.get_object(), request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response({"snapshot_id": snapshot.pk, "revision": snapshot.revision})

    @decorators.action(detail=True, methods=["post"])
    def withdraw(self, request, pk=None):
        try:
            publication = withdraw(
                self.get_object(),
                request.user,
                reason=_request_reason(request),
            )
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(publication).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        publication = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
            unit_id=publication_unit_id(publication),
            exclude_user_ids={publication.submitted_by_id},
        )
        try:
            publication = reassign_publication(
                publication, request.user, reviewer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(publication).data)


class ImportBatchViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ImportBatch.objects.select_related("uploaded_by")
    serializer_class = ImportBatchSerializer
    permission_classes = [permissions.IsAuthenticated]

    def _has_import_access(self, user, *, write=False):
        capabilities = (
            (CapabilityCode.CONTRACT_IMPORT_MANAGE,)
            if write
            else (
                CapabilityCode.CONTRACT_IMPORT_VIEW,
                CapabilityCode.CONTRACT_IMPORT_MANAGE,
            )
        )
        return has_role(user, *capabilities, unit_id="")

    def list(self, request, *args, **kwargs):
        if not self._has_import_access(request.user):
            return response.Response({"detail": "Sem permissão."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        if not self._has_import_access(request.user):
            return response.Response({"detail": "Sem permissão."}, status=status.HTTP_403_FORBIDDEN)
        return super().retrieve(request, *args, **kwargs)

    @decorators.action(
        detail=False,
        methods=["post"],
        parser_classes=[MultiPartParser, FormParser],
    )
    def upload(self, request):
        if not self._has_import_access(request.user, write=True):
            return response.Response({"detail": "Sem permissão."}, status=status.HTTP_403_FORBIDDEN)
        uploaded = request.FILES.get("file")
        if not uploaded or not uploaded.name.lower().endswith(".csv"):
            return response.Response(
                {"detail": "Envie o campo file com um arquivo CSV."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if uploaded.size > 20 * 1024 * 1024:
            return response.Response(
                {"detail": "O arquivo não pode exceder 20 MiB."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            with transaction.atomic():
                batch = create_import_upload(uploaded.read(), uploaded.name, request.user)
                job, _ = BackgroundJob.enqueue(
                    "contract.stage_import",
                    {"batch_id": str(batch.pk)},
                    unique_key=f"contract-stage:{batch.pk}",
                    priority=25,
                )
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(
            {"batch": self.get_serializer(batch).data, "job_id": job.pk},
            status=status.HTTP_202_ACCEPTED,
        )

    @decorators.action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        batch = get_object_or_404(ImportBatch, pk=pk)
        if not self._has_import_access(request.user, write=True):
            return response.Response({"detail": "Sem permissão."}, status=status.HTTP_403_FORBIDDEN)
        if batch.status != ImportStatus.VALIDATED or batch.rows.filter(status="INVALID").exists():
            return response.Response(
                {"detail": "O lote não está validado ou contém linhas inválidas."},
                status=status.HTTP_409_CONFLICT,
            )
        job, _ = BackgroundJob.enqueue(
            "contract.import_batch",
            {"batch_id": str(batch.pk)},
            unique_key=f"contract-import:{batch.pk}",
            priority=30,
        )
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)
