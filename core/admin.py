from django.contrib import admin

from core.models import AuditEvent, BackgroundJob, Notification, OrganizationUnit, RoleAssignment


@admin.register(OrganizationUnit)
class OrganizationUnitAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "parent", "active"]
    search_fields = ["code", "name"]
    list_filter = ["active"]


@admin.register(RoleAssignment)
class RoleAssignmentAdmin(admin.ModelAdmin):
    list_display = ["user", "role", "unit", "source"]
    list_filter = ["role", "source"]
    search_fields = ["user__username", "unit__code"]


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ["id", "occurred_at", "actor_identifier", "action", "object_type", "object_id"]
    list_filter = ["action", "source"]
    search_fields = ["actor_identifier", "object_type", "object_id", "request_id"]
    readonly_fields = [field.name for field in AuditEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BackgroundJob)
class BackgroundJobAdmin(admin.ModelAdmin):
    list_display = ["id", "job_type", "status", "priority", "attempts", "run_at", "locked_by"]
    list_filter = ["status", "job_type"]
    search_fields = ["id", "unique_key", "last_error"]
    readonly_fields = [field.name for field in BackgroundJob._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ["recipient", "title", "severity", "email_state", "created_at", "read_at"]
    list_filter = ["severity", "email_state"]
    search_fields = ["recipient__username", "title", "dedup_key"]
