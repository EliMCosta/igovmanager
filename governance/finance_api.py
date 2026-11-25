"""API for budget and finance: appropriations, movements, forecasts, expenses without a contract, and the
accrual, cash and carried-over reports."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import decorators, serializers, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response

from core.api import navigation_read
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import authorized_queryset, has_action_capability
from governance.api import ScopedModelViewSet, _request_action
from governance.management_views.finance import finance_year, readable_contracts
from governance.models import (
    BudgetAppropriation,
    BudgetMovement,
    Contract,
    FinancialEntry,
    FinancialEntryType,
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


class BudgetAppropriationSerializer(_ModelErrors, WriteScopedRelationsMixin, ValidatedModelSerializer):
    authorized = serializers.SerializerMethodField()
    available = serializers.SerializerMethodField()

    def scoped_relations(self, user, action):
        units = OrganizationUnit.objects.filter(active=True)
        if isinstance(self.instance, BudgetAppropriation) and self.instance.unit_id:
            units = (units | OrganizationUnit.objects.filter(pk=self.instance.unit_id)).distinct()
        return {"unit": units}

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
        suppliers = finance.suppliers_for(
            user, include=self.instance.supplier_id if isinstance(self.instance, FinancialForecast) else None
        )
        return {
            "appropriation": finance.appropriations_for(user, action),
            "contract": authorized_queryset(
                Contract.objects.all(), user, "unit_id", roles=finance.roles(action, BUDGET)
            ),
            "supplier": suppliers,
        }

    class Meta:
        model = FinancialForecast
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at"]


ForecastSerializer = FinancialForecastSerializer


class DirectEntrySerializer(_ModelErrors, WriteScopedRelationsMixin, ValidatedModelSerializer):
    # A reversal takes both from its original entry.
    supplier = serializers.PrimaryKeyRelatedField(queryset=Supplier.objects.all(), required=False)
    appropriation = serializers.PrimaryKeyRelatedField(
        queryset=BudgetAppropriation.objects.all(), required=False
    )

    def scoped_relations(self, user, action):
        appropriations = finance.ledger_appropriations_for(user, action)
        is_existing = isinstance(self.instance, FinancialEntry) and self.instance.pk is not None
        if is_existing and self.instance.appropriation_id:
            appropriations = (
                appropriations | BudgetAppropriation.objects.filter(pk=self.instance.appropriation_id)
            ).distinct()
        suppliers = finance.suppliers_for(user, include=self.instance.supplier_id if is_existing else None)
        reversals = finance.entries_for(user, action).filter(
            contract__isnull=True,
            entry_type__in=[
                FinancialEntryType.COMMITMENT,
                FinancialEntryType.SETTLEMENT,
                FinancialEntryType.PAYMENT,
            ],
        )
        if is_existing:
            reversals = reversals.exclude(pk=self.instance.pk)
            if self.instance.reversal_of_id:
                reversals = (
                    reversals | FinancialEntry.objects.filter(pk=self.instance.reversal_of_id)
                ).distinct()
        budget_items = finance.items_within(PlanningBudgetItem.objects.all(), appropriations)
        if is_existing and self.instance.budget_item_id:
            budget_items = (
                budget_items | PlanningBudgetItem.objects.filter(pk=self.instance.budget_item_id)
            ).distinct()
        return {
            "appropriation": appropriations,
            "reversal_of": reversals,
            "budget_item": budget_items,
            "supplier": suppliers,
        }

    class Meta:
        model = FinancialEntry
        exclude = ["contract", "performance_review"]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {"fiscal_year": {"required": False}}

    def validate(self, attrs):
        # Like the form: a blank fiscal year on creation follows the entry date or what the entry charges;
        # on PUT/PATCH of a recorded entry, keep the stored fiscal year instead of recomputing it.
        if not attrs.get("fiscal_year"):
            if self.instance is not None:
                attrs["fiscal_year"] = self.instance.fiscal_year
            elif attrs.get("occurred_on"):
                attrs["fiscal_year"] = finance.blank_fiscal_year(attrs)
        from governance.services.financial_access import has_entry_target, require_entry_permission

        values = (
            {f.name: getattr(self.instance, f.name) for f in FinancialEntry._meta.fields if not f.primary_key}
            if self.instance
            else {}
        )
        candidate = FinancialEntry(**{**values, **attrs})
        if has_entry_target(candidate):
            require_entry_permission(
                self.context["request"].user, candidate, "update" if self.instance else "create"
            )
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

    @extend_schema(responses={200: OpenApiTypes.BINARY}, parameters=[OpenApiParameter("year", int)])
    @decorators.action(
        detail=False, methods=["get"], url_path=r"export\.xlsx", permission_classes=[IsAuthenticated]
    )
    def export(self, request):
        """The page's own download: its checks and its file."""
        from governance.management_views.finance import export_appropriations

        return export_appropriations(request._request)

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
    write_roles = (CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)
    read_roles = (BUDGET, *write_roles)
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
        item = serializer.validated_data.get("budget_item") or getattr(
            serializer.instance, "budget_item", None
        )
        if item is not None and item.appropriation_id:
            return str(item.appropriation.unit_id)
        return super()._validated_unit_id(serializer)

    def perform_destroy(self, instance):
        raise serializers.ValidationError(gettext(RECORDED_ENTRY_MESSAGE))


# Reports: the accrual, cash and carried-over pages, answering whoever reads those pages.

# The page's legend; "pending" (past month awaiting recognition) is a flag of its own.
CELL_KIND_LABELS = {
    "actual": gettext_lazy("actual"),
    "override": gettext_lazy("adjusted month"),
    "generated": gettext_lazy("forecast"),
}


class _ReportSchema(AutoSchema):
    """A report is one object, though it answers its collection's list route."""

    def _is_list_view(self, serializer=None) -> bool:
        return False


YEAR_PARAMETER = OpenApiParameter(
    "year", int, description="Fiscal year, 2000 to 2100; the current one by default"
)


class ProjectionCellSerializer(serializers.Serializer):
    month = serializers.DateField()
    value = serializers.CharField()
    kind = serializers.CharField(help_text="actual, override (adjusted month), generated (forecast) or empty")
    kind_label = serializers.SerializerMethodField()
    pending = serializers.BooleanField(help_text="Past month awaiting recognition")

    def get_kind_label(self, cell) -> str:
        return str(CELL_KIND_LABELS.get(cell["kind"], ""))


class ProjectionRowSerializer(serializers.Serializer):
    label = serializers.CharField()
    contract = serializers.SerializerMethodField(help_text="The contract, when the reader can open it")
    cells = ProjectionCellSerializer(many=True)
    total = serializers.CharField()

    def get_contract(self, row) -> str | None:
        readable = row["group"] == "contract" and row["object"].pk in self.context["readable_contracts"]
        return str(row["object"].pk) if readable else None


class ProjectionGroupSerializer(serializers.Serializer):
    group = serializers.CharField(help_text="contract, direct or pipeline")
    label = serializers.CharField()
    rows = ProjectionRowSerializer(many=True)


class ProjectionSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    basis = serializers.CharField()
    months = serializers.ListField(child=serializers.DateField())
    groups = ProjectionGroupSerializer(many=True)
    totals = serializers.ListField(child=serializers.CharField())
    cumulative = serializers.ListField(child=serializers.CharField())
    total = serializers.CharField()


@extend_schema_view(list=extend_schema(parameters=[YEAR_PARAMETER], responses=ProjectionSerializer))
class FinanceAccrualViewSet(viewsets.GenericViewSet):
    """The projected accrual budget of a fiscal year, as its page shows it."""

    basis = finance.ACCRUAL
    permission_classes = [navigation_read("finance")]
    # The page reads every unit the reader may read: no analysis scope, no pages.
    filter_backends = []
    pagination_class = None
    schema = _ReportSchema()

    def list(self, request, *args, **kwargs):
        year = finance_year(request.query_params)
        data = finance.projection(request.user, year, self.basis)
        groups = [{"group": group, "label": label, "rows": rows} for group, label, rows in data["groups"]]
        report = {**data, "year": year, "basis": self.basis, "groups": groups}
        context = {"readable_contracts": readable_contracts(request.user)}
        return Response(ProjectionSerializer(report, context=context).data)


class FinanceCashViewSet(FinanceAccrualViewSet):
    """The projected cash flow of a fiscal year, as its page shows it."""

    basis = finance.CASH


class CarriedOverAmountsSerializer(serializers.Serializer):
    opening = serializers.CharField(help_text="Opening balance")
    recognized = serializers.CharField(help_text="Of which recognized")
    unrecognized = serializers.CharField(help_text="Of which not recognized")
    settled = serializers.CharField(help_text="Recognized in the year")
    paid = serializers.CharField(help_text="Paid in the year")
    cancelled = serializers.CharField(help_text="Cancelled in the year")
    closing = serializers.CharField(help_text="Closing balance")


class CarriedOverRowSerializer(CarriedOverAmountsSerializer):
    fiscal_year = serializers.IntegerField()
    label = serializers.CharField(help_text="Contract or supplier")
    contract = serializers.SerializerMethodField()

    def get_contract(self, row) -> str | None:
        return str(row["contract_id"]) if row["contract_id"] in self.context["readable_contracts"] else None


class CarriedOverSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    rows = CarriedOverRowSerializer(many=True)
    totals = CarriedOverAmountsSerializer()


@extend_schema_view(list=extend_schema(parameters=[YEAR_PARAMETER], responses=CarriedOverSerializer))
class FinanceCarriedOverViewSet(viewsets.GenericViewSet):
    """Commitments of earlier fiscal years still unpaid on 1 January, as their page shows them."""

    permission_classes = [navigation_read("finance")]
    filter_backends = []
    pagination_class = None
    schema = _ReportSchema()

    def list(self, request, *args, **kwargs):
        year = finance_year(request.query_params)
        rows = finance.carried_over(request.user, year)
        report = {"year": year, "rows": rows, "totals": finance.carried_over_totals(rows)}
        context = {"readable_contracts": readable_contracts(request.user)}
        return Response(CarriedOverSerializer(report, context=context).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[YEAR_PARAMETER, OpenApiParameter("basis", str, enum=["accrual", "cash"])],
        responses={200: OpenApiTypes.BINARY},
    )
)
class FinanceProjectionExportViewSet(viewsets.ViewSet):
    """The projection spreadsheet of its page: the page's own download, its checks and its file."""

    permission_classes = [IsAuthenticated]

    def list(self, request, *args, **kwargs):
        from governance.management_views.finance import export_projection

        return export_projection(request._request)
