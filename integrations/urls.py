from django.urls import include, path

from core.api import Router
from integrations.api import ExternalMappingViewSet, GLPIConnectionViewSet, GLPIWebhookSubscriptionViewSet
from integrations.views import glpi_webhook

app_name = "integrations"

router = Router()
router.include_root_view = False
router.register("settings/integrations/connections", GLPIConnectionViewSet)
router.register("settings/integrations/mappings", ExternalMappingViewSet)
router.register("settings/integrations/webhook-subscriptions", GLPIWebhookSubscriptionViewSet)

urlpatterns = [
    path("", include(router.urls)),
    path(
        "integrations/glpi/<uuid:connection_id>/webhooks/<uuid:subscription_id>",
        glpi_webhook,
        name="glpi-subscription-webhook",
    ),
    path("integrations/glpi/<uuid:connection_id>/webhook", glpi_webhook, name="glpi-webhook"),
]
