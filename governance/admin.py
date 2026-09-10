from django.contrib import admin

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
    GovernanceRisk,
    GovernanceSettings,
    ICTStrategicObjective,
    ImportBatch,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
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


class InstrumentInline(admin.TabularInline):
    model = ContractInstrument
    extra = 0


class AssignmentInline(admin.TabularInline):
    model = ContractAssignment
    extra = 0


@admin.register(Contract)
class ContractAdmin(admin.ModelAdmin):
    list_display = ["display_number", "supplier", "unit", "status", "current_end_date", "current_value"]
    list_filter = ["status", "phase", "unit"]
    search_fields = ["number", "object", "supplier__legal_name"]
    readonly_fields = ["current_value", "current_end_date"]
    inlines = [InstrumentInline, AssignmentInline]


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ["name", "service_type", "unit", "criticality", "lifecycle"]
    list_filter = ["service_type", "criticality", "lifecycle", "unit"]
    search_fields = ["name", "description"]


@admin.register(ITProcess)
class ITProcessAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "category", "unit", "owner", "criticality", "lifecycle"]
    list_filter = ["category", "criticality", "lifecycle", "unit"]
    search_fields = ["code", "name", "description", "purpose"]


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ["legal_name", "cnpj", "status"]
    search_fields = ["legal_name", "trade_name", "cnpj"]
    list_filter = ["status"]


@admin.register(Publication)
class PublicationAdmin(admin.ModelAdmin):
    list_display = ["title", "resource_type", "state", "updated_by", "updated_at"]
    list_filter = ["resource_type", "state"]
    search_fields = ["title", "slug"]
    readonly_fields = ["draft_payload", "created_by", "updated_by", "submitted_by", "submitted_at"]


@admin.register(PublishedSnapshot)
class SnapshotAdmin(admin.ModelAdmin):
    list_display = ["publication", "revision", "approved_by", "published_at", "withdrawn_at"]
    readonly_fields = [field.name for field in PublishedSnapshot._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(ContractInstrument)
admin.site.register(ContractAssignment)
admin.site.register(FinancialEntry)
admin.site.register(GovernanceSettings)
admin.site.register(InstitutionalPage)
admin.site.register(TopologyNode)
admin.site.register(TopologyEdge)
admin.site.register(ImportBatch)
admin.site.register(ReferenceValue)


@admin.register(ICTStrategicObjective)
class ICTStrategicObjectiveAdmin(admin.ModelAdmin):
    list_display = ["code", "unit", "status", "progress_percent"]
    list_filter = ["status", "unit"]
    search_fields = ["code"]

    def has_add_permission(self, request):
        return False


admin.site.register(GovernanceDecision)
admin.site.register(GovernanceRisk)
admin.site.register(PerformanceIndicator)
admin.site.register(IndicatorMeasurement)
admin.site.register(ContractObligation)
admin.site.register(ContractPerformanceReview)
admin.site.register(ChangeAssessment)
admin.site.register(ContinuityPlan)
admin.site.register(ContinuityExercise)
admin.site.register(SupplierEvaluation)
