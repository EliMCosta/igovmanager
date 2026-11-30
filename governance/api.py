from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.db.models.deletion import ProtectedError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import content_disposition_header
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import decorators, permissions, response, serializers, status, viewsets
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated

from core.api import ProtectedDeletionConflict, QueryFilter
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobPosition,
    OrganizationUnit,
    Position,
    RoleAssignment,
    SegregationRule,
)
from core.parsers import JSONObjectParser
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    action_capability_candidates,
    apply_active_unit_scope,
    authorized_queryset,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from core.review import record_transition, reviewer_queryset
from core.sod import (
    assignment_conflicts,
    lock_access_changes,
    users_with_activation_conflict,
    users_with_conflict,
)
from governance.bpms_models import ProcessIncident, ProcessInstance, listed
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
    ContractRenewalDecision,
    DecisionStatus,
    EvaluationState,
    ExerciseOutcome,
    FinancialEntry,
    FinancialEntryType,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceRiskAssessment,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ImportBatch,
    ImportStatus,
    IndicatorMeasurement,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalPage,
    InstitutionalTheme,
    ITProcess,
    Lifecycle,
    MeasurementState,
    ObligationStatus,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionUpdate,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningBudgetItem,
    PlanningCapabilityAssessment,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationSection,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningIndicatorMeasurement,
    PlanningMaturityAssessment,
    PlanningMilestone,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPersonnelUpdate,
    PlanningPlanSection,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskUpdate,
    PlanningScope,
    PlanningStakeholder,
    PlanningStrategicTheme,
    PlanningSWOTItem,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningVisibility,
    Publication,
    ReferenceValue,
    RiskCategoryTolerance,
    RiskPolicy,
    Service,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
    TopologyNode,
    in_force_q,
    official_action_updates,
)
from governance.models.contracts import RECORDED_ENTRY_MESSAGE
from governance.models.indicators import validate_measurement_period
from governance.publication_models import PublicationResource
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
    GovernanceRiskAssessmentInputSerializer,
    GovernanceRiskAssessmentSerializer,
    GovernanceRiskSerializer,
    GuidingDocumentRevisionSerializer,
    GuidingDocumentSerializer,
    ICTObjectiveAlignmentSerializer,
    ICTPlanRevisionSerializer,
    ICTPlanSerializer,
    ICTStrategicObjectiveSerializer,
    ICTStrategicObjectiveVersionSerializer,
    ImportBatchSerializer,
    IndicatorMeasurementSerializer,
    InstitutionalIndicatorTargetSerializer,
    InstitutionalObjectiveSerializer,
    InstitutionalObjectiveVersionSerializer,
    InstitutionalThemeSerializer,
    ITProcessSerializer,
    JobPositionSerializer,
    OrganizationUnitSerializer,
    PerformanceIndicatorSerializer,
    PlanningActionSerializer,
    PlanningActionUpdateSerializer,
    PlanningBudgetItemSerializer,
    PlanningCapabilityAssessmentSerializer,
    PlanningCriticalSuccessFactorSerializer,
    PlanningCycleSerializer,
    PlanningFoundationRevisionSerializer,
    PlanningFoundationSectionSerializer,
    PlanningGoalSerializer,
    PlanningGuidingDocumentSerializer,
    PlanningIndicatorCommitmentSerializer,
    PlanningIndicatorMeasurementSerializer,
    PlanningMaturityAssessmentSerializer,
    PlanningMilestoneSerializer,
    PlanningMonitoringPeriodSerializer,
    PlanningNeedAlignmentSerializer,
    PlanningNeedCampaignSerializer,
    PlanningNeedDispositionSerializer,
    PlanningNeedSerializer,
    PlanningObjectiveUpdateSerializer,
    PlanningOperationalObjectiveSerializer,
    PlanningPersonnelActionSerializer,
    PlanningPersonnelUpdateSerializer,
    PlanningPlanSectionSerializer,
    PlanningPrincipleSerializer,
    PlanningPriorityCriterionSerializer,
    PlanningReferenceDocumentSerializer,
    PlanningRiskSerializer,
    PlanningRiskUpdateSerializer,
    PlanningStakeholderSerializer,
    PlanningStrategicThemeSerializer,
    PlanningSWOTItemSerializer,
    PlanningTacticalObjectiveSerializer,
    PlanningTeamMemberSerializer,
    PositionSerializer,
    ProcessCorrectionSerializer,
    ProcessIncidentSerializer,
    ProcessInstanceDetailSerializer,
    ProcessInstanceSerializer,
    ProcessMessageSerializer,
    ProcessResponsibilityChangeSerializer,
    ProcessStartSerializer,
    ProcessStepsInputSerializer,
    PublicationSerializer,
    ReferenceValueSerializer,
    ResponsibleSerializer,
    RiskPolicySerializer,
    RoleAssignmentSerializer,
    SegregationRuleSerializer,
    ServiceSerializer,
    SupplierEvaluationSerializer,
    SupplierSerializer,
    TopologyEdgeSerializer,
    TopologyNodeSerializer,
)
from governance.services import bpms_engine
from governance.services.contracts import (
    CONTRACT_STATUS_TABS,
    close_contract,
    close_contract_warnings,
    contract_search_q,
    contracts_expiring_within,
    contracts_with_status,
    ensure_contract_open,
    notify_assignment,
    reopen_contract,
    scoped_suppliers,
)
from governance.services.finance import CONTRACT_READERS
from governance.services.guiding_documents import (
    approve_revision,
    can_download_revision,
    create_revision,
    discard_revision,
    reassign_revision,
    return_revision,
    revision_authors,
    revoke_revision,
    submit_revision,
    update_revision,
)
from governance.services.imports import create_import_upload, queue_import
from governance.services.objectives import objective_catalog
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    cancel_continuity_exercise,
    cancel_decision,
    close_change,
    complete_continuity_exercise,
    complete_supplier_action,
    decide_change,
    discard_measurement,
    discard_supplier_evaluation,
    implement_decision,
    reassign_change,
    reassign_continuity_plan,
    reassign_contract_preparer,
    reassign_contract_review,
    reassign_measurement,
    reassign_supplier_evaluation,
    reassign_supplier_evaluator,
    require_exercisable_plan,
    require_exercise_lead,
    retire_continuity_plan,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    start_decision,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
    visible_contract_reviews,
)
from governance.services.planning import (
    CYCLE_BODY_FIELDS,
    applicable_indicator_commitments,
    apply_cycle_edit,
    clone_annual_cycle,
    close_need_campaign,
    configure_plan_organization,
    consolidate_need_campaign,
    create_next_tactical_plan,
    create_plan_revision,
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    ensure_cycle_update_scope,
    ensure_monitor_contributor,
    ensure_need_alignment_editor,
    ensure_need_contributor,
    initialize_cycle,
    lock_cycle_for_edit,
    need_contributor_units,
    next_revision_number,
    open_need_campaign,
    override_need_rank,
    register_legacy_plan,
    score_need,
    set_need_disposition,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    sync_indicator_commitment,
    triage_need,
    unstaffed_cycle_bodies,
    upload_signed_artifact,
    withdraw_artifact,
)
from governance.services.planning_access import (
    can_view_cycle,
    ensure_cycle_manager,
    ensure_need_campaign_collecting,
    scoped_planning_cycles,
    visible_indicator_measurements,
    visible_indicator_measurements_for_units,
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
from governance.services.risks import (
    RISK_ASSESSMENT_FIELDS,
    announce_risk_policy_draft,
    approve_risk_policy,
    assess_risk,
    ensure_risk_treatment_owner,
    missing_justification,
    record_risk_snapshot,
    risk_control_posture,
    set_risk_controls,
)
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    lock_closure,
    scoped_topology_nodes,
)
from work.execution_serializers import (
    ActionExecutionSerializer,
    ExecutionRoutineSerializer,
    ExecutionTaskSerializer,
)
from work.project_services import lock_graph
from work.serializers import ProjectSerializer


def _required_write_roles(view) -> tuple[str, ...]:
    action_roles = getattr(view, "action_write_roles", {})
    return action_roles.get(getattr(view, "action", None), getattr(view, "write_roles", ()))


ACTION_PERMISSION_NAMES = {
    "list": "read",
    "retrieve": "read",
    "metadata": "read",
    "create": "create",
    "update": "update",
    "partial_update": "update",
    "destroy": "delete",
    "approve": "approve",
    "reject": "approve",
    "publish": "publish",
    "import": "import",
    "upload": "import",
    "confirm": "import",
    "export": "export",
    "download": "export",
    "execute": "execute",
    "retry": "execute",
    "complete": "execute",
    "reassign": "reassign",
    "return_item": "review",
    "prepare": "create",
    "add_mitigation": "create",
    "enterprise_matrix": "update",
    "submit": "update",
    "retire": "update",
    "lifecycle": "update",
    "cancel": "delete",
    "replan": "update",
    "reassess": "update",
    "withdraw": "publish",
    "revoke": "publish",
    "history": "read",
    "posture": "read",
    "graph": "read",
    "impact": "read",
    "matrix": "read",
}


def _request_action(view, request) -> str | None:
    """Map every exposed viewset action to one catalog action.

    An action without an explicit mapping is denied by ``RolePermission``.
    This keeps newly added endpoints closed until their permission semantics
    are deliberately selected.
    """
    operation = getattr(view, "action", "")
    overrides = getattr(view, "action_permission_names", {})
    return overrides.get(operation, ACTION_PERMISSION_NAMES.get(operation))


def _required_action_capabilities(view, request) -> tuple[str, ...]:
    action = _request_action(view, request)
    if action is None:
        return ()
    return tuple(
        candidate
        for role in _required_write_roles(view)
        for candidate in action_capability_candidates(role, action)
    )


class RolePermission(permissions.BasePermission):
    write_roles: tuple[str, ...] = ()
    read_roles: tuple[str, ...] = ()

    def has_permission(self, request, view):
        action = _request_action(view, request)
        if action is None:
            return False
        if request.method in permissions.SAFE_METHODS:
            read_roles = getattr(view, "read_roles", ()) or getattr(view, "write_roles", ())
            if read_roles:
                return any(has_action_capability(request.user, role, action) for role in read_roles)
            return False
        if view.action in getattr(view, "admin_actions", ()):
            return any(
                has_action_capability(
                    request.user,
                    role,
                    action,
                )
                for role in _required_write_roles(view)
            )
        return any(has_action_capability(request.user, role, action) for role in _required_write_roles(view))


def _request_reviewer_id(request, field="reviewer", missing=None):
    reviewer_id = request.data.get(field)
    if not reviewer_id:
        raise serializers.ValidationError({field: missing or gettext("Select the reviewer.")})
    try:
        reviewer_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(reviewer_id)
    except serializers.ValidationError as exc:
        raise serializers.ValidationError({field: exc.detail}) from exc
    return reviewer_id


def _request_reviewer(request, *, roles, unit_id=None, exclude_user_ids=()):
    reviewer_id = _request_reviewer_id(request)
    reviewer = (
        reviewer_queryset(
            roles=roles,
            unit_id=unit_id,
            exclude_user_ids=exclude_user_ids,
        )
        .filter(pk=reviewer_id)
        .first()
    )
    if reviewer is None:
        raise serializers.ValidationError(
            {"reviewer": gettext("The reviewer is not eligible in this scope.")}
        )
    return reviewer


def _request_reason(request, field="reason") -> str:
    try:
        return serializers.CharField(
            error_messages={
                "null": gettext("Please state a justification."),
                "blank": gettext("Please state a justification."),
            }
        ).run_validation(request.data.get(field))
    except serializers.ValidationError as exc:
        raise serializers.ValidationError({field: exc.detail}) from exc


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
        max_digits=8, decimal_places=2, min_value=0, required=False, allow_null=True
    )
    achieved_rpo_hours = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=0, required=False, allow_null=True
    )
    findings = serializers.CharField(required=False, allow_blank=True)
    corrective_actions = serializers.CharField(required=False, allow_blank=True)
    action_due = serializers.DateField(required=False, allow_null=True)


class SupplierActionCompletionInputSerializer(serializers.Serializer):
    responsible = serializers.IntegerField(min_value=1)
    notes = serializers.CharField(trim_whitespace=True)
    evidence_url = serializers.URLField()


class GovernanceDecisionStartInputSerializer(serializers.Serializer):
    status_note = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", trim_whitespace=False
    )


class GovernanceDecisionImplementInputSerializer(serializers.Serializer):
    evidence_url = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", trim_whitespace=False
    )


class PlanningRecorderInputSerializer(serializers.Serializer):
    recorder = serializers.IntegerField(min_value=1)


class PlanningMonitoringSubmitInputSerializer(PlanningRecorderInputSerializer):
    lessons_learned = serializers.CharField(required=False, allow_blank=True)


class PlanningDecisionInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=PlanningDecisionOutcome.choices)
    reference = serializers.CharField(max_length=100)
    decided_on = serializers.DateField()
    opinion = serializers.CharField()
    evidence = serializers.FileField(required=False)
    evidence_url = serializers.URLField(required=False, allow_blank=True)

    def validate(self, attrs):
        if bool(attrs.get("evidence")) == bool(attrs.get("evidence_url")):
            raise serializers.ValidationError(
                gettext("Please provide exactly one piece of evidence: PDF file or URL.")
            )
        return attrs


class PlanningLegacyInputSerializer(serializers.Serializer):
    recorder = serializers.IntegerField(min_value=1)
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    next_review = serializers.DateField()
    presentation = serializers.CharField()
    introduction = serializers.CharField()
    reference = serializers.CharField(max_length=100)
    decided_on = serializers.DateField()
    opinion = serializers.CharField()
    decision_evidence = serializers.FileField(required=False)
    decision_evidence_url = serializers.URLField(required=False, allow_blank=True)
    signed_pdf = serializers.FileField()
    public = serializers.BooleanField(default=True)
    strategic_plan_revision = serializers.UUIDField(required=False, allow_null=True)

    def validate(self, attrs):
        if bool(attrs.get("decision_evidence")) == bool(attrs.get("decision_evidence_url")):
            raise serializers.ValidationError(
                gettext("Provide exactly one piece of evidence for the decision: a PDF file or a URL.")
            )
        return attrs


class PlanningNextTacticalInputSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=60)
    title = serializers.CharField(max_length=255)
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    next_review = serializers.DateField(required=False)


class PlanningAnnualCloneInputSerializer(serializers.Serializer):
    coordinated = serializers.BooleanField(default=False)
    campaign_starts_on = serializers.DateField(required=False)
    campaign_ends_on = serializers.DateField(required=False)


def _planning_recorder(value):
    recorder = get_user_model().objects.filter(pk=value, is_active=True).first()
    if recorder is None:
        raise serializers.ValidationError(
            {"recorder": gettext("The selected decision recorder is inactive.")}
        )
    return recorder


def _planning_decision_payload(request) -> dict:
    input_serializer = PlanningDecisionInputSerializer(data=request.data)
    input_serializer.is_valid(raise_exception=True)
    values = input_serializer.validated_data
    return {
        "outcome": values["outcome"],
        "reference": values["reference"],
        "decided_on": values["decided_on"],
        "opinion": values["opinion"],
        "upload": values.get("evidence"),
        "evidence_url": values.get("evidence_url", ""),
    }


class ScopedModelViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    unit_field = "unit_id"

    def get_queryset(self):
        if self.request.method in permissions.SAFE_METHODS:
            base_roles = getattr(self, "read_roles", ()) or _required_write_roles(self)
            roles = tuple(
                candidate for role in base_roles for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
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
        action = _request_action(self, self.request)
        if not any(
            has_action_capability(self.request.user, role, action, unit_id=unit_id)
            for role in self.write_roles
        ):
            raise PermissionDenied(gettext("The record is outside the scope of your unit."))

    def perform_create(self, serializer):
        self._check_write_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._check_write_scope(serializer)
        serializer.save()


class LifecycleActionMixin:
    @extend_schema(
        request=inline_serializer(
            "LifecycleTransition",
            {
                "target": serializers.ChoiceField(Lifecycle.choices),
                "reason": serializers.CharField(required=False),
                "change": serializers.UUIDField(required=False),
            },
        )
    )
    @decorators.action(detail=True, methods=["post"])
    def lifecycle(self, request, pk=None):
        from governance.services.portfolio import retirement_change, transition_lifecycle

        try:
            item = transition_lifecycle(
                self.get_object(),
                request.user,
                str(request.data.get("target", "")),
                reason=str(request.data.get("reason", "")),
                change=retirement_change(request.user, request.data.get("change")),
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)


class ServiceViewSet(LifecycleActionMixin, ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = Service.objects.select_related("unit", "owner")
    serializer_class = ServiceSerializer
    write_roles = (CapabilityCode.SERVICES_MANAGE,)


class ProductViewSet(LifecycleActionMixin, ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    from governance.models import Product
    from governance.serializers import ProductSerializer

    queryset = Product.objects.select_related("unit", "owner")
    serializer_class = ProductSerializer
    write_roles = (CapabilityCode.PRODUCTS_MANAGE,)


class ApplicationViewSet(LifecycleActionMixin, ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    from governance.models import Application
    from governance.serializers import ApplicationSerializer

    queryset = Application.objects.select_related("unit", "owner")
    serializer_class = ApplicationSerializer
    write_roles = (CapabilityCode.APPLICATIONS_MANAGE,)


class ConfigurationItemViewSet(LifecycleActionMixin, ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    from governance.models import ConfigurationItem
    from governance.serializers import ConfigurationItemSerializer

    queryset = ConfigurationItem.objects.select_related("unit", "owner")
    serializer_class = ConfigurationItemSerializer
    write_roles = (CapabilityCode.CONFIGURATION_ITEMS_MANAGE,)


class ITProcessViewSet(LifecycleActionMixin, ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = ITProcess.objects.select_related("unit", "owner", "category", "parent")
    serializer_class = ITProcessSerializer
    write_roles = (CapabilityCode.PROCESSES_MANAGE,)
    query_filters = {
        "q": QueryFilter(
            serializers.CharField(),
            lambda queryset, value: queryset.filter(ITProcess.search_q(value)),
            "Code, name, description or purpose contains, as the process list's search.",
        )
    }
    # Whoever reads the process reaches its instances and steps; the engine decides who may start one, and
    # the process's improvement who may edit its steps. The form's choices are for those who create processes.
    action_permission_names = {"instances": "read", "messages": "read", "steps": "read", "choices": "create"}

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        from work.project_services import lock_graph

        lock_graph()
        # DRF loads and validates against the locked row before saving it.
        return super().update(request, *args, **kwargs)

    def _check_services(self, serializer):
        from governance.services.topology import process_services

        allowed = authorized_queryset(
            Service.objects.all(),
            self.request.user,
            roles=action_capability_candidates(CapabilityCode.SERVICES_MANAGE, "read"),
        )
        serializer.editable_services = allowed
        for field_name, attr_name in (
            ("services", "validated_services"),
            ("managed_services", "validated_managed_services"),
        ):
            services = getattr(serializer, attr_name, serializers.empty)
            if services is serializers.empty:
                continue
            if any(not allowed.filter(pk=item.pk).exists() for item in services):
                raise PermissionDenied(gettext("A linked service is outside the scope of your unit."))
            existing_ids = set()
            if serializer.instance is not None:
                if field_name == "services":
                    existing_ids = set(
                        process_services(serializer.instance, allowed).values_list("pk", flat=True)
                    )
                else:
                    existing_ids = set(
                        allowed.filter(managing_processes=serializer.instance).values_list("pk", flat=True)
                    )
            if any(item.lifecycle == Lifecycle.RETIRED and item.pk not in existing_ids for item in services):
                raise serializers.ValidationError({field_name: gettext("Retired services cannot be linked.")})

    def perform_create(self, serializer):
        self._check_services(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_services(serializer)
        super().perform_update(serializer)

    @extend_schema(
        methods=["GET"],
        operation_id="api_v1_portfolio_processes_process_instances_list",
        responses=ProcessInstanceSerializer(many=True),
    )
    @extend_schema(
        methods=["POST"], request=ProcessStartSerializer, responses={201: ProcessInstanceSerializer}
    )
    @decorators.action(detail=True, methods=["get", "post"])
    def instances(self, request, pk=None):
        """The process's instances; POST starts one at its start event without a trigger."""
        process = self.get_object()
        if request.method == "GET":
            page = self.paginate_queryset(listed(process.instances.all()))
            return self.get_paginated_response(
                ProcessInstanceSerializer(page, many=True, context=self.get_serializer_context()).data
            )
        bpms_engine.require_operator(request.user, process)  # 403 before any 400 or 409
        payload = ProcessStartSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            instance = bpms_engine.start(
                request.user,
                process,
                element_id=payload.validated_data["element"] or None,
                variables=payload.validated_data["variables"],
                business_key=payload.validated_data["business_key"],
                is_test=payload.validated_data["test"],
                responsibilities=payload.validated_data["responsibilities"],
                target_date=payload.validated_data.get("target_date"),
            )
        except DjangoValidationError as exc:
            if getattr(exc, "code", None) == "blocked":
                raise StartBlocked(exc.messages[0]) from exc
            raise
        return response.Response(
            ProcessInstanceSerializer(
                listed(ProcessInstance.objects.filter(pk=instance.pk)).get(),
                context=self.get_serializer_context(),
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(responses={200: OpenApiResponse(description="The choices of a new process's fields.")})
    @decorators.action(detail=False, methods=["get"])
    def choices(self, request):
        """What a new process may take, as its form offers it to you: units (those where you create processes),
        categories and parents ([{id, label}] each). owner is a person's user id: yours is in the MCP
        instructions. Then POST the process to this collection and its steps to its steps action."""
        from governance.management_views.catalog import _process_form

        form = _process_form(request)
        return response.Response(
            {
                name: [
                    {"id": str(value), "label": str(label)}
                    for value, label in form.fields[field].choices
                    if str(value)
                ]
                for name, field in (("units", "unit"), ("categories", "category"), ("parents", "parent"))
            }
        )

    @extend_schema(
        methods=["GET"],
        parameters=[OpenApiParameter("choices", bool, required=False)],
        responses={200: OpenApiResponse(description="The process's steps.")},
    )
    @extend_schema(
        methods=["POST"],
        request=ProcessStepsInputSerializer,
        responses={200: OpenApiResponse(description="The draft's steps as saved.")},
    )
    @decorators.action(detail=True, methods=["get", "post"])
    def steps(self, request, pk=None):
        """The process as a list of steps: those of its draft, else of the version in force (in_force), with
        problems (why the model is not a list of steps: edit it in the modeler) and publish_blockers (what keeps
        the owner from publishing the draft without review).

        POST replaces the draft's steps, opening a simplified edit when there is none; the model, its BPMN
        diagram and the step codes are generated. Publishing stays on the process page (draft.url). A step:
        code (from GET; omit for a new step), name, performer (starter, owner, binding:<responsibility key>,
        user:<id>, role:<id> or capability:<code>), unit (id; omit for the process unit), duration (planned
        working days), due_days, predecessors (step numbers counted from 1 in this list, or codes; omitted:
        the step before; []: starts with the process; several make the steps run in parallel), template (task
        template id), decision (a choice field key of that template), separate_from (codes of saved steps
        whose performer may not perform this one), evidence_required, description. responsibilities are
        people named when the process starts ({name, key?, default?: role:<id> or capability:<code>}); margin
        is the safety margin in working days; version (from GET draft.version) refuses to overwrite a newer
        edit. GET with choices=true adds, for whoever may edit the steps, the values the editor offers you
        (choices: performers, capability_pools as codes for capability:<code>, units, and templates with
        their decision fields; a responsibility's default takes a role:<id> performer or a capability pool)."""
        from governance.management_views import process_steps as editor
        from governance.services import bpm, bpm_steps

        process = self.get_object()
        if request.method == "POST":
            if not has_action_capability(
                request.user, CapabilityCode.PROCESSES_MANAGE, "update", unit_id=str(process.unit_id)
            ):
                raise PermissionDenied(
                    gettext("You cannot perform this process action in the participating units.")
                )
            if process.classification_level in editor.GROUPING:
                raise serializers.ValidationError(gettext("Categories and process groups have no steps."))
            payload = ProcessStepsInputSerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            values = payload.validated_data
            try:
                with transaction.atomic():  # a refused save opens no simplified edit
                    draft = bpm.steps_draft(request.user, process)
                    steps, responsibilities, problems, _frame = bpm_steps.steps_from_xml(draft.xml)
                    if problems:
                        raise DjangoValidationError(
                            gettext("This model is not a list of steps: edit it in the modeler.")
                        )
                    rows, kept, errors = editor.submitted_steps(
                        request.user, process, steps, responsibilities, values
                    )
                    if errors:
                        raise serializers.ValidationError(errors)
                    version = values.get("version")
                    bpm.save_steps(
                        request.user,
                        draft,
                        steps=rows,
                        responsibilities=kept,
                        version=draft.version if version is None else version,
                        margin=values.get("margin"),
                    )
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.messages) from exc
        choices = request.method == "GET" and request.query_params.get("choices") in {"true", "1"}
        return response.Response(editor.steps_payload(request.user, process, choices=choices))

    @extend_schema(
        request=ProcessMessageSerializer,
        parameters=[OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=False)],
        responses={
            202: inline_serializer(
                "ProcessMessageResult",
                {"instance": serializers.UUIDField(), "started": serializers.BooleanField()},
            ),
            404: OpenApiResponse(description="No process instance is waiting for this message."),
            409: OpenApiResponse(description="Several waiting elements match, or the process cannot start."),
            422: OpenApiResponse(description="The Idempotency-Key was already used for another message."),
        },
    )
    @decorators.action(detail=True, methods=["post"])
    def messages(self, request, pk=None):
        """Delivers a message to the instance waiting for it, or starts one at a message start."""
        process = self.get_object()
        bpms_engine.require_operator(request.user, process)  # a service account acts on its own roles
        payload = ProcessMessageSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if len(idempotency_key) > 120:
            raise serializers.ValidationError({"Idempotency-Key": gettext("Use at most 120 characters.")})
        if idempotency_key.startswith(bpms_engine.INTERNAL_KEY):
            raise serializers.ValidationError(
                {"Idempotency-Key": gettext("Keys starting with “govtic:” are reserved for the platform.")}
            )
        try:
            result = bpms_engine.correlate(
                request.user,
                process,
                name=payload.validated_data["name"],
                key=payload.validated_data["correlation_key"],
                payload=payload.validated_data["payload"],
                idempotency_key=idempotency_key or None,
                is_test=payload.validated_data["test"],
            )
        except DjangoValidationError as exc:
            refusals = {
                "missing": NothingWaiting,
                "ambiguous": AmbiguousMessage,
                "reused": IdempotencyKeyReused,
            }
            raise refusals.get(exc.code, StartBlocked)(exc.messages[0]) from exc
        return response.Response(result, status=status.HTTP_202_ACCEPTED)

    @extend_schema(responses={200: OpenApiTypes.STR}, operation_id="portfolio_processes_snapshot_diagram")
    @decorators.action(
        detail=True, methods=["get"], url_path=r"reference/diagram", permission_classes=[IsAuthenticated]
    )
    def reference_diagram(self, request, pk=None):
        """The page's own download: its checks and its file."""
        from governance.process_reference_views import snapshot_diagram_response

        return snapshot_diagram_response(request.user, pk)


class StartBlocked(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "start_blocked"


class NothingWaiting(APIException):
    status_code = status.HTTP_404_NOT_FOUND
    default_code = "not_waiting"


class AmbiguousMessage(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "ambiguous_message"


class IdempotencyKeyReused(APIException):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_code = "idempotency_key_reused"


def _readable_process_ids(user):
    """Primary keys of ITProcess records visible to ``user``, enforcing object visibility."""
    return authorized_queryset(
        ITProcess.objects.all(),
        user,
        roles=action_capability_candidates(CapabilityCode.PROCESSES_MANAGE, "read"),
    ).values("pk")


def _readable_processes(queryset, user, field):
    """Rows of the processes the user reads, the scope ``ITProcessViewSet`` lists."""
    process_filter = f"{field[: -len('__unit_id')]}_id__in" if field.endswith("__unit_id") else "pk__in"
    return queryset.filter(**{process_filter: _readable_process_ids(user)})


class ProcessInstanceViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProcessInstance.objects.all()  # narrowed in get_queryset
    serializer_class = ProcessInstanceSerializer
    permission_classes = [permissions.IsAuthenticated]
    # Whoever reads the instance reaches the action; the engine decides who may operate it.

    def get_serializer_class(self):
        return ProcessInstanceDetailSerializer if self.action == "retrieve" else ProcessInstanceSerializer

    def get_queryset(self):
        from work.permissions import project_queryset_for_user

        readable = _readable_processes(ProcessInstance.objects.all(), self.request.user, "process__unit_id")
        queryset = listed(
            ProcessInstance.objects.filter(
                Q(pk__in=readable.values("pk"))
                | Q(project__in=project_queryset_for_user(self.request.user, detail=True))
            )
        ).select_related("project")
        if self.action == "list":
            params = self.request.query_params
            if params.get("process"):
                queryset = queryset.filter(
                    process_id=serializers.UUIDField().run_validation(params["process"])
                )
            if params.get("state"):
                state = serializers.ChoiceField(ProcessInstance.State.choices).run_validation(params["state"])
                queryset = queryset.filter(state=state)
            if params.get("is_test"):
                queryset = queryset.filter(
                    is_test=serializers.BooleanField().run_validation(params["is_test"])
                )
        return queryset

    @extend_schema(request=inline_serializer("ProcessInstanceCancel", {"reason": serializers.CharField()}))
    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        instance = self.get_object()
        if not bpms_engine.operates_context(request.user, instance):
            bpms_engine.require_operator_or_manager(request.user, instance)
        bpms_engine.cancel(request.user, instance, reason=_request_reason(request))
        return response.Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=inline_serializer("ProcessInstanceSuspend", {"reason": serializers.CharField()}))
    @decorators.action(detail=True, methods=["post"])
    def suspend(self, request, pk=None):
        instance = self.get_object()
        bpms_engine.require_operator(request.user, instance.process)
        bpms_engine.suspend(request.user, instance, reason=_request_reason(request))
        return response.Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=inline_serializer("ProcessInstanceResume", {"reason": serializers.CharField()}))
    @decorators.action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        instance = self.get_object()
        bpms_engine.require_operator(request.user, instance.process)
        bpms_engine.resume(request.user, instance, reason=_request_reason(request))
        return response.Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=ProcessResponsibilityChangeSerializer)
    @decorators.action(detail=True, methods=["post"])
    def responsibility(self, request, pk=None):
        instance = self.get_object()
        bpms_engine.require_operator_or_manager(request.user, instance)
        payload = ProcessResponsibilityChangeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        bpms_engine.change_responsibility(
            request.user,
            instance,
            key=payload.validated_data["key"],
            value=payload.validated_data["value"],
        )
        return response.Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=ProcessCorrectionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def correct(self, request, pk=None):
        """Sets a variable of an instance while an open incident can be retried, so that Retry runs the step
        with it; refused otherwise."""
        instance = self.get_object()
        bpms_engine.require_operator(request.user, instance.process)
        payload = ProcessCorrectionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        bpms_engine.correct_variable(
            request.user,
            instance,
            name=payload.validated_data["name"],
            text=payload.validated_data["value"],
            reason=payload.validated_data["reason"],
        )
        return response.Response(self.get_serializer(self.get_object()).data)


class ProcessIncidentViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProcessIncident.objects.all()  # narrowed in get_queryset
    serializer_class = ProcessIncidentSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.PROCESSES_MANAGE,)
    analysis_scoped = True
    # Whoever reads the incident reaches the actions; the engine decides who may settle it.
    action_permission_names = {"retry": "read", "resolve": "read"}

    def get_queryset(self):
        queryset = _readable_processes(
            ProcessIncident.objects.select_related("instance__process", "instance__deployment", "token"),
            self.request.user,
            "instance__process__unit_id",
        )
        if self.action == "list":
            queryset = apply_active_unit_scope(queryset, self.request.user, "instance__process__unit_id")
            params = self.request.query_params
            if params.get("process"):
                process = serializers.UUIDField().run_validation(params["process"])
                queryset = queryset.filter(instance__process_id=process)
            if params.get("state"):
                state = serializers.ChoiceField(ProcessIncident.State.choices).run_validation(params["state"])
                queryset = queryset.filter(state=state)
        return queryset

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        bpms_engine.retry(request.user, self.get_object())
        return response.Response(self.get_serializer(self.get_object()).data)

    @extend_schema(request=inline_serializer("ProcessIncidentResolve", {"note": serializers.CharField()}))
    @decorators.action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        incident = self.get_object()
        bpms_engine.require_operator(request.user, incident.instance.process)
        bpms_engine.resolve(request.user, incident, note=_request_reason(request, "note"))
        return response.Response(self.get_serializer(self.get_object()).data)


class SupplierViewSet(viewsets.ModelViewSet):
    analysis_scoped = True
    queryset = Supplier.objects.select_related("category")
    serializer_class = SupplierSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.SUPPLIERS_MANAGE,)
    # Like the supplier pages: contract inspectors read the suppliers of their units' contracts.
    read_roles = (CapabilityCode.SUPPLIERS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)
    query_filters = {
        "q": QueryFilter(
            serializers.CharField(),
            lambda queryset, value: queryset.filter(
                Q(legal_name__icontains=value) | Q(trade_name__icontains=value) | Q(tax_id__icontains=value)
            ),
            "Legal name, trade name or tax identifier contains, as the supplier list's search.",
        ),
        "status": QueryFilter(
            serializers.ChoiceField(choices=SupplierStatus.choices),
            lambda queryset, value: queryset.filter(status=value),
            "Supplier status.",
        ),
        "currently_blocked": QueryFilter(
            serializers.BooleanField(),
            lambda queryset, value: (
                queryset.currently_blocked()
                if value
                else queryset.exclude(
                    Q(status=SupplierStatus.BLOCKED)
                    & (Q(blocked_until__isnull=True) | Q(blocked_until__gte=timezone.localdate()))
                )
            ),
            "true: suppliers currently blocked; false: all others.",
        ),
    }

    def get_queryset(self):
        queryset = scoped_suppliers(self.request.user).select_related("category")
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    def _check_global_write(self):
        if not has_action_capability(
            self.request.user,
            CapabilityCode.SUPPLIERS_MANAGE,
            _request_action(self, self.request),
            unit_id="",
        ):
            raise PermissionDenied(gettext("Suppliers require global scope."))

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        lock_graph()
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        self._check_global_write()
        try:
            serializer.save()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    def perform_update(self, serializer):
        self._check_global_write()
        try:
            serializer.save()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    def perform_destroy(self, instance):
        self._check_global_write()
        try:
            instance.delete()
        except ProtectedError as exc:
            raise ProtectedDeletionConflict(
                gettext("This supplier has linked records and cannot be deleted.")
            ) from exc


class ContractViewSet(ScopedModelViewSet):
    # Like the web pages, contracts are closed, not deleted.
    http_method_names = ["get", "post", "put", "patch", "head", "options"]
    queryset = Contract.objects.select_related("supplier", "unit").prefetch_related("assignments")
    serializer_class = ContractSerializer
    write_roles = (CapabilityCode.CONTRACTS_MANAGE,)
    read_roles = (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)
    action_permission_names = {"close": "update", "reopen": "update", "request_renewal_planning": "update"}
    # The contract list's rules (governance.services.contracts.filter_contracts), without its default tab.
    query_filters = {
        "q": QueryFilter(
            serializers.CharField(),
            lambda queryset, value: queryset.filter(contract_search_q(value)),
            "Number, object or supplier name contains, as the contract list's search.",
        ),
        "unit": QueryFilter(
            serializers.UUIDField(),
            lambda queryset, value: queryset.filter(unit_id=value),
            "Contracts of this organizational unit.",
        ),
        "status": QueryFilter(
            serializers.ChoiceField(choices=[value for value, _label in CONTRACT_STATUS_TABS]),
            lambda queryset, value: contracts_with_status(queryset, value, timezone.localdate()),
            "Effective status, as the contract list's tabs: an active contract past its end date is EXPIRED.",
        ),
        "expires_within": QueryFilter(
            serializers.IntegerField(min_value=0, max_value=36500),
            lambda queryset, value: contracts_expiring_within(queryset, value, timezone.localdate()),
            "Current term ends between today and this many days from today, as the list's validity filter.",
        ),
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    @staticmethod
    def _lock_supplier_from_request(request) -> None:
        from governance.services.finance import _is_uuid

        supplier_id = request.data.get("supplier") if hasattr(request.data, "get") else None
        if supplier_id and _is_uuid(str(supplier_id)):
            Supplier.objects.select_for_update().filter(pk=supplier_id).first()

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        lock_graph()
        self._lock_supplier_from_request(request)
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        lock_graph()
        self._lock_supplier_from_request(request)
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        previous_decision = serializer.instance.renewal_decision
        ensure_contract_open(serializer.instance)
        super().perform_update(serializer)
        if (
            serializer.instance.renewal_decision
            in {ContractRenewalDecision.WILL_NOT_RENEW, ContractRenewalDecision.NEW_PROCUREMENT}
            and serializer.instance.renewal_decision != previous_decision
        ):
            from work.flows import cancel_for_subject

            cancel_for_subject(
                "contract-renewal",
                serializer.instance.pk,
                actor=self.request.user,
                reason=gettext("Renewal decision changed to not renew."),
            )

    @decorators.action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        contract = self.get_object()
        warnings = [str(issue) for issue in close_contract_warnings(contract)]
        contract = close_contract(
            actor=request.user,
            contract=contract,
            reason=_request_reason(request),
            objectives=str(request.data.get("final_objectives") or ""),
            lessons_learned=str(request.data.get("final_lessons_learned") or ""),
            report_url=str(request.data.get("final_report_url") or ""),
        )
        data = self.get_serializer(contract).data
        data["warnings"] = warnings
        return response.Response(data)

    @decorators.action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        contract = reopen_contract(
            actor=request.user, contract=self.get_object(), reason=_request_reason(request)
        )
        return response.Response(self.get_serializer(contract).data)

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"], url_path="request-renewal-planning")
    def request_renewal_planning(self, request, pk=None):
        from governance.services.contracts import request_renewal_planning

        contract = self.get_object()
        request_renewal_planning(contract, request.user)
        return response.Response(self.get_serializer(contract).data)


class ContractChildViewSet(viewsets.ModelViewSet):
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.CONTRACTS_INSPECT,)
    contract_field = "contract__unit_id"

    def get_queryset(self):
        if self.request.method in permissions.SAFE_METHODS:
            roles = tuple(
                candidate
                for role in getattr(self, "read_roles", ()) or self.write_roles
                for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
        queryset = scope_queryset(super().get_queryset(), self.request.user, self.contract_field, roles=roles)
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    def _check_contract_scope(self, serializer):
        contract = serializer.validated_data.get("contract")
        if contract is None and serializer.instance is not None:
            contract = serializer.instance.contract
        action = _request_action(self, self.request)
        if not contract or not any(
            has_action_capability(
                self.request.user,
                role,
                action,
                unit_id=str(contract.unit_id),
            )
            for role in self.write_roles
        ):
            raise PermissionDenied(gettext("The contract is outside the scope of your unit."))
        self._check_open(contract)

    def _check_open(self, contract):
        # The ledger keeps settling a closed contract; FinancialEntry.clean() limits what it takes.
        if self.queryset.model is not FinancialEntry:
            ensure_contract_open(contract)

    # Lock first, then read: the record and its contract are loaded after a close or an addendum that
    # committed while this request waited, as the web pages and ContractViewSet do.
    def create(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_graph()
            return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_graph()
            return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_graph()
            return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        self._check_contract_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        # Moving a record off a closed contract changes that contract too.
        self._check_open(serializer.instance.contract)
        self._check_contract_scope(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        self._check_open(instance.contract)
        super().perform_destroy(instance)


class InstrumentViewSet(ContractChildViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = ContractInstrument.objects.select_related("contract")
    serializer_class = ContractInstrumentSerializer


class AssignmentViewSet(ContractChildViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = ContractAssignment.objects.select_related("contract", "user")
    serializer_class = ContractAssignmentSerializer

    # The designated user is told, as on the page; the notice is sent once per person and designation.
    def perform_create(self, serializer):
        super().perform_create(serializer)
        if serializer.instance.user_id:
            notify_assignment(serializer.instance, self.request.user)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        if serializer.instance.user_id:
            notify_assignment(serializer.instance, self.request.user)


def _contract_filter():
    return QueryFilter(
        serializers.UUIDField(),
        lambda queryset, value: queryset.filter(contract_id=value),
        "Records of this contract.",
    )


class FinancialEntryViewSet(ContractChildViewSet):
    queryset = FinancialEntry.objects.filter(contract__isnull=False).select_related("contract")
    serializer_class = FinancialEntrySerializer
    query_filters = {
        "contract": _contract_filter(),
        "entry_type": QueryFilter(
            serializers.ChoiceField(choices=FinancialEntryType.choices),
            lambda queryset, value: queryset.filter(entry_type=value),
            "Entries of this type.",
        ),
    }
    write_roles = (CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)
    # Whoever reads the contract reads its ledger, as on the contract page.
    read_roles = CONTRACT_READERS

    def perform_destroy(self, instance):
        raise serializers.ValidationError(gettext(RECORDED_ENTRY_MESSAGE))


class ContractObligationViewSet(ContractChildViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = ContractObligation.objects.select_related("contract", "owner", "frequency")
    serializer_class = ContractObligationSerializer
    query_filters = {
        "contract": _contract_filter(),
        "status": QueryFilter(
            serializers.ChoiceField(choices=ObligationStatus.choices),
            lambda queryset, value: queryset.filter(status=value),
            "Obligations in this status.",
        ),
        "overdue": QueryFilter(
            serializers.BooleanField(),
            lambda queryset, value: (queryset.filter if value else queryset.exclude)(
                ContractObligation.overdue_q()
            ),
            "true: pending obligations past their deadline (is_overdue); false: the others.",
        ),
    }


class ContractPerformanceReviewViewSet(ContractChildViewSet):
    admin_actions = {"reassign", "reassign_preparer"}
    action_permission_names = {"reassign_preparer": "reassign"}
    queryset = ContractPerformanceReview.objects.select_related(
        "contract", "prepared_by", "reviewer", "approved_by"
    ).prefetch_related("measurements__indicator")
    serializer_class = ContractPerformanceReviewSerializer
    write_roles = (CapabilityCode.CONTRACTS_INSPECT,)
    action_write_roles = {
        "return_item": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
        "approve": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
        "reassign": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
        "reassign_preparer": (CapabilityCode.CONTRACTS_INSPECT_REVIEW,),
    }

    def get_queryset(self):
        unit_ids = (
            None
            if globally_scoped(self.request.user, capability=CapabilityCode.CONTRACTS_INSPECT)
            or globally_scoped(self.request.user, capability=CapabilityCode.CONTRACTS_INSPECT_REVIEW)
            else permitted_unit_ids(self.request.user, capability=CapabilityCode.CONTRACTS_INSPECT)
            | permitted_unit_ids(self.request.user, capability=CapabilityCode.CONTRACTS_INSPECT_REVIEW)
        )
        return visible_contract_reviews(
            super().get_queryset(),
            self.request.user,
            unit_ids,
        )

    def _check_measurements(self, serializer):
        measurements = serializer.validated_data.get("measurements")
        if measurements is None:
            return
        contract = serializer.validated_data.get("contract")
        if contract is None and serializer.instance is not None:
            contract = serializer.instance.contract
        allowed = visible_indicator_measurements_for_units(
            IndicatorMeasurement.objects.filter(
                indicator__contract=contract,
                state=MeasurementState.APPROVED,
            ),
            self.request.user,
            {str(contract.unit_id)},
        )
        allowed_ids = set(allowed.values_list("pk", flat=True))
        if any(item.pk not in allowed_ids for item in measurements):
            raise PermissionDenied(
                gettext("A linked measurement is outside the visible scope of the monitoring record.")
            )

    def perform_create(self, serializer):
        self._check_contract_scope(serializer)
        self._check_measurements(serializer)
        serializer.save(prepared_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied(gettext("Only editable monitoring records can be changed."))
        if serializer.instance.prepared_by_id != self.request.user.pk:
            raise PermissionDenied(gettext("Only those who prepared the monitoring record can change it."))
        self._check_measurements(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        from governance.services.oversight import discard_contract_review

        try:
            discard_contract_review(instance, self.request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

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
            review = return_contract_review(self.get_object(), request.user, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        review = self.get_object()
        try:
            review = approve_contract_review(review, request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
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
            review = reassign_contract_review(review, request.user, reviewer, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)

    @decorators.action(detail=True, methods=["post"], url_path="reassign-preparer")
    def reassign_preparer(self, request, pk=None):
        review = self.get_object()
        preparer_id = _request_reviewer_id(request, "preparer", gettext("Select the preparer."))
        preparer = get_user_model().objects.filter(pk=preparer_id).first()
        try:
            review = reassign_contract_preparer(
                review, request.user, preparer, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(review).data)


class ICTStrategicObjectiveViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ICTStrategicObjective.objects.all()
    serializer_class = ICTStrategicObjectiveSerializer
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, *args, **kwargs):
        items = objective_catalog(request.user)
        page = self.paginate_queryset(items)
        serializer = self.get_serializer(page if page is not None else items, many=True)
        return (
            self.get_paginated_response(serializer.data)
            if page is not None
            else response.Response(serializer.data)
        )

    def retrieve(self, request, *args, **kwargs):
        item = next(
            (objective for objective in objective_catalog(request.user) if str(objective.pk) == kwargs["pk"]),
            None,
        )
        if item is None:
            raise Http404
        return response.Response(self.get_serializer(item).data)


class GovernanceDecisionViewSet(ScopedModelViewSet):
    queryset = GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective")
    serializer_class = GovernanceDecisionSerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)
    action_permission_names = {"start": "update", "implement": "update", "cancel": "update"}

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        lock_graph()
        locked = GovernanceDecision.objects.select_for_update().get(pk=self.get_object().pk)
        if locked.status in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}:
            raise PermissionDenied(gettext("Implemented or cancelled decisions are closed records."))
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        if serializer.instance.status in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}:
            raise PermissionDenied(gettext("Implemented or cancelled decisions are closed records."))
        super().perform_update(serializer)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        lock_graph()
        locked = GovernanceDecision.objects.select_for_update().get(pk=self.get_object().pk)
        self.perform_destroy(locked)
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance):
        if instance.status != DecisionStatus.OPEN:
            raise PermissionDenied(gettext("Only pending decisions can be deleted."))
        instance.delete()

    @extend_schema(request=GovernanceDecisionStartInputSerializer, responses=GovernanceDecisionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        payload = GovernanceDecisionStartInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        decision = start_decision(
            self.get_object(), request.user, status_note=payload.validated_data.get("status_note") or ""
        )
        return response.Response(self.get_serializer(decision).data)

    @extend_schema(request=GovernanceDecisionImplementInputSerializer, responses=GovernanceDecisionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def implement(self, request, pk=None):
        payload = GovernanceDecisionImplementInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        decision = implement_decision(
            self.get_object(), request.user, evidence_url=payload.validated_data.get("evidence_url") or ""
        )
        return response.Response(self.get_serializer(decision).data)

    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        decision = cancel_decision(self.get_object(), request.user, reason=_request_reason(request))
        return response.Response(self.get_serializer(decision).data)


def _scoped_governance_queryset(queryset, user):
    if not any(
        has_action_capability(user, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
    ):
        return queryset.none()
    if globally_scoped(user, GOVERNANCE_READ_CAPABILITIES):
        return apply_active_unit_scope(queryset, user)
    unit_ids = permitted_unit_ids(user, GOVERNANCE_READ_CAPABILITIES)
    return apply_active_unit_scope(queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids)), user)


def _scoped_guiding_document_queryset(queryset, user):
    return _scoped_governance_queryset(queryset, user)


class GovernanceBodyViewSet(ScopedModelViewSet):
    queryset = GovernanceBody.objects.select_related("unit", "chair").prefetch_related("members")
    serializer_class = GovernanceBodySerializer
    read_roles = GOVERNANCE_READ_CAPABILITIES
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
                gettext("Instances linked to normative decisions or revisions cannot be deleted.")
            ) from exc


def _planning_restricted_cycle_ids(user) -> set:
    return {
        cycle.pk for cycle in scoped_planning_cycles(user) if can_view_cycle(user, cycle, restricted=True)
    }


class PlanningCycleViewSet(viewsets.ModelViewSet):
    queryset = PlanningCycle.objects.select_related(
        "template", "owner", "preparation_body", "inventory_body", "final_body"
    ).prefetch_related("covered_units", "team_memberships")
    serializer_class = PlanningCycleSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return scoped_planning_cycles(self.request.user)

    @transaction.atomic
    def perform_create(self, serializer):
        cycle = serializer.save(created_by=self.request.user)
        # As the page: a body in which no one can record its decision is a dead end (R4-PLAN-01).
        if unstaffed := unstaffed_cycle_bodies(cycle):
            raise serializers.ValidationError(unstaffed)
        initialize_cycle(cycle, self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        locked = lock_cycle_for_edit(serializer.instance.pk)
        requested_scope = serializer.validated_data.get("scope", locked.scope)
        requested_units = serializer.validated_data.get("covered_units", list(locked.covered_units.all()))
        requested_owner = serializer.validated_data.get("owner", locked.owner)
        ensure_cycle_update_scope(
            self.request.user,
            locked,
            requested_scope=requested_scope,
            requested_units=requested_units,
            requested_owner=requested_owner,
        )
        serializer.instance = locked
        changed_bodies = [
            name
            for name in CYCLE_BODY_FIELDS
            if name in serializer.validated_data and serializer.validated_data[name] != getattr(locked, name)
        ]
        mode = serializer.validated_data.pop("mode", locked.mode)
        serializer.instance = configure_plan_organization(locked, self.request.user, mode)
        cycle = serializer.save()
        if unstaffed := unstaffed_cycle_bodies(cycle, changed_bodies):
            raise serializers.ValidationError(unstaffed)
        apply_cycle_edit(cycle, locked)

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Planning cycles preserve history and cannot be deleted."))

    @extend_schema(
        request=PlanningAnnualCloneInputSerializer,
        responses={
            201: inline_serializer(
                name="PlanningAnnualReviewResult",
                fields={
                    "foundation": serializers.UUIDField(),
                    "plan_revisions": serializers.ListField(child=serializers.UUIDField()),
                },
            )
        },
    )
    @decorators.action(detail=True, methods=["post"], url_path="clone-annual-revision")
    def clone_annual(self, request, pk=None):
        input_serializer = PlanningAnnualCloneInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        foundation, revisions = clone_annual_cycle(
            self.get_object(),
            request.user,
            **input_serializer.validated_data,
        )
        return response.Response(
            {
                "foundation": str(foundation.pk),
                "plan_revisions": [str(item.pk) for item in revisions],
            },
            status=status.HTTP_201_CREATED,
        )


class PlanningTeamMemberViewSet(viewsets.ModelViewSet):
    queryset = PlanningTeamMember.objects.select_related("cycle", "user", "unit")
    serializer_class = PlanningTeamMemberSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(cycle__in=scoped_planning_cycles(self.request.user))
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(~Q(visibility=PlanningVisibility.RESTRICTED) | Q(cycle_id__in=restricted_ids))

    def perform_create(self, serializer):
        cycle = serializer.validated_data["cycle"]
        ensure_cycle_manager(self.request.user, cycle, action="create")
        serializer.save()

    def perform_update(self, serializer):
        ensure_cycle_manager(self.request.user, serializer.instance.cycle, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        raise PermissionDenied(
            gettext("Disable participation to preserve the historical composition of the team.")
        )


class PlanningFoundationRevisionViewSet(viewsets.ModelViewSet):
    queryset = PlanningFoundationRevision.objects.select_related(
        "cycle", "predecessor", "submitted_by", "decision_recorder"
    )
    serializer_class = PlanningFoundationRevisionSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONObjectParser, MultiPartParser, FormParser]

    def get_queryset(self):
        return self.queryset.filter(cycle__in=scoped_planning_cycles(self.request.user))

    @transaction.atomic
    def perform_create(self, serializer):
        cycle = serializer.validated_data["cycle"]
        ensure_cycle_manager(self.request.user, cycle, action="create")
        predecessor = cycle.current_foundation
        revision = next_revision_number(cycle.foundation_revisions)
        serializer.save(
            predecessor=predecessor,
            revision=revision,
            created_by=self.request.user,
        )

    def perform_update(self, serializer):
        ensure_cycle_manager(self.request.user, serializer.instance.cycle, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        ensure_cycle_manager(self.request.user, instance.cycle, action="delete")
        instance.delete()

    def _submit(self, request, service):
        input_serializer = PlanningRecorderInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        recorder = _planning_recorder(input_serializer.validated_data["recorder"])
        item = service(self.get_object(), request.user, recorder)
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="submit-work-plan")
    def submit_work_plan_action(self, request, pk=None):
        return self._submit(request, submit_work_plan)

    @decorators.action(detail=True, methods=["post"], url_path="decide-work-plan")
    def decide_work_plan_action(self, request, pk=None):
        item = decide_work_plan(self.get_object(), request.user, **_planning_decision_payload(request))
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="open-campaign")
    def open_campaign(self, request, pk=None):
        foundation = self.get_object()
        try:
            campaign = open_need_campaign(foundation.need_campaign, request.user)
        except (DjangoValidationError, ObjectDoesNotExist) as exc:
            if isinstance(exc, DjangoValidationError):
                raise
            raise serializers.ValidationError(gettext("Register the campaign before you open it.")) from exc
        return response.Response({"id": campaign.pk, "state": campaign.state})

    @decorators.action(detail=True, methods=["post"], url_path="close-campaign")
    def close_campaign(self, request, pk=None):
        foundation = self.get_object()
        try:
            campaign = close_need_campaign(foundation.need_campaign, request.user)
        except ObjectDoesNotExist as exc:
            raise serializers.ValidationError(gettext("Register the campaign before you close it.")) from exc
        return response.Response({"id": campaign.pk, "state": campaign.state})

    @decorators.action(detail=True, methods=["post"], url_path="consolidate-campaign")
    def consolidate_campaign(self, request, pk=None):
        foundation = self.get_object()
        try:
            campaign = consolidate_need_campaign(foundation.need_campaign, request.user)
        except ObjectDoesNotExist as exc:
            raise serializers.ValidationError(
                gettext("Register the campaign before you consolidate it.")
            ) from exc
        return response.Response({"id": campaign.pk, "state": campaign.state})

    @decorators.action(detail=True, methods=["post"], url_path="submit-inventory")
    def submit_inventory_action(self, request, pk=None):
        return self._submit(request, submit_inventory)

    @decorators.action(detail=True, methods=["post"], url_path="decide-inventory")
    def decide_inventory_action(self, request, pk=None):
        item = decide_inventory(self.get_object(), request.user, **_planning_decision_payload(request))
        return response.Response(self.get_serializer(item).data)


class PlanningNeedCampaignViewSet(viewsets.ModelViewSet):
    queryset = PlanningNeedCampaign.objects.select_related("foundation__cycle", "created_by").order_by(
        "-created_at", "pk"
    )
    serializer_class = PlanningNeedCampaignSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return self.queryset.filter(foundation__cycle__in=scoped_planning_cycles(self.request.user)).order_by(
            "-created_at", "pk"
        )

    def perform_create(self, serializer):
        foundation = serializer.validated_data["foundation"]
        ensure_cycle_manager(self.request.user, foundation.cycle, action="create")
        serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        ensure_cycle_manager(self.request.user, serializer.instance.foundation.cycle, action="update")
        if serializer.instance.state != PlanningNeedCampaignState.DRAFT:
            raise serializers.ValidationError(gettext("Only a draft campaign can be edited."))
        serializer.save()

    def perform_destroy(self, instance):
        ensure_cycle_manager(self.request.user, instance.foundation.cycle, action="delete")
        if instance.state != PlanningNeedCampaignState.DRAFT or instance.needs.exists():
            raise serializers.ValidationError(
                gettext("The campaign already has history and cannot be deleted.")
            )
        instance.delete()


class PlanningFoundationContentViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(foundation__cycle__in=scoped_planning_cycles(self.request.user))
        if any(field.name == "visibility" for field in queryset.model._meta.fields):
            restricted_ids = _planning_restricted_cycle_ids(self.request.user)
            queryset = queryset.filter(
                ~Q(visibility=PlanningVisibility.RESTRICTED) | Q(foundation__cycle_id__in=restricted_ids)
            )
        return queryset

    def perform_create(self, serializer):
        foundation = serializer.validated_data["foundation"]
        ensure_cycle_manager(self.request.user, foundation.cycle, action="create")
        serializer.save()

    def perform_update(self, serializer):
        ensure_cycle_manager(self.request.user, serializer.instance.foundation.cycle, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        ensure_cycle_manager(self.request.user, instance.foundation.cycle, action="delete")
        instance.delete()


class PlanningReferenceDocumentViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningReferenceDocument.objects.select_related("foundation__cycle")
    serializer_class = PlanningReferenceDocumentSerializer


class PlanningGuidingDocumentViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningGuidingDocument.objects.select_related(
        "foundation__cycle", "document_revision__document"
    )
    serializer_class = PlanningGuidingDocumentSerializer


class PlanningPrincipleViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningPrinciple.objects.select_related("foundation__cycle")
    serializer_class = PlanningPrincipleSerializer


class PlanningSWOTItemViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningSWOTItem.objects.select_related("foundation__cycle").order_by(
        "kind", "sort_order", "pk"
    )
    serializer_class = PlanningSWOTItemSerializer

    def get_queryset(self):
        return super().get_queryset().order_by("kind", "sort_order", "pk")


class PlanningStakeholderViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningStakeholder.objects.select_related("foundation__cycle")
    serializer_class = PlanningStakeholderSerializer


class PlanningMaturityAssessmentViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningMaturityAssessment.objects.select_related("foundation__cycle", "compliance_program")
    serializer_class = PlanningMaturityAssessmentSerializer


class PlanningCapabilityAssessmentViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningCapabilityAssessment.objects.select_related("foundation__cycle", "business_capability")
    serializer_class = PlanningCapabilityAssessmentSerializer


class PlanningFoundationSectionViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningFoundationSection.objects.select_related("foundation__cycle", "template_section")
    serializer_class = PlanningFoundationSectionSerializer


class PlanningPriorityCriterionViewSet(PlanningFoundationContentViewSet):
    queryset = PlanningPriorityCriterion.objects.select_related("foundation__cycle")
    serializer_class = PlanningPriorityCriterionSerializer


class ICTPlanViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ICTPlan.objects.select_related("cycle", "current_revision")
    serializer_class = ICTPlanSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONObjectParser, MultiPartParser, FormParser]

    def get_queryset(self):
        return self.queryset.filter(cycle__in=scoped_planning_cycles(self.request.user))

    @extend_schema(request=ICTPlanRevisionSerializer, responses={201: ICTPlanRevisionSerializer})
    @decorators.action(detail=True, methods=["post"], url_path="revise")
    def revise(self, request, pk=None):
        plan = self.get_object()
        data = request.data.copy()
        data["plan"] = str(plan.pk)
        command = ICTPlanRevisionSerializer(data=data, context={"request": request}, partial=True)
        command.validators = []
        command.is_valid(raise_exception=True)
        values = dict(command.validated_data)
        values.pop("plan")
        revision = create_plan_revision(plan, request.user, **values)
        return response.Response(
            ICTPlanRevisionSerializer(revision, context={"request": request}).data, status=201
        )

    @extend_schema(request=PlanningNextTacticalInputSerializer, responses={201: ICTPlanRevisionSerializer})
    @decorators.action(detail=True, methods=["post"], url_path="next-tactical-plan")
    def next_tactical_plan(self, request, pk=None):
        command = PlanningNextTacticalInputSerializer(data=request.data)
        command.is_valid(raise_exception=True)
        revision = create_next_tactical_plan(self.get_object(), request.user, **command.validated_data)
        return response.Response(
            ICTPlanRevisionSerializer(revision, context={"request": request}).data, status=201
        )

    @decorators.action(detail=True, methods=["post"], url_path="authority")
    def configure_authority(self, request, pk=None):
        from governance.planning_value_api import run
        from governance.services import planning_assurance

        class Authority(serializers.Serializer):
            body = serializers.PrimaryKeyRelatedField(
                queryset=planning_assurance.related(request.user, GovernanceBody),
                required=False,
                allow_null=True,
                default=None,
            )

        command = Authority(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(
            planning_assurance.configure_authority,
            request.user,
            self.get_object(),
            command.validated_data["body"],
        )
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="record-history")
    def register_history(self, request, pk=None):
        plan = self.get_object()
        input_serializer = PlanningLegacyInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        values = input_serializer.validated_data
        strategic = None
        strategic_id = values.pop("strategic_plan_revision", None)
        if strategic_id:
            strategic = get_object_or_404(
                ICTPlanRevision.objects.filter(plan__cycle=plan.cycle),
                pk=strategic_id,
            )
        revision = register_legacy_plan(
            plan,
            request.user,
            recorder=_planning_recorder(values.pop("recorder")),
            strategic_plan_revision=strategic,
            signed_upload=values.pop("signed_pdf"),
            decision_upload=values.pop("decision_evidence", None),
            **values,
        )
        return response.Response(
            ICTPlanRevisionSerializer(revision, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class ICTPlanRevisionViewSet(viewsets.ModelViewSet):
    queryset = ICTPlanRevision.objects.select_related(
        "plan__cycle", "foundation", "predecessor", "strategic_plan_revision"
    ).prefetch_related("artifacts", "decisions")
    serializer_class = ICTPlanRevisionSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONObjectParser, MultiPartParser, FormParser]

    def get_queryset(self):
        return self.queryset.filter(plan__cycle__in=scoped_planning_cycles(self.request.user))

    @transaction.atomic
    def perform_create(self, serializer):
        plan = serializer.validated_data["plan"]
        ensure_cycle_manager(self.request.user, plan.cycle, action="create")
        values = dict(serializer.validated_data)
        values.pop("plan")
        serializer.instance = create_plan_revision(plan, self.request.user, **values)

    def perform_update(self, serializer):
        ensure_cycle_manager(self.request.user, serializer.instance.plan.cycle, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        ensure_cycle_manager(self.request.user, instance.plan.cycle, action="delete")
        instance.delete()

    @decorators.action(detail=True, methods=["post"], url_path="submit")
    def submit_revision_action(self, request, pk=None):
        input_serializer = PlanningRecorderInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        item = submit_plan_revision(
            self.get_object(),
            request.user,
            _planning_recorder(input_serializer.validated_data["recorder"]),
        )
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="decide")
    def decide_revision_action(self, request, pk=None):
        revision = self.get_object()
        expected_state = {"appraise_revision": "APPRAISAL", "final_approval": "REVIEW"}.get(
            self.action, request.data.get("expected_state", revision.state)
        )
        if expected_state not in {"APPRAISAL", "REVIEW"}:
            raise serializers.ValidationError(gettext("Specify the committee or final approval stage."))
        item = decide_plan_revision(
            revision, request.user, expected_state=expected_state, **_planning_decision_payload(request)
        )
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="appraise")
    def appraise_revision(self, request, pk=None):
        if self.get_object().state != ICTPlanRevisionState.APPRAISAL:
            raise serializers.ValidationError(gettext("The revision is not awaiting committee appraisal."))
        return self.decide_revision_action(request, pk)

    @decorators.action(detail=True, methods=["post"], url_path="final-approval")
    def final_approval(self, request, pk=None):
        if self.get_object().state != "REVIEW":
            raise serializers.ValidationError(gettext("The revision is not awaiting final approval."))
        return self.decide_revision_action(request, pk)

    @decorators.action(detail=True, methods=["post"], url_path="upload-signed")
    def upload_signed(self, request, pk=None):
        upload = request.FILES.get("file")
        if upload is None:
            raise serializers.ValidationError({"file": gettext("Send the signed PDF.")})
        artifact = upload_signed_artifact(
            self.get_object(),
            request.user,
            kind=request.data.get("kind", PlanningArtifactKind.SIGNED_INTERNAL),
            upload=upload,
        )
        return response.Response(
            {"id": artifact.pk, "kind": artifact.kind, "sha256": artifact.sha256},
            status=status.HTTP_201_CREATED,
        )

    @decorators.action(detail=True, methods=["post"], url_path="withdraw-artifact")
    def withdraw_artifact_action(self, request, pk=None):
        artifact = get_object_or_404(
            PlanningArtifact,
            pk=request.data.get("artifact"),
            plan_revision=self.get_object(),
        )
        artifact = withdraw_artifact(
            artifact,
            request.user,
            reason=_request_reason(request),
        )
        return response.Response({"id": artifact.pk, "state": artifact.state})

    @extend_schema(
        responses={200: OpenApiTypes.BINARY},
        parameters=[
            OpenApiParameter(
                "kind",
                str,
                OpenApiParameter.PATH,
                enum=["inventory", "actions", "personnel", "budget", "risks"],
            )
        ],
    )
    @decorators.action(
        detail=True,
        methods=["get"],
        # Any kind reaches the page's view, which refuses an unknown one with 404.
        url_path=r"spreadsheets/(?P<kind>[^/.]+)\.xlsx",
        permission_classes=[IsAuthenticated],
    )
    def spreadsheet(self, request, pk=None, kind=None):
        """The page's own download: its checks and its file."""
        from governance.management_views.planning import planning_revision_spreadsheet

        return planning_revision_spreadsheet(request._request, revision_pk=pk, kind=kind)


class PlanningArtifactViewSet(viewsets.GenericViewSet):
    """A plan revision's artifact file, through its page's own download: its checks and its file."""

    queryset = PlanningArtifact.objects.none()
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    @decorators.action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        from governance.management_views.planning import planning_artifact_download

        return planning_artifact_download(request._request, pk)


class PlanningNeedViewSet(viewsets.ModelViewSet):
    queryset = PlanningNeed.objects.select_related(
        "campaign__foundation__cycle", "unit", "requester", "merged_into"
    ).prefetch_related("scores", "services", "processes", "contracts")
    serializer_class = PlanningNeedSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(
            campaign__foundation__cycle__in=scoped_planning_cycles(self.request.user)
        )
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            ~Q(visibility=PlanningVisibility.RESTRICTED)
            | Q(campaign__foundation__cycle_id__in=restricted_ids)
        )

    def _validate_relations(self, serializer, campaign):
        allowed_unit_ids = set(
            need_contributor_units(self.request.user, campaign).values_list("pk", flat=True)
        )
        for field in (
            "services",
            "processes",
            "contracts",
            "products",
            "applications",
            "configuration_items",
        ):
            values = serializer.validated_data.get(field)
            if values is not None and any(
                item.unit_id not in allowed_unit_ids
                or not authorized_queryset(type(item).objects.filter(pk=item.pk), self.request.user).exists()
                for item in values
            ):
                raise PermissionDenied(gettext("A related object is outside its scope of contribution."))

    @transaction.atomic
    def perform_create(self, serializer):
        lock_graph()
        campaign = PlanningNeedCampaign.objects.select_for_update().get(
            pk=serializer.validated_data["campaign"].pk
        )
        unit = serializer.validated_data["unit"]
        ensure_need_contributor(self.request.user, campaign, unit)
        self._validate_relations(serializer, campaign)
        ensure_need_campaign_collecting(campaign)
        serializer.save(requester=self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        lock_graph()
        item = serializer.instance
        campaign = PlanningNeedCampaign.objects.select_for_update().get(
            pk=serializer.validated_data.get("campaign", item.campaign).pk
        )
        item = PlanningNeed.objects.select_for_update().get(pk=item.pk)
        serializer.instance = item
        unit = serializer.validated_data.get("unit", item.unit)
        ensure_need_contributor(self.request.user, campaign, unit)
        self._validate_relations(serializer, campaign)
        if item.requester_id != self.request.user.pk or item.state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise PermissionDenied(gettext("The need is not editable by you."))
        ensure_need_campaign_collecting(campaign, need=item)
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_graph()
        campaign = PlanningNeedCampaign.objects.select_for_update().get(pk=instance.campaign_id)
        instance = PlanningNeed.objects.select_for_update().get(pk=instance.pk)
        ensure_need_contributor(self.request.user, campaign, instance.unit)
        if instance.requester_id != self.request.user.pk or instance.state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise PermissionDenied(gettext("Need cannot be deleted by you."))
        ensure_need_campaign_collecting(campaign, need=instance)
        instance.delete()

    @decorators.action(detail=True, methods=["post"], url_path="submit")
    def submit_need_action(self, request, pk=None):
        item = submit_need(self.get_object(), request.user)
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="triage")
    def triage(self, request, pk=None):
        data = request.data
        need = self.get_object()
        merged_into = None
        if data.get("merged_into"):
            merge_candidates = PlanningNeed.objects.filter(campaign=need.campaign)
            if not can_view_cycle(request.user, need.campaign.foundation.cycle, restricted=True):
                merge_candidates = merge_candidates.exclude(visibility=PlanningVisibility.RESTRICTED)
            merged_into = get_object_or_404(merge_candidates, pk=data["merged_into"])
        item = triage_need(
            need,
            request.user,
            outcome=serializers.ChoiceField(
                choices=[
                    PlanningNeedState.RETURNED,
                    PlanningNeedState.ACCEPTED,
                    PlanningNeedState.MERGED,
                    PlanningNeedState.REJECTED,
                ]
            ).run_validation(data.get("outcome")),
            reason=serializers.CharField(allow_blank=True).run_validation(data.get("reason", "")),
            merged_into=merged_into,
        )
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="score")
    def score(self, request, pk=None):
        raw_scores = request.data.get("scores")
        if not isinstance(raw_scores, dict):
            raise serializers.ValidationError({"scores": gettext("Report an object of notes by criterion.")})
        values = {}
        for code, item in raw_scores.items():
            if not isinstance(item, dict) or "value" not in item:
                raise serializers.ValidationError(
                    {"scores": gettext("Invalid note for {value0}.").format(value0=f"{code}")}
                )
            values[code] = (
                serializers.IntegerField(min_value=0, max_value=5).run_validation(item["value"]),
                serializers.CharField(allow_blank=True).run_validation(item.get("rationale", "")),
            )
        item = score_need(self.get_object(), request.user, values)
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="override-rank")
    def override_rank(self, request, pk=None):
        rank = serializers.IntegerField(min_value=1).run_validation(request.data.get("rank"))
        item = override_need_rank(
            self.get_object(),
            request.user,
            rank=rank,
            reason=_request_reason(request),
        )
        return response.Response(self.get_serializer(item).data)


class PlanningNeedAlignmentViewSet(viewsets.ModelViewSet):
    queryset = PlanningNeedAlignment.objects.select_related(
        "need__campaign__foundation__cycle",
        "need__unit",
        "institutional_objective_version__objective",
        "institutional_objective_version__document_revision__document",
    )
    serializer_class = PlanningNeedAlignmentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(
            need__campaign__foundation__cycle__in=scoped_planning_cycles(self.request.user)
        )
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            (
                ~Q(visibility=PlanningVisibility.RESTRICTED)
                & ~Q(need__visibility=PlanningVisibility.RESTRICTED)
            )
            | Q(need__campaign__foundation__cycle_id__in=restricted_ids)
        )

    def _ensure_need(self, need):
        ensure_need_alignment_editor(self.request.user, need)

    def perform_create(self, serializer):
        self._ensure_need(serializer.validated_data["need"])
        serializer.save()

    def perform_update(self, serializer):
        self._ensure_need(serializer.instance.need)
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_need(instance.need)
        instance.delete()


# The planning lists hold the revision in force and its draft (and earlier revisions).
PLAN_REVISION_FILTERS = {
    "plan_revision": QueryFilter(
        serializers.UUIDField(),
        lambda queryset, value: queryset.filter(plan_revision_id=value),
        "Rows of this plan revision.",
    ),
    "revision_state": QueryFilter(
        serializers.ChoiceField(choices=ICTPlanRevisionState.choices),
        lambda queryset, value: queryset.filter(plan_revision__state=value),
        "Rows of plan revisions in this state, e.g. APPROVED or DRAFT.",
    ),
    "in_force": QueryFilter(
        serializers.BooleanField(),
        lambda queryset, value: (queryset.filter if value else queryset.exclude)(in_force_q()),
        "true: only rows of the revision in force (approved and current); false: the other revisions.",
    ),
}


class PlanningActionViewSet(viewsets.ModelViewSet):
    queryset = PlanningAction.objects.select_related(
        "plan_revision__plan__cycle", "goal", "operational_objective", "owner"
    ).prefetch_related(
        "needs",
        "services",
        "processes",
        "contracts",
        Prefetch(
            "progress_updates",
            queryset=official_action_updates(PlanningActionUpdate.objects.select_related("period")),
            to_attr="official_updates",
        ),
    )
    serializer_class = PlanningActionSerializer
    permission_classes = [permissions.IsAuthenticated]
    query_filters = PLAN_REVISION_FILTERS

    def _execution_links(self, request, kind):
        from work.execution import (
            eligible_targets,
            execution_summary,
            is_project_task,
            link_execution,
            linked_targets,
            project_task_message,
        )
        from work.planning import action_for_user

        item = action_for_user(request.user, self.get_object().pk)
        if request.method == "POST":
            name = "task" if kind == "tasks" else "routine"
            operation = serializers.ChoiceField(choices=["link", "remove"]).run_validation(
                request.data.get("operation", "link")
            )
            targets = linked_targets if operation == "remove" else eligible_targets
            field = serializers.PrimaryKeyRelatedField(queryset=targets(request.user, item, kind))
            try:
                target = field.run_validation(request.data.get(name))
            except serializers.ValidationError:
                if operation == "link" and is_project_task(request.user, kind, request.data.get(name)):
                    raise serializers.ValidationError({name: [project_task_message()]}) from None
                raise
            link_execution(
                actor=request.user, action=item, target=target, kind=kind, remove=operation == "remove"
            )
        return response.Response(execution_summary(request.user, item)[kind])

    @extend_schema(
        request=inline_serializer(
            name="PlanningTaskLinkCommand",
            fields={
                "task": serializers.UUIDField(),
                "operation": serializers.ChoiceField(choices=["link", "remove"], default="link"),
            },
        ),
        responses=ExecutionTaskSerializer(many=True),
    )
    # The linked items come whole, not paginated.
    @decorators.action(detail=True, methods=["get", "post"], pagination_class=None)
    def tasks(self, request, pk=None):
        return self._execution_links(request, "tasks")

    @extend_schema(
        request=inline_serializer(
            name="PlanningRoutineLinkCommand",
            fields={
                "routine": serializers.UUIDField(),
                "operation": serializers.ChoiceField(choices=["link", "remove"], default="link"),
            },
        ),
        responses=ExecutionRoutineSerializer(many=True),
    )
    @decorators.action(detail=True, methods=["get", "post"], pagination_class=None)
    def routines(self, request, pk=None):
        return self._execution_links(request, "routines")

    @extend_schema(responses=ActionExecutionSerializer)
    @decorators.action(detail=True, methods=["get"])
    def execution(self, request, pk=None):
        from work.execution import execution_summary

        return response.Response(execution_summary(request.user, self.get_object()))

    def get_queryset(self):
        queryset = self.queryset.filter(
            plan_revision__plan__cycle__in=scoped_planning_cycles(self.request.user)
        )
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            ~Q(visibility=PlanningVisibility.RESTRICTED) | Q(plan_revision__plan__cycle_id__in=restricted_ids)
        )

    def _ensure_editable(self, revision, *, action):
        ensure_cycle_manager(self.request.user, revision.plan.cycle, action=action)
        if revision.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
            raise serializers.ValidationError(gettext("The revision of the plan is not editable."))

    def perform_create(self, serializer):
        self._ensure_editable(serializer.validated_data["plan_revision"], action="create")
        serializer.save()

    def perform_update(self, serializer):
        self._ensure_editable(serializer.instance.plan_revision, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_editable(instance.plan_revision, action="delete")
        instance.delete()

    @extend_schema(
        responses=inline_serializer(
            name="PlanningProjectReference",
            many=True,
            fields={
                "id": serializers.UUIDField(),
                "code": serializers.CharField(),
                "title": serializers.CharField(),
                "status": serializers.CharField(),
                "progress_percent": serializers.IntegerField(),
                "planned_end": serializers.DateField(),
            },
        )
    )
    @extend_schema(
        methods=["POST"],
        request=inline_serializer(
            name="PlanningProjectLinkCommand",
            fields={
                "project": serializers.UUIDField(),
                "operation": serializers.ChoiceField(choices=["link", "remove"], default="link"),
            },
        ),
    )
    @decorators.action(detail=True, methods=["get", "post"], url_path="projects", pagination_class=None)
    def projects(self, request, pk=None):
        from work.planning import action_for_user, eligible_projects, link_project, project_references

        action = action_for_user(request.user, self.get_object().pk)
        if request.method == "POST":
            field = serializers.PrimaryKeyRelatedField(queryset=eligible_projects(action, request.user))
            project = field.run_validation(request.data.get("project"))
            operation = serializers.ChoiceField(choices=["link", "remove"]).run_validation(
                request.data.get("operation", "link")
            )
            link_project(actor=request.user, action=action, project=project, remove=operation == "remove")
        return response.Response(
            [
                {
                    "id": str(p.pk),
                    "code": p.code,
                    "title": p.title,
                    "status": p.status,
                    "progress_percent": p.progress_percent,
                    "planned_end": p.planned_end,
                }
                for p in project_references(action, request.user)
            ]
        )

    @extend_schema(
        request=ProjectSerializer,
        responses={
            201: inline_serializer(
                name="PlanningProjectCreated",
                fields={"id": serializers.UUIDField(), "code": serializers.CharField()},
            )
        },
    )
    @decorators.action(detail=True, methods=["post"], url_path="create-project")
    def create_project(self, request, pk=None):
        from work.planning import create_linked_project

        serializer = ProjectSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        project = create_linked_project(
            actor=request.user, action=self.get_object(), **serializer.validated_data
        )
        return response.Response({"id": str(project.pk), "code": project.code}, status=201)


class PlanningPlanContentViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(
            plan_revision__plan__cycle__in=scoped_planning_cycles(self.request.user)
        )
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            ~Q(visibility=PlanningVisibility.RESTRICTED) | Q(plan_revision__plan__cycle_id__in=restricted_ids)
        )

    def _ensure_revision(self, revision, *, action):
        ensure_cycle_manager(self.request.user, revision.plan.cycle, action=action)
        if revision.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
            raise serializers.ValidationError(gettext("The revision of the plan is not editable."))

    def perform_create(self, serializer):
        self._ensure_revision(serializer.validated_data["plan_revision"], action="create")
        serializer.save()

    def perform_update(self, serializer):
        self._ensure_revision(serializer.instance.plan_revision, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_revision(instance.plan_revision, action="delete")
        instance.delete()


class PlanningStrategicThemeViewSet(PlanningPlanContentViewSet):
    queryset = PlanningStrategicTheme.objects.select_related("plan_revision__plan__cycle")
    serializer_class = PlanningStrategicThemeSerializer


class ICTStrategicObjectiveVersionViewSet(PlanningPlanContentViewSet):
    queryset = ICTStrategicObjectiveVersion.objects.select_related(
        "objective", "objective__unit", "plan_revision__plan__cycle", "theme", "owner"
    )
    serializer_class = ICTStrategicObjectiveVersionSerializer

    def _check_objective_scope(self, serializer):
        revision = serializer.validated_data.get("plan_revision") or serializer.instance.plan_revision
        cycle = revision.plan.cycle
        new_values = getattr(serializer, "new_objective_values", None)
        if new_values:
            new_unit = new_values["unit"]
            if not has_action_capability(
                self.request.user,
                CapabilityCode.PLANNING_MANAGE,
                "create",
                unit_id=str(new_unit.pk) if new_unit else "",
            ):
                raise PermissionDenied(gettext("The goal is beyond your planning scope."))
            if new_unit is not None and (
                (revision.plan.unit_id and new_unit.pk != revision.plan.unit_id)
                or (
                    cycle.scope == PlanningScope.SELECTED_UNITS
                    and not cycle.covered_units.filter(pk=new_unit.pk).exists()
                )
            ):
                raise serializers.ValidationError(
                    {"new_unit": gettext("The unit of the goal is not covered by the cycle.")}
                )
        objective = serializer.validated_data.get("objective")
        if objective and objective.pk not in {item.pk for item in objective_catalog(self.request.user)}:
            raise PermissionDenied(gettext("The goal is beyond your planning scope."))
        for field, model in (("services", Service), ("processes", ITProcess)):
            values = serializer.validated_data.get(field)
            if values is None:
                continue
            allowed = scope_queryset(
                model.objects.all(),
                self.request.user,
                roles=(CapabilityCode.PLANNING_MANAGE,),
            )
            if any(not allowed.filter(pk=item.pk).exists() for item in values):
                raise PermissionDenied(gettext("A related object is out of its scope."))

    def perform_create(self, serializer):
        self._ensure_revision(serializer.validated_data["plan_revision"], action="create")
        self._check_objective_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._ensure_revision(serializer.instance.plan_revision, action="update")
        self._check_objective_scope(serializer)
        serializer.save()


class ICTObjectiveAlignmentViewSet(viewsets.ModelViewSet):
    queryset = ICTObjectiveAlignment.objects.select_related(
        "ict_objective_version__plan_revision__plan__cycle",
        "institutional_objective_version__objective",
        "institutional_objective_version__document_revision__document",
    )
    serializer_class = ICTObjectiveAlignmentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = self.queryset.filter(
            ict_objective_version__plan_revision__plan__cycle__in=scoped_planning_cycles(self.request.user)
        )
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            (
                ~Q(visibility=PlanningVisibility.RESTRICTED)
                & ~Q(ict_objective_version__visibility=PlanningVisibility.RESTRICTED)
            )
            | Q(ict_objective_version__plan_revision__plan__cycle_id__in=restricted_ids)
        )

    def _ensure_objective(self, objective, *, action):
        ensure_cycle_manager(self.request.user, objective.plan_revision.plan.cycle, action=action)
        if objective.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise serializers.ValidationError(gettext("The IT strategic objective is not editable."))

    def perform_create(self, serializer):
        self._ensure_objective(serializer.validated_data["ict_objective_version"], action="create")
        serializer.save()

    def perform_update(self, serializer):
        self._ensure_objective(serializer.instance.ict_objective_version, action="update")
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_objective(instance.ict_objective_version, action="delete")
        instance.delete()


class PlanningIndicatorCommitmentViewSet(PlanningPlanContentViewSet):
    queryset = PlanningIndicatorCommitment.objects.select_related(
        "plan_revision__plan__cycle", "objective", "tactical_objective", "operational_objective", "indicator"
    )
    serializer_class = PlanningIndicatorCommitmentSerializer

    @decorators.action(detail=True, methods=["post"], url_path="sync")
    def sync_definition(self, request, pk=None):
        commitment = sync_indicator_commitment(self.get_object(), request.user)
        return response.Response(self.get_serializer(commitment).data)


class PlanningTacticalObjectiveViewSet(PlanningPlanContentViewSet):
    queryset = PlanningTacticalObjective.objects.select_related(
        "plan_revision__plan__cycle", "strategic_objective", "owner"
    ).prefetch_related("programs")
    serializer_class = PlanningTacticalObjectiveSerializer


class PlanningOperationalObjectiveViewSet(PlanningPlanContentViewSet):
    queryset = PlanningOperationalObjective.objects.select_related(
        "plan_revision__plan__cycle", "tactical_objective", "program", "owner"
    )
    serializer_class = PlanningOperationalObjectiveSerializer


class PlanningGoalViewSet(PlanningPlanContentViewSet):
    queryset = PlanningGoal.objects.select_related(
        "plan_revision__plan__cycle",
        "strategic_objective",
        "tactical_objective",
        "operational_objective",
        "owner",
    ).prefetch_related("indicator_commitments")
    serializer_class = PlanningGoalSerializer


class PlanningMilestoneViewSet(PlanningPlanContentViewSet):
    queryset = PlanningMilestone.objects.select_related("plan_revision__plan__cycle", "action").order_by(
        "due_date", "sort_order", "pk"
    )
    serializer_class = PlanningMilestoneSerializer

    def get_queryset(self):
        return super().get_queryset().order_by("due_date", "sort_order", "pk")


class PlanningPersonnelActionViewSet(PlanningPlanContentViewSet):
    queryset = PlanningPersonnelAction.objects.select_related("plan_revision__plan__cycle", "owner")
    serializer_class = PlanningPersonnelActionSerializer


class PlanningBudgetItemViewSet(PlanningPlanContentViewSet):
    queryset = PlanningBudgetItem.objects.select_related("plan_revision__plan__cycle", "action")
    serializer_class = PlanningBudgetItemSerializer
    query_filters = PLAN_REVISION_FILTERS


class PlanningCriticalSuccessFactorViewSet(PlanningPlanContentViewSet):
    queryset = PlanningCriticalSuccessFactor.objects.select_related("plan_revision__plan__cycle").order_by(
        "sort_order", "title", "pk"
    )
    serializer_class = PlanningCriticalSuccessFactorSerializer

    def get_queryset(self):
        return super().get_queryset().order_by("sort_order", "title", "pk")


class PlanningRiskViewSet(PlanningPlanContentViewSet):
    queryset = PlanningRisk.objects.select_related("plan_revision__plan__cycle", "action", "owner")
    serializer_class = PlanningRiskSerializer
    query_filters = PLAN_REVISION_FILTERS


class PlanningPlanSectionViewSet(PlanningPlanContentViewSet):
    queryset = PlanningPlanSection.objects.select_related("plan_revision__plan__cycle", "template_section")
    serializer_class = PlanningPlanSectionSerializer


def _ensure_restricted_visible(user, period, target) -> None:
    if target.visibility == PlanningVisibility.RESTRICTED and not can_view_cycle(
        user, period.plan_revision.plan.cycle, restricted=True
    ):
        raise PermissionDenied(gettext("The follow-up item is restricted."))


class PlanningMonitoringPeriodViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = PlanningMonitoringPeriod.objects.select_related(
        "plan_revision__plan__cycle", "submitted_by", "decision_recorder"
    )
    serializer_class = PlanningMonitoringPeriodSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONObjectParser, MultiPartParser, FormParser]

    def get_queryset(self):
        return self.queryset.filter(plan_revision__plan__cycle__in=scoped_planning_cycles(self.request.user))

    @decorators.action(detail=True, methods=["post"], url_path="update-objective")
    def update_objective(self, request, pk=None):
        with transaction.atomic():
            lock_graph()
            period = (
                PlanningMonitoringPeriod.objects.select_for_update()
                .select_related("plan_revision__plan__cycle")
                .get(pk=self.get_object().pk)
            )
            objective_version = get_object_or_404(
                ICTStrategicObjectiveVersion.objects.select_related("objective"),
                pk=request.data.get("objective_version"),
                plan_revision=period.plan_revision,
            )
            _ensure_restricted_visible(request.user, period, objective_version)
            instance = PlanningObjectiveUpdate.objects.filter(
                period=period,
                objective_version=objective_version,
            ).first()
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=objective_version.owner_id,
                action="update" if instance else "create",
            )
            payload = request.data.copy()
            payload["period"] = str(period.pk)
            serializer = PlanningObjectiveUpdateSerializer(instance, data=payload)
            serializer.is_valid(raise_exception=True)
            item = serializer.save(updated_by=request.user)
        return response.Response(PlanningObjectiveUpdateSerializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="update-action")
    def update_action(self, request, pk=None):
        with transaction.atomic():
            lock_graph()
            period = (
                PlanningMonitoringPeriod.objects.select_for_update()
                .select_related("plan_revision__plan__cycle")
                .get(pk=self.get_object().pk)
            )
            action = get_object_or_404(
                PlanningAction, pk=request.data.get("action"), plan_revision=period.plan_revision
            )
            _ensure_restricted_visible(request.user, period, action)
            instance = PlanningActionUpdate.objects.filter(period=period, action=action).first()
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=action.owner_id,
                action="update" if instance else "create",
            )
            payload = request.data.copy()
            payload["period"] = str(period.pk)
            serializer = PlanningActionUpdateSerializer(instance, data=payload)
            serializer.is_valid(raise_exception=True)
            item = serializer.save(updated_by=request.user)
        return response.Response(PlanningActionUpdateSerializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="update-personnel")
    def update_personnel(self, request, pk=None):
        with transaction.atomic():
            lock_graph()
            period = (
                PlanningMonitoringPeriod.objects.select_for_update()
                .select_related("plan_revision__plan__cycle")
                .get(pk=self.get_object().pk)
            )
            action = get_object_or_404(
                PlanningPersonnelAction,
                pk=request.data.get("personnel_action"),
                plan_revision=period.plan_revision,
            )
            _ensure_restricted_visible(request.user, period, action)
            instance = PlanningPersonnelUpdate.objects.filter(period=period, personnel_action=action).first()
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=action.owner_id,
                action="update" if instance else "create",
            )
            payload = request.data.copy()
            payload["period"] = str(period.pk)
            serializer = PlanningPersonnelUpdateSerializer(instance, data=payload)
            serializer.is_valid(raise_exception=True)
            item = serializer.save(updated_by=request.user)
        return response.Response(PlanningPersonnelUpdateSerializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="update-indicator")
    def update_indicator(self, request, pk=None):
        period = self.get_object()
        commitment = get_object_or_404(
            applicable_indicator_commitments(period.plan_revision).select_related("indicator"),
            pk=request.data.get("commitment"),
        )
        _ensure_restricted_visible(request.user, period, commitment)
        existing_link = PlanningIndicatorMeasurement.objects.filter(
            period=period, commitment=commitment
        ).first()
        ensure_monitor_contributor(
            request.user,
            period.plan_revision.plan.cycle,
            owner_id=commitment.indicator.owner_id,
            action="update" if existing_link else "create",
        )
        measurement_id = request.data.get("measurement")
        if measurement_id:
            readable_measurement_roles = tuple(
                candidate
                for role in (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW)
                for candidate in action_capability_candidates(role, "read")
            )
            visible_measurements = visible_indicator_measurements(
                authorized_queryset(
                    IndicatorMeasurement.objects.all(),
                    request.user,
                    "indicator__unit_id",
                    roles=readable_measurement_roles,
                ),
                request.user,
            )
            if existing_link and existing_link.measurement_id:
                visible_measurements = visible_measurements | IndicatorMeasurement.objects.filter(
                    pk=existing_link.measurement_id
                )
            existing_measurement = get_object_or_404(visible_measurements.distinct(), pk=measurement_id)
        else:
            existing_measurement = None
        if existing_measurement is not None and request.data.get("actual_value") not in {
            None,
            "",
        }:
            raise serializers.ValidationError(gettext("Report measurement or current_value, not both."))
        item = set_planning_indicator_measurement(
            period,
            request.user,
            commitment=commitment,
            existing_link=existing_link,
            existing_measurement=existing_measurement,
            actual_value=request.data.get("actual_value"),
            deduction_amount=request.data.get("deduction_amount", 0),
            source_reference=request.data.get("source_reference", ""),
            evidence_url=request.data.get("evidence_url", ""),
            notes=request.data.get("notes", ""),
            narrative=request.data.get("narrative", ""),
        )
        return response.Response(PlanningIndicatorMeasurementSerializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="update-budget")
    def update_budget(self, request, pk=None):
        # Budget execution comes from the ledger; earlier manual reports remain as history.
        raise PermissionDenied(
            gettext("Budget execution comes from the financial entries in Budget and finance.")
        )

    @decorators.action(detail=True, methods=["post"], url_path="update-risk")
    def update_risk(self, request, pk=None):
        with transaction.atomic():
            lock_graph()
            period = (
                PlanningMonitoringPeriod.objects.select_for_update()
                .select_related("plan_revision__plan__cycle")
                .get(pk=self.get_object().pk)
            )
            risk = get_object_or_404(
                PlanningRisk, pk=request.data.get("risk"), plan_revision=period.plan_revision
            )
            _ensure_restricted_visible(request.user, period, risk)
            instance = PlanningRiskUpdate.objects.filter(period=period, risk=risk).first()
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=risk.owner_id,
                action="update" if instance else "create",
            )
            payload = request.data.copy()
            payload["period"] = str(period.pk)
            serializer = PlanningRiskUpdateSerializer(
                instance, data=payload, context=self.get_serializer_context()
            )
            serializer.is_valid(raise_exception=True)
            item = serializer.save(updated_by=request.user)
            from governance.services.risk_planning import settle_after_update

            settle_after_update(item)
        return response.Response(PlanningRiskUpdateSerializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="submit")
    def submit_period(self, request, pk=None):
        input_serializer = PlanningMonitoringSubmitInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        item = submit_monitoring_period(
            self.get_object(),
            request.user,
            _planning_recorder(input_serializer.validated_data["recorder"]),
            lessons_learned=input_serializer.validated_data.get("lessons_learned"),
        )
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"], url_path="decide")
    def decide_period(self, request, pk=None):
        item = decide_monitoring_period(
            self.get_object(), request.user, **_planning_decision_payload(request)
        )
        return response.Response(self.get_serializer(item).data)


class GuidingDocumentViewSet(ScopedModelViewSet):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    serializer_class = GuidingDocumentSerializer
    read_roles = GOVERNANCE_READ_CAPABILITIES
    write_roles = (CapabilityCode.GUIDING_DOCUMENTS_MANAGE,)

    def get_queryset(self):
        queryset = self.queryset.all()
        if self.request.method in permissions.SAFE_METHODS:
            return _scoped_guiding_document_queryset(queryset, self.request.user)
        return super().get_queryset()

    def perform_destroy(self, instance):
        if instance.revisions.exists():
            raise PermissionDenied(gettext("Documents with history cannot be deleted."))
        super().perform_destroy(instance)


class GuidingDocumentRevisionViewSet(viewsets.ModelViewSet):
    action_permission_names = {"submit": "publish"}
    queryset = GuidingDocumentRevision.objects.select_related(
        "document__unit",
        "document__owner",
        "catalog_release",
        "approval_body",
        "created_by",
        "submitted_by",
        "reviewer",
        "returned_by",
        "approved_by",
    ).prefetch_related("controls")
    serializer_class = GuidingDocumentRevisionSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.GUIDING_DOCUMENTS_MANAGE,)
    read_roles = GOVERNANCE_READ_CAPABILITIES
    action_write_roles = {
        "approve": (CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
        "return_item": (CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
        "reassign": (CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
    }
    parser_classes = [JSONObjectParser, MultiPartParser, FormParser]

    def get_queryset(self):
        documents = _scoped_guiding_document_queryset(GuidingDocument.objects.all(), self.request.user)
        return self.queryset.filter(document__in=documents)

    def _ensure_manageable(self, document, *, action):
        unit_id = "" if document.unit_id is None else str(document.unit_id)
        if not has_action_capability(
            self.request.user,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            action,
            unit_id=unit_id,
        ):
            raise PermissionDenied(gettext("The review of the document is beyond its scope."))

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        controls = data.pop("controls", [])
        source = {
            "source_kind": data.pop("source_kind"),
            "upload": data.pop("file", None),
            "url": data.pop("url", ""),
        }
        self._ensure_manageable(data["document"], action="create")
        revision = create_revision(GuidingDocumentRevision(**data), request.user, controls=controls, **source)
        return response.Response(
            self.get_serializer(revision).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_update(self, serializer):
        revision = serializer.instance
        self._ensure_manageable(revision.document, action="update")
        data = dict(serializer.validated_data)
        controls = data.pop("controls", None)
        upload = data.pop("file", None)
        source_kind = data.pop("source_kind", revision.source_kind)
        url = data.pop("url", revision.url if source_kind == GuidingDocumentSourceKind.LINK else "")
        for field, value in data.items():
            setattr(revision, field, value)
        update_revision(
            revision, self.request.user, controls=controls, source_kind=source_kind, upload=upload, url=url
        )

    def perform_destroy(self, instance):
        try:
            discard_revision(instance, self.request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        revision = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids=revision_authors(revision) | {request.user.pk},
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
            item = return_revision(self.get_object(), request.user, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        revision = self.get_object()
        reviewer = _request_reviewer(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids=revision_authors(revision),
        )
        try:
            item = reassign_revision(revision, request.user, reviewer, reason=_request_reason(request))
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
        if not can_download_revision(request.user, item):
            raise PermissionDenied(gettext("The review of the document is outside its export scope."))
        if not item.file:
            raise serializers.ValidationError(gettext("The review uses an official link."))
        from governance.services.artifacts import ArtifactIntegrityError, verified_file

        try:
            snapshot = verified_file(item, expected=item.source_sha256, actor=request.user, request=request)
        except ArtifactIntegrityError:
            return response.Response({"detail": "Artifact integrity verification failed."}, status=409)
        response_file = FileResponse(snapshot, content_type="application/pdf")
        response_file["Content-Disposition"] = content_disposition_header(
            True, item.original_name or f"{item.document.code}.pdf"
        )
        response_file["X-Content-Type-Options"] = "nosniff"
        response_file["Cache-Control"] = "private, no-store"
        return response_file


class InstitutionalObjectiveViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = InstitutionalObjective.objects.select_related("document")
    serializer_class = InstitutionalObjectiveSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        documents = _scoped_guiding_document_queryset(
            GuidingDocument.objects.filter(kind=GuidingDocumentKind.INSTITUTIONAL_PLAN),
            self.request.user,
        )
        return self.queryset.filter(document__in=documents)


def _ensure_institutional_revision(user, revision, *, action) -> None:
    if not has_action_capability(
        user,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        action,
        unit_id=str(revision.document.unit_id or ""),
    ):
        raise PermissionDenied(gettext("The organizational plan is out of its scope."))
    if revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise serializers.ValidationError(gettext("The content of this review is unchangeable."))


class InstitutionalObjectiveVersionViewSet(viewsets.ModelViewSet):
    queryset = InstitutionalObjectiveVersion.objects.select_related(
        "objective__document", "document_revision__document"
    )
    serializer_class = InstitutionalObjectiveVersionSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.GUIDING_DOCUMENTS_MANAGE,)

    def get_queryset(self):
        documents = _scoped_guiding_document_queryset(
            GuidingDocument.objects.filter(kind=GuidingDocumentKind.INSTITUTIONAL_PLAN),
            self.request.user,
        )
        return self.queryset.filter(document_revision__document__in=documents)

    def _ensure_revision(self, revision, *, action):
        _ensure_institutional_revision(self.request.user, revision, action=action)

    def perform_create(self, serializer):
        revision = serializer.validated_data["document_revision"]
        self._ensure_revision(revision, action="create")
        with transaction.atomic():
            serializer.save()
            record_transition(revision, self.request.user, "EDIT")

    def perform_update(self, serializer):
        revision = serializer.instance.document_revision
        self._ensure_revision(revision, action="update")
        with transaction.atomic():
            serializer.save()
            record_transition(revision, self.request.user, "EDIT")

    def perform_destroy(self, instance):
        revision = instance.document_revision
        self._ensure_revision(revision, action="delete")
        with transaction.atomic():
            instance.delete()
            record_transition(revision, self.request.user, "EDIT")


class InstitutionalThemeViewSet(viewsets.ModelViewSet):
    queryset = InstitutionalTheme.objects.select_related("document_revision__document")
    serializer_class = InstitutionalThemeSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.GUIDING_DOCUMENTS_MANAGE,)

    def get_queryset(self):
        documents = _scoped_guiding_document_queryset(
            GuidingDocument.objects.filter(kind=GuidingDocumentKind.INSTITUTIONAL_PLAN),
            self.request.user,
        )
        return self.queryset.filter(document_revision__document__in=documents)

    def perform_create(self, serializer):
        revision = serializer.validated_data["document_revision"]
        _ensure_institutional_revision(
            self.request.user,
            revision,
            action="create",
        )
        with transaction.atomic():
            serializer.save()
            record_transition(revision, self.request.user, "EDIT")

    def perform_update(self, serializer):
        revision = serializer.instance.document_revision
        _ensure_institutional_revision(
            self.request.user,
            revision,
            action="update",
        )
        with transaction.atomic():
            serializer.save()
            record_transition(revision, self.request.user, "EDIT")

    def perform_destroy(self, instance):
        revision = instance.document_revision
        _ensure_institutional_revision(
            self.request.user,
            revision,
            action="delete",
        )
        with transaction.atomic():
            instance.delete()
            record_transition(revision, self.request.user, "EDIT")


class InstitutionalIndicatorTargetViewSet(viewsets.ModelViewSet):
    queryset = InstitutionalIndicatorTarget.objects.select_related(
        "institutional_objective_version__document_revision__document", "indicator"
    )
    serializer_class = InstitutionalIndicatorTargetSerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.GUIDING_DOCUMENTS_MANAGE,)

    def get_queryset(self):
        documents = _scoped_guiding_document_queryset(
            GuidingDocument.objects.filter(kind=GuidingDocumentKind.INSTITUTIONAL_PLAN),
            self.request.user,
        )
        return self.queryset.filter(
            institutional_objective_version__document_revision__document__in=documents
        )

    def _ensure_version(self, version, *, action):
        _ensure_institutional_revision(
            self.request.user,
            version.document_revision,
            action=action,
        )

    def perform_create(self, serializer):
        version = serializer.validated_data["institutional_objective_version"]
        self._ensure_version(version, action="create")
        with transaction.atomic():
            serializer.save()
            record_transition(version.document_revision, self.request.user, "EDIT")

    def perform_update(self, serializer):
        version = serializer.instance.institutional_objective_version
        self._ensure_version(version, action="update")
        with transaction.atomic():
            serializer.save()
            record_transition(version.document_revision, self.request.user, "EDIT")

    def perform_destroy(self, instance):
        version = instance.institutional_objective_version
        self._ensure_version(version, action="delete")
        with transaction.atomic():
            instance.delete()
            record_transition(version.document_revision, self.request.user, "EDIT")


class RiskPolicyViewSet(viewsets.ModelViewSet):
    queryset = RiskPolicy.objects.select_related("created_by", "approved_by").prefetch_related(
        Prefetch("category_tolerances", queryset=RiskCategoryTolerance.objects.select_related("category"))
    )
    serializer_class = RiskPolicySerializer
    permission_classes = [RolePermission]
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)

    def perform_create(self, serializer):
        if not has_action_capability(
            self.request.user,
            CapabilityCode.GOVERNANCE_MANAGE,
            "create",
            unit_id="",
        ):
            raise PermissionDenied
        policy = RiskPolicy(
            **serializer.validated_data,
            created_by=self.request.user,
        )
        policy.full_clean()
        policy.save()
        AuditEvent.append(
            action="RISK_POLICY_CREATED",
            object_type="governance.riskpolicy",
            object_id=str(policy.pk),
            actor=self.request.user,
            source="API",
            metadata={"version": policy.version},
        )
        announce_risk_policy_draft(policy, self.request.user)
        serializer.instance = policy

    def perform_update(self, serializer):
        policy = self.get_object()
        if not has_action_capability(
            self.request.user,
            CapabilityCode.GOVERNANCE_MANAGE,
            "update",
            unit_id="",
        ):
            raise PermissionDenied
        if policy.state != "DRAFT":
            raise DjangoValidationError(gettext("Approved or replaced policies are immutable."))
        serializer.save()

    def perform_destroy(self, instance):
        if not has_action_capability(
            self.request.user,
            CapabilityCode.GOVERNANCE_MANAGE,
            "delete",
            unit_id="",
        ):
            raise PermissionDenied
        if instance.state != "DRAFT":
            raise PermissionDenied
        instance.delete()

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        policy = approve_risk_policy(self.get_object(), request.user)
        return response.Response(self.get_serializer(policy).data)


class EnterpriseRiskMatrixInputSerializer(serializers.Serializer):
    include = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class GovernanceRiskViewSet(ScopedModelViewSet):
    queryset = GovernanceRisk.objects.select_related(
        "unit",
        "owner",
        "category",
        "owner_holder__position__unit",
        "owner_holder__position__career_position",
        "owner_holder__position__function",
        "owner_holder__role",
        "owner_holder__unit",
    ).prefetch_related(
        "services",
        "processes",
        "contracts",
        "program_controls__control",
        "assessments",
        "scf_risks",
        "scf_threats",
    )
    serializer_class = GovernanceRiskSerializer
    write_roles = (CapabilityCode.GOVERNANCE_MANAGE,)
    # visible_risks scopes by the risk's unit or by a linked finding's program, as the risk list does.
    analysis_scoped = True

    def get_queryset(self):
        from governance.services.institutional_risks import visible_risks

        if self.request.method in {"GET", "HEAD", "OPTIONS"}:
            return self.queryset.filter(pk__in=visible_risks(self.request.user).values("pk"))
        return super().get_queryset()

    @decorators.action(detail=True, methods=["post"], url_path="add-mitigation")
    def add_mitigation(self, request, pk=None):
        from governance.grc_forms import SharedTreatmentActionForm, TreatmentTaskForm
        from governance.services.institutional_risks import add_treatment_task, link_finding_treatment

        risk = self.get_object()
        if "finding_action" in request.data:
            form = SharedTreatmentActionForm(request.data, risk=risk, actor=request.user)
            if not form.is_valid():
                raise serializers.ValidationError(form.errors)
            link = link_finding_treatment(risk, request.user, **form.cleaned_data)
            return response.Response(
                {"id": str(link.pk), "finding_action": str(link.finding_action_id)}, status=201
            )
        form = TreatmentTaskForm(request.data, risk=risk)
        if not form.is_valid():
            raise serializers.ValidationError(form.errors)
        task = add_treatment_task(risk, request.user, **form.cleaned_data)
        return response.Response({"task": str(task.pk)}, status=201)

    @extend_schema(request=EnterpriseRiskMatrixInputSerializer)
    @decorators.action(detail=True, methods=["post"], url_path="enterprise-matrix")
    def enterprise_matrix(self, request, pk=None):
        from governance.services.institutional_risks import set_enterprise_matrix

        risk = self.get_object()
        decision = EnterpriseRiskMatrixInputSerializer(data=request.data)
        decision.is_valid(raise_exception=True)
        item = set_enterprise_matrix(risk, request.user, **decision.validated_data)
        return response.Response(
            {
                "risk": str(item.pk),
                "program": str(item.program_id) if item.program_id else None,
                "institutional_id": item.institutional_id,
                "enterprise_matrix": item.enterprise_matrix,
                "enterprise_marked_at": item.enterprise_marked_at,
            }
        )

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
                raise PermissionDenied(gettext("A related object is out of its scope."))

        controls = getattr(serializer, "_program_controls", None)
        if controls is not None:
            unit = serializer.validated_data.get("unit")
            if unit is None and serializer.instance is not None:
                unit = serializer.instance.unit
            from governance.services.institutional_risks import central_manager

            institutional = (
                serializer.instance and serializer.instance.program_id and central_manager(self.request.user)
            )
            if unit is None or (
                not institutional and any(control.baseline.program.unit_id != unit.pk for control in controls)
            ):
                raise serializers.ValidationError(
                    {"program_control_ids": gettext("The controls must belong to the risk unit.")}
                )

    def perform_create(self, serializer):
        self._check_write_scope(serializer)
        self._check_relations(serializer)
        with transaction.atomic():
            item = serializer.save()
            controls = getattr(serializer, "_program_controls", None)
            if controls is not None:
                set_risk_controls(item, self.request.user, controls)
            record_risk_snapshot(
                item,
                self.request.user,
                rationale=getattr(serializer, "_rationale", ""),
                accepted_until=getattr(serializer, "_accepted_until", None),
            )
        serializer.instance = item

    def perform_update(self, serializer):
        self._check_write_scope(serializer)
        self._check_relations(serializer)
        with transaction.atomic():
            from work.project_services import lock_graph

            # Graph before risk, as risk_edit does: the snapshot may open or close the risk's tasks.
            lock_graph()
            # Locked: concurrent edits must not label snapshots against state never persisted.
            serializer.instance = GovernanceRisk.objects.select_for_update().get(pk=serializer.instance.pk)
            acceptance_changed = hasattr(serializer, "_accepted_until") or hasattr(serializer, "_rationale")
            ensure_risk_treatment_owner(
                self.request.user,
                serializer.instance,
                {**serializer.validated_data, "_acceptance_changed": acceptance_changed},
            )
            data, current = serializer.validated_data, serializer.instance
            changed = {
                field
                for field in RISK_ASSESSMENT_FIELDS
                if field in data and data[field] != getattr(current, field)
            } | ({"accepted_until"} if acceptance_changed else set())
            reassessed = bool(changed)
            message = reassessed and missing_justification(
                response=data.get("response", current.response),
                status=data.get("status", current.status),
                previous_status=current.status,
                rationale=getattr(serializer, "_rationale", ""),
                changed=changed,
            )
            if message:
                raise serializers.ValidationError({"rationale": message})
            item = serializer.save()
            controls = getattr(serializer, "_program_controls", None)
            if controls is not None:
                set_risk_controls(item, self.request.user, controls)
            accepted_until = getattr(serializer, "_accepted_until", None)
            if accepted_until is None and item.response == "ACCEPT":
                accepted_until = item.assessments.values_list("accepted_until", flat=True).first()
            if reassessed:
                record_risk_snapshot(
                    item,
                    self.request.user,
                    rationale=getattr(serializer, "_rationale", ""),
                    accepted_until=accepted_until,
                )
        serializer.instance = item

    @decorators.action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        history = GovernanceRiskAssessment.objects.filter(risk=self.get_object()).select_related(
            "policy", "assessed_by"
        )
        return response.Response(GovernanceRiskAssessmentSerializer(history, many=True).data)

    @decorators.action(detail=True, methods=["get"])
    def posture(self, request, pk=None):
        return response.Response(risk_control_posture(self.get_object(), self.request.user))

    @decorators.action(detail=True, methods=["post"])
    def reassess(self, request, pk=None):
        risk = self.get_object()
        input_serializer = GovernanceRiskAssessmentInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        values = input_serializer.validated_data
        assessment = assess_risk(risk, request.user, **values)
        return response.Response(
            GovernanceRiskAssessmentSerializer(assessment).data, status=status.HTTP_201_CREATED
        )


class PerformanceIndicatorViewSet(ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = PerformanceIndicator.objects.select_related(
        "unit",
        "owner",
        "service",
        "product",
        "application",
        "configuration_item",
        "process",
        "contract",
        "objective",
        "institutional_objective",
        "unit_of_measure",
    )
    serializer_class = PerformanceIndicatorSerializer
    read_roles = (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW)
    write_roles = (CapabilityCode.INDICATORS_MANAGE,)

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        protected = {
            "unit",
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "objective",
            "institutional_objective",
            "direction",
            "target_value",
            "warning_value",
            "unit_of_measure",
            "periodicity",
            "calculation_method",
        }
        current = serializer.instance
        if current.measurements.filter(state=MeasurementState.APPROVED).exists() and protected & set(
            serializer.validated_data
        ):
            changed = {
                name
                for name in protected & set(serializer.validated_data)
                if serializer.validated_data[name] != getattr(current, name)
            }
            if changed:
                raise PermissionDenied(
                    gettext("The definition of a measured indicator is immutable; create a new version.")
                )
        super().perform_update(serializer)


class IndicatorMeasurementViewSet(viewsets.ModelViewSet):
    admin_actions = {"reassign"}
    queryset = IndicatorMeasurement.objects.select_related(
        "indicator", "measured_by", "reviewer", "approved_by"
    )
    serializer_class = IndicatorMeasurementSerializer
    permission_classes = [RolePermission]
    read_roles = PerformanceIndicatorViewSet.read_roles
    write_roles = PerformanceIndicatorViewSet.write_roles
    action_write_roles = {
        "return_item": (CapabilityCode.INDICATORS_REVIEW,),
        "approve": (CapabilityCode.INDICATORS_REVIEW,),
        "reassign": (CapabilityCode.INDICATORS_REVIEW,),
    }

    def get_queryset(self):
        if self.request.method in permissions.SAFE_METHODS:
            roles = tuple(
                candidate
                for role in self.read_roles
                for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
        base_queryset = super().get_queryset()
        queryset = scope_queryset(
            base_queryset,
            self.request.user,
            "indicator__unit_id",
            roles=roles,
        )
        visible = visible_indicator_measurements(queryset, self.request.user)
        if self.action in {"update", "partial_update"}:
            return base_queryset.filter(pk__in=visible.values("pk")).select_for_update(of=("self",))
        return visible

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        lock_graph()
        return super().update(request, *args, **kwargs)

    def _check_indicator(self, serializer):
        indicator = serializer.validated_data.get("indicator")
        if indicator is None and serializer.instance is not None:
            indicator = serializer.instance.indicator
        action = _request_action(self, self.request)
        if not indicator or not any(
            has_action_capability(
                self.request.user,
                role,
                action,
                unit_id="" if indicator.unit_id is None else str(indicator.unit_id),
            )
            for role in self.write_roles
        ):
            raise PermissionDenied(gettext("The indicator is out of its scope."))
        if serializer.instance is None and not indicator.active:
            raise serializers.ValidationError(
                {"indicator": gettext("Select an active indicator to record the measurement.")}
            )
        data = serializer.validated_data
        instance = serializer.instance
        # Only a new or changed period is checked: a PATCH of the notes keeps a prepared draft's period.
        if instance is None or any(
            name in data and data[name] != getattr(instance, name)
            for name in ("period_start", "period_end", "initial_partial", "partial_reason")
        ):
            try:
                validate_measurement_period(
                    indicator,
                    data.get("period_start", getattr(instance, "period_start", None)),
                    data.get("period_end", getattr(instance, "period_end", None)),
                    initial_partial=data.get("initial_partial", getattr(instance, "initial_partial", False)),
                    partial_reason=data.get("partial_reason", getattr(instance, "partial_reason", "")),
                    exclude_pk=getattr(instance, "pk", None),
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.message_dict) from exc

    def perform_create(self, serializer):
        self._check_indicator(serializer)
        serializer.save(measured_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.source_monitoring_period_id:
            raise PermissionDenied(gettext("Planning measurements are edited in the period of origin."))
        if serializer.instance.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied(gettext("Only editable measurements can be changed."))
        if serializer.instance.measured_by_id != self.request.user.pk:
            raise PermissionDenied(gettext("Only those who recorded the measurement can change it."))
        self._check_indicator(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        try:
            discard_measurement(instance, self.request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        measurement = self.get_object()
        if measurement.source_monitoring_period_id:
            raise PermissionDenied(gettext("The measurement will be submitted with the planning period."))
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
        measurement = self.get_object()
        if measurement.source_monitoring_period_id:
            raise PermissionDenied(gettext("The measurement will be decided with the planning period."))
        try:
            measurement = return_measurement(measurement, request.user, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(measurement).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        measurement = self.get_object()
        if measurement.source_monitoring_period_id:
            raise PermissionDenied(gettext("The measurement will be decided with the planning period."))
        try:
            measurement = approve_measurement(measurement, request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(measurement).data)

    @decorators.action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        measurement = self.get_object()
        if measurement.source_monitoring_period_id:
            raise PermissionDenied(gettext("The reviewer is defined by the planning period."))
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


class _ChangeCancelPermission(permissions.BasePermission):
    """Allow execute-capable callers or update-capable owners/requesters (checked per-object in cancel)."""

    def has_permission(self, request, view):
        return any(
            has_action_capability(request.user, CapabilityCode.CHANGES_MANAGE, action)
            for action in ("execute", "update")
        )


class ChangeAssessmentViewSet(ScopedModelViewSet):
    @decorators.action(detail=True, methods=["post"], url_path="authorize-standard")
    def authorize_standard(self, request, pk=None):
        from governance.services.service_management import authorize_standard

        try:
            change = authorize_standard(actor=request.user, change=self.get_object())
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)

    action_permission_names = {
        "submit": "execute",
        "cancel": "execute",
        "replan": "execute",
        "authorize_standard": "execute",
    }
    admin_actions = {"reassign"}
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
    read_roles = (CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW)
    write_roles = (CapabilityCode.CHANGES_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.CHANGES_REVIEW,),
        "approve": (CapabilityCode.CHANGES_REVIEW,),
        "reject": (CapabilityCode.CHANGES_REVIEW,),
        "reassign": (CapabilityCode.CHANGES_REVIEW,),
    }

    def get_permissions(self):
        if self.action == "cancel":
            return [_ChangeCancelPermission()]
        return super().get_permissions()

    def get_queryset(self):
        if self.action == "cancel":
            roles = tuple(
                dict.fromkeys(
                    candidate
                    for action in ("execute", "update")
                    for candidate in action_capability_candidates(CapabilityCode.CHANGES_MANAGE, action)
                )
            )
            return scope_queryset(
                super(ScopedModelViewSet, self).get_queryset(),
                self.request.user,
                self.unit_field,
                roles=roles,
            )
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update", "destroy"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        from governance.services.releases import lock_releases

        lock_releases()
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        from governance.services.releases import lock_releases

        lock_releases()
        return super().destroy(request, *args, **kwargs)

    def _check_targets(self, serializer):
        targets = serializer.validated_data.get("target_nodes")
        if targets is None:
            return
        visible = scoped_topology_nodes(self.request.user, roles=self.write_roles)
        if any(not visible.filter(pk=item.pk).exists() for item in targets):
            raise PermissionDenied(gettext("A target of change is beyond your scope."))

    def perform_create(self, serializer):
        self._check_targets(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        if serializer.instance.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
            raise PermissionDenied(gettext("The scope of an assessed change cannot change."))
        self._check_targets(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.status != ChangeStatus.DRAFT:
            raise PermissionDenied(gettext("Only draft changes can be deleted."))
        instance.delete()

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
            change = return_change(self.get_object(), request.user, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)

    def _decide(self, request, *, approve: bool):
        change = self.get_object()
        if not has_action_capability(
            request.user,
            CapabilityCode.CHANGES_REVIEW,
            "approve",
            unit_id=str(change.unit_id),
        ):
            raise PermissionDenied(gettext("The decision requires the role of governance manager."))
        raw_meeting_date = str(request.data.get("meeting_date") or "").strip()
        try:
            meeting_date = parse_date(raw_meeting_date) if raw_meeting_date else None
            if raw_meeting_date and meeting_date is None:
                raise ValueError("Invalid meeting date.")
            change = decide_change(
                change,
                request.user,
                approve=approve,
                notes=str(request.data.get("notes") or ""),
                meeting_date=meeting_date,
                minutes_url=str(request.data.get("minutes_url") or ""),
            )
        except ValueError as exc:
            raise serializers.ValidationError([gettext("Enter a valid meeting date.")]) from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, approve=True)

    @decorators.action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, approve=False)

    def _close(self, request, outcome, *, change=None):
        target = change if change is not None else self.get_object()
        try:
            closed = close_change(target, request.user, outcome=outcome, notes=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(closed).data)

    @extend_schema(
        request=inline_serializer(
            "ChangeCompletion",
            {
                "outcome": serializers.ChoiceField(choices=[ChangeStatus.IMPLEMENTED, ChangeStatus.FAILED]),
                "reason": serializers.CharField(),
            },
        )
    )
    @decorators.action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        change = self.get_object()
        try:
            outcome = serializers.ChoiceField(
                choices=[ChangeStatus.IMPLEMENTED, ChangeStatus.FAILED]
            ).run_validation(request.data.get("outcome"))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"outcome": exc.detail}) from exc
        return self._close(request, outcome, change=change)

    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        from governance.services.oversight import own_withdrawal

        change = self.get_object()
        required_action = (
            "update" if own_withdrawal(change, request.user, ChangeStatus.CANCELLED) else "execute"
        )
        if not has_action_capability(
            request.user,
            CapabilityCode.CHANGES_MANAGE,
            required_action,
            unit_id=str(change.unit_id),
        ):
            raise PermissionDenied(gettext("You do not have permission to cancel this change."))
        return self._close(request, ChangeStatus.CANCELLED, change=change)

    @decorators.action(detail=True, methods=["post"])
    def replan(self, request, pk=None):
        return self._close(request, ChangeStatus.RETURNED)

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
            change = reassign_change(change, request.user, reviewer, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(change).data)


class ContinuityPlanViewSet(ScopedModelViewSet):
    admin_actions = {"reassign"}
    queryset = ContinuityPlan.objects.select_related(
        "unit",
        "service",
        "product",
        "application",
        "configuration_item",
        "process",
        "owner",
        "strategy",
        "reviewer",
        "approved_by",
    )
    serializer_class = ContinuityPlanSerializer
    read_roles = (CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW)
    write_roles = (CapabilityCode.CONTINUITY_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.CONTINUITY_REVIEW,),
        "approve": (CapabilityCode.CONTINUITY_REVIEW,),
    }

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_graph()
            locked = (
                ContinuityPlan.objects.select_for_update(of=("self",))
                .filter(pk=serializer.instance.pk)
                .first()
            )
            if locked is None:
                raise serializers.ValidationError(gettext("This continuity plan no longer exists."))
            if not any(
                has_action_capability(self.request.user, role, "update", unit_id=str(locked.unit_id))
                for role in self.write_roles
            ):
                raise PermissionDenied(gettext("The record is outside the scope of your unit."))
            if locked.status not in {
                ContinuityPlanStatus.DRAFT,
                ContinuityPlanStatus.RETURNED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
                ContinuityPlanStatus.APPROVED,
            }:
                raise PermissionDenied(gettext("The plan is not available for change."))
            serializer.instance = locked
            self._check_write_scope(serializer)
            changed = {
                key: value
                for key, value in serializer.validated_data.items()
                if getattr(locked, key) != value
            }
            if locked.status == ContinuityPlanStatus.APPROVED and changed:
                plan = serializer.save(status=ContinuityPlanStatus.REVIEW_REQUIRED)
                record_transition(
                    plan,
                    self.request.user,
                    "REVIEW_REQUIRED",
                    metadata={"fields": sorted(changed)},
                )
                return
            serializer.save()

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Remove the plan to preserve your history."))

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
            plan = return_continuity_plan(self.get_object(), request.user, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        plan = self.get_object()
        if not has_action_capability(
            request.user,
            CapabilityCode.CONTINUITY_REVIEW,
            "approve",
            unit_id=str(plan.unit_id),
        ):
            raise PermissionDenied(gettext("Approval requires the role of governance manager."))
        try:
            plan = approve_continuity_plan(plan, request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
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
            plan = reassign_continuity_plan(plan, request.user, reviewer, reason=_request_reason(request))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(plan).data)


class ContinuityExerciseViewSet(viewsets.ModelViewSet):
    action_permission_names = {"cancel": "update"}
    queryset = ContinuityExercise.objects.select_related(
        "plan",
        "plan__service",
        "plan__product",
        "plan__application",
        "plan__configuration_item",
        "plan__process",
        "exercise_type",
        "led_by",
    )
    serializer_class = ContinuityExerciseSerializer
    permission_classes = [RolePermission]
    read_roles = ContinuityPlanViewSet.read_roles
    write_roles = ContinuityPlanViewSet.write_roles

    def get_queryset(self):
        if self.request.method in permissions.SAFE_METHODS:
            roles = tuple(
                candidate
                for role in self.read_roles
                for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
        return scope_queryset(super().get_queryset(), self.request.user, "plan__unit_id", roles=roles)

    def _check_plan(self, serializer):
        plan = serializer.validated_data.get("plan") or getattr(serializer.instance, "plan", None)
        action = _request_action(self, self.request)
        if not plan or not any(
            has_action_capability(self.request.user, role, action, unit_id=str(plan.unit_id))
            for role in self.write_roles
        ):
            raise PermissionDenied(gettext("The plan is beyond your scope."))
        require_exercisable_plan(plan)
        if "led_by" in serializer.validated_data:
            try:
                require_exercise_lead(plan, serializer.validated_data["led_by"])
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.message_dict) from exc
        if (
            serializer.instance is not None
            and "plan" in serializer.validated_data
            and serializer.instance.plan_id != plan.pk
        ):
            raise PermissionDenied(gettext("An exercise cannot be moved to another plan."))

    def perform_create(self, serializer):
        plan_ref = serializer.validated_data.get("plan")
        if plan_ref is None:
            raise PermissionDenied(gettext("The plan is beyond your scope."))
        with transaction.atomic():
            lock_graph()
            locked_plan = (
                ContinuityPlan.objects.select_for_update(of=("self",)).filter(pk=plan_ref.pk).first()
            )
            if locked_plan is None:
                raise PermissionDenied(gettext("The plan is beyond your scope."))
            serializer.validated_data["plan"] = locked_plan
            self._check_plan(serializer)
            saved = serializer.save()
            if locked_plan.approved_at:
                record_transition(
                    saved,
                    self.request.user,
                    "PLAN_EXERCISE",
                    metadata={"plan_approved_at": locked_plan.approved_at.isoformat()},
                )

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_graph()
            locked_plan = (
                ContinuityPlan.objects.select_for_update(of=("self",))
                .filter(pk=serializer.instance.plan_id)
                .first()
            )
            if locked_plan is None:
                raise PermissionDenied(gettext("The plan is beyond your scope."))
            locked_exercise = (
                ContinuityExercise.objects.select_for_update(of=("self",))
                .select_related("plan")
                .filter(pk=serializer.instance.pk, plan_id=locked_plan.pk)
                .first()
            )
            if locked_exercise is None or locked_exercise.outcome != ExerciseOutcome.PLANNED:
                raise PermissionDenied(gettext("Only planned exercises can be altered."))
            locked_exercise.plan = locked_plan
            serializer.instance = locked_exercise
            self._check_plan(serializer)
            serializer.save()

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Complete or cancel the exercise to preserve your history."))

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


def _filter_supplier_evaluation_focus(queryset, focus):
    from governance.services.supplier_evidence import latest_approved_evaluations

    if focus == "latest-approved":
        return latest_approved_evaluations(queryset)
    if focus in {"action-required", "overdue"}:
        queryset = queryset.filter(
            state=EvaluationState.APPROVED,
            action_completed_at__isnull=True,
        ).exclude(action_plan="")
        if focus == "overdue":
            queryset = queryset.filter(action_due__lt=timezone.localdate())
    return queryset


class SupplierEvaluationViewSet(ScopedModelViewSet):
    admin_actions = {"reassign", "reassign_evaluator"}
    action_permission_names = {"reassign_evaluator": "reassign"}
    queryset = SupplierEvaluation.objects.select_related(
        "unit", "supplier", "evaluator", "reviewer", "approved_by", "action_responsible"
    )
    serializer_class = SupplierEvaluationSerializer
    read_roles = (
        CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
        CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
    )
    write_roles = (CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,)
    action_write_roles = {
        "return_item": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
        "approve": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
        "reassign": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
        "complete": (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
    }
    query_filters = {
        "q": QueryFilter(
            serializers.CharField(),
            lambda queryset, value: queryset.filter(
                Q(supplier__legal_name__icontains=value)
                | Q(supplier__trade_name__icontains=value)
                | Q(unit__code__icontains=value)
                | Q(unit__name__icontains=value)
                | Q(evaluator__first_name__icontains=value)
                | Q(evaluator__last_name__icontains=value)
                | Q(evaluator__username__icontains=value)
            ),
            "Supplier, unit or evaluator contains, as the evaluation list's search.",
        ),
        "supplier": QueryFilter(
            serializers.UUIDField(),
            lambda queryset, value: queryset.filter(supplier_id=value),
            "Evaluations of this supplier.",
        ),
        "contract": QueryFilter(
            serializers.UUIDField(),
            lambda queryset, value: queryset.filter(contract_id=value),
            "Evaluations of this contract.",
        ),
        "state": QueryFilter(
            serializers.ChoiceField(choices=EvaluationState.choices),
            lambda queryset, value: queryset.filter(state=value),
            "Evaluation status.",
        ),
        "focus": QueryFilter(
            serializers.ChoiceField(choices=["action-required", "overdue", "latest-approved"]),
            _filter_supplier_evaluation_focus,
            "Focused evaluation set, matching the web list.",
        ),
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    def _check_supplier(self, serializer):
        if serializer.instance is not None and (
            "supplier" not in serializer.validated_data
            or serializer.validated_data["supplier"].pk == serializer.instance.supplier_id
        ):
            return
        supplier = serializer.validated_data.get("supplier") or getattr(serializer.instance, "supplier", None)
        suppliers = scoped_suppliers(self.request.user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE)
        if not supplier or not suppliers.filter(pk=supplier.pk).exists():
            raise PermissionDenied(gettext("The supplier is out of your scope."))
        # The contract's readability and unit are checked by SupplierEvaluationSerializer.validate().

    def perform_create(self, serializer):
        self._check_supplier(serializer)
        super().perform_create(serializer)

    def update(self, request, *args, **kwargs):
        # Lock first, then read: a submit committed while this request waited is seen, not overwritten.
        with transaction.atomic():
            lock_graph()
            return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        if serializer.instance.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
            raise PermissionDenied(gettext("Only editable evaluations can be changed."))
        # As on the page; another evaluator takes over through the reassign-evaluator action.
        if serializer.instance.evaluator_id != self.request.user.pk:
            raise PermissionDenied(gettext("Only the assigned evaluator can change the evaluation."))
        self._check_supplier(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        try:
            discard_supplier_evaluation(instance, self.request.user)
        except DjangoValidationError as exc:
            raise PermissionDenied(exc.messages[0]) from exc

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        evaluation = self.get_object()
        if evaluation.evaluator_id != request.user.pk:
            raise PermissionDenied(gettext("Only the assigned evaluator can submit the evaluation."))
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
            raise serializers.ValidationError(exc.messages) from exc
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

    @decorators.action(detail=True, methods=["post"], url_path="reassign-evaluator")
    def reassign_evaluator(self, request, pk=None):
        evaluation = self.get_object()
        evaluator_id = _request_reviewer_id(request, "evaluator", gettext("Select a valid evaluator."))
        evaluator = get_user_model().objects.filter(pk=evaluator_id).first()
        if evaluator is None:
            raise serializers.ValidationError({"evaluator": gettext("Select a valid evaluator.")})
        try:
            evaluation = reassign_supplier_evaluator(
                evaluation, request.user, evaluator, reason=_request_reason(request)
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(self.get_serializer(evaluation).data)

    @decorators.action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        input_serializer = SupplierActionCompletionInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        evaluation = self.get_object()
        responsible = (
            reviewer_queryset(
                roles=(CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,),
                unit_id=evaluation.unit_id,
            )
            .filter(pk=input_serializer.validated_data["responsible"])
            .first()
        )
        if responsible is None:
            raise serializers.ValidationError(
                {"responsible": gettext("The person responsible is not eligible in this scope.")}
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
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
            _crud_action(request),
            unit_id="",
        )


class UnitSettingsPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_UNITS_MANAGE,
            _crud_action(request),
            unit_id="",
        )


def _crud_action(request) -> str:
    if request.method in permissions.SAFE_METHODS:
        return "read"
    if request.method == "POST":
        return "create"
    if request.method == "DELETE":
        return "delete"
    return "update"


class AccessCatalogPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW,
            "read",
            unit_id="",
        ) or has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
            "read",
            unit_id="",
        )


class RoleManagementPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
            _crud_action(request),
            unit_id="",
        )


class AssignmentManagementPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
            _crud_action(request),
            unit_id="",
        )


class UserManagementPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_USERS_MANAGE,
            _crud_action(request),
            unit_id="",
        )


class SegregationPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_SOD_MANAGE,
            _crud_action(request),
            unit_id="",
        )


class SegregationConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "segregation_conflict"
    default_detail = gettext_lazy(
        "The amendment would create a segregation conflict with existing assignments."
    )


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
        raise PermissionDenied(gettext("Disable the unit to preserve the history."))


class PositionPermission(permissions.BasePermission):
    """A seat grants access: changing it needs the unit and the assignment capability."""

    def has_permission(self, request, view):
        action = _crud_action(request)
        return has_action_capability(
            request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, action, unit_id=""
        ) and (
            action == "read"
            or has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE, action, unit_id=""
            )
        )


class JobPositionViewSet(viewsets.ModelViewSet):
    queryset = JobPosition.objects.all()
    serializer_class = JobPositionSerializer
    permission_classes = [UnitSettingsPermission]

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Disable the career position or function to preserve the history."))


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("unit", OpenApiTypes.UUID)]))
class PositionViewSet(viewsets.ModelViewSet):
    queryset = Position.objects.select_related(
        "unit", "career_position", "function", "occupant"
    ).prefetch_related("default_roles")
    serializer_class = PositionSerializer
    permission_classes = [PositionPermission]

    def get_queryset(self):
        queryset = super().get_queryset()
        unit = self.request.query_params.get("unit")
        return queryset.filter(unit_id=unit) if unit else queryset

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.position.created",
            object_type="Position",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.position.updated",
            object_type="Position",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        from core.positions import delete_position

        object_id = str(instance.pk)
        try:
            delete_position(instance)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        AuditEvent.append(
            action="settings.position.removed",
            object_type="Position",
            object_id=object_id,
            actor=self.request.user,
        )


class ResponsibleViewSet(viewsets.ModelViewSet):
    queryset = get_user_model().objects.all().order_by("first_name", "last_name", "username")
    serializer_class = ResponsibleSerializer
    permission_classes = [UserManagementPermission]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        lock_access_changes()
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        lock_access_changes()
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        item = serializer.save()
        AuditEvent.append(
            action="settings.user.created",
            object_type="auth.user",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    def perform_update(self, serializer):
        if serializer.instance.is_superuser:
            raise PermissionDenied(gettext("The contingency administrative account cannot be changed here."))
        item = serializer.save()
        AuditEvent.append(
            action="settings.user.updated",
            object_type="auth.user",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Disable the person responsible to preserve the history."))


class RoleAssignmentViewSet(viewsets.ModelViewSet):
    queryset = RoleAssignment.objects.select_related("user", "unit")
    serializer_class = RoleAssignmentSerializer
    permission_classes = [AssignmentManagementPermission]

    def handle_exception(self, exc):
        # DRF validates the serializer before ``perform_create``/``update``.
        # Promote the structured segregation error to the same 409 contract
        # used by matrix edits instead of returning a generic 400 response.
        if isinstance(exc, serializers.ValidationError):
            detail = exc.detail
            if isinstance(detail, dict) and (detail.get("pairs") or detail.get("users")):
                return super().handle_exception(SegregationConflict(detail))
        return super().handle_exception(exc)

    def get_queryset(self):
        return super().get_queryset()

    @staticmethod
    def _conflict_detail(user, role):
        pairs = assignment_conflicts(user.pk, include_role=role.pk)
        if not pairs:
            return None
        return {
            "role": gettext("The assignment violates the separation of duties matrix."),
            "users": [user.username],
            "pairs": [{"role_a": item.role_a_id, "role_b": item.role_b_id} for item in pairs],
        }

    @transaction.atomic
    def perform_create(self, serializer):
        try:
            item = serializer.save(source=AssignmentSource.LOCAL)
        except DjangoValidationError as exc:
            user = serializer.validated_data.get("user")
            role = serializer.validated_data.get("role")
            detail = self._conflict_detail(user, role) if user and role else None
            if detail:
                raise SegregationConflict(detail) from exc
            raise
        AuditEvent.append(
            action="settings.role-assignment.created",
            object_type="RoleAssignment",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        if serializer.instance.source == AssignmentSource.LDAP:
            raise PermissionDenied(gettext("LDAP assignments should be changed in the directory."))
        if serializer.instance.source == AssignmentSource.POSITION:
            raise PermissionDenied(gettext("Roles granted by a position should be changed on the position."))
        try:
            item = serializer.save(source=AssignmentSource.LOCAL)
        except DjangoValidationError as exc:
            user = serializer.validated_data.get("user", serializer.instance.user)
            role = serializer.validated_data.get("role", serializer.instance.role)
            detail = self._conflict_detail(user, role) if user and role else None
            if detail:
                raise SegregationConflict(detail) from exc
            raise
        AuditEvent.append(
            action="settings.role-assignment.updated",
            object_type="RoleAssignment",
            object_id=str(item.pk),
            actor=self.request.user,
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        if instance.source == AssignmentSource.LDAP:
            raise PermissionDenied(gettext("LDAP assignments should be changed in the directory."))
        if instance.source == AssignmentSource.POSITION:
            raise PermissionDenied(gettext("Roles granted by a position should be changed on the position."))
        object_id = str(instance.pk)
        instance.delete()
        AuditEvent.append(
            action="settings.role-assignment.removed",
            object_type="RoleAssignment",
            object_id=object_id,
            actor=self.request.user,
        )


class SegregationRuleViewSet(viewsets.ModelViewSet):
    queryset = SegregationRule.objects.select_related("role_a", "role_b").order_by(
        "role_a__name", "role_b__name"
    )
    serializer_class = SegregationRuleSerializer
    permission_classes = [SegregationPermission]

    def _save_audit(self, action, item):
        AuditEvent.append(
            action=action,
            object_type="SegregationRule",
            object_id=str(item.pk),
            actor=self.request.user,
            after={
                "role_a": item.role_a_id,
                "role_b": item.role_b_id,
                "reason": item.reason,
                "active": item.active,
            },
        )

    @staticmethod
    def _conflict_detail(exc, role_a, role_b):
        return {
            "detail": gettext("The amendment would create a segregation conflict with existing assignments."),
            "users": users_with_conflict(role_a.pk, role_b.pk),
            "pairs": [{"role_a": role_a.pk, "role_b": role_b.pk}],
            "validation": exc.message_dict if hasattr(exc, "message_dict") else exc.messages,
        }

    @transaction.atomic
    def perform_create(self, serializer):
        try:
            item = serializer.save()
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            if "active" in (detail if isinstance(detail, dict) else {}):
                role_a = serializer.validated_data.get("role_a")
                role_b = serializer.validated_data.get("role_b")
                raise SegregationConflict(self._conflict_detail(exc, role_a, role_b)) from exc
            raise serializers.ValidationError(detail) from exc
        self._save_audit("settings.segregation.created", item)

    @transaction.atomic
    def perform_update(self, serializer):
        try:
            item = serializer.save()
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            if "active" in (detail if isinstance(detail, dict) else {}):
                role_a = serializer.validated_data.get("role_a", serializer.instance.role_a)
                role_b = serializer.validated_data.get("role_b", serializer.instance.role_b)
                raise SegregationConflict(self._conflict_detail(exc, role_a, role_b)) from exc
            raise serializers.ValidationError(detail) from exc
        self._save_audit("settings.segregation.updated", item)

    @transaction.atomic
    def perform_destroy(self, instance):
        object_id = str(instance.pk)
        instance.delete()
        AuditEvent.append(
            action="settings.segregation.removed",
            object_type="SegregationRule",
            object_id=object_id,
            actor=self.request.user,
        )


class CapabilityViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Capability.objects.all()
    serializer_class = CapabilitySerializer
    permission_classes = [AccessCatalogPermission]


class AccessRoleViewSet(viewsets.ModelViewSet):
    queryset = (
        AccessRole.objects.annotate(assignment_count=Count("assignments"))
        .prefetch_related("capabilities")
        .order_by("name", "code")
    )
    serializer_class = AccessRoleSerializer
    permission_classes = [RoleManagementPermission]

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
        before = {
            "name": serializer.instance.name,
            "active": serializer.instance.active,
            "capabilities": list(serializer.instance.capabilities.values_list("code", flat=True)),
        }
        try:
            item = serializer.save()
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            if isinstance(detail, dict) and "active" in detail:
                role = serializer.instance
                raise SegregationConflict(
                    {
                        "detail": gettext(
                            "Reactivation would create a segregation conflict with existing assignments."
                        ),
                        "users": users_with_activation_conflict(role.pk),
                        "pairs": [
                            {"role_a": rule.role_a_id, "role_b": rule.role_b_id}
                            for rule in SegregationRule.objects.filter(active=True).filter(
                                Q(role_a_id=role.pk) | Q(role_b_id=role.pk)
                            )
                        ],
                        "validation": detail,
                    }
                ) from exc
            raise serializers.ValidationError(detail) from exc
        AuditEvent.append(
            action="settings.role.updated",
            object_type="AccessRole",
            object_id=item.code,
            actor=self.request.user,
            before=before,
            after={
                "name": item.name,
                "active": item.active,
                "capabilities": list(item.capabilities.values_list("code", flat=True)),
            },
        )

    def perform_destroy(self, instance):
        raise PermissionDenied(gettext("Disable the role to preserve attributions and history."))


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
        raise PermissionDenied(gettext("Disable the value to preserve the history."))


class TopologyNodeViewSet(ScopedModelViewSet):
    queryset = TopologyNode.objects.select_related("unit", "service", "process", "contract", "supplier")
    serializer_class = TopologyNodeSerializer
    write_roles = (CapabilityCode.TOPOLOGY_MANAGE,)

    def get_queryset(self):
        if self.request.method in permissions.SAFE_METHODS:
            roles = tuple(
                candidate
                for role in self.write_roles
                for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
        return scoped_topology_nodes(self.request.user, self.queryset.all(), roles=roles)

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_closure()
            locked = (
                TopologyNode.objects.select_for_update(of=("self",)).filter(pk=serializer.instance.pk).first()
            )
            if locked is None:
                raise serializers.ValidationError(gettext("This topology node no longer exists."))
            if locked.is_canonical:
                raise serializers.ValidationError(
                    gettext("A node linked to a record follows that record; change the record instead.")
                )
            if not any(
                has_action_capability(
                    self.request.user,
                    role,
                    "update",
                    unit_id=str(locked.unit_id) if locked.unit_id else "",
                )
                for role in self.write_roles
            ):
                raise PermissionDenied(gettext("The record is outside the scope of your unit."))
            serializer.instance = locked
            self._check_write_scope(serializer)
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            lock_closure()
            locked = TopologyNode.objects.select_for_update(of=("self",)).filter(pk=instance.pk).first()
            if locked is None:
                return
            if locked.is_canonical:
                raise serializers.ValidationError(
                    gettext("A node linked to a record follows that record; change the record instead.")
                )
            if not any(
                has_action_capability(
                    self.request.user,
                    role,
                    "delete",
                    unit_id=str(locked.unit_id) if locked.unit_id else "",
                )
                for role in self.write_roles
            ):
                raise PermissionDenied(gettext("The record is outside the scope of your unit."))
            super().perform_destroy(locked)

    @extend_schema(parameters=[OpenApiParameter("depth", int, description="1 to 6; 2 by default")])
    @decorators.action(detail=True, methods=["get"])
    def graph(self, request, pk=None):
        node = self.get_object()
        try:
            max_depth = min(max(int(request.query_params.get("depth", 2)), 1), 6)
        except (TypeError, ValueError):
            return response.Response(
                {"detail": gettext("Depth must be a number between 1 and 6.")},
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

    @decorators.action(detail=False, methods=["get"], url_path="matrix")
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
        if self.request.method in permissions.SAFE_METHODS:
            roles = tuple(
                candidate
                for role in self.write_roles
                for candidate in action_capability_candidates(role, "read")
            )
        else:
            roles = _required_action_capabilities(self, self.request)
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
        # Both ends need the requested action in their own unit; inherited read is not enough.
        visible_nodes = scoped_topology_nodes(
            self.request.user,
            roles=_required_action_capabilities(self, self.request),
        )
        for field in ("source", "target"):
            node = serializer.validated_data.get(field) or getattr(serializer.instance, field, None)
            if not node or not visible_nodes.filter(pk=node.pk).exists():
                raise PermissionDenied(gettext("One of the nodes is outside the scope of its unit."))

    def perform_create(self, serializer):
        with transaction.atomic():
            lock_closure()
            self._check_node_scope(serializer)
            serializer.save()

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_closure()
            locked = (
                TopologyEdge.objects.select_for_update(of=("self",))
                .select_related("source", "target")
                .filter(pk=serializer.instance.pk)
                .first()
            )
            if locked is None:
                raise serializers.ValidationError(gettext("This topology relationship no longer exists."))
            serializer.instance = locked
            self._check_node_scope(serializer)
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            lock_closure()
            locked = (
                TopologyEdge.objects.select_for_update(of=("self",))
                .select_related("source", "target")
                .filter(pk=instance.pk)
                .first()
            )
            if locked is None:
                return
            visible_nodes = scoped_topology_nodes(
                self.request.user,
                roles=_required_action_capabilities(self, self.request),
            )
            if not (
                visible_nodes.filter(pk=locked.source_id).exists()
                and visible_nodes.filter(pk=locked.target_id).exists()
            ):
                raise PermissionDenied(gettext("One of the nodes is outside the scope of its unit."))
            snapshot = {
                "source": str(locked.source_id),
                "target": str(locked.target_id),
                "relation": locked.relation,
                "notes": locked.notes,
            }
            locked_pk = str(locked.pk)
            locked.delete()
            AuditEvent.append(
                action="TOPOLOGY_EDGE_REMOVED",
                object_type="governance.topologyedge",
                object_id=locked_pk,
                actor=self.request.user,
                source="API",
                before=snapshot,
            )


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
            "GUIDING_DOCUMENT": GuidingDocument,
            "PLAN": ICTPlan,
        }
        resource_type = serializers.ChoiceField(choices=list(models)).run_validation(resource_type)
        resource_id = serializers.UUIDField().run_validation(resource_id)
        model = models[resource_type]
        try:
            publication = prepare_draft(get_object_or_404(model, pk=resource_id), request.user)
        except DjangoValidationError as exc:
            return response.Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response(self.get_serializer(publication).data, status=status.HTTP_201_CREATED)

    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        publication = self.get_object()
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = (
                get_user_model().objects.filter(pk=_request_reviewer_id(request), is_active=True).first()
            )
            if reviewer is None:
                raise serializers.ValidationError({"reviewer": gettext("Select an active publisher.")})
        else:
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
            raise serializers.ValidationError(exc.messages) from exc
        return response.Response(
            {"snapshot_id": snapshot.pk, "revision": snapshot.revision, "semver": snapshot.semver}
        )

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
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = (
                get_user_model().objects.filter(pk=_request_reviewer_id(request), is_active=True).first()
            )
            if reviewer is None:
                raise serializers.ValidationError({"reviewer": gettext("Select an active publisher.")})
        else:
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

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    @decorators.action(
        detail=True, methods=["get"], url_path=r"plan-preview\.pdf", permission_classes=[IsAuthenticated]
    )
    def plan_preview(self, request, pk=None):
        """The page's own download: its checks and its file."""
        from governance.management_views.publications import publication_plan_preview_download

        return publication_plan_preview_download(request._request, pk)


class ImportBatchViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ImportBatch.objects.select_related("uploaded_by").defer("source_content")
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
        action = "import" if write else "read"
        return any(has_action_capability(user, capability, action, unit_id="") for capability in capabilities)

    def list(self, request, *args, **kwargs):
        if not self._has_import_access(request.user):
            return response.Response({"detail": gettext("No permission.")}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        if not self._has_import_access(request.user):
            return response.Response({"detail": gettext("No permission.")}, status=status.HTTP_403_FORBIDDEN)
        return super().retrieve(request, *args, **kwargs)

    @decorators.action(
        detail=False,
        methods=["post"],
        parser_classes=[MultiPartParser, FormParser],
    )
    def upload(self, request):
        if not self._has_import_access(request.user, write=True):
            return response.Response({"detail": gettext("No permission.")}, status=status.HTTP_403_FORBIDDEN)
        uploaded = request.FILES.get("file")
        if not uploaded or not uploaded.name.lower().endswith(".csv"):
            return response.Response(
                {"detail": gettext("Send the file field with a CSV file.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if uploaded.size > 20 * 1024 * 1024:
            return response.Response(
                {"detail": gettext("The file must not exceed 20 MiB.")},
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
        if not self._has_import_access(request.user, write=True):
            return response.Response({"detail": gettext("No permission.")}, status=status.HTTP_403_FORBIDDEN)
        batch = get_object_or_404(ImportBatch, pk=pk)
        if batch.status != ImportStatus.VALIDATED or batch.rows.filter(status="INVALID").exists():
            return response.Response(
                {"detail": gettext("The batch is not validated or contains invalid lines.")},
                status=status.HTTP_409_CONFLICT,
            )
        job = queue_import(batch, request.user, request.request_id)
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)


class PlanningNeedDispositionViewSet(PlanningPlanContentViewSet):
    queryset = PlanningNeedDisposition.objects.select_related("plan_revision__plan__cycle", "need")
    serializer_class = PlanningNeedDispositionSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        restricted_ids = _planning_restricted_cycle_ids(self.request.user)
        return queryset.filter(
            ~Q(need__visibility=PlanningVisibility.RESTRICTED)
            | Q(plan_revision__plan__cycle_id__in=restricted_ids)
        )

    def perform_create(self, serializer):
        serializer.instance = set_need_disposition(
            serializer.validated_data["plan_revision"],
            serializer.validated_data["need"],
            self.request.user,
            state=serializer.validated_data.get("state", "PENDING"),
            reason=serializer.validated_data.get("reason", ""),
        )

    def perform_update(self, serializer):
        item = serializer.instance
        serializer.instance = set_need_disposition(
            item.plan_revision,
            item.need,
            self.request.user,
            state=serializer.validated_data.get("state", item.state),
            reason=serializer.validated_data.get("reason", item.reason),
        )
