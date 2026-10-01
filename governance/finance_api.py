"""API for budget and finance: appropriations, movements, forecasts and expenses without a contract."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.api import ScopedModelViewSet
from governance.models import BudgetAppropriation, BudgetMovement, FinancialEntry, FinancialForecast, Supplier
from governance.serializers import ValidatedModelSerializer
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


class BudgetAppropriationSerializer(_ModelErrors, ValidatedModelSerializer):
    authorized = serializers.SerializerMethodField()
    available = serializers.SerializerMethodField()

    class Meta:
        model = BudgetAppropriation
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_authorized(self, obj) -> str:
        return str(obj.authorized())

    def get_available(self, obj) -> str:
        return str(obj.available())


class BudgetMovementSerializer(_ModelErrors, ValidatedModelSerializer):
    class Meta:
        model = BudgetMovement
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class FinancialForecastSerializer(_ModelErrors, ValidatedModelSerializer):
    class Meta:
        model = FinancialForecast
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


class DirectEntrySerializer(_ModelErrors, ValidatedModelSerializer):
    supplier = serializers.PrimaryKeyRelatedField(queryset=Supplier.objects.all())
    appropriation = serializers.PrimaryKeyRelatedField(queryset=BudgetAppropriation.objects.all())

    class Meta:
        model = FinancialEntry
        exclude = ["contract", "performance_review"]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {"fiscal_year": {"required": False}}

    def validate(self, attrs):
        # Like the form: a blank fiscal year follows the entry date.
        if not attrs.get("fiscal_year") and attrs.get("occurred_on"):
            attrs["fiscal_year"] = attrs["occurred_on"].year
        return super().validate(attrs)


class _AppropriationScoped(ScopedModelViewSet):
    unit_field = "appropriation__unit_id"
    write_roles = (BUDGET,)

    def _validated_unit_id(self, serializer):
        appropriation = serializer.validated_data.get("appropriation") or getattr(
            serializer.instance, "appropriation", None
        )
        return str(appropriation.unit_id) if appropriation else ""


class BudgetAppropriationViewSet(ScopedModelViewSet):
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

    def get_queryset(self):
        from governance.api import _request_action

        return finance.forecasts_for(self.request.user, _request_action(self, self.request) or "read")

    def _validated_unit_id(self, serializer):
        data = serializer.validated_data
        contract = data.get("contract") or getattr(serializer.instance, "contract", None)
        appropriation = data.get("appropriation") or getattr(serializer.instance, "appropriation", None)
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

    @transaction.atomic
    def perform_destroy(self, instance):
        BudgetAppropriation.objects.select_for_update().get(pk=instance.appropriation_id)
        if instance.reversals.exists():
            raise serializers.ValidationError(gettext("An entry with reversals cannot be deleted."))
        instance.delete()
