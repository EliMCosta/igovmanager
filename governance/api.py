from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from rest_framework import decorators, permissions, response, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from core.models import AssignmentSource, BackgroundJob, OrganizationUnit, Role, RoleAssignment
from core.permissions import globally_scoped, has_role, permitted_unit_ids, scope_queryset
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    EvaluationState,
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
    revoke_revision,
    submit_revision,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    decide_change,
)
from governance.services.publication import (
    approve,
    prepare_draft,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    scoped_topology_nodes,
)


class RolePermission(permissions.BasePermission):
    write_roles: tuple[str, ...] = ()

    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user.is_authenticated
        roles = getattr(view, "write_roles", self.write_roles)
        return has_role(request.user, Role.ADMIN, *roles)


class ScopedModelViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    unit_field = "unit_id"

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = (Role.ADMIN, *self.write_roles)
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
        if not has_role(self.request.user, Role.ADMIN, *self.write_roles, unit_id=unit_id):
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
    write_roles = (Role.SERVICE_ARCHITECT,)


class ITProcessViewSet(ScopedModelViewSet):
    queryset = ITProcess.objects.select_related("unit", "owner", "category", "parent")
    serializer_class = ITProcessSerializer
    write_roles = (Role.SERVICE_ARCHITECT,)

    def _check_services(self, serializer):
        allowed = scope_queryset(
            Service.objects.all(),
            self.request.user,
            roles=(Role.ADMIN, *self.write_roles),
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
    write_roles = (Role.CONTRACT_MANAGER,)

    def get_queryset(self):
        return scoped_suppliers(self.request.user)

    def _check_global_write(self):
        if not has_role(self.request.user, Role.ADMIN, Role.CONTRACT_MANAGER, unit_id=""):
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
    write_roles = (Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)


class ContractChildViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    write_roles = (Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
    contract_field = "contract__unit_id"

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = (Role.ADMIN, *self.write_roles)
        return scope_queryset(super().get_queryset(), self.request.user, self.contract_field, roles=roles)

    def _check_contract_scope(self, serializer):
        contract = serializer.validated_data.get("contract")
        if contract is None and serializer.instance is not None:
            contract = serializer.instance.contract
        if not contract or not has_role(
            self.request.user,
            Role.ADMIN,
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
        "contract", "prepared_by", "approved_by"
    ).prefetch_related("measurements")
    serializer_class = ContractPerformanceReviewSerializer
    write_roles = (
        Role.GOVERNANCE_MANAGER,
        Role.CONTRACT_MANAGER,
        Role.CONTRACT_INSPECTOR,
    )

    def perform_create(self, serializer):
        self._check_contract_scope(serializer)
        serializer.save(prepared_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.state == MeasurementState.APPROVED:
            raise PermissionDenied("Fiscalizações aprovadas são imutáveis.")
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.state == MeasurementState.APPROVED:
            raise PermissionDenied("Fiscalizações aprovadas são imutáveis.")
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        review = self.get_object()
        try:
            review = approve_contract_review(review, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(review).data)


class GovernanceObjectiveViewSet(ScopedModelViewSet):
    queryset = GovernanceObjective.objects.select_related("unit", "owner").prefetch_related(
        "services", "processes"
    )
    serializer_class = GovernanceObjectiveSerializer
    write_roles = (Role.GOVERNANCE_MANAGER,)

    def _check_relations(self, serializer):
        role_scope = (Role.ADMIN, *self.write_roles)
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
    write_roles = (Role.GOVERNANCE_MANAGER,)


def _scoped_governance_queryset(queryset, user):
    roles = [
        Role.ADMIN,
        Role.GOVERNANCE_MANAGER,
        Role.AUDITOR,
        Role.VIEWER,
        Role.EDITOR,
        Role.PUBLISHER,
    ]
    if globally_scoped(user, roles):
        return queryset
    unit_ids = permitted_unit_ids(user, roles)
    return queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))


def _scoped_normative_queryset(queryset, user):
    scoped = _scoped_governance_queryset(queryset, user)
    return queryset.filter(Q(pk__in=scoped.values("pk")) | Q(owner=user)).distinct()


class GovernanceBodyViewSet(ScopedModelViewSet):
    queryset = GovernanceBody.objects.select_related("unit", "chair").prefetch_related("members")
    serializer_class = GovernanceBodySerializer
    write_roles = (Role.GOVERNANCE_MANAGER,)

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
    write_roles = (Role.GOVERNANCE_MANAGER,)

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
            Role.ADMIN,
            Role.GOVERNANCE_MANAGER,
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
            if instrument.revisions.filter(state=NormativeRevisionState.DRAFT).exists():
                raise serializers.ValidationError("O normativo já possui uma revisão em rascunho.")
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
            if revision.state != NormativeRevisionState.DRAFT:
                raise serializers.ValidationError("Somente rascunhos podem ser alterados.")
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
            if revision.state != NormativeRevisionState.DRAFT:
                raise serializers.ValidationError("Somente rascunhos podem ser excluídos.")
            file_name = revision.file.name if revision.file else ""
            storage = revision.file.storage if file_name else None
            revision.delete()
            if file_name:
                transaction.on_commit(lambda: storage.delete(file_name))

    @decorators.action(detail=True, methods=["post"])
    def submeter(self, request, pk=None):
        try:
            item = submit_revision(self.get_object(), request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def aprovar(self, request, pk=None):
        try:
            item = approve_revision(self.get_object(), request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def revogar(self, request, pk=None):
        try:
            item = revoke_revision(self.get_object(), request.user)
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
    write_roles = (Role.GOVERNANCE_MANAGER,)

    def _check_relations(self, serializer):
        role_scope = (Role.ADMIN, *self.write_roles)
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
    write_roles = (
        Role.GOVERNANCE_MANAGER,
        Role.SERVICE_ARCHITECT,
        Role.CONTRACT_MANAGER,
        Role.CONTRACT_INSPECTOR,
    )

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
    queryset = IndicatorMeasurement.objects.select_related("indicator", "measured_by", "approved_by")
    serializer_class = IndicatorMeasurementSerializer
    permission_classes = [RolePermission]
    write_roles = PerformanceIndicatorViewSet.write_roles

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = (Role.ADMIN, *self.write_roles)
        return scope_queryset(super().get_queryset(), self.request.user, "indicator__unit_id", roles=roles)

    def _check_indicator(self, serializer):
        indicator = serializer.validated_data.get("indicator")
        if indicator is None and serializer.instance is not None:
            indicator = serializer.instance.indicator
        if not indicator or not has_role(
            self.request.user, Role.ADMIN, *self.write_roles, unit_id=str(indicator.unit_id)
        ):
            raise PermissionDenied("O indicador está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_indicator(serializer)
        serializer.save(measured_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.state == MeasurementState.APPROVED:
            raise PermissionDenied("Medições aprovadas são imutáveis.")
        self._check_indicator(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        if instance.state == MeasurementState.APPROVED:
            raise PermissionDenied("Medições aprovadas são imutáveis.")
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        measurement = self.get_object()
        try:
            measurement = approve_measurement(measurement, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(measurement).data)


class ChangeAssessmentViewSet(ScopedModelViewSet):
    queryset = ChangeAssessment.objects.select_related(
        "unit", "owner", "requester", "change_type", "assessed_by", "decision_by"
    ).prefetch_related("target_nodes")
    serializer_class = ChangeAssessmentSerializer
    write_roles = (Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT)

    def _check_targets(self, serializer):
        targets = serializer.validated_data.get("target_nodes")
        if targets is None:
            return
        visible = scoped_topology_nodes(self.request.user, roles=(Role.ADMIN, *self.write_roles))
        if any(not visible.filter(pk=item.pk).exists() for item in targets):
            raise PermissionDenied("Um alvo da mudança está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_targets(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        if serializer.instance.status != ChangeStatus.DRAFT:
            raise PermissionDenied("A mudança avaliada não pode ter seu escopo alterado.")
        self._check_targets(serializer)
        super().perform_update(serializer)

    @decorators.action(detail=True, methods=["post"])
    def assess(self, request, pk=None):
        change = self.get_object()
        try:
            change = assess_change(change, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(change).data)

    @decorators.action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        change = self.get_object()
        if not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=str(change.unit_id)):
            raise PermissionDenied("A decisão exige o papel de gestor de governança.")
        choice = request.data.get("decision")
        if choice not in {"approve", "reject"}:
            return response.Response(
                {"detail": "Informe decision como approve ou reject."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            change = decide_change(
                change,
                request.user,
                approve=choice == "approve",
                notes=str(request.data.get("notes") or ""),
            )
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(change).data)


class ContinuityPlanViewSet(ScopedModelViewSet):
    queryset = ContinuityPlan.objects.select_related(
        "unit", "service", "process", "owner", "strategy", "approved_by"
    )
    serializer_class = ContinuityPlanSerializer
    write_roles = (Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT)

    def perform_update(self, serializer):
        if serializer.instance.status == "APPROVED" and serializer.validated_data:
            serializer.save(status="REVIEW_REQUIRED", approved_by=None, approved_at=None)
            return
        super().perform_update(serializer)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        plan = self.get_object()
        if not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=str(plan.unit_id)):
            raise PermissionDenied("A aprovação exige o papel de gestor de governança.")
        try:
            plan = approve_continuity_plan(plan, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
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
            roles = (Role.ADMIN, *self.write_roles)
        return scope_queryset(super().get_queryset(), self.request.user, "plan__unit_id", roles=roles)

    def _check_plan(self, serializer):
        plan = serializer.validated_data.get("plan") or getattr(serializer.instance, "plan", None)
        if not plan or not has_role(
            self.request.user, Role.ADMIN, *self.write_roles, unit_id=str(plan.unit_id)
        ):
            raise PermissionDenied("O plano está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_plan(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._check_plan(serializer)
        serializer.save()


class SupplierEvaluationViewSet(ScopedModelViewSet):
    queryset = SupplierEvaluation.objects.select_related("unit", "supplier", "evaluator", "approved_by")
    serializer_class = SupplierEvaluationSerializer
    write_roles = (Role.GOVERNANCE_MANAGER, Role.CONTRACT_MANAGER)

    def _check_supplier(self, serializer):
        supplier = serializer.validated_data.get("supplier") or getattr(serializer.instance, "supplier", None)
        if not supplier or not scoped_suppliers(self.request.user).filter(pk=supplier.pk).exists():
            raise PermissionDenied("O fornecedor está fora do seu escopo.")

    def perform_create(self, serializer):
        self._check_supplier(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        if serializer.instance.state == EvaluationState.APPROVED:
            raise PermissionDenied("Avaliações aprovadas são imutáveis.")
        self._check_supplier(serializer)
        super().perform_update(serializer)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        evaluation = self.get_object()
        try:
            evaluation = approve_supplier_evaluation(evaluation, request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(evaluation).data)


class ReferenceDataPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user.is_authenticated
        return has_role(request.user, Role.ADMIN, unit_id="")


class AdminReferencePermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, Role.ADMIN, unit_id="")


class OrganizationUnitViewSet(viewsets.ModelViewSet):
    queryset = OrganizationUnit.objects.select_related("parent")
    serializer_class = OrganizationUnitSerializer
    permission_classes = [ReferenceDataPermission]

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative a unidade para preservar o histórico.")


class ResponsibleViewSet(viewsets.ModelViewSet):
    queryset = get_user_model().objects.all().order_by("first_name", "last_name", "username")
    serializer_class = ResponsibleSerializer
    permission_classes = [AdminReferencePermission]

    def perform_update(self, serializer):
        if serializer.instance.is_superuser:
            raise PermissionDenied("A conta administrativa de contingência não pode ser alterada aqui.")
        serializer.save()

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative o responsável para preservar o histórico.")


class RoleAssignmentViewSet(viewsets.ModelViewSet):
    queryset = RoleAssignment.objects.select_related("user", "unit")
    serializer_class = RoleAssignmentSerializer
    permission_classes = [AdminReferencePermission]

    def get_queryset(self):
        return super().get_queryset()

    def perform_update(self, serializer):
        if serializer.instance.source == AssignmentSource.LDAP:
            raise PermissionDenied("Atribuições LDAP devem ser alteradas no diretório.")
        serializer.save(source=AssignmentSource.LOCAL)

    def perform_destroy(self, instance):
        if instance.source == AssignmentSource.LDAP:
            raise PermissionDenied("Atribuições LDAP devem ser alteradas no diretório.")
        instance.delete()


class ReferenceValueViewSet(viewsets.ModelViewSet):
    queryset = ReferenceValue.objects.all()
    serializer_class = ReferenceValueSerializer
    permission_classes = [ReferenceDataPermission]

    def perform_destroy(self, instance):
        raise PermissionDenied("Desative o valor para preservar o histórico.")


class TopologyNodeViewSet(ScopedModelViewSet):
    queryset = TopologyNode.objects.select_related("unit", "service", "process", "contract", "supplier")
    serializer_class = TopologyNodeSerializer
    write_roles = (Role.SERVICE_ARCHITECT,)

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = (Role.ADMIN, *self.write_roles)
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
    write_roles = (Role.SERVICE_ARCHITECT,)

    def get_queryset(self):
        roles = None
        if self.request.method not in permissions.SAFE_METHODS:
            roles = (Role.ADMIN, *self.write_roles)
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
            roles=(Role.ADMIN, *self.write_roles),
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
        "created_by", "updated_by", "submitted_by"
    ).prefetch_related("snapshots")
    serializer_class = PublicationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            scoped_publications(self.request.user)
            .select_related("created_by", "updated_by", "submitted_by")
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
        try:
            publication = submit_for_review(self.get_object(), request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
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
            publication = withdraw(self.get_object(), request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(publication).data)


class ImportBatchViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ImportBatch.objects.select_related("uploaded_by")
    serializer_class = ImportBatchSerializer
    permission_classes = [permissions.IsAuthenticated]

    def _has_import_access(self, user, *, write=False):
        roles = [Role.CONTRACT_MANAGER]
        if not write:
            roles.append(Role.AUDITOR)
        return has_role(user, Role.ADMIN, *roles, unit_id="")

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
        if not uploaded or not uploaded.name.lower().endswith(".xlsx"):
            return response.Response(
                {"detail": "Envie o campo file com uma planilha XLSX."},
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
