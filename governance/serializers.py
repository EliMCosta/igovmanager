from __future__ import annotations

from copy import copy

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions, serializers

from compliance.models import ProgramControl, SCFRiskCatalogEntry, SCFThreatCatalogEntry
from core.holder_api import HolderSerializerMixin, VisibilitySerializerMixin, set_value
from core.local_accounts import clean_account_username
from core.models import (
    CONFIGURATION_CAPABILITIES,
    AccessRole,
    Capability,
    CapabilityCode,
    JobPosition,
    OrganizationUnit,
    Position,
    RoleAssignment,
    SegregationRule,
)
from core.permissions import (
    authorized_queryset,
    has_action_capability,
    missing_read_capabilities,
    missing_read_message,
)
from core.semver_api import SemVerSerializerMixin
from core.sod import conflicting_pairs
from governance.bpms_models import ProcessIncident, ProcessInstance
from governance.models import (
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    FinancialEntry,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceRiskAssessment,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ImportBatch,
    IndicatorMeasurement,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    InstrumentType,
    ITProcess,
    Lifecycle,
    MeasurementState,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningBudgetItem,
    PlanningCapabilityAssessment,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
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
    PlanningNeedCategory,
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
    PlanningStakeholder,
    PlanningStrategicTheme,
    PlanningSWOTItem,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningVisibility,
    Product,
    Publication,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    RiskPolicy,
    RiskResponse,
    RiskStatus,
    Service,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
    TopologyNode,
    official_action_updates,
)
from governance.portfolio_serializers import (
    PORTFOLIO_FIELDS,
    CatalogueVersionsMixin,
    PortfolioReferencesMixin,
)
from governance.services.institutional_risks import readable_risks
from governance.services.objectives import resolve_objective_definition
from governance.services.planning_access import can_view_cycle
from governance.services.topology import (
    keep_hidden_managed_services,
    process_services,
    set_process_services,
)


class ValidatedModelSerializer(SemVerSerializerMixin, PortfolioReferencesMixin, serializers.ModelSerializer):
    def validate(self, attrs):
        # Permission and transition checks must still see the persisted values.
        instance = copy(self.instance) if self.instance is not None else self.Meta.model()
        for key, value in attrs.items():
            field = instance._meta.get_field(key)
            if not field.many_to_many:
                set_value(instance, key, value)  # an assignment may name a position or a role
        try:
            instance.full_clean(exclude=[] if self.instance else None, validate_unique=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return attrs


class WriteScopedRelationsMixin:
    """Relations accept only records the user may write to.

    Model validation runs before the view authorizes the write: it must never read a record of another
    unit, whose balances its messages would state. Such a record fails as a missing one.
    """

    def scoped_relations(self, user, action: str) -> dict:
        """Field name -> queryset the field may resolve."""
        raise NotImplementedError

    def get_fields(self):
        from governance.api import _request_action

        fields = super().get_fields()
        request, view = self.context.get("request"), self.context.get("view")
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            for name, queryset in self.scoped_relations(
                user, _request_action(view, request) or "create"
            ).items():
                if name in fields:
                    fields[name].queryset = queryset
        return fields


class ImmutableParentSerializerMixin(SemVerSerializerMixin, PortfolioReferencesMixin):
    immutable_parent_fields: tuple[str, ...] = ()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is None:
            return attrs

        errors = {}
        for field_name in self.immutable_parent_fields:
            if field_name not in attrs:
                continue
            current_id = getattr(self.instance, f"{field_name}_id")
            value = attrs[field_name]
            value_id = value.pk if value is not None else None
            if current_id != value_id:
                errors[field_name] = gettext("This link cannot be changed.")
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class PlanningCycleSerializer(serializers.ModelSerializer):
    mode_label = serializers.CharField(source="get_mode_display", read_only=True)
    scope_label = serializers.CharField(source="get_scope_display", read_only=True)

    class Meta:
        model = PlanningCycle
        fields = "__all__"
        read_only_fields = [
            "id",
            "slug",
            "created_by",
            "current_foundation",
            "created_at",
            "updated_at",
        ]


class PlanningTeamMemberSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("cycle",)

    class Meta:
        model = PlanningTeamMember
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class PlanningFoundationRevisionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("cycle",)

    state_label = serializers.CharField(source="get_state_display", read_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request and not can_view_cycle(request.user, instance.cycle, restricted=True):
            if instance.preparation_visibility == PlanningVisibility.RESTRICTED:
                data["ict_mission"] = ""
                data["ict_vision"] = ""
                data["value_chain"] = ""
                data["methodology"] = ""
                data["organizational_strategies"] = ""
                data["work_plan"] = ""
            if instance.diagnosis_visibility == PlanningVisibility.RESTRICTED:
                data["previous_plan_results"] = ""
                data["ict_organization"] = ""
                data["execution_capacity"] = ""
        return data

    class Meta:
        model = PlanningFoundationRevision
        fields = "__all__"
        read_only_fields = [
            "id",
            "revision",
            "predecessor",
            "state",
            "preparation_hash",
            "diagnosis_hash",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "created_by",
            "preparation_carried_from",
            "inventory_carried_from",
            "created_at",
            "updated_at",
        ]


class ICTPlanSerializer(serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)

    class Meta:
        model = ICTPlan
        fields = "__all__"
        read_only_fields = [field.name for field in ICTPlan._meta.fields]


class ICTPlanRevisionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("plan",)

    state_label = serializers.CharField(source="get_state_display", read_only=True)

    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    next_review = serializers.DateField(required=False)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        restricted = bool(request and can_view_cycle(request.user, instance.plan.cycle, restricted=True))
        if instance.narrative_visibility == PlanningVisibility.RESTRICTED and not restricted:
            data["presentation"] = ""
            data["introduction"] = ""
            data["terms_and_abbreviations"] = ""
            data["no_personnel_reason"] = ""
            data["no_budget_reason"] = ""
        from governance.services.planning_assurance import can_read_evidence

        restricted = restricted and can_read_evidence(request.user, instance)
        if instance.snapshot:
            key = "restricted" if restricted else "internal"
            data["snapshot"] = instance.snapshot.get(key, {})
            if "renewals" in data["snapshot"]:
                from governance.services.planning_tactical import visible_renewal_snapshot

                data["snapshot"] = {
                    **data["snapshot"],
                    "renewals": visible_renewal_snapshot(
                        data["snapshot"]["renewals"], request.user if request else None
                    ),
                }
        return data

    class Meta:
        model = ICTPlanRevision
        fields = "__all__"
        read_only_fields = [
            "id",
            "revision",
            "predecessor",
            "origin",
            "state",
            "content_hash",
            "snapshot_sha256",
            "snapshot",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "approved_by",
            "approved_at",
            "created_by",
            "approval_carried_from",
            "created_at",
            "updated_at",
        ]


class PlanningNeedSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("campaign",)
    portfolio_fields = (*PORTFOLIO_FIELDS, "services", "processes", "contracts")

    weighted_score = serializers.DecimalField(max_digits=5, decimal_places=2, read_only=True)
    state_label = serializers.CharField(source="get_state_display", read_only=True)

    class Meta:
        model = PlanningNeed
        fields = "__all__"
        read_only_fields = [
            "id",
            "requester",
            "state",
            "merged_into",
            "decision_reason",
            "submitted_at",
            "decided_by",
            "decided_at",
            "manual_rank",
            "rank_override_reason",
            "created_at",
            "updated_at",
        ]


class PlanRevisionStateMixin(serializers.Serializer):
    """Which revision of its plan a row belongs to: the lists hold the revision in force and its draft."""

    plan_revision_state = serializers.CharField(source="plan_revision.state", read_only=True)
    plan_revision_state_label = serializers.CharField(
        source="plan_revision.get_state_display", read_only=True
    )
    in_force = serializers.BooleanField(source="plan_revision.in_force", read_only=True)


class PlanningActionSerializer(
    PlanRevisionStateMixin, ImmutableParentSerializerMixin, serializers.ModelSerializer
):
    immutable_parent_fields = ("plan_revision",)
    # The official status: the latest approved monitoring period's update (null before the first).
    current_status = serializers.SerializerMethodField()
    current_status_label = serializers.SerializerMethodField()
    current_progress_percent = serializers.SerializerMethodField()
    status_period = serializers.SerializerMethodField()
    status_period_end = serializers.SerializerMethodField()

    @staticmethod
    def _official(instance):
        # The list prefetches official_updates; a single action reads its own.
        if not hasattr(instance, "official_updates"):
            instance.official_updates = list(
                official_action_updates(instance.progress_updates.select_related("period"))[:1]
            )
        return instance.official_updates[0] if instance.official_updates else None

    @extend_schema_field(serializers.ChoiceField(choices=PlanningActionStatus.choices, allow_null=True))
    def get_current_status(self, instance):
        update = self._official(instance)
        return update.status if update else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_current_status_label(self, instance):
        update = self._official(instance)
        return update.get_status_display() if update else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_current_progress_percent(self, instance):
        update = self._official(instance)
        return update.progress_percent if update else None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_status_period(self, instance):
        update = self._official(instance)
        return str(update.period_id) if update else None

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_status_period_end(self, instance):
        update = self._official(instance)
        return update.period.period_end.isoformat() if update else None

    # The action page lists only the linked records the reader may read.
    portfolio_fields = (*PORTFOLIO_FIELDS, "contracts", "services", "processes", "governance_risks")

    # Linked records the reader cannot read are neither listed nor accepted back: saving keeps them.
    scoped_links = ("needs", "linked_indicators")

    def create(self, values):
        from governance.services.planning_solutions import save_action

        return save_action(self.context["request"].user, PlanningAction(), values)

    def update(self, instance, values):
        from governance.services.planning_solutions import save_action

        return save_action(self.context["request"].user, instance, values)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        for name in ("objective", "tactical_objective"):
            target = getattr(instance, name)
            if target and (
                not request
                or not can_view_cycle(
                    request.user,
                    target.plan_revision.plan.cycle,
                    restricted=target.visibility == "RESTRICTED",
                )
            ):
                data[name] = None
        if request:
            from governance.services import planning_solutions

            if (
                instance.solution_id
                and not planning_solutions.visible(request.user).filter(pk=instance.solution_id).exists()
            ):
                data["solution"] = None
            data["contributing_goals"] = list(
                planning_solutions.related(request.user, PlanningGoal)
                .filter(pk__in=instance.contributing_goals.values("pk"))
                .values_list("pk", flat=True)
            )
            for name in self.scoped_links:
                if name in data:
                    relation = self.fields[name].child_relation
                    data[name] = [
                        str(pk)
                        for pk in relation.queryset.filter(
                            pk__in=getattr(instance, name).values("pk")
                        ).values_list("pk", flat=True)
                    ]
        else:
            data["solution"], data["contributing_goals"] = None, []
            for name in self.scoped_links:
                if name in data:
                    data[name] = []
        return data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Legacy clients re-align a strategic action by sending only its goal.
        alignment = ("objective", "tactical_objective", "operational_objective")
        instance = self.instance
        if (
            attrs.get("goal")
            and instance is not None
            and not any(name in attrs for name in alignment)
            and not (instance.tactical_objective_id or instance.operational_objective_id)
        ):
            attrs["objective"] = attrs["goal"].strategic_objective
        return attrs

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            from governance.services import planning_solutions
            from governance.services.planning_access import scoped_planning_cycles

            fields["solution"].queryset = planning_solutions.visible(request.user)
            fields["contributing_goals"].child_relation.queryset = planning_solutions.related(
                request.user, PlanningGoal
            )
            for name in self.scoped_links:
                relation = fields[name].child_relation
                relation.queryset = planning_solutions.related(request.user, relation.queryset.model)
            cycles = scoped_planning_cycles(request.user)
            restricted = [
                cycle.pk for cycle in cycles if can_view_cycle(request.user, cycle, restricted=True)
            ]
            for name in (
                "objective",
                "tactical_objective",
                "operational_objective",
                "goal",
                "strategic_action",
            ):
                fields[name].queryset = (
                    fields[name]
                    .queryset.filter(plan_revision__plan__cycle__in=cycles)
                    .filter(~Q(visibility="RESTRICTED") | Q(plan_revision__plan__cycle_id__in=restricted))
                )
        return fields

    class Meta:
        model = PlanningAction
        fields = "__all__"
        read_only_fields = ["id", "predecessor_action", "created_at", "updated_at"]


class PlanningMonitoringPeriodSerializer(serializers.ModelSerializer):
    state_label = serializers.CharField(source="get_state_display", read_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        restricted = bool(
            request
            and can_view_cycle(
                request.user,
                instance.plan_revision.plan.cycle,
                restricted=True,
            )
        )
        if instance.snapshot:
            key = "restricted" if restricted else "internal"
            data["snapshot"] = instance.snapshot.get(key, {})
        return data

    class Meta:
        model = PlanningMonitoringPeriod
        fields = "__all__"
        read_only_fields = [
            "id",
            "plan_revision",
            "period_start",
            "period_end",
            "due_date",
            "state",
            "snapshot",
            "content_hash",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "created_at",
            "updated_at",
        ]


class PlanningActionUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlanningActionUpdate
        fields = "__all__"
        read_only_fields = ["id", "updated_by", "created_at", "updated_at"]


class PlanningPersonnelUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlanningPersonnelUpdate
        fields = "__all__"
        read_only_fields = ["id", "updated_by", "created_at", "updated_at"]


class PlanningObjectiveUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlanningObjectiveUpdate
        fields = "__all__"
        read_only_fields = ["id", "updated_by", "created_at", "updated_at"]


class PlanningIndicatorMeasurementSerializer(serializers.ModelSerializer):
    result = serializers.CharField(read_only=True)
    result_label = serializers.CharField(read_only=True)

    class Meta:
        model = PlanningIndicatorMeasurement
        fields = "__all__"
        read_only_fields = ["id", "updated_by", "created_at", "updated_at"]


class PlanningRiskUpdateSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            self.fields["linked_risk"].queryset = readable_risks(request.user)
        else:
            self.fields["linked_risk"].queryset = GovernanceRisk.objects.none()

    class Meta:
        model = PlanningRiskUpdate
        fields = "__all__"
        read_only_fields = ["id", "updated_by", "created_at", "updated_at"]


class PlanningNeedCampaignSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("foundation",)

    class Meta:
        model = PlanningNeedCampaign
        fields = "__all__"
        read_only_fields = [
            "id",
            "state",
            "opened_at",
            "closed_at",
            "created_by",
            "created_at",
            "updated_at",
        ]


class PlanningContentSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("foundation", "plan_revision")

    class Meta:
        fields = "__all__"
        read_only_fields = ["id", "phase", "created_at", "updated_at"]


class _ValidatedPlanningContentSerializer(ImmutableParentSerializerMixin, ValidatedModelSerializer):
    immutable_parent_fields = ("foundation", "plan_revision")

    def validate(self, attrs):
        if "code" in attrs and isinstance(attrs["code"], str):
            attrs["code"] = attrs["code"].strip().upper()
        attrs = super().validate(attrs)
        instance = copy(self.instance) if self.instance is not None else self.Meta.model()
        for key, value in attrs.items():
            field = instance._meta.get_field(key)
            if not field.many_to_many:
                setattr(instance, key, value)
        exclude = [
            field.name
            for field in instance._meta.fields
            if field.name in getattr(self.Meta, "read_only_fields", ())
            and getattr(instance, field.attname, None) is None
        ]
        try:
            instance.validate_unique(exclude=exclude)
            instance.validate_constraints(exclude=exclude)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return attrs

    class Meta(PlanningContentSerializer.Meta):
        pass


def _scoped_guiding_revision_queryset(request):
    from governance.api import _scoped_guiding_document_queryset

    if not request or not request.user.is_authenticated:
        return GuidingDocumentRevision.objects.none()
    documents = _scoped_guiding_document_queryset(GuidingDocument.objects.all(), request.user)
    return GuidingDocumentRevision.objects.filter(document__in=documents)


class PlanningReferenceDocumentSerializer(_ValidatedPlanningContentSerializer):
    class Meta(_ValidatedPlanningContentSerializer.Meta):
        model = PlanningReferenceDocument


class PlanningGuidingDocumentSerializer(_ValidatedPlanningContentSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and "document_revision" in self.fields:
            self.fields["document_revision"].queryset = _scoped_guiding_revision_queryset(request)

    class Meta(_ValidatedPlanningContentSerializer.Meta):
        model = PlanningGuidingDocument


class PlanningPrincipleSerializer(_ValidatedPlanningContentSerializer):
    class Meta(_ValidatedPlanningContentSerializer.Meta):
        model = PlanningPrinciple


class PlanningSWOTItemSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = PlanningSWOTItem


class PlanningStakeholderSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = PlanningStakeholder


class PlanningMaturityAssessmentSerializer(PlanningContentSerializer):
    def validate_compliance_program(self, value):
        from compliance.permissions import scoped_programs

        request = self.context.get("request")
        if value and request and not scoped_programs(request.user).filter(pk=value.pk).exists():
            raise serializers.ValidationError(gettext("Select an authorized compliance program."))
        return value

    def validate(self, attrs):
        program = attrs.get("compliance_program", getattr(self.instance, "compliance_program", None))
        for field, value in PlanningMaturityAssessment.program_levels(program).items():
            if attrs.get(field, getattr(self.instance, field, None)) is None:
                attrs[field] = value
        return super().validate(attrs)

    class Meta(PlanningContentSerializer.Meta):
        model = PlanningMaturityAssessment


class PlanningCapabilityAssessmentSerializer(PlanningContentSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from governance.planning_value_models import ValueStream
        from governance.services.planning_value import visible as value_visible

        request = self.context.get("request")
        user = request.user if request and request.user.is_authenticated else None
        # Same link scopes as the web form: out-of-scope records would leak into the diagnosis snapshot.
        for field, model in (
            ("services", Service),
            ("products", Product),
            ("applications", Application),
            ("configuration_items", ConfigurationItem),
            ("governance_risks", GovernanceRisk),
        ):
            self.fields[field].child_relation.queryset = (
                authorized_queryset(model.objects.all(), user) if user else model.objects.none()
            )
        self.fields["value_streams"].child_relation.queryset = (
            value_visible(user, ValueStream) if user else ValueStream.objects.none()
        )

    class Meta(PlanningContentSerializer.Meta):
        model = PlanningCapabilityAssessment


class PlanningFoundationSectionSerializer(_ValidatedPlanningContentSerializer):
    class Meta(_ValidatedPlanningContentSerializer.Meta):
        model = PlanningFoundationSection


class PlanningPriorityCriterionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("foundation",)

    class Meta:
        model = PlanningPriorityCriterion
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class PlanningStrategicThemeSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = PlanningStrategicTheme
        read_only_fields = ["id", "created_at", "updated_at"]


class ICTStrategicObjectiveVersionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    semver = serializers.CharField(source="plan_revision.semver", read_only=True)

    immutable_parent_fields = ("plan_revision", "objective")
    objective = serializers.PrimaryKeyRelatedField(
        queryset=ICTStrategicObjective.objects.all(),
        required=False,
    )
    code = serializers.CharField(source="objective.code", read_only=True)
    new_code = serializers.CharField(max_length=60, write_only=True, required=False)
    new_unit = serializers.PrimaryKeyRelatedField(
        queryset=OrganizationUnit.objects.filter(active=True),
        write_only=True,
        required=False,
        allow_null=True,
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is not None:
            if "new_code" in attrs or "new_unit" in attrs:
                raise serializers.ValidationError(gettext("The code and scope of identity are immutable."))
            return attrs
        objective = attrs.get("objective")
        code = attrs.pop("new_code", "").strip().upper()
        unit = attrs.pop("new_unit", None)
        if bool(objective) == bool(code):
            raise serializers.ValidationError(gettext("Report an existing goal or exactly a new code."))
        self.new_objective_values = {"code": code, "unit": unit} if code else None
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        if self.new_objective_values:
            validated_data["objective"] = ICTStrategicObjective.objects.create(**self.new_objective_values)
        return super().create(validated_data)

    class Meta:
        model = ICTStrategicObjectiveVersion
        fields = [
            "semver",
            "id",
            "objective",
            "code",
            "new_code",
            "new_unit",
            "plan_revision",
            "theme",
            "title",
            "description",
            "target_description",
            "start_date",
            "target_date",
            "owner",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "visibility",
            "sort_order",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        validators = []


class ICTObjectiveAlignmentSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("ict_objective_version",)
    ict_objective_code = serializers.CharField(source="ict_objective_version.objective.code", read_only=True)
    institutional_objective_code = serializers.CharField(
        source="institutional_objective_version.objective.code", read_only=True
    )

    class Meta:
        model = ICTObjectiveAlignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class PlanningNeedAlignmentSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("need",)
    institutional_objective_code = serializers.CharField(
        source="institutional_objective_version.objective.code", read_only=True
    )

    class Meta:
        model = PlanningNeedAlignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class PlanningIndicatorCommitmentSerializer(PlanningStrategicThemeSerializer):
    definition_stale = serializers.BooleanField(read_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and "indicator" in self.fields:
            self.fields["indicator"].queryset = (
                authorized_queryset(PerformanceIndicator.objects.all(), request.user)
                if request.user.is_authenticated
                else PerformanceIndicator.objects.none()
            )

    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningIndicatorCommitment
        read_only_fields = [
            "id",
            "definition_snapshot",
            "definition_hash",
            "definition_stale",
            "created_at",
            "updated_at",
        ]


class _ProgramScopedSerializer(PlanningStrategicThemeSerializer):
    """Only programs the requester may see in portfolio management can be linked."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from work.ppm_services import visible

        request = self.context.get("request")
        for name in ("programs", "program"):
            if name in self.fields:
                field = getattr(self.fields[name], "child_relation", self.fields[name])
                field.queryset = visible(request.user, "program") if request else field.queryset.none()


class PlanningTacticalObjectiveSerializer(_ProgramScopedSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningTacticalObjective


class PlanningOperationalObjectiveSerializer(_ProgramScopedSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningOperationalObjective


class PlanningGoalSerializer(_ValidatedPlanningContentSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(self.instance, list):
            return
        from governance.services.planning_access import visible_indicator_commitments

        request = self.context.get("request")
        if request is not None and "indicator_commitments" in self.fields:
            field = self.fields["indicator_commitments"].child_relation
            if request.user.is_authenticated:
                queryset = visible_indicator_commitments(
                    PlanningIndicatorCommitment.objects.all(),
                    request.user,
                )
                if isinstance(self.instance, PlanningGoal):
                    queryset = queryset.filter(plan_revision=self.instance.plan_revision)
                field.queryset = queryset
            else:
                field.queryset = PlanningIndicatorCommitment.objects.none()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        target_revision = attrs.get("plan_revision") or getattr(self.instance, "plan_revision", None)
        commitments = attrs.get("indicator_commitments")
        if (
            commitments
            and target_revision is not None
            and any(item.plan_revision_id != target_revision.pk for item in commitments)
        ):
            raise serializers.ValidationError(
                {"indicator_commitments": gettext("The indicator must belong to the same revision.")}
            )
        return attrs

    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningGoal


class PlanningMilestoneSerializer(PlanningStrategicThemeSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningMilestone


class PlanningPersonnelActionSerializer(_ValidatedPlanningContentSerializer):
    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request:
            from governance.services.planning_solutions import related

            fields["action"].queryset = related(request.user, PlanningAction)
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        from governance.services.planning_solutions import related

        if not request or (
            instance.action_id
            and not related(request.user, PlanningAction).filter(pk=instance.action_id).exists()
        ):
            data["action"] = None
        return data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = self.instance or PlanningPersonnelAction()
        for key, value in attrs.items():
            if key != "needs":
                setattr(instance, key, value)
        foundation_id = instance.plan_revision.foundation_id
        if any(
            need.campaign.foundation_id != foundation_id
            or need.state != PlanningNeedState.ACCEPTED
            or need.category != PlanningNeedCategory.PERSONNEL
            for need in attrs.get("needs", ())
        ):
            raise serializers.ValidationError(
                {"needs": gettext("Select accepted IT staff needs from the foundation of this plan.")}
            )
        return attrs

    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningPersonnelAction


class PlanningBudgetItemSerializer(PlanRevisionStateMixin, PlanningStrategicThemeSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningBudgetItem

    def validate_appropriation(self, value):
        # Like the form: a planner links only appropriations they can read.
        from governance.services.finance import appropriations_for

        request = self.context.get("request")
        if value is None or value.pk == getattr(self.instance, "appropriation_id", None):
            return value
        if request is None or not appropriations_for(request.user).filter(pk=value.pk).exists():
            raise serializers.ValidationError(gettext("The appropriation is outside the scope of your unit."))
        return value


class PlanningCriticalSuccessFactorSerializer(PlanningStrategicThemeSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningCriticalSuccessFactor


class PlanningRiskSerializer(PlanRevisionStateMixin, PlanningStrategicThemeSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            self.fields["linked_risk"].queryset = readable_risks(request.user)
        else:
            self.fields["linked_risk"].queryset = GovernanceRisk.objects.none()

    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningRisk


class PlanningPlanSectionSerializer(_ValidatedPlanningContentSerializer):
    class Meta(PlanningStrategicThemeSerializer.Meta):
        model = PlanningPlanSection


class PlanningStrategicReferenceSerializer(_ValidatedPlanningContentSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and "document_revision" in self.fields:
            scoped = _scoped_guiding_revision_queryset(request)
            current_id = getattr(self.instance, "document_revision_id", None)
            self.fields["document_revision"].queryset = (
                scoped.filter(Q(state="APPROVED") | Q(pk=current_id))
                if current_id
                else scoped.filter(state="APPROVED")
            )

    class Meta(PlanningStrategicThemeSerializer.Meta):
        from governance.planning_value_models import PlanningStrategicReference

        model = PlanningStrategicReference


class ScopedProcessesRepresentationMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is not None:
            data["processes"] = [
                str(pk)
                for pk in authorized_queryset(instance.processes.all(), request.user).values_list(
                    "pk", flat=True
                )
            ]
        return data


class LifecycleFieldMixin:
    def validate_lifecycle(self, value):
        if self.instance is not None:
            if value != self.instance.lifecycle:
                raise serializers.ValidationError(gettext("Use the lifecycle action to change the stage."))
        elif value not in {Lifecycle.PLANNED, Lifecycle.ACTIVE}:
            raise serializers.ValidationError(gettext("New records start as planned or active."))
        return value


class ServiceSerializer(LifecycleFieldMixin, CatalogueVersionsMixin, ValidatedModelSerializer):
    class Meta:
        model = Service
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "slug"]


class ProductSerializer(LifecycleFieldMixin, CatalogueVersionsMixin, ValidatedModelSerializer):
    class Meta:
        model = Product
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ApplicationSerializer(ServiceSerializer):
    class Meta(ServiceSerializer.Meta):
        model = Application


class ConfigurationItemSerializer(ServiceSerializer):
    class Meta(ServiceSerializer.Meta):
        model = ConfigurationItem


@extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
class ProcessServicesField(serializers.Field):
    default_error_messages = {
        "not_list": gettext_lazy("Please provide a list of service identifiers."),
        "invalid": gettext_lazy("One or more of the given services do not exist."),
    }

    def get_attribute(self, instance):
        return instance

    def to_representation(self, process):
        queryset = Service.objects.all()
        request = self.context.get("request")
        if request is not None:
            queryset = authorized_queryset(queryset, request.user)
        return [str(pk) for pk in self.linked(process, queryset).values_list("pk", flat=True)]

    def linked(self, process, queryset):
        return process_services(process, queryset)

    def to_internal_value(self, data):
        if not isinstance(data, list):
            self.fail("not_list")
        try:
            ids = [serializers.UUIDField().run_validation(value) for value in data]
        except serializers.ValidationError:
            self.fail("invalid")
        if len(ids) != len(set(ids)):
            self.fail("invalid")
        services = list(Service.objects.filter(pk__in=ids))
        if len(services) != len(ids):
            self.fail("invalid")
        by_id = {item.pk: item for item in services}
        return [by_id[item_id] for item_id in ids]


class ManagedServicesField(ProcessServicesField):
    def linked(self, process, queryset):
        return queryset.filter(managing_processes=process)


class ITProcessSerializer(
    HolderSerializerMixin, VisibilitySerializerMixin, LifecycleFieldMixin, ValidatedModelSerializer
):
    holder_fields = ("owner",)
    holder_without_roles = ("owner",)  # the engine acts as the process owner
    holder_required = ("owner",)
    services = ProcessServicesField(required=False)
    managed_services = ManagedServicesField(required=False)
    review_overdue = serializers.BooleanField(read_only=True)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request is not None and getattr(request.user, "is_authenticated", False) and "parent" in fields:
            current_parent_id = getattr(self.instance, "parent_id", None)
            fields["parent"].queryset = authorized_queryset(ITProcess.objects.all(), request.user).filter(
                ~Q(lifecycle=Lifecycle.RETIRED) | Q(pk=current_parent_id)
            )
        return fields

    def validate(self, attrs):
        from core.holders import same_assignee
        from governance.services import bpms_engine

        request = self.context.get("request")
        if self.instance is not None and request is not None:
            if attrs.get("owner_holder") is not None:
                owner_changed = not same_assignee(self.instance, "owner", attrs["owner_holder"])
            elif "owner" in attrs:
                owner_changed = not same_assignee(self.instance, "owner", attrs["owner"])
            elif "owner_holder" in attrs:
                owner_changed = not same_assignee(self.instance, "owner", None)
            else:
                owner_changed = False
            unit_changed = "unit" in attrs and attrs["unit"].pk != self.instance.unit_id
            if (owner_changed or unit_changed) and not bpms_engine.can_change_owner(
                request.user, self.instance
            ):
                raise exceptions.PermissionDenied(bpms_engine.OWNER_LOCKED)
        self.validated_services = attrs.pop("services", serializers.empty)
        self.validated_managed_services = attrs.pop("managed_services", serializers.empty)
        changes = {key: attrs[key] for key in ("flow_type", "default_for_flow_type") if key in attrs}
        if problem := bpms_engine.default_change_problem(
            self.context["request"].user, self.instance, changes
        ):
            raise serializers.ValidationError({next(iter(changes)): problem})
        if "flow_type" in attrs and not attrs["flow_type"] and not attrs.get("default_for_flow_type"):
            attrs["default_for_flow_type"] = False
        return super().validate(attrs)

    def _save_managed_services(self, process):
        if self.validated_managed_services is serializers.empty:
            return
        before = list(process.managed_services.all())
        process.managed_services.set(self.validated_managed_services)
        keep_hidden_managed_services(process, before, getattr(self, "editable_services", None))

    @transaction.atomic
    def create(self, validated_data):
        # As on the page: a new process is planned unless it is registered as already active.
        validated_data.setdefault("lifecycle", Lifecycle.PLANNED)
        process = super().create(validated_data)
        services = [] if self.validated_services is serializers.empty else self.validated_services
        set_process_services(
            process,
            services,
            editable_services=getattr(self, "editable_services", None),
        )
        self._save_managed_services(process)
        return process

    @transaction.atomic
    def update(self, instance, validated_data):
        process = super().update(instance, validated_data)
        if self.validated_services is not serializers.empty:
            set_process_services(
                process,
                self.validated_services,
                editable_services=getattr(self, "editable_services", None),
            )
        self._save_managed_services(process)
        return process

    class Meta:
        model = ITProcess
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "slug",
            "review_overdue",
            "reference_key",
            "reference_version",
            "reference_snapshot",
        ]


class SupplierSerializer(ValidatedModelSerializer):
    # `status` stays the stored value; this says whether a BLOCKED status still bars the supplier today.
    currently_blocked = serializers.BooleanField(source="is_blocked", read_only=True)

    class Meta:
        # Model validation checks the conditional country/identifier constraint
        # without turning the two optional fields into required API inputs.
        validators = []
        model = Supplier
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        # Supplier.clean() requires the basis and reason of a block; lifting it clears them here too.
        if attrs.get("status", getattr(self.instance, "status", None)) != SupplierStatus.BLOCKED:
            attrs.update(sanction="", sanction_reason="", sanction_reference="", blocked_until=None)
        return super().validate(attrs)


class _ContractChildRelationsMixin(WriteScopedRelationsMixin):
    """Contract child endpoints only resolve contracts the caller may write to."""

    def scoped_relations(self, user, action):
        from governance.api import _required_action_capabilities

        roles = _required_action_capabilities(self.context["view"], self.context["request"])
        return {"contract": authorized_queryset(Contract.objects.all(), user, "unit_id", roles=roles)}


class ContractAssignmentSerializer(
    _ContractChildRelationsMixin, ImmutableParentSerializerMixin, ValidatedModelSerializer
):
    immutable_parent_fields = ("contract",)

    class Meta:
        model = ContractAssignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]
        # Derived from the user when there is one; the model still requires it for a person without one.
        extra_kwargs = {"name": {"required": False}}

    def validate(self, attrs):
        # As the page: a linked user names the designation.
        user = attrs["user"] if "user" in attrs else getattr(self.instance, "user", None)
        if user is not None:
            attrs["name"] = user.get_full_name() or user.username
        return super().validate(attrs)


class ContractInstrumentSerializer(
    _ContractChildRelationsMixin, ImmutableParentSerializerMixin, ValidatedModelSerializer
):
    immutable_parent_fields = ("contract",)

    class Meta:
        model = ContractInstrument
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class FinancialEntrySerializer(WriteScopedRelationsMixin, ValidatedModelSerializer):
    # Expenses without a contract use the budget and finance API.
    contract = serializers.PrimaryKeyRelatedField(queryset=Contract.objects.all())

    def scoped_relations(self, user, action):
        from governance.api import _required_action_capabilities
        from governance.services.oversight import visible_contract_reviews

        roles = _required_action_capabilities(self.context["view"], self.context["request"])
        contracts = authorized_queryset(Contract.objects.all(), user, "unit_id", roles=roles)
        visible_unit_ids = {str(uid) for uid in contracts.values_list("unit_id", flat=True).distinct()}
        reviews = visible_contract_reviews(
            ContractPerformanceReview.objects.filter(contract__in=contracts, state=MeasurementState.APPROVED),
            user,
            visible_unit_ids,
        )
        if self.instance is not None and getattr(self.instance, "performance_review_id", None):
            reviews = (
                reviews | ContractPerformanceReview.objects.filter(pk=self.instance.performance_review_id)
            ).distinct()
        return {"contract": contracts, "performance_review": reviews}

    def create(self, validated_data):
        try:
            return super().create(validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    def update(self, instance, validated_data):
        try:
            return super().update(instance, validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    class Meta:
        model = FinancialEntry
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {"fiscal_year": {"required": False}}

    def validate(self, attrs):
        if (
            self.instance is not None
            and "contract" in attrs
            and attrs["contract"].pk != self.instance.contract_id
        ):
            raise serializers.ValidationError({"contract": gettext("This link cannot be changed.")})
        from core.module_access import current_availability

        # Like the form: without budget and finance, the entry charges the plan budget item only.
        if not current_availability().enabled("finance"):
            attrs.pop("appropriation", None)
        contract = attrs.get("contract") or getattr(self.instance, "contract", None)
        # Like the form: a blank fiscal year follows the entry date or the commitment it executes.
        occurred_on = attrs.get("occurred_on") or getattr(self.instance, "occurred_on", None)
        if not attrs.get("fiscal_year") and not getattr(self.instance, "fiscal_year", None) and occurred_on:
            from governance.services.finance import blank_fiscal_year

            attrs["fiscal_year"] = blank_fiscal_year({**attrs, "occurred_on": occurred_on}, contract)
        from governance.services.financial_access import has_entry_target, require_entry_permission

        values = (
            {f.name: getattr(self.instance, f.name) for f in FinancialEntry._meta.fields if not f.primary_key}
            if self.instance
            else {}
        )
        candidate = FinancialEntry(**{**values, **attrs})
        if has_entry_target(candidate):
            require_entry_permission(
                self.context["request"].user,
                candidate,
                "update" if self.instance else "create",
            )
        return super().validate(attrs)


class ContractObligationSerializer(
    _ContractChildRelationsMixin, ImmutableParentSerializerMixin, ValidatedModelSerializer
):
    immutable_parent_fields = ("contract",)
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = ContractObligation
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "is_overdue"]


class ContractPerformanceReviewSerializer(
    _ContractChildRelationsMixin, ImmutableParentSerializerMixin, ValidatedModelSerializer
):
    immutable_parent_fields = ("contract",)
    deduction_amount = serializers.DecimalField(
        source="calculated_deduction_amount", max_digits=20, decimal_places=4, read_only=True
    )
    accepted_amount = serializers.DecimalField(max_digits=20, decimal_places=4, read_only=True)

    def validate(self, attrs):
        if self.instance is None:
            attrs["prepared_by"] = self.context["request"].user
        attrs = super().validate(attrs)
        measurements = attrs.get("measurements")
        if measurements is None and self.instance is not None:
            measurements = list(self.instance.measurements.all())
        period_start = attrs.get("period_start", getattr(self.instance, "period_start", None))
        period_end = attrs.get("period_end", getattr(self.instance, "period_end", None))
        if measurements and period_start and period_end:
            from governance.services.oversight import review_measurement_errors

            probe = self.instance or ContractPerformanceReview()
            errors = review_measurement_errors(probe, period_start, period_end, measurements)
            if errors:
                raise serializers.ValidationError({"measurements": errors})
        return attrs

    class Meta:
        model = ContractPerformanceReview
        exclude = ("return_snapshot",)
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "prepared_by",
            "deduction_amount",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "evidence_snapshot",
            "approved_by",
            "approved_at",
            "accepted_amount",
        ]


class ContractSerializer(ValidatedModelSerializer):
    supplier_name = serializers.CharField(source="supplier.legal_name", read_only=True)
    unit_name = serializers.CharField(source="unit.name", read_only=True)
    renewal_state = serializers.CharField(read_only=True)
    effective_status = serializers.CharField(read_only=True)
    effective_status_label = serializers.CharField(read_only=True)
    days_to_expiry = serializers.IntegerField(read_only=True)
    value_at_risk = serializers.DecimalField(max_digits=20, decimal_places=4, read_only=True)
    quality_issues = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = "__all__"
        # Status is the source of truth; active always follows it (see Contract.save).
        read_only_fields = ["id", "created_at", "updated_at", "current_value", "current_end_date", "active"]

    def get_quality_issues(self, obj) -> list[str]:
        return obj.quality_issues()

    def validate(self, attrs):
        # Contract.clean() clears the evaluation of an undecided renewal on the instance the page saves.
        decision = attrs.get(
            "renewal_decision", getattr(self.instance, "renewal_decision", ContractRenewalDecision.UNDECIDED)
        )
        if decision == ContractRenewalDecision.UNDECIDED:
            attrs["renewal_evaluation"] = None
        if attrs.get("phase") == ContractPhase.CLOSED:
            raise serializers.ValidationError(
                {"phase": gettext("Use the close action to close the contract.")}
            )
        if self.instance and "phase" in attrs and self.instance.procurement_lots.exists():
            signed = self.instance.instruments.filter(
                instrument_type=InstrumentType.ORIGINAL, signed_at__isnull=False
            ).exists()
            phase = ContractPhase.EXECUTION if signed else ContractPhase.PROCUREMENT
            if attrs["phase"] != phase:
                raise serializers.ValidationError(
                    {"phase": gettext("The contract phase follows its signature.")}
                )
        return super().validate(attrs)

    def validate_supplier(self, value):
        if value and (self.instance is None or self.instance.supplier_id != value.pk):
            try:
                value.ensure_can_contract()
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.messages) from exc
        return value

    def validate_status(self, value):
        # Closing/reopening are actions with a reason and an audit trail (Contract.close/reopen
        # actions); mirror ContractForm, which never offers CLOSED as a plain field choice.
        current = self.instance.status if self.instance else None
        if value == ContractStatus.CLOSED and current != ContractStatus.CLOSED:
            raise serializers.ValidationError(
                gettext(
                    "Use the close action to close the contract, so the reason and warnings are recorded."
                )
            )
        if current == ContractStatus.CLOSED and value != ContractStatus.CLOSED:
            raise serializers.ValidationError(
                gettext("Use the reopen action to reopen the contract, so the reason is recorded.")
            )
        return value


class TopologyNodeSerializer(ValidatedModelSerializer):
    def validate(self, attrs):
        if self.instance is not None and self.instance.is_canonical:
            raise serializers.ValidationError(
                gettext("A node linked to a record follows that record; change the record instead.")
            )
        return super().validate(attrs)

    class Meta:
        model = TopologyNode
        fields = "__all__"
        read_only_fields = [
            "id",
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "supplier",
            "created_at",
            "updated_at",
        ]


class TopologyEdgeSerializer(ValidatedModelSerializer):
    class Meta:
        model = TopologyEdge
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class SnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = PublishedSnapshot
        fields = "__all__"
        read_only_fields = [field.name for field in PublishedSnapshot._meta.fields]


class PublicationSerializer(SemVerSerializerMixin, serializers.ModelSerializer):
    snapshots = SnapshotSerializer(many=True, read_only=True)
    # Without draft rights a reader gets the published version (its snapshots), not the draft.
    DRAFT_FIELDS = (
        "title",
        "slug",
        "state",
        "updated_at",
        "updated_by",
        "draft_semver",
        "draft_payload",
        "submitted_by",
        "submitted_at",
        "reviewer",
        "returned_by",
        "returned_at",
        "return_reason",
        "returned_payload",
    )

    def to_representation(self, instance):
        from governance.models import InstitutionalPage, PublicationResource
        from governance.services.publication import can_see_publication_drafts, publication_draft_unit_ids

        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is None:
            return data
        # Once per list: who sees drafts everywhere or nowhere needs no query per row.
        context = self.context
        if "publication_draft_units" not in context:
            context["publication_draft_units"] = publication_draft_unit_ids(request.user)
        units = context["publication_draft_units"]
        if units is not None and "publication_draft_pages" not in context:
            context["publication_draft_pages"] = has_action_capability(
                request.user, CapabilityCode.PAGES_MANAGE, "update", unit_id=""
            )
        if not can_see_publication_drafts(
            request.user,
            instance,
            units=units,
            pages=context.get("publication_draft_pages", False),
        ):
            # Fail closed if the current snapshot was withdrawn after this row was selected.
            for name in self.DRAFT_FIELDS:
                data.pop(name, None)
            current = next((snapshot for snapshot in data["snapshots"] if not snapshot["withdrawn_at"]), None)
            # Prefetched content is immutable, but its withdrawal status can change before serialization.
            live = bool(
                current
                and instance.state != PublicationState.WITHDRAWN
                and PublishedSnapshot.objects.filter(pk=current["id"], withdrawn_at__isnull=True).exists()
                and (
                    instance.resource_type != PublicationResource.PAGE
                    or InstitutionalPage.objects.filter(pk=instance.resource_id, active=True).exists()
                )
            )
            if live:
                data.update(
                    title=current["title"],
                    slug=current["slug"],
                    state=PublicationState.PUBLISHED,
                    updated_at=current["published_at"],
                )
            for snapshot in data.get("snapshots", ()):
                if not live or snapshot["id"] != current["id"]:
                    snapshot["payload"] = {}
                    snapshot["search_text"] = ""
            if not live and "snapshot_payload" in data:
                data["snapshot_payload"] = {}
        return data

    class Meta:
        model = Publication
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
            "submitted_by",
            "submitted_at",
            "reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
            "returned_payload",
            "withdrawn_by",
            "withdrawn_at",
            "withdraw_reason",
            "state",
        ]


class ImportBatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = ImportBatch
        exclude = ["source_hash", "source_content"]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "uploaded_by",
            "parameters",
            "summary",
            "confirmed_at",
            "completed_at",
            "error",
        ]


class OrganizationUnitSerializer(ValidatedModelSerializer):
    head = serializers.IntegerField(source="head.pk", read_only=True, allow_null=True)
    deputy_head = serializers.IntegerField(source="deputy_head.pk", read_only=True, allow_null=True)

    class Meta:
        model = OrganizationUnit
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class JobPositionSerializer(ValidatedModelSerializer):
    class Meta:
        model = JobPosition
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class PositionSerializer(serializers.ModelSerializer):
    """Writes go through core.positions.save_position so occupants' roles stay in sync."""

    class Meta:
        model = Position
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]

    def _save(self, instance, validated_data):
        from core.positions import save_position

        roles = validated_data.pop("default_roles", None)
        for key, value in validated_data.items():
            setattr(instance, key, value)
        try:
            return save_position(instance, roles)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    def create(self, validated_data):
        validated_data.setdefault("default_roles", [])
        return self._save(Position(), validated_data)

    def update(self, instance, validated_data):
        return self._save(instance, validated_data)


class ResponsibleSerializer(serializers.ModelSerializer):
    display_name = serializers.SerializerMethodField()
    identity_source = serializers.CharField(source="identity_metadata.source", read_only=True)
    identity_last_synced_at = serializers.DateTimeField(
        source="identity_metadata.last_directory_sync_at", read_only=True
    )

    class Meta:
        from django.contrib.auth import get_user_model

        model = get_user_model()
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "email",
            "is_active",
            "display_name",
            "identity_source",
            "identity_last_synced_at",
        ]
        read_only_fields = ["id", "display_name"]

    def get_display_name(self, obj) -> str:
        return obj.get_full_name() or obj.username

    def validate_username(self, value):
        return clean_account_username(value, instance=self.instance)

    def create(self, validated_data):
        user = self.Meta.model(**validated_data)
        user.set_unusable_password()
        user.save()
        return user

    def update(self, instance, validated_data):
        identity = getattr(instance, "identity_metadata", None)
        if identity and identity.source == "LDAP":
            synchronized = {"username", "first_name", "last_name", "email"}
            if synchronized & set(validated_data):
                raise serializers.ValidationError(
                    gettext("Identity fields synchronized by LDAP are read-only.")
                )
        for key, value in validated_data.items():
            setattr(instance, key, value)
        instance.save(update_fields=validated_data.keys())
        return instance


class RoleAssignmentSerializer(ValidatedModelSerializer):
    role = serializers.SlugRelatedField(slug_field="code", queryset=AccessRole.objects.filter(active=True))

    class Meta:
        model = RoleAssignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "source"]

    def validate(self, attrs):
        user = attrs.get("user", getattr(self.instance, "user", None))
        role = attrs.get("role", getattr(self.instance, "role", None))
        if user and role:
            existing = RoleAssignment.objects.filter(user=user, role__active=True)
            if self.instance:
                existing = existing.exclude(pk=self.instance.pk)
            role_ids = set(existing.values_list("role_id", flat=True)) | {role.pk}
            conflicts = conflicting_pairs(role_ids)
            if conflicts:
                labels = ", ".join(
                    gettext("{value0} × {value1}").format(
                        value0=f"{item.role_a.display_name}", value1=f"{item.role_b.display_name}"
                    )
                    for item in conflicts
                )
                raise serializers.ValidationError(
                    {
                        "role": (
                            gettext(
                                "The assignment violates the Separation of duties matrix: {value0}; incompatible roles cannot be attributed to the same person."
                            ).format(value0=f"{labels}")
                        ),
                        "users": [user.username],
                        "pairs": [{"role_a": item.role_a_id, "role_b": item.role_b_id} for item in conflicts],
                    }
                )
        return super().validate(attrs)


class SegregationRuleSerializer(ValidatedModelSerializer):
    role_a = serializers.SlugRelatedField(slug_field="code", queryset=AccessRole.objects.all())
    role_b = serializers.SlugRelatedField(slug_field="code", queryset=AccessRole.objects.all())
    role_a_name = serializers.CharField(source="role_a.display_name", read_only=True)
    role_b_name = serializers.CharField(source="role_b.display_name", read_only=True)

    class Meta:
        model = SegregationRule
        fields = [
            "id",
            "role_a",
            "role_b",
            "role_a_name",
            "role_b_name",
            "reason",
            "active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        role_a = attrs.get("role_a", getattr(self.instance, "role_a", None))
        role_b = attrs.get("role_b", getattr(self.instance, "role_b", None))
        if role_a and role_b and role_a.pk == role_b.pk:
            raise serializers.ValidationError(
                {"role_b": gettext("A role cannot be incompatible with itself.")}
            )
        if role_a and role_b and role_a.pk > role_b.pk:
            attrs["role_a"], attrs["role_b"] = role_b, role_a
            role_a, role_b = role_b, role_a
        if role_a and role_b:
            duplicate = SegregationRule.objects.filter(role_a=role_a, role_b=role_b)
            if self.instance is not None:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                raise serializers.ValidationError(
                    {"non_field_errors": [gettext("This incompatibility already exists in the matrix.")]}
                )
        # SegregationRule.save() performs the final validation inside the
        # transaction so the view can return HTTP 409 with the conflicting
        # users when the matrix change is not feasible.
        return attrs


class CapabilitySerializer(serializers.ModelSerializer):
    display_name = serializers.CharField(read_only=True)
    display_description = serializers.CharField(read_only=True)
    category_label = serializers.CharField(source="get_category_display", read_only=True)
    resource = serializers.CharField(read_only=True)
    action = serializers.CharField(read_only=True)
    is_configuration = serializers.BooleanField(read_only=True)

    class Meta:
        model = Capability
        fields = [
            "id",
            "code",
            "name",
            "description",
            "display_name",
            "display_description",
            "category",
            "category_label",
            "resource",
            "action",
            "is_configuration",
        ]
        read_only_fields = fields


class AccessRoleSerializer(ValidatedModelSerializer):
    display_name = serializers.CharField(read_only=True)
    display_description = serializers.CharField(read_only=True)
    capabilities = serializers.SlugRelatedField(
        many=True,
        slug_field="code",
        queryset=Capability.objects.all(),
        required=False,
    )
    assignment_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = AccessRole
        fields = [
            "id",
            "code",
            "name",
            "description",
            "display_name",
            "display_description",
            "active",
            "protected",
            "capabilities",
            "assignment_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "protected", "assignment_count", "created_at", "updated_at"]

    def validate(self, attrs):
        if "code" in attrs:
            code = attrs["code"].strip().upper()
            if not code.replace("_", "").isalnum():
                raise serializers.ValidationError(
                    {"code": gettext("Use only letters, numbers and underlined.")}
                )
            existing = AccessRole.objects.filter(code__iexact=code)
            if self.instance is not None:
                existing = existing.exclude(pk=self.instance.pk)
            if existing.exists():
                raise serializers.ValidationError({"code": gettext("There's already a role with this code.")})
            attrs["code"] = code
        if self.instance:
            supplied_code = self.initial_data.get("code")
            if supplied_code is not None and str(supplied_code).strip().upper() != self.instance.code:
                raise serializers.ValidationError({"code": gettext("The role code is unchangeable.")})
            capabilities = attrs.get("capabilities")
            if capabilities is None:
                capabilities = self.instance.capabilities.all()
        else:
            capabilities = attrs.get("capabilities", [])
        missing = missing_read_capabilities(capability.code for capability in capabilities)
        if missing:
            raise serializers.ValidationError({"capabilities": missing_read_message(missing)})
        if attrs.get("capabilities") is not None or self.instance is None:
            if (self.instance and self.instance.code == "ADMIN") or attrs.get("code") == "ADMIN":
                if any(
                    capability.code not in CONFIGURATION_CAPABILITIES
                    and not capability.code.startswith("settings.")
                    for capability in capabilities
                ):
                    raise serializers.ValidationError(
                        {
                            "capabilities": gettext(
                                "The administrator role can only contain configuration permissions."
                            )
                        }
                    )
        # AccessRole.save() performs the final model validation while holding
        # the access configuration lock. Keeping that check out of serializer
        # validation lets the view translate reactivation conflicts to HTTP
        # 409 together with the affected users and role pairs.
        return attrs


class ReferenceValueSerializer(ValidatedModelSerializer):
    display_label = serializers.CharField(read_only=True)

    class Meta:
        model = ReferenceValue
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ICTStrategicObjectiveSerializer(serializers.ModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)
    definition_state = serializers.CharField(read_only=True)
    definition = serializers.SerializerMethodField()
    next_definition = serializers.SerializerMethodField()

    def _definition(self, instance, attribute):
        if not hasattr(instance, "definition_state"):
            resolve_objective_definition(instance)
        definition = getattr(instance, attribute, None)
        if definition is None:
            return None
        request = self.context.get("request")
        processes = definition.processes.all()
        services = definition.services.all()
        if request is not None:
            processes = authorized_queryset(processes, request.user)
            services = authorized_queryset(services, request.user)
        return {
            "id": str(definition.pk),
            "plan_revision": str(definition.plan_revision_id or ""),
            "title": definition.title,
            "description": definition.description,
            "target_description": definition.target_description,
            "start_date": definition.start_date,
            "target_date": definition.target_date,
            "owner": str(definition.owner_id),
            "services": [str(pk) for pk in services.values_list("pk", flat=True)],
            **{
                field: [
                    str(pk)
                    for pk in authorized_queryset(getattr(definition, field).all(), request.user).values_list(
                        "pk", flat=True
                    )
                ]
                if request
                else []
                for field in ("products", "applications", "configuration_items")
            },
            "processes": [str(pk) for pk in processes.values_list("pk", flat=True)],
            "visibility": definition.visibility,
        }

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_definition(self, instance):
        return self._definition(instance, "resolved_definition")

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_next_definition(self, instance):
        return self._definition(instance, "next_definition")

    class Meta:
        model = ICTStrategicObjective
        fields = [
            "id",
            "code",
            "unit",
            "status",
            "progress_percent",
            "last_monitoring_period",
            "definition_state",
            "definition",
            "next_definition",
            "is_overdue",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class GovernanceDecisionSerializer(ValidatedModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = GovernanceDecision
        fields = "__all__"
        # Status is the source of truth for the decision lifecycle: it only moves through
        # the dedicated implement/cancel actions below, never a plain field edit.
        read_only_fields = ["id", "created_at", "updated_at", "is_overdue", "status", "status_note"]


class GovernanceBodySerializer(ValidatedModelSerializer):
    def validate(self, attrs):
        attrs = super().validate(attrs)
        unit = attrs.get("unit", getattr(self.instance, "unit", None))
        members = attrs.get("members")
        if members is None:
            members = self.instance.members.all() if self.instance else []
        people = list(members)
        chair = attrs.get("chair", getattr(self.instance, "chair", None))
        if chair:
            people.append(chair)
        scope = Q(role_assignments__unit__isnull=True)
        if unit:
            scope |= Q(role_assignments__unit=unit)
        scope &= Q(role_assignments__role__active=True)
        invalid = [
            person
            for person in people
            if not person.is_active or not person.__class__.objects.filter(Q(pk=person.pk) & scope).exists()
        ]
        if invalid:
            raise serializers.ValidationError(
                {"members": gettext("Chair and members shall act within the scope of the body.")}
            )
        return attrs

    class Meta:
        model = GovernanceBody
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class GuidingDocumentSerializer(ValidatedModelSerializer):
    current_title = serializers.CharField(source="current_revision.title", read_only=True)
    current_status = serializers.CharField(source="current_revision.effective_status", read_only=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        unit = attrs.get("unit", getattr(self.instance, "unit", None))
        owner = attrs.get("owner", getattr(self.instance, "owner", None))
        scope = Q(role_assignments__unit__isnull=True)
        if unit:
            scope |= Q(role_assignments__unit=unit)
        scope &= Q(role_assignments__role__active=True)
        if owner and not owner.__class__.objects.filter(Q(pk=owner.pk) & scope).exists():
            raise serializers.ValidationError(
                {"owner": gettext("The person responsible shall act within the scope of the document.")}
            )
        return attrs

    class Meta:
        model = GuidingDocument
        fields = "__all__"
        read_only_fields = ["id", "slug", "current_revision", "created_at", "updated_at"]


class GuidingDocumentRevisionSerializer(ValidatedModelSerializer):
    effective_status = serializers.CharField(read_only=True)
    review_due = serializers.BooleanField(read_only=True)
    download_url = serializers.SerializerMethodField()
    control_codes = serializers.SlugRelatedField(
        source="controls", slug_field="code", many=True, read_only=True
    )

    def get_download_url(self, obj) -> str:
        if not obj.file:
            return ""
        path = reverse("guidingdocumentrevision-download", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path

    def validate(self, attrs):
        # create_revision/update_revision validate the whole revision once its number and source are set.
        return attrs

    class Meta:
        model = GuidingDocumentRevision
        fields = "__all__"
        extra_kwargs = {"file": {"write_only": True}}
        read_only_fields = [
            "id",
            "revision",
            "state",
            "effective_status",
            "review_due",
            "control_codes",
            "original_name",
            "mime_type",
            "size",
            "source_sha256",
            "content_hash",
            "created_by",
            "submitted_by",
            "submitted_at",
            "reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "revoked_by",
            "revoked_at",
            "revoke_reason",
            "created_at",
            "updated_at",
        ]


class InstitutionalObjectiveSerializer(serializers.ModelSerializer):
    class Meta:
        model = InstitutionalObjective
        fields = ["id", "document", "code", "created_at", "updated_at"]
        read_only_fields = fields


class InstitutionalObjectiveVersionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    semver = serializers.CharField(source="document_revision.semver", read_only=True)

    immutable_parent_fields = ("document_revision", "objective")
    objective = serializers.PrimaryKeyRelatedField(
        queryset=InstitutionalObjective.objects.all(), required=False
    )
    code = serializers.CharField(source="objective.code", read_only=True)
    new_code = serializers.CharField(max_length=60, write_only=True, required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is not None:
            if "new_code" in attrs:
                raise serializers.ValidationError(
                    gettext("The code of the organizational goal is unchangeable.")
                )
            return attrs
        objective = attrs.get("objective")
        code = attrs.pop("new_code", "").strip().upper()
        if bool(objective) == bool(code):
            raise serializers.ValidationError(
                gettext("Report an existing organizational goal or exactly a new code.")
            )
        revision = attrs.get("document_revision")
        if objective and revision and objective.document_id != revision.document_id:
            raise serializers.ValidationError(
                {
                    "objective": gettext(
                        "The organizational objective must belong to the same organizational plan."
                    )
                }
            )
        self.new_code = code
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        if self.new_code:
            validated_data["objective"] = InstitutionalObjective.objects.create(
                document=validated_data["document_revision"].document,
                code=self.new_code,
            )
        return super().create(validated_data)

    class Meta:
        model = InstitutionalObjectiveVersion
        fields = [
            "semver",
            "id",
            "objective",
            "code",
            "new_code",
            "document_revision",
            "title",
            "description",
            "expected_outcome",
            "theme",
            "sort_order",
            "visibility",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        validators = []


class InstitutionalThemeSerializer(ValidatedModelSerializer):
    class Meta:
        model = InstitutionalTheme
        fields = [
            "id",
            "document_revision",
            "code",
            "title",
            "description",
            "sort_order",
            "visibility",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class InstitutionalIndicatorTargetSerializer(ValidatedModelSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and "indicator" in self.fields:
            self.fields["indicator"].queryset = (
                authorized_queryset(PerformanceIndicator.objects.all(), request.user)
                if request.user.is_authenticated
                else PerformanceIndicator.objects.none()
            )

    class Meta:
        model = InstitutionalIndicatorTarget
        fields = [
            "id",
            "institutional_objective_version",
            "indicator",
            "fiscal_year",
            "baseline_value",
            "target_value",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class RiskCategoryToleranceSerializer(serializers.Serializer):
    category = serializers.UUIDField(source="category_id", read_only=True)
    category_label = serializers.StringRelatedField(source="category")
    unit = serializers.UUIDField(source="unit_id", allow_null=True, read_only=True)
    max_level = serializers.ChoiceField(choices=Criticality.choices, read_only=True)
    rationale = serializers.CharField(read_only=True)


class RiskPolicySerializer(ValidatedModelSerializer):
    state_label = serializers.CharField(source="get_state_display", read_only=True)
    category_tolerances = RiskCategoryToleranceSerializer(many=True, read_only=True)

    class Meta:
        model = RiskPolicy
        fields = [
            "semver",
            "id",
            "version",
            "state",
            "state_label",
            "level_matrix",
            "probability_scale",
            "impact_scale",
            "appetite_level",
            "capacity_level",
            "escalation_level",
            "review_interval_months",
            "category_tolerances",
            "effective_from",
            "next_review",
            "notes",
            "created_by",
            "approved_by",
            "approved_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "state",
            "state_label",
            "created_by",
            "approved_by",
            "approved_at",
            "created_at",
            "updated_at",
        ]


class GovernanceRiskAssessmentSerializer(serializers.ModelSerializer):
    decision_label = serializers.CharField(source="get_decision_display", read_only=True)
    response_label = serializers.CharField(source="get_response_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = GovernanceRiskAssessment
        fields = [
            "id",
            "risk",
            "policy",
            "decision",
            "decision_label",
            "assessed_by",
            "inherent_probability",
            "inherent_impact",
            "residual_probability",
            "residual_impact",
            "response",
            "response_label",
            "treatment_plan",
            "due_date",
            "next_review",
            "status",
            "status_label",
            "rationale",
            "accepted_until",
            "created_at",
        ]
        read_only_fields = fields


class GovernanceRiskAssessmentInputSerializer(serializers.Serializer):
    rationale = serializers.CharField(required=False, allow_blank=True)
    accepted_until = serializers.DateField(required=False, allow_null=True)
    inherent_probability = serializers.IntegerField(min_value=1, max_value=5, required=False)
    inherent_impact = serializers.IntegerField(min_value=1, max_value=5, required=False)
    residual_probability = serializers.IntegerField(min_value=1, max_value=5, required=False)
    residual_impact = serializers.IntegerField(min_value=1, max_value=5, required=False)
    response = serializers.ChoiceField(choices=RiskResponse.choices, required=False)
    treatment_plan = serializers.CharField(required=False)
    due_date = serializers.DateField(required=False, allow_null=True)
    next_review = serializers.DateField(required=False)
    status = serializers.ChoiceField(choices=RiskStatus.choices, required=False)


class GovernanceRiskSerializer(
    HolderSerializerMixin,
    VisibilitySerializerMixin,
    ScopedProcessesRepresentationMixin,
    ValidatedModelSerializer,
):
    holder_fields = ("owner",)
    holder_required = ("owner",)
    scf_risk_ids = serializers.PrimaryKeyRelatedField(
        source="scf_risks", queryset=SCFRiskCatalogEntry.objects.all(), many=True, required=False
    )
    scf_threat_ids = serializers.PrimaryKeyRelatedField(
        source="scf_threats", queryset=SCFThreatCatalogEntry.objects.all(), many=True, required=False
    )
    inherent_score = serializers.IntegerField(read_only=True)
    residual_score = serializers.IntegerField(read_only=True)
    inherent_level = serializers.CharField(read_only=True)
    residual_level = serializers.CharField(read_only=True)
    review_overdue = serializers.BooleanField(read_only=True)
    program_controls = serializers.PrimaryKeyRelatedField(many=True, read_only=True)
    program_control_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ProgramControl.objects.all(),
        required=False,
        write_only=True,
    )
    accepted_until = serializers.DateField(required=False, allow_null=True, write_only=True)
    rationale = serializers.CharField(required=False, allow_blank=True, write_only=True)
    policy_version = serializers.SerializerMethodField()
    latest_assessment = serializers.SerializerMethodField()
    posture = serializers.SerializerMethodField()

    def get_fields(self):
        from governance.services.risks import eligible_risk_owners

        fields = super().get_fields()
        unit_id = getattr(self.instance, "unit_id", None)
        try:
            unit_id = (
                serializers.UUIDField().run_validation(getattr(self, "initial_data", {}).get("unit", unit_id))
                if unit_id or getattr(self, "initial_data", {}).get("unit")
                else None
            )
        except serializers.ValidationError:
            unit_id = None
        fields["owner"].queryset = eligible_risk_owners(unit_id)
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request:
            from compliance.permissions import scoped_programs

            data["program_controls"] = [
                str(pk)
                for pk in instance.program_controls.filter(
                    baseline__program__in=scoped_programs(request.user)
                ).values_list("pk", flat=True)
            ]
        return data

    def validate(self, attrs):
        # The owner (a person, or whoever a position or role names) is checked by GovernanceRisk.clean, which
        # ValidatedModelSerializer runs once HolderSerializerMixin swapped the holder in.
        controls = attrs.pop("program_control_ids", serializers.empty)
        accepted_until = attrs.pop("accepted_until", serializers.empty)
        rationale = attrs.pop("rationale", serializers.empty)
        if controls is not serializers.empty:
            self._program_controls = controls
        if accepted_until is not serializers.empty:
            self._accepted_until = accepted_until
        if rationale is not serializers.empty:
            self._rationale = rationale
        return super().validate(attrs)

    def get_policy_version(self, obj) -> int | None:
        policy = RiskPolicy.current()
        return policy.version if policy else None

    @extend_schema_field(GovernanceRiskAssessmentSerializer(allow_null=True))
    def get_latest_assessment(self, obj):
        item = obj.assessments.select_related("policy", "assessed_by").first()
        return GovernanceRiskAssessmentSerializer(item).data if item else None

    def get_posture(self, obj) -> dict:
        from governance.services.risks import risk_control_posture

        return risk_control_posture(
            obj, self.context.get("request").user if self.context.get("request") else None
        )

    class Meta:
        model = GovernanceRisk
        fields = [
            "id",
            "created_at",
            "updated_at",
            "code",
            "title",
            "description",
            "program",
            "institutional_id",
            "institutionalized_at",
            "enterprise_matrix",
            "enterprise_marked_at",
            "enterprise_marked_by",
            "risk_factors",
            "potential_consequences",
            "observations",
            "external_decision_required",
            "requested_resources",
            "category",
            "unit",
            "owner",
            "visibility",
            "visible_units",
            "team_users",
            "team_holders",
            "probability",
            "impact",
            "inherent_score",
            "inherent_level",
            "residual_probability",
            "residual_impact",
            "residual_score",
            "residual_level",
            "response",
            "treatment_plan",
            "due_date",
            "next_review",
            "review_overdue",
            "status",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
            "program_controls",
            "program_control_ids",
            "scf_risk_ids",
            "scf_threat_ids",
            "accepted_until",
            "rationale",
            "policy_version",
            "latest_assessment",
            "posture",
        ]
        read_only_fields = [
            "program",
            "institutional_id",
            "institutionalized_at",
            "enterprise_matrix",
            "enterprise_marked_at",
            "enterprise_marked_by",
            "id",
            "created_at",
            "updated_at",
            "inherent_score",
            "residual_score",
            "inherent_level",
            "residual_level",
            "review_overdue",
            "program_controls",
            "policy_version",
            "latest_assessment",
            "posture",
        ]


class PerformanceIndicatorSerializer(ValidatedModelSerializer):
    portfolio_fields = (
        *PORTFOLIO_FIELDS,
        "service",
        "process",
        "contract",
        "objective",
        "institutional_objective",
    )

    def _scope_portfolio_field(self, name, queryset, user):
        if name == "institutional_objective":
            return authorized_queryset(queryset, user, field="document__unit_id")
        if name == "objective":
            from core.unit_scope import authorization_only
            from governance.services.objectives import objective_catalog

            with authorization_only(user):
                allowed_ids = [item.pk for item in objective_catalog(user)]
            return queryset.filter(pk__in=allowed_ids)
        return super()._scope_portfolio_field(name, queryset, user)

    class Meta:
        model = PerformanceIndicator
        fields = "__all__"
        read_only_fields = ["id", "definition_hash", "created_at", "updated_at"]


class IndicatorMeasurementSerializer(ValidatedModelSerializer):
    result = serializers.CharField(read_only=True)
    result_label = serializers.CharField(read_only=True)

    def validate(self, attrs):
        if self.instance is None:
            attrs["measured_by"] = self.context["request"].user
        elif (
            "indicator" in attrs
            and attrs["indicator"] is not None
            and attrs["indicator"].pk != self.instance.indicator_id
        ):
            raise serializers.ValidationError(
                {"indicator": gettext("The indicator of an existing measurement cannot be changed.")}
            )
        return super().validate(attrs)

    class Meta:
        model = IndicatorMeasurement
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "measured_by",
            "source_monitoring_period",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "result",
            "result_label",
        ]


class ChangeAssessmentSerializer(ValidatedModelSerializer):
    def get_fields(self):
        from governance.service_management_models import ChangePolicy
        from governance.services.service_management import visible

        fields = super().get_fields()
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and "policy" in fields:
            fields["policy"].queryset = visible(user, ChangePolicy)
        return fields

    def to_internal_value(self, data):
        from governance.service_management_models import ChangePolicy
        from governance.services.service_management import visible

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            self.instance is not None
            and self.instance.policy_id
            and user is not None
            and user.is_authenticated
            and not visible(user, ChangePolicy).filter(pk=self.instance.policy_id).exists()
        ):
            attrs = super().to_internal_value(data)
            if (
                "policy" in attrs
                and attrs["policy"] is not None
                and attrs["policy"].pk != self.instance.policy_id
            ):
                raise exceptions.PermissionDenied(gettext("The policy is out of your scope."))
            if "policy" not in attrs or attrs["policy"] is None:
                attrs["policy"] = self.instance.policy
            return attrs
        return super().to_internal_value(data)

    def to_representation(self, instance):
        from governance.service_management_models import ChangePolicy
        from governance.services.service_management import visible

        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            user is not None
            and user.is_authenticated
            and instance.policy_id
            and not visible(user, ChangePolicy).filter(pk=instance.policy_id).exists()
        ):
            data["policy"] = None
        # The complete authorization context may include dependent units. Its
        # digest and decision remain public within the change's authorized scope.
        data["authorization_snapshot"] = {
            key: value for key, value in instance.authorization_snapshot.items() if key != "context"
        }
        return data

    risk_score = serializers.IntegerField(read_only=True)
    risk_level = serializers.CharField(read_only=True)

    class Meta:
        model = ChangeAssessment
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "impact_score",
            "impact_snapshot",
            "assessed_by",
            "assessed_at",
            "decision_by",
            "decision_at",
            "decision_reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
            "decision_notes",
            "implementation_notes",
            "risk_score",
            "risk_level",
        ]


class ContinuityPlanSerializer(ValidatedModelSerializer):
    portfolio_fields = (*PORTFOLIO_FIELDS, "service", "process")
    review_overdue = serializers.BooleanField(read_only=True)

    def to_internal_value(self, data):
        attrs = super().to_internal_value(data)
        if "unit" not in attrs and self.instance is None:
            targets = [
                attrs[field]
                for field in ("service", "product", "application", "configuration_item", "process")
                if attrs.get(field) is not None
            ]
            if len(targets) == 1:
                attrs["unit"] = targets[0].unit
        return attrs

    class Meta:
        model = ContinuityPlan
        fields = "__all__"
        extra_kwargs = {"unit": {"required": False}}
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "last_review",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "retired_by",
            "retired_at",
            "retire_reason",
            "review_overdue",
        ]


class ContinuityExerciseSerializer(ValidatedModelSerializer):
    met_rto = serializers.BooleanField(read_only=True, allow_null=True)
    met_rpo = serializers.BooleanField(read_only=True, allow_null=True)

    class Meta:
        model = ContinuityExercise
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "outcome",
            "occurred_on",
            "achieved_rto_hours",
            "achieved_rpo_hours",
            "findings",
            "corrective_actions",
            "action_due",
            "closed_at",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
            "met_rto",
            "met_rpo",
        ]


class SupplierEvaluationSerializer(ValidatedModelSerializer):
    overall_score = serializers.DecimalField(max_digits=4, decimal_places=2, read_only=True)

    def to_internal_value(self, data):
        attrs = super().to_internal_value(data)
        request = self.context.get("request")
        # An evaluator who cannot read the stored contract cannot detach or replace it via API either.
        if (
            self.instance is not None
            and self.instance.contract_id
            and "contract" in attrs
            and getattr(attrs["contract"], "pk", None) != self.instance.contract_id
            and request is not None
            and not authorized_queryset(
                Contract.objects.filter(pk=self.instance.contract_id), request.user
            ).exists()
        ):
            raise exceptions.PermissionDenied(gettext("The contract is out of your scope."))
        contract = attrs.get("contract", getattr(self.instance, "contract", None))
        changed = self.instance is None or getattr(contract, "pk", None) != self.instance.contract_id
        if (
            self.instance is not None
            and self.instance.contract_id
            and not changed
            and "unit" in attrs
            and getattr(attrs["unit"], "pk", None) != self.instance.unit_id
        ):
            raise serializers.ValidationError(
                {"unit": gettext("The unit of a contract evaluation cannot be changed.")}
            )
        if contract is not None and changed:
            # A contract the caller cannot read stays a 403 that says nothing about it (not even its unit).
            if (
                request is not None
                and not authorized_queryset(Contract.objects.filter(pk=contract.pk), request.user).exists()
            ):
                raise exceptions.PermissionDenied(gettext("The contract is out of your scope."))
            # A contract is evaluated in its own unit, so the unit may be left out. It is derived before
            # the validators run: the write scope, the uniqueness and the evaluator checks all see that
            # one, and the scope answers before any of them does.
            if request is not None and not has_action_capability(
                request.user,
                CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
                "create" if self.instance is None else "update",
                unit_id=str(contract.unit_id),
            ):
                raise exceptions.PermissionDenied(gettext("The record is outside the scope of your unit."))
            attrs["unit"] = contract.unit
        return attrs

    def validate(self, attrs):
        # As on the page, another evaluator takes over only through the reassign-evaluator action.
        if (
            self.instance is not None
            and "evaluator" in attrs
            and getattr(attrs["evaluator"], "pk", None) != self.instance.evaluator_id
        ):
            raise serializers.ValidationError(
                {"evaluator": gettext("Use the reassign-evaluator action to change the evaluator.")}
            )
        contract = attrs.get("contract", getattr(self.instance, "contract", None))
        unit = attrs.get("unit", getattr(self.instance, "unit", None))
        if contract is None and unit is None:
            raise serializers.ValidationError({"unit": gettext("This field is required.")})
        return super().validate(attrs)

    class Meta:
        model = SupplierEvaluation
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "action_responsible",
            "action_completed_by",
            "action_completed_at",
            "action_completion_notes",
            "action_evidence_url",
            "overall_score",
        ]
        extra_kwargs = {"unit": {"required": False}}


class PlanningNeedDispositionSerializer(ImmutableParentSerializerMixin, serializers.ModelSerializer):
    immutable_parent_fields = ("plan_revision", "need")

    class Meta:
        model = PlanningNeedDisposition
        fields = "__all__"
        read_only_fields = ("visibility", "created_at", "updated_at")


class ProcessInstanceSerializer(serializers.ModelSerializer):
    """An instance as ``bpms_models.listed`` loads it, without the data it holds."""

    version = serializers.CharField(source="deployment.revision.semver", read_only=True)
    business_key = serializers.SerializerMethodField()
    subject = serializers.SerializerMethodField()
    current_elements = serializers.ListField(child=serializers.CharField(), read_only=True)
    open_incidents = serializers.IntegerField(read_only=True)

    class Meta:
        model = ProcessInstance
        fields = (
            "id",
            "process",
            "version",
            "state",
            "is_test",
            "business_key",
            "subject",
            "started_at",
            "started_by",
            "ended_at",
            "current_elements",
            "open_incidents",
        )
        read_only_fields = fields

    def get_business_key(self, instance) -> str:
        return instance.business_key if _operates(self, instance.process) else ""

    def get_subject(self, instance) -> dict | None:
        if instance.subject_type and _operates(self, instance.process):
            return {"type": instance.subject_type, "id": instance.subject_id}
        return None


def _operates(serializer, process) -> bool:
    """Instance data is for whoever operates the process; the others read state and history."""
    from governance.services.bpms_engine import can_start_manually

    return can_start_manually(serializer.context["request"].user, process)


class ProcessInstanceDetailSerializer(ProcessInstanceSerializer):
    """An instance's own page: its variables too, but only for the operators of its process and the manager of
    its project."""

    variables = serializers.SerializerMethodField()
    responsibilities = serializers.SerializerMethodField()
    target_date = serializers.SerializerMethodField()

    class Meta(ProcessInstanceSerializer.Meta):
        fields = (*ProcessInstanceSerializer.Meta.fields, "variables", "responsibilities", "target_date")
        read_only_fields = fields

    def _can_read(self, instance) -> bool:
        cached = getattr(self, "_readable_instance", None)
        if cached and cached[0] == instance.pk:
            return cached[1]
        from governance.services.bpms_engine import can_read_data

        allowed = can_read_data(self.context["request"].user, instance)
        self._readable_instance = (instance.pk, allowed)
        return allowed

    def get_variables(self, instance) -> dict | None:
        if not self._can_read(instance):
            return None
        from core.audit import redact

        return redact(instance.variables)

    def get_responsibilities(self, instance) -> dict | None:
        return instance.responsibilities if self._can_read(instance) else None

    def get_target_date(self, instance) -> str | None:
        return instance.target_date.isoformat() if instance.target_date and self._can_read(instance) else None


class ProcessIncidentSerializer(serializers.ModelSerializer):
    element = serializers.SerializerMethodField()
    retryable = serializers.SerializerMethodField()

    class Meta:
        model = ProcessIncident
        fields = (
            "id",
            "instance",
            "element_id",
            "element",
            "kind",
            "message",
            "details",
            "state",
            "created_at",
            "resolved_by",
            "resolved_at",
            "retryable",
        )
        read_only_fields = fields

    def to_representation(self, incident):
        data = super().to_representation(incident)
        if not _operates(self, incident.instance.process):
            data["details"] = {}  # an answer excerpt, a note: kept for the operators
        return data

    def get_element(self, incident) -> str:
        return incident.instance.element_name(incident.element_id)

    def get_retryable(self, incident) -> bool:
        """As the instance page offers Retry: an open incident whose token still waits (not, e.g., a
        refused send whose path went on)."""
        return incident.state == "OPEN" and incident.token is not None and incident.token.state == "WAITING"


class ProcessMessageSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    correlation_key = serializers.CharField(max_length=120, allow_blank=True)
    payload = serializers.DictField(required=False, default=dict)
    test = serializers.BooleanField(required=False, default=False)

    def validate_payload(self, value):
        from governance.services.bpms_engine import check_input

        try:
            check_input(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value


class ProcessCorrectionSerializer(serializers.Serializer):
    """A variable set before Retry: ``value`` is written as in the modeler (text as written, ``{name}`` to
    insert a value, ``=expression`` to compute one), and ``reason`` is the justification the audit trail keeps."""

    name = serializers.CharField()
    value = serializers.CharField(allow_blank=True, trim_whitespace=False)
    reason = serializers.CharField(
        error_messages=dict.fromkeys(
            ("required", "null", "blank"), gettext_lazy("Please state a justification.")
        )
    )


class ProcessStepInputSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=60, required=False, allow_blank=True)
    name = serializers.CharField(max_length=200)
    performer = serializers.CharField(max_length=120)
    unit = serializers.CharField(max_length=60, required=False, allow_blank=True)
    duration = serializers.IntegerField(min_value=1, max_value=3650, required=False, allow_null=True)
    due_days = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    predecessors = serializers.ListField(
        child=serializers.CharField(max_length=80), required=False, allow_null=True, max_length=200
    )
    template = serializers.CharField(max_length=60, required=False, allow_blank=True)
    decision = serializers.CharField(max_length=120, required=False, allow_blank=True)
    separate_from = serializers.ListField(
        child=serializers.CharField(max_length=80), required=False, max_length=200
    )
    evidence_required = serializers.BooleanField(required=False, default=False)
    description = serializers.CharField(required=False, allow_blank=True)


class ProcessResponsibilityInputSerializer(serializers.Serializer):
    key = serializers.RegexField(r"^[a-z][a-z0-9_]*$", max_length=80, required=False)
    name = serializers.CharField(max_length=200)
    default = serializers.CharField(max_length=120, required=False, allow_blank=True)


class ProcessStepsInputSerializer(serializers.Serializer):
    steps = ProcessStepInputSerializer(many=True, allow_empty=False, max_length=200)
    responsibilities = ProcessResponsibilityInputSerializer(many=True, required=False, default=list)
    margin = serializers.IntegerField(min_value=0, max_value=3650, required=False, allow_null=True)
    version = serializers.IntegerField(min_value=1, required=False, allow_null=True)


class ProcessResponsibilityChangeSerializer(serializers.Serializer):
    key = serializers.CharField(max_length=80)
    value = serializers.CharField(max_length=255)


class ProcessStartSerializer(serializers.Serializer):
    business_key = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    variables = serializers.DictField(required=False, default=dict)
    test = serializers.BooleanField(required=False, default=False)
    element = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    responsibilities = serializers.DictField(
        child=serializers.CharField(max_length=255, allow_blank=True), required=False, default=dict
    )
    target_date = serializers.DateField(required=False, allow_null=True)

    def validate_variables(self, value):
        from governance.services.bpms_engine import check_input

        try:
            check_input(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value
