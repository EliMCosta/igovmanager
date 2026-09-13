from django.contrib import admin

from core.admin import CapabilityAdminMixin
from core.models import CapabilityCode
from governance.forms import GLPIConnectionForm
from integrations.models import ExternalMapping, GLPIConnection, GLPIWebhookSubscription, WebhookEvent


@admin.register(GLPIConnection)
class GLPIConnectionAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE
    form = GLPIConnectionForm
    list_display = ["name", "version", "direction", "enabled", "last_sync_at"]
    list_filter = ["version", "direction", "enabled"]
    exclude = ["access_token", "refresh_token", "verify_tls"]
    readonly_fields = [
        "access_token_status",
        "refresh_token_status",
        "token_expires_at",
        "last_sync_at",
        "last_error",
    ]

    @admin.display(description="Access token")
    def access_token_status(self, obj):
        return "Configured" if obj.access_token else "Not configured"

    @admin.display(description="Refresh token")
    def refresh_token_status(self, obj):
        return "Configured" if obj.refresh_token else "Not configured"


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


@admin.register(GLPIWebhookSubscription)
class GLPIWebhookSubscriptionAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE
    list_display = ["connection", "item_type", "enabled"]
    fields = ["connection", "item_type", "enabled", "webhook_url"]
    readonly_fields = ["webhook_url"]

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields + (["connection", "item_type"] if obj else [])

    @admin.display(description="Webhook URL")
    def webhook_url(self, obj):
        from django.urls import reverse

        return (
            reverse("integrations:glpi-subscription-webhook", args=[obj.connection_id, obj.pk])
            if obj and not obj._state.adding
            else ""
        )

    def response_add(self, request, obj, post_url_continue=None):
        from django.template.response import TemplateResponse

        return TemplateResponse(
            request,
            "admin/webhook_provisioned.html",
            {
                **self.admin_site.each_context(request),
                "title": "Webhook subscription created",
                "webhook_url": request.build_absolute_uri(self.webhook_url(obj)),
                "secret": obj.secret,
            },
            headers={"Cache-Control": "private, no-store"},
        )
