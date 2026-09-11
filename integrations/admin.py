from django.contrib import admin

from core.admin import CapabilityAdminMixin
from core.models import CapabilityCode
from governance.forms import GLPIConnectionForm
from integrations.models import ExternalMapping, GLPIConnection, WebhookEvent


@admin.register(GLPIConnection)
class GLPIConnectionAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE
    form = GLPIConnectionForm
    list_display = ["name", "version", "direction", "enabled", "last_sync_at"]
    list_filter = ["version", "direction", "enabled"]
    readonly_fields = ["access_token", "refresh_token", "token_expires_at", "last_sync_at", "last_error"]


@admin.register(ExternalMapping)
class ExternalMappingAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SYNCED_DATA_VIEW
    list_display = ["connection", "entity_type", "external_id", "local_id", "state", "last_synced_at"]
    list_filter = ["connection", "entity_type", "state"]
    search_fields = ["external_id", "local_id"]
    readonly_fields = [field.name for field in ExternalMapping._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WebhookEvent)
class WebhookEventAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SYNCED_DATA_VIEW
    list_display = ["connection", "delivery_id", "state", "received_at", "processed_at"]
    list_filter = ["connection", "state"]
    readonly_fields = [field.name for field in WebhookEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
