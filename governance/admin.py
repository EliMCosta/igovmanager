from django import forms
from django.contrib import admin
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.utils.translation import gettext_lazy

from core.admin import CapabilityAdminMixin
from core.models import CapabilityCode
from governance.models import (
    Application,
    ArchitectureElement,
    ArchitectureRelation,
    ArchitectureScenario,
    ArchitectureSnapshot,
    ArchitectureTransition,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    FinancialEntry,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    ICTStrategicObjective,
    ImportBatch,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    PerformanceIndicator,
    Product,
    Publication,
    PublishedSnapshot,
    ReferenceValue,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)


class GovernanceDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.GOVERNANCE_MANAGE
    admin_unit_fields = ("unit_id",)


class ContractDataAdmin(GovernanceDataAdmin):
    configuration_capability = CapabilityCode.CONTRACTS_MANAGE
    read_capabilities = (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)


class InspectionDataAdmin(GovernanceDataAdmin):
    configuration_capability = CapabilityCode.CONTRACTS_INSPECT
    admin_unit_fields = ("contract__unit_id",)


class ReferenceDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE


class ReadOnlyDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.AUDIT_VIEW


class TopologyDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.TOPOLOGY_MANAGE
    admin_unit_fields = ("unit_id",)


class TopologyEdgeDataAdmin(TopologyDataAdmin):
    admin_unit_fields = ("source__unit_id", "target__unit_id")


class IndicatorDataAdmin(GovernanceDataAdmin):
    configuration_capability = CapabilityCode.INDICATORS_MANAGE
    read_capabilities = (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW)


class LockedSaveAdminMixin:
    """Lock, then re-read, as on the pages: Django admin loaded the record before the lock wait and saves every
    column, so the fields its form does not edit, and those the user left unchanged, come from the row committed
    meanwhile (a term extension resets the renewal decision, for example)."""

    def _check_locked(self, obj, locked):
        """Refuse the save when the row committed meanwhile (``locked``; None when adding) no longer allows it."""

    def save_model(self, request, obj, form, change):
        from work.project_services import lock_graph

        lock_graph()
        locked = type(obj).objects.select_for_update().get(pk=obj.pk) if change else None
        self._check_locked(obj, locked)
        if locked is not None:
            fields = {field.name: field.attname for field in obj._meta.concrete_fields}
            unchanged = set(form.fields) - set(form.changed_data) if form is not None else set()
            for name in {*self.get_readonly_fields(request, obj), *unchanged}:
                if name in fields:
                    setattr(obj, fields[name], getattr(locked, fields[name]))
        super().save_model(request, obj, form, change)


class ReadOnlyErrorsForm(forms.ModelForm):
    """Map model.clean() errors for fields excluded by readonly_fields onto non-field errors."""

    def _update_errors(self, errors):
        if hasattr(errors, "error_dict"):
            remapped = {}
            for field, messages in errors.error_dict.items():
                target = field if field == NON_FIELD_ERRORS or field in self.fields else NON_FIELD_ERRORS
                remapped.setdefault(target, []).extend(messages)
            errors = ValidationError(remapped)
        super()._update_errors(errors)


class WorkflowReadOnlyMixin(LockedSaveAdminMixin):
    """The workflow sets these fields; editing them here would bypass reviewer segregation. As on the pages,
    only a draft or returned record can be changed or deleted: once submitted, its content is what the reviewer
    decides on, and changes go through the workflow."""

    form = ReadOnlyErrorsForm
    workflow_fields = (
        "state",
        "reviewer",
        "submitted_by",
        "submitted_at",
        "returned_by",
        "returned_at",
        "approved_by",
        "approved_at",
    )
    author_field = ""
    locked_message = gettext_lazy("Only editable measurements can be changed.")

    def has_change_permission(self, request, obj=None):
        return self._editable(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._editable(obj) and super().has_delete_permission(request, obj)

    @staticmethod
    def _editable(obj):
        return obj is None or obj.state in (MeasurementState.DRAFT, MeasurementState.RETURNED)

    def get_readonly_fields(self, request, obj=None):
        authored = (self.author_field,) if obj is not None and self.author_field else ()
        return (*super().get_readonly_fields(request, obj), *self.workflow_fields, *authored)

    def _check_locked(self, obj, locked):
        from django.core.exceptions import PermissionDenied

        editable = {MeasurementState.DRAFT, MeasurementState.RETURNED}
        # A submit or an approval committed while this save waited: the form was for an earlier state.
        if locked is not None and locked.state != obj.state and locked.state not in editable:
            raise PermissionDenied(self.locked_message)
        super()._check_locked(obj, locked)


class IndicatorMeasurementDataAdmin(WorkflowReadOnlyMixin, IndicatorDataAdmin):
    admin_unit_fields = ("indicator__unit_id",)
    author_field = "measured_by"


class ImportDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.CONTRACT_IMPORT_VIEW


class PageDataAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.PAGES_MANAGE


class ChangeDataAdmin(GovernanceDataAdmin):
    configuration_capability = CapabilityCode.CHANGES_MANAGE


class ContinuityDataAdmin(GovernanceDataAdmin):
    configuration_capability = CapabilityCode.CONTINUITY_MANAGE


class SupplierEvaluationDataAdmin(WorkflowReadOnlyMixin, GovernanceDataAdmin):
    configuration_capability = CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE
    workflow_fields = (
        *WorkflowReadOnlyMixin.workflow_fields,
        "action_completed_by",
        "action_completed_at",
    )
    author_field = "evaluator"
    locked_message = gettext_lazy("Only editable evaluations can be changed.")


class ContinuityExerciseDataAdmin(ContinuityDataAdmin):
    admin_unit_fields = ("plan__unit_id",)


class OpenContractAdminMixin(LockedSaveAdminMixin):
    """Closed contracts are read-only until reopened, as on their pages and in the API; viewing stays."""

    def _is_open(self, obj):
        contract = obj if isinstance(obj, Contract) or obj is None else obj.contract
        return contract is None or not contract.is_closed

    def has_add_permission(self, request, obj=None):
        return self._is_open(obj) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._is_open(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._is_open(obj) and super().has_delete_permission(request, obj)

    def _check_locked(self, obj, locked):
        from django.core.exceptions import PermissionDenied, ValidationError

        from governance.services.contracts import ensure_contract_open

        # The stored contract, and for a record the one it moves to: neither may be closed. Locked and
        # re-read as on the pages, so a close committed while this save waited refuses it.
        ids = {obj.pk if isinstance(obj, Contract) else obj.contract_id}
        if locked is not None and not isinstance(obj, Contract):
            ids.add(locked.contract_id)
        for contract in Contract.objects.select_for_update().filter(pk__in=ids - {None}).order_by("pk"):
            try:
                ensure_contract_open(contract)
            except ValidationError as exc:
                raise PermissionDenied(exc.messages[0]) from exc
        super()._check_locked(obj, locked)


class ContractInline(OpenContractAdminMixin, CapabilityAdminMixin, admin.TabularInline):
    configuration_capability = CapabilityCode.CONTRACTS_INSPECT
    admin_unit_fields = ("contract__unit_id",)

    def _permission_unit_ids(self, obj=None):
        if isinstance(obj, Contract):
            return (str(obj.unit_id),)
        return super()._permission_unit_ids(obj)


class InstrumentInline(ContractInline):
    model = ContractInstrument
    extra = 0


class AssignmentInline(ContractInline):
    model = ContractAssignment
    extra = 0


@admin.register(Contract)
class ContractAdmin(OpenContractAdminMixin, ContractDataAdmin):
    list_display = ["display_number", "supplier", "unit", "status", "current_end_date", "current_value"]
    list_filter = ["status", "phase", "unit"]
    search_fields = ["number", "object", "supplier__legal_name"]
    # Closing and reopening go through their actions, which require the final report and a reason.
    readonly_fields = ["current_value", "current_end_date", "status"]
    inlines = [InstrumentInline, AssignmentInline]

    def has_delete_permission(self, request, obj=None):
        # Pages and the API close a contract; deleting it would cascade to its instruments and assignments.
        return False


@admin.register(Service)
class ServiceAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SERVICES_MANAGE
    admin_unit_fields = ("unit_id",)
    list_display = ["name", "service_type", "unit", "criticality", "lifecycle"]
    list_filter = ["service_type", "criticality", "lifecycle", "unit"]
    search_fields = ["name", "description"]


@admin.register(Product)
class ProductAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.PRODUCTS_MANAGE
    admin_unit_fields = ("unit_id",)
    list_display = ["name", "unit", "owner", "criticality", "lifecycle"]
    list_filter = ["criticality", "lifecycle", "unit"]
    search_fields = ["name", "description"]


@admin.register(Application)
class ApplicationAdmin(ProductAdmin):
    configuration_capability = CapabilityCode.APPLICATIONS_MANAGE


@admin.register(ConfigurationItem)
class ConfigurationItemAdmin(ProductAdmin):
    configuration_capability = CapabilityCode.CONFIGURATION_ITEMS_MANAGE


@admin.register(ITProcess)
class ITProcessAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    form = ReadOnlyErrorsForm
    configuration_capability = CapabilityCode.PROCESSES_MANAGE
    admin_unit_fields = ("unit_id",)
    list_display = ["code", "name", "category", "unit", "owner", "criticality", "lifecycle"]
    list_filter = ["category", "criticality", "lifecycle", "unit"]
    search_fields = ["code", "name", "description", "purpose"]

    def get_readonly_fields(self, request, obj=None):
        """A process the platform executes changes its owner and unit only through its operators, as on its
        edit page and in the API: they decide who operates its instances and whom the engine acts as."""
        from governance.services.bpms_engine import can_change_owner

        locked = obj is not None and not can_change_owner(request.user, obj)
        return (
            *super().get_readonly_fields(request, obj),
            *(("owner", "owner_holder", "unit") if locked else ()),
        )


@admin.register(Supplier)
class SupplierAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SUPPLIERS_MANAGE
    list_display = ["legal_name", "tax_id", "status"]
    search_fields = ["legal_name", "trade_name", "tax_id"]
    list_filter = ["status"]


@admin.register(Publication)
class PublicationAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.PUBLICATIONS_PREPARE
    list_display = ["title", "resource_type", "state", "updated_by", "updated_at"]
    list_filter = ["resource_type", "state"]
    search_fields = ["title", "slug"]
    # The publication workflow sets these; editing them here would bypass review and leave no transition trail.
    readonly_fields = [
        "draft_payload",
        "created_by",
        "updated_by",
        "submitted_by",
        "submitted_at",
        "state",
        "reviewer",
        "returned_by",
        "returned_at",
        "return_reason",
        "returned_payload",
        "withdrawn_by",
        "withdrawn_at",
        "withdraw_reason",
        "resource_type",
        "resource_id",
        "slug",
    ]

    def has_add_permission(self, request):
        # A publication is created by preparing its record (publication-prepare), which sets these fields.
        return False


@admin.register(PublishedSnapshot)
class SnapshotAdmin(ReadOnlyDataAdmin):
    list_display = ["publication", "revision", "approved_by", "published_at", "withdrawn_at"]
    readonly_fields = [field.name for field in PublishedSnapshot._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ContractRecordAdmin(OpenContractAdminMixin, InspectionDataAdmin):
    pass


admin.site.register(ContractInstrument, ContractRecordAdmin)
admin.site.register(ContractAssignment, ContractRecordAdmin)


class FinancialEntryAdminForm(forms.ModelForm):
    """A blank fiscal year is chosen as in the entry forms."""

    class Meta:
        model = FinancialEntry
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fiscal_year"].required = False
        # Expenses without a contract are recorded on the finance pages.
        self.fields["contract"].required = True

    def clean(self):
        from governance.services.finance import blank_fiscal_year

        cleaned_data = super().clean()
        if not cleaned_data.get("fiscal_year") and cleaned_data.get("occurred_on"):
            cleaned_data["fiscal_year"] = blank_fiscal_year(cleaned_data)
        return cleaned_data


@admin.register(FinancialEntry)
class FinancialEntryAdmin(InspectionDataAdmin):
    form = FinancialEntryAdminForm
    read_capabilities = (
        CapabilityCode.CONTRACTS_MANAGE,
        CapabilityCode.CONTRACTS_INSPECT,
        CapabilityCode.FINANCIAL_EXECUTE,
        CapabilityCode.FINANCIAL_PAY,
    )

    def _has_permission(self, request, action, obj=None):
        from core.permissions import has_action_capability
        from governance.services.financial_access import WRITE_ROLES, can_write_entry

        if obj is not None:
            return can_write_entry(request.user, obj, action)
        return any(has_action_capability(request.user, capability, action) for capability in WRITE_ROLES)

    def has_delete_permission(self, request, obj=None):
        # A recorded entry is never removed; the admin's bulk delete would skip FinancialEntry.delete().
        return False

    # Expenses without a contract belong to budget and finance, scoped by appropriation, not here.
    def get_queryset(self, request):
        return super().get_queryset(request).filter(contract__isnull=False)


@admin.register(ContractPerformanceReview)
class ContractPerformanceReviewAdmin(WorkflowReadOnlyMixin, OpenContractAdminMixin, InspectionDataAdmin):
    author_field = "prepared_by"
    locked_message = gettext_lazy("Only editable monitoring records can be changed.")


admin.site.register(GovernanceSettings, ReferenceDataAdmin)
admin.site.register(InstitutionalPage, PageDataAdmin)
admin.site.register(TopologyNode, TopologyDataAdmin)
admin.site.register(TopologyEdge, TopologyEdgeDataAdmin)
admin.site.register(ImportBatch, ImportDataAdmin)
admin.site.register(ReferenceValue, ReferenceDataAdmin)


@admin.register(ICTStrategicObjective)
class ICTStrategicObjectiveAdmin(GovernanceDataAdmin):
    list_display = ["code", "unit", "status", "progress_percent"]
    list_filter = ["status", "unit"]
    search_fields = ["code"]

    def has_add_permission(self, request):
        return False


class ServiceManagedDataAdmin(GovernanceDataAdmin):
    """Inspection only: risks and decisions change through their services (snapshots, acceptance rules)."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ArchitectureDataAdmin(ServiceManagedDataAdmin):
    """Inspection only: enterprise architecture changes through its services (snapshots, verification)."""

    configuration_capability = CapabilityCode.ARCHITECTURE_MANAGE
    read_capabilities = (CapabilityCode.ARCHITECTURE_MANAGE, CapabilityCode.ARCHITECTURE_REVIEW)
    list_display = ["title", "unit", "owner", "updated_at"]
    list_filter = ["unit"]
    search_fields = ["title"]

    def get_queryset(self, request):
        from governance.services.architecture import visible

        return super().get_queryset(request).filter(pk__in=visible(request.user, self.model))

    def has_view_permission(self, request, obj=None):
        from core.module_access import current_availability

        return (
            current_availability().enabled("architecture")
            and super().has_view_permission(request, obj)
            and (obj is None or self.get_queryset(request).filter(pk=obj.pk).exists())
        )

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def get_fields(self, request, obj=None):
        from governance.services.architecture import readable_related

        fields = super().get_fields(request, obj)
        if obj is None:
            return fields
        visible_fields = []
        for name in fields:
            field = self.model._meta.get_field(name)
            if field.is_relation:
                allowed = readable_related(request.user, field.related_model)
                if field.many_to_many:
                    if getattr(obj, name).exclude(pk__in=allowed).exists():
                        continue
                else:
                    pk = getattr(obj, field.attname)
                    if pk is not None and not allowed.filter(pk=pk).exists():
                        continue
            visible_fields.append(name)
        return visible_fields


class ArchitectureElementAdmin(ArchitectureDataAdmin):
    list_display = ["code", "title", "kind", "unit", "state", "next_review"]
    list_filter = ["kind", "state", "unit"]
    search_fields = ["code", "title"]


class ArchitectureRelationAdmin(ArchitectureDataAdmin):
    list_display = ["title", "kind", "source", "target", "unit", "state"]
    list_filter = ["kind", "state", "unit"]


admin.site.register(GovernanceDecision, ServiceManagedDataAdmin)
admin.site.register(GovernanceRisk, ServiceManagedDataAdmin)
admin.site.register(ArchitectureElement, ArchitectureElementAdmin)
admin.site.register(ArchitectureRelation, ArchitectureRelationAdmin)
admin.site.register(ArchitectureSnapshot, ArchitectureDataAdmin)
admin.site.register(ArchitectureScenario, ArchitectureDataAdmin)
admin.site.register(ArchitectureTransition, ArchitectureDataAdmin)
admin.site.register(PerformanceIndicator, IndicatorDataAdmin)
admin.site.register(IndicatorMeasurement, IndicatorMeasurementDataAdmin)
admin.site.register(ContractObligation, ContractRecordAdmin)
admin.site.register(ChangeAssessment, ChangeDataAdmin)
admin.site.register(ContinuityPlan, ContinuityDataAdmin)
admin.site.register(ContinuityExercise, ContinuityExerciseDataAdmin)
admin.site.register(SupplierEvaluation, SupplierEvaluationDataAdmin)
