from django.contrib import admin
from django.templatetags.static import static
from django.urls import include, path
from django.utils.functional import lazy
from django.views.generic import RedirectView
from django.views.i18n import JavaScriptCatalog
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.permissions import IsAuthenticated

from core.forms import TotpAdminAuthenticationForm
from integrations.release_transport import release_artifact, release_callback

handler403 = "core.views.error_403"
handler404 = "core.views.error_404"
handler500 = "core.views.error_500"

admin.site.login_form = TotpAdminAuthenticationForm

urlpatterns = [
    path("jsi18n/", JavaScriptCatalog.as_view(), name="javascript-catalog"),
    path(
        "integrations/releases/<uuid:execution_id>/artifacts/<uuid:version_id>/",
        release_artifact,
        name="release-artifact",
    ),
    path("integrations/releases/<uuid:execution_id>/callback/", release_callback, name="release-callback"),
    path(
        "favicon.ico",
        RedirectView.as_view(url=lazy(static, str)("img/favicon.svg"), permanent=False),
        name="favicon",
    ),
    path("admin/", admin.site.urls),
    path("", include("governance.public_urls")),
    path("management/compliance/", include("compliance.urls")),
    path("management/", include("governance.management_urls")),
    path("account/", include("core.urls")),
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
    path("api/v1/compliance/", include("compliance.api_urls")),
    path("api/v1/", include("work.api_urls")),
    path("api/v1/", include("governance.api_urls")),
    path("api/v1/integrations/", include("integrations.urls")),
]
