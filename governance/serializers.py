from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.models import (
    AUDITOR_INCOMPATIBLE_CAPABILITIES,
    AccessRole,
    Capability,
    OrganizationUnit,
    RoleAssignment,
)
from core.permissions import scope_queryset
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
    GovernanceBody,
    GovernanceDecision,
    GovernanceObjective,
    GovernanceRisk,
    ImportBatch,
    IndicatorMeasurement,
    ITProcess,
    NormativeInstrument,
    NormativeRevision,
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
from governance.services.topology import process_services, set_process_services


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


class ScopedProcessesRepresentationMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is not None:
            data["processes"] = [
                str(pk)
                for pk in scope_queryset(instance.processes.all(), request.user).values_list("pk", flat=True)
            ]
        return data


class ServiceSerializer(ValidatedModelSerializer):
    class Meta:
        model = Service
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "slug"]


@extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
class ProcessServicesField(serializers.Field):
    default_error_messages = {
        "not_list": "Informe uma lista de identificadores de serviços.",
        "invalid": "Um ou mais serviços informados não existem.",
    }

    def get_attribute(self, instance):
        return instance

    def to_representation(self, process):
        queryset = Service.objects.all()
        request = self.context.get("request")
        if request is not None:
            queryset = scope_queryset(queryset, request.user)
        return [str(pk) for pk in process_services(process, queryset).values_list("pk", flat=True)]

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


class ITProcessSerializer(ValidatedModelSerializer):
    services = ProcessServicesField(required=False)
    review_overdue = serializers.BooleanField(read_only=True)

    def validate(self, attrs):
        self.validated_services = attrs.pop("services", serializers.empty)
        return super().validate(attrs)

    @transaction.atomic
    def create(self, validated_data):
        process = super().create(validated_data)
        services = [] if self.validated_services is serializers.empty else self.validated_services
        set_process_services(
            process,
            services,
            editable_services=getattr(self, "editable_services", None),
        )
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
        return process

    class Meta:
        model = ITProcess
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "slug", "review_overdue"]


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
            "reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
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
    class Meta:
        model = OrganizationUnit
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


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
                    "Campos de identidade sincronizados pelo LDAP são somente leitura."
                )
        for key, value in validated_data.items():
            setattr(instance, key, value)
        instance.save()
        return instance


class RoleAssignmentSerializer(ValidatedModelSerializer):
    role = serializers.SlugRelatedField(
        slug_field="code", queryset=AccessRole.objects.filter(active=True)
    )
    class Meta:
        model = RoleAssignment
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "source"]


class CapabilitySerializer(serializers.ModelSerializer):
    category_label = serializers.CharField(source="get_category_display", read_only=True)

    class Meta:
        model = Capability
        fields = ["code", "name", "description", "category", "category_label"]
        read_only_fields = fields


class AccessRoleSerializer(ValidatedModelSerializer):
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
            "code",
            "name",
            "description",
            "active",
            "protected",
            "capabilities",
            "assignment_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["protected", "assignment_count", "created_at", "updated_at"]

    def validate(self, attrs):
        if "code" in attrs:
            code = attrs["code"].strip().upper()
            if not code.replace("_", "").isalnum():
                raise serializers.ValidationError(
                    {"code": "Use somente letras, números e sublinhado."}
                )
            existing = AccessRole.objects.filter(code__iexact=code)
            if self.instance is not None:
                existing = existing.exclude(pk=self.instance.pk)
            if existing.exists():
                raise serializers.ValidationError(
                    {"code": "Já existe um papel com este código."}
                )
            attrs["code"] = code
        if self.instance:
            if self.instance.protected and attrs:
                raise serializers.ValidationError("Papéis padrão protegidos não podem ser alterados.")
            supplied_code = self.initial_data.get("code")
            if supplied_code is not None and str(supplied_code).strip().upper() != self.instance.code:
                raise serializers.ValidationError({"code": "O código do papel é imutável."})
            effective_active = attrs.get("active", self.instance.active)
            capabilities = attrs.get("capabilities")
            if capabilities is None:
                capabilities = self.instance.capabilities.all()
            if (
                effective_active
                and self.instance.has_assigned_auditors()
                and any(
                    capability.code in AUDITOR_INCOMPATIBLE_CAPABILITIES
                    for capability in capabilities
                )
            ):
                field = "capabilities" if "capabilities" in attrs else "active"
                raise serializers.ValidationError(
                    {
                        field: (
                            "Papéis de gestão de conformidade não podem ser atribuídos "
                            "a um Auditor."
                        )
                    }
                )
        return super().validate(attrs)


class ReferenceValueSerializer(ValidatedModelSerializer):
    class Meta:
        model = ReferenceValue
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class GovernanceObjectiveSerializer(ScopedProcessesRepresentationMixin, ValidatedModelSerializer):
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
            if not person.is_active
            or (
                not person.is_superuser
                and not person.__class__.objects.filter(Q(pk=person.pk) & scope).exists()
            )
        ]
        if invalid:
            raise serializers.ValidationError(
                {"members": "Presidência e membros devem atuar no escopo da instância."}
            )
        return attrs

    class Meta:
        model = GovernanceBody
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class NormativeInstrumentSerializer(ValidatedModelSerializer):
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
        if (
            owner
            and not owner.is_superuser
            and not owner.__class__.objects.filter(Q(pk=owner.pk) & scope).exists()
        ):
            raise serializers.ValidationError({"owner": "O responsável deve atuar no escopo do normativo."})
        return attrs

    class Meta:
        model = NormativeInstrument
        fields = "__all__"
        read_only_fields = ["id", "slug", "current_revision", "created_at", "updated_at"]


class NormativeRevisionSerializer(ValidatedModelSerializer):
    effective_status = serializers.CharField(read_only=True)
    review_due = serializers.BooleanField(read_only=True)
    control_codes = serializers.SlugRelatedField(
        source="controls", slug_field="code", many=True, read_only=True
    )

    def validate(self, attrs):
        release = attrs.get("catalog_release", getattr(self.instance, "catalog_release", None))
        controls = attrs.get("controls")
        if controls is None and self.instance is not None:
            controls = self.instance.controls.all()
        if release and controls and any(item.release_id != release.pk for item in controls):
            raise serializers.ValidationError(
                {"controls": "Todos os controles devem pertencer ao catálogo selecionado."}
            )
        return attrs

    class Meta:
        model = NormativeRevision
        fields = "__all__"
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


class GovernanceRiskSerializer(ScopedProcessesRepresentationMixin, ValidatedModelSerializer):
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
