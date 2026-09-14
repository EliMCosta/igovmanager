from django.urls import path
from rest_framework.routers import DefaultRouter

from integrations.api import ExternalMappingViewSet, GLPIConnectionViewSet, GLPIWebhookSubscriptionViewSet
from integrations.views import glpi_webhook

app_name = "integrations"

router = DefaultRouter()
router.register("connections", GLPIConnectionViewSet)
router.register("mappings", ExternalMappingViewSet)
router.register("webhook-subscriptions", GLPIWebhookSubscriptionViewSet)

urlpatterns = router.urls + [
    path(
        "glpi/<uuid:connection_id>/webhooks/<uuid:subscription_id>",
        glpi_webhook,
        name="glpi-subscription-webhook",
    ),
    path("glpi/<uuid:connection_id>/webhook", glpi_webhook, name="glpi-webhook"),
]
