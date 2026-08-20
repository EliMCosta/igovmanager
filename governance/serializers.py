from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from core.models import OrganizationUnit, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    FinancialEntry,
    GovernanceDecision,
    GovernanceObjective,
    GovernanceRisk,
    ImportBatch,
    IndicatorMeasurement,
    PerformanceIndicator,
    Publication,
    PublishedSnapshot,
    ReferenceValue,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)


class ValidatedModelSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        instance = self.instance or self.Meta.model()
        for key, value in attrs.items():
            field = instance._meta.get_field(key)
            if not field.many_to_many:
                setattr(instance, key, value)
        try:
            instance.full_clean(exclude=[] if self.instance else None, validate_unique=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return attrs


class ServiceSerializer(ValidatedModelSerializer):
    class Meta:
        model = Service
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "slug"]


class SupplierSerializer(ValidatedModelSerializer):
    formatted_cnpj = serializers.CharField(read_only=True)

    class Meta:
        model = Supplier
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ContractAssignmentSerializer(ValidatedModelSerializer):
    class Meta:
        model = ContractAssignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ContractInstrumentSerializer(ValidatedModelSerializer):
    class Meta:
        model = ContractInstrument
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class FinancialEntrySerializer(ValidatedModelSerializer):
    class Meta:
        model = FinancialEntry
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ContractObligationSerializer(ValidatedModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = ContractObligation
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "is_overdue"]


class ContractPerformanceReviewSerializer(ValidatedModelSerializer):
    accepted_amount = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)

    def validate(self, attrs):
        if self.instance is None:
            attrs["prepared_by"] = self.context["request"].user
        return super().validate(attrs)

    class Meta:
        model = ContractPerformanceReview
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "prepared_by",
            "deduction_amount",
            "state",
            "evidence_snapshot",
            "approved_by",
            "approved_at",
            "accepted_amount",
        ]


class ContractSerializer(ValidatedModelSerializer):
    supplier_name = serializers.CharField(source="supplier.legal_name", read_only=True)
    unit_name = serializers.CharField(source="unit.name", read_only=True)
    renewal_state = serializers.CharField(read_only=True)
    days_to_expiry = serializers.IntegerField(read_only=True)
    value_at_risk = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)
    quality_issues = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "current_value", "current_end_date"]

    def get_quality_issues(self, obj) -> list[str]:
        return obj.quality_issues()


class TopologyNodeSerializer(ValidatedModelSerializer):
    class Meta:
        model = TopologyNode
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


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


class PublicationSerializer(serializers.ModelSerializer):
    snapshots = SnapshotSerializer(many=True, read_only=True)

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
    class Meta:
        model = OrganizationUnit
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class ResponsibleSerializer(serializers.ModelSerializer):
    display_name = serializers.SerializerMethodField()

    class Meta:
        from django.contrib.auth import get_user_model

        model = get_user_model()
        fields = ["id", "username", "first_name", "last_name", "email", "is_active", "display_name"]
        read_only_fields = ["id", "display_name"]

    def get_display_name(self, obj) -> str:
        return obj.get_full_name() or obj.username

    def create(self, validated_data):
        user = self.Meta.model(**validated_data)
        user.set_unusable_password()
        user.save()
        return user

    def update(self, instance, validated_data):
        for key, value in validated_data.items():
            setattr(instance, key, value)
        instance.save()
        return instance


class RoleAssignmentSerializer(ValidatedModelSerializer):
    class Meta:
        model = RoleAssignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "source"]


class ReferenceValueSerializer(ValidatedModelSerializer):
    class Meta:
        model = ReferenceValue
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class GovernanceObjectiveSerializer(ValidatedModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = GovernanceObjective
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "is_overdue"]


class GovernanceDecisionSerializer(ValidatedModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = GovernanceDecision
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "is_overdue"]


class GovernanceRiskSerializer(ValidatedModelSerializer):
    inherent_score = serializers.IntegerField(read_only=True)
    residual_score = serializers.IntegerField(read_only=True)
    inherent_level = serializers.CharField(read_only=True)
    residual_level = serializers.CharField(read_only=True)
    review_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = GovernanceRisk
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "inherent_score",
            "residual_score",
            "inherent_level",
            "residual_level",
            "review_overdue",
        ]


class PerformanceIndicatorSerializer(ValidatedModelSerializer):
    class Meta:
        model = PerformanceIndicator
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class IndicatorMeasurementSerializer(ValidatedModelSerializer):
    result = serializers.CharField(read_only=True)
    result_label = serializers.CharField(read_only=True)

    def validate(self, attrs):
        if self.instance is None:
            attrs["measured_by"] = self.context["request"].user
        return super().validate(attrs)

    class Meta:
        model = IndicatorMeasurement
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "measured_by",
            "state",
            "approved_by",
            "approved_at",
            "result",
            "result_label",
        ]


class ChangeAssessmentSerializer(ValidatedModelSerializer):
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
            "decision_notes",
            "risk_score",
            "risk_level",
        ]


class ContinuityPlanSerializer(ValidatedModelSerializer):
    review_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = ContinuityPlan
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "last_review",
            "approved_by",
            "approved_at",
            "review_overdue",
        ]


class ContinuityExerciseSerializer(ValidatedModelSerializer):
    met_rto = serializers.BooleanField(read_only=True, allow_null=True)
    met_rpo = serializers.BooleanField(read_only=True, allow_null=True)

    class Meta:
        model = ContinuityExercise
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "met_rto", "met_rpo"]


class SupplierEvaluationSerializer(ValidatedModelSerializer):
    overall_score = serializers.DecimalField(max_digits=4, decimal_places=2, read_only=True)

    class Meta:
        model = SupplierEvaluation
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "state",
            "approved_by",
            "approved_at",
            "overall_score",
        ]
