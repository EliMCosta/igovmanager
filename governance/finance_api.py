"""API for budget and finance: appropriations, movements, forecasts and expenses without a contract."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS

from core.models import CapabilityCode
from core.permissions import authorized_queryset, has_action_capability
from governance.api import ScopedModelViewSet, _request_action
from governance.models import (
    BudgetAppropriation,
    BudgetMovement,
    Contract,
    FinancialEntry,
    FinancialForecast,
    PlanningBudgetItem,
    Supplier,
)
from governance.models.contracts import RECORDED_ENTRY_MESSAGE
from governance.serializers import ValidatedModelSerializer, WriteScopedRelationsMixin
from governance.services import finance

BUDGET = CapabilityCode.BUDGET_MANAGE


class _ModelErrors:
    """Model rules checked again on save surface as API validation errors."""

    def create(self, validated_data):
        try:
            return super().create(validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(getattr(exc, "message_dict", exc.messages)) from exc

    def update(self, instance, validated_data):
        try:
            return super().update(instance, validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(getattr(exc, "message_dict", exc.messages)) from exc


class _AppropriationListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        # The page's totals in a few queries (appropriation_rows), not several per appropriation.
        appropriations = list(data.all() if hasattr(data, "all") else data)
        self.child.rows = {row["appropriation"].pk: row for row in finance.appropriation_rows(appropriations)}
        return super().to_representation(appropriations)


class BudgetAppropriationSerializer(_ModelErrors, ValidatedModelSerializer):
    authorized = serializers.SerializerMethodField()
    available = serializers.SerializerMethodField()

    class Meta:
        model = BudgetAppropriation
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]
        list_serializer_class = _AppropriationListSerializer

    def _row(self, obj):
        if obj.pk not in getattr(self, "rows", {}):
            self.rows = {obj.pk: finance.appropriation_rows([obj])[0]}
        return self.rows[obj.pk]

    def get_authorized(self, obj) -> str:
        return str(self._row(obj)["authorized"])

    def get_available(self, obj) -> str:
        return str(self._row(obj)["available"])


class BudgetMovementSerializer(_ModelErrors, WriteScopedRelationsMixin, ValidatedModelSerializer):
    def scoped_relations(self, user, action):
        # A movement changes the credit of both appropriations: it needs "update" on each.
        appropriations = finance.appropriations_for(user, "update")
        return {"appropriation": appropriations, "target": appropriations}

    class Meta:
        model = BudgetMovement
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class FinancialForecastSerializer(_ModelErrors, WriteScopedRelationsMixin, ValidatedModelSerializer):
    def scoped_relations(self, user, action):
        return {
            "appropriation": finance.appropriations_for(user, action),
            "contract": authorized_queryset(
                Contract.objects.all(), user, "unit_id", roles=finance.roles(action, BUDGET)
            ),
        }

    class Meta:
        model = FinancialForecast
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class DirectEntrySerializer(_ModelErrors, WriteScopedRelationsMixin, ValidatedModelSerializer):
    # A reversal takes both from its original entry.
    supplier = serializers.PrimaryKeyRelatedField(queryset=Supplier.objects.all(), required=False)
    appropriation = serializers.PrimaryKeyRelatedField(
        queryset=BudgetAppropriation.objects.all(), required=False
    )

    def scoped_relations(self, user, action):
        appropriations = finance.appropriations_for(user, action)
        return {
            "appropriation": appropriations,
            "reversal_of": finance.entries_for(user, action),
            "budget_item": finance.items_within(PlanningBudgetItem.objects.all(), appropriations),
        }

    class Meta:
        model = FinancialEntry
        exclude = ["contract", "performance_review"]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {"fiscal_year": {"required": False}}

    def validate(self, attrs):
        # Like the form: a blank fiscal year follows the entry date or what the entry charges.
        if not attrs.get("fiscal_year") and attrs.get("occurred_on"):
            attrs["fiscal_year"] = finance.blank_fiscal_year(attrs)
        return super().validate(attrs)


class _AppropriationScoped(ScopedModelViewSet):
    unit_field = "appropriation__unit_id"
    write_roles = (BUDGET,)
    analysis_scoped = True  # get_queryset applies the analysis by the appropriation's unit

    def _validated_unit_id(self, serializer):
        appropriation = serializer.validated_data.get("appropriation") or getattr(
            serializer.instance, "appropriation", None
        )
        return str(appropriation.unit_id) if appropriation else ""


class BudgetAppropriationViewSet(ScopedModelViewSet):
    http_method_names = ["get", "post", "put", "patch", "head", "options"]  # retire instead of delete
    queryset = BudgetAppropriation.objects.select_related("unit")
    serializer_class = BudgetAppropriationSerializer
    write_roles = (BUDGET,)


class BudgetMovementViewSet(_AppropriationScoped):
    # Movements are recorded once; an opposite movement corrects them.
    http_method_names = ["get", "post", "head", "options"]
    # A movement changes the appropriations' credit: like the web form, it needs "update" on both.
    action_permission_names = {"create": "update"}
    queryset = BudgetMovement.objects.select_related("appropriation", "target")
    serializer_class = BudgetMovementSerializer

    def get_queryset(self):
        if self.request.method not in SAFE_METHODS:
            return super().get_queryset()
        # Like the appropriation page, a reader of either side lists the movement.
        appropriations = finance.appropriations_for(self.request.user)
        return self.queryset.filter(Q(appropriation__in=appropriations) | Q(target__in=appropriations))

    def perform_create(self, serializer):
        target = serializer.validated_data.get("target")
        if target is not None and not has_action_capability(
            self.request.user, BUDGET, "update", unit_id=str(target.unit_id)
        ):
            raise PermissionDenied(gettext("The receiving appropriation is outside the scope of your unit."))
        super().perform_create(serializer)


class FinancialForecastViewSet(ScopedModelViewSet):
    serializer_class = FinancialForecastSerializer
    queryset = FinancialForecast.objects.all()
    write_roles = (BUDGET,)
    # forecasts_for scopes contract forecasts by the contract, others by the appropriation.
    analysis_scoped = True

    def get_queryset(self):
        return finance.forecasts_for(self.request.user, _request_action(self, self.request) or "read")

    def _validated_unit_id(self, serializer):
        # An explicit null clears the field: authorize the resulting state, not the stored one.
        data, instance = serializer.validated_data, serializer.instance
        contract = data["contract"] if "contract" in data else getattr(instance, "contract", None)
        appropriation = (
            data["appropriation"] if "appropriation" in data else getattr(instance, "appropriation", None)
        )
        if contract is not None:
            return str(contract.unit_id)
        return str(appropriation.unit_id) if appropriation else ""


class DirectEntryViewSet(_AppropriationScoped):
    queryset = FinancialEntry.objects.filter(contract__isnull=True).select_related(
        "supplier", "appropriation"
    )
    serializer_class = DirectEntrySerializer

    def _validated_unit_id(self, serializer):
        # A reversal charges its original entry's appropriation (FinancialEntry.clean), so scope on that one.
        original = serializer.validated_data.get("reversal_of") or getattr(
            serializer.instance, "reversal_of", None
        )
        if original is not None:
            return str(original.appropriation.unit_id) if original.appropriation_id else ""
        return super()._validated_unit_id(serializer)

    def perform_destroy(self, instance):
        raise serializers.ValidationError(gettext(RECORDED_ENTRY_MESSAGE))
