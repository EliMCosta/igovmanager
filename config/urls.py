from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.permissions import IsAuthenticated

from core.forms import TotpAuthenticationForm

admin.site.login_form = TotpAuthenticationForm

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("governance.public_urls")),
    path("gestao/conformidade/", include("compliance.urls")),
    path("gestao/", include("governance.management_urls")),
    path("conta/", include("core.urls")),
    path(
        "api/v1/schema/",
        SpectacularAPIView.as_view(permission_classes=[IsAuthenticated]),
        name="api-schema",
    ),
    path(
        "api/v1/docs/",
        SpectacularSwaggerView.as_view(url_name="api-schema", permission_classes=[IsAuthenticated]),
        name="api-docs",
    ),
    path("api/v1/conformidade/", include("compliance.api_urls")),
    path("api/v1/", include("governance.api_urls")),
    path("api/v1/integracoes/", include("integrations.urls")),
]
