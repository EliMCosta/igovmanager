from django.urls import include, path
from django.views.decorators.cache import never_cache
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.permissions import IsAuthenticated
from rest_framework.routers import APIRootView
from rest_framework.urlpatterns import format_suffix_patterns

from compliance import api_urls as compliance_api
from governance import api_urls as governance_api
from integrations import urls as integrations_api
from work import api_urls as work_api

# Mounts drive both URL registration and discovery.
API_MOUNTS = (
    ("management/compliance/", compliance_api),
    ("", work_api),
    ("", governance_api),
    ("", integrations_api),
)
api_root = {}
for mount, app in API_MOUNTS:
    namespace = f"{app.app_name}:" if hasattr(app, "app_name") else ""
    route_names = {pattern.name for pattern in app.router.urls}
    for prefix, _viewset, basename in app.router.registry:
        # Detail-only resources have no collection URL. Do not rely on
        # APIRootView silently swallowing a nonexistent list route.
        if f"{basename}-list" in route_names:
            api_root[mount + prefix] = f"{namespace}{basename}-list"

urlpatterns = [
    path(
        "compliance/programs/<uuid:pk>/journey/",
        compliance_api.ProgramViewSet.as_view({"get": "journey"}),
        name="compliance-program-journey-alias",
    ),
    path(
        "schema/",
        SpectacularAPIView.as_view(permission_classes=[IsAuthenticated]),
        name="api-schema",
    ),
    path(
        "docs/",
        # The split view serves its initializer as a script file, so the CSP needs no inline script.
        never_cache(
            SpectacularSwaggerSplitView.as_view(url_name="api-schema", permission_classes=[IsAuthenticated])
        ),
        name="api-docs",
    ),
    *format_suffix_patterns(
        [
            path(
                "",
                APIRootView.as_view(api_root_dict=api_root, permission_classes=[IsAuthenticated]),
                name="api-root",
            )
        ]
    ),
    *(path(mount, include(app)) for mount, app in API_MOUNTS),
]
