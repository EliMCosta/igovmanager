from django.contrib import admin
from django.templatetags.static import static
from django.urls import include, path
from django.utils.functional import lazy
from django.views.generic import RedirectView

from core.forms import TotpAdminAuthenticationForm
from core.mcp import mcp_endpoint
from core.translation_catalog import JavaScriptCatalog
from core.views import error_403, organization_logo
from governance import mcp_oauth
from governance.management_views.contracts import forbidden_contract_url
from integrations.release_transport import release_artifact, release_callback

handler404 = "core.views.error_404"
handler500 = "core.views.error_500"


def handler403(request, exception):
    return error_403(request, exception, related_record_url=forbidden_contract_url)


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
    path("organization-logo/", organization_logo, name="organization-logo"),
    path(
        "admin/password_change/",
        RedirectView.as_view(pattern_name="password-change", permanent=False),
        name="admin-password-change-redirect",
    ),
    path("admin/", admin.site.urls),
    path("", include("governance.public_urls")),
    path("manage/management/compliance/", include("compliance.urls")),
    path("manage/", include("governance.management_urls")),
    path("account/", include("core.urls")),
    path("api/v1/", include("config.api_urls")),
    path("mcp", mcp_endpoint, name="mcp"),
    path(
        ".well-known/oauth-protected-resource",
        mcp_oauth.protected_resource_metadata,
        name="oauth-protected-resource",
    ),
    path(".well-known/oauth-protected-resource/mcp", mcp_oauth.protected_resource_metadata),
    path(".well-known/oauth-authorization-server", mcp_oauth.authorization_server_metadata),
    path("oauth/register", mcp_oauth.register, name="oauth-register"),
    path("oauth/token", mcp_oauth.token, name="oauth-token"),
]
