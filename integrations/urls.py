from django.urls import path
from rest_framework.routers import DefaultRouter

from integrations.api import ExternalMappingViewSet, GLPIConnectionViewSet
from integrations.views import glpi_webhook

app_name = "integrations"

router = DefaultRouter()
router.register("conexoes", GLPIConnectionViewSet)
router.register("mapeamentos", ExternalMappingViewSet)

urlpatterns = router.urls + [
    path("glpi/<uuid:connection_id>/webhook", glpi_webhook, name="glpi-webhook"),
]
