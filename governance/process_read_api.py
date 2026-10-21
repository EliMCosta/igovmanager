"""Read APIs of the Processes pages that had none: each answers whoever reads its page, with the page's filters."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, viewsets
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from governance import process_reference as reference
from governance.bpms_models import ProcessConnector
from governance.management_views.process_execution import HEALTH, can_read_monitoring, overview_data
from governance.management_views.process_instances import can_manage_connectors, filter_connectors
from governance.process_catalog import platform_process_groups
from governance.process_reference_views import (
    can_read_reference,
    catalog_groups,
    catalog_reader,
    detail_context,
)

# As the monitoring page labels how each workflow is observed.
OBSERVED_AS = {
    "INSTRUMENTED": _("Executions"),
    "VOLUME": _("Counted by volume"),
    "PARTIAL": _("Partially covered"),
    "PENDING": _("Pending"),
}


class MonitoringRead(BasePermission):
    """The monitoring page's rule: catalog readers, or readers of an instrumented workflow's records."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and can_read_monitoring(request.user))


class ConnectorRead(BasePermission):
    """The connector pages' rule: process managers with institution-wide reach."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and can_manage_connectors(request.user))


@extend_schema_view(
    list=extend_schema(
        description="Every GovTIC workflow (and executable process) the monitoring page shows this person: how "
        "it is observed and, where they may see it, its health and figures for the period.",
        parameters=[
            OpenApiParameter(
                "start", OpenApiTypes.DATE, description="Start of the period (default: 90 days ago)"
            ),
            OpenApiParameter("end", OpenApiTypes.DATE, description="End of the period (default: today)"),
            OpenApiParameter("category", str, description="Category key, e.g. direction or executable"),
            OpenApiParameter("health", str, enum=list(HEALTH)),
            OpenApiParameter("mine", str, enum=["1"], description="1: only processes this person owns"),
            # The page's figures follow the analysis scope (services.process_execution.panel).
            OpenApiParameter(
                "scope_unit", str, description="Optional organizational analysis: all or a unit id"
            ),
            OpenApiParameter("scope_mode", str, enum=["own", "subtree"]),
        ],
        responses=OpenApiTypes.OBJECT,
    )
)
class ProcessMonitoringViewSet(viewsets.GenericViewSet):
    permission_classes = [MonitoringRead]

    def list(self, request):
        data = overview_data(request)
        rows = [
            {
                "key": row["entry"]["key"],
                "code": row["entry"]["code"],
                "name": row["entry"]["name"],
                "category": group["category"]["key"],
                "category_name": group["category"]["name"],
                "observed_as": row["status"],
                "observed_as_label": OBSERVED_AS[row["status"]],
                "note": row["note"],
                "owners": row["owners"],
                "mine": row["mine"],
                "health": row["health"],
                "health_label": HEALTH.get(row["health"], ""),
                "figures": row["figures"],
                **({"process_id": row["process_id"]} if "process_id" in row else {}),
            }
            for group in data["groups"]
            for row in group["rows"]
        ]
        return Response(
            {
                "start": data["start"],
                "end": data["end"],
                "maintained_at": data["maintained_at"],
                "stale": data["stale"],
                "attention": data["attention"],
                "observed_as_counts": data["matrix_counts"],
                "categories": data["categories"],
                "count": len(rows),
                "results": rows,
            }
        )


class ProcessConnectorSerializer(serializers.ModelSerializer):
    """What the connector pages show; the secret is never returned."""

    unit_name = serializers.CharField(source="unit.name", read_only=True)

    class Meta:
        model = ProcessConnector
        fields = [
            "id",
            "code",
            "name",
            "unit",
            "unit_name",
            "base_url",
            "enabled",
            "created_at",
            "updated_at",
        ]


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Code or name"),
            OpenApiParameter("status", str, enum=["enabled", "disabled"]),
        ]
    )
)
class ProcessConnectorViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [ConnectorRead]
    serializer_class = ProcessConnectorSerializer
    filter_backends = []  # the connector pages list every connector, whatever the analysis scope

    def get_queryset(self):
        if self.action == "list":
            return filter_connectors(self.request.query_params)[0]
        return ProcessConnector.objects.select_related("unit")


def _ref(row) -> dict:
    return {"key": row["key"], "code": row["code"], "name": row["name"], "level": row["level"]}


@extend_schema_view(
    list=extend_schema(
        operation_id="api_v1_portfolio_processes_reference_list",
        description="The GovTIC workflows (platform processes) this person may consult, with their group and "
        "category. Readers of the process catalog get its platform section, which has no category filter.",
        parameters=[
            OpenApiParameter("q", str, description="Search workflows"),
            OpenApiParameter("category", str, description="Category key"),
        ],
        responses=OpenApiTypes.OBJECT,
    ),
    retrieve=extend_schema(
        description="A GovTIC workflow's documentation as its page shows it: purpose, inputs and outputs, "
        "activities and tasks, rules, decisions, measures, related processes, the screens where the work is "
        "done, and the organizational processes it supports.",
        responses=OpenApiTypes.OBJECT,
    ),
)
class ProcessReferenceViewSet(viewsets.GenericViewSet):
    lookup_field = "key"
    lookup_value_regex = r"[-a-zA-Z0-9_]+"

    def list(self, request):
        if not can_read_reference(request.user):
            raise PermissionDenied
        if catalog_reader(request.user):  # the page sends them to the platform section of the process list
            groups = platform_process_groups({"q": request.query_params.get("q", "")}, lifecycle="", focus="")
        else:
            groups = catalog_groups(request.user, request.query_params)[0]
        rows = [
            {
                **_ref(process),
                "description": process["description"],
                "group": _ref(group["group"]),
                "category": _ref(group["category"]),
            }
            for group in groups
            for process in group["processes"]
        ]
        return Response({"version": reference.catalog()["version"], "count": len(rows), "results": rows})

    def retrieve(self, request, key=None):
        legacy_key = None
        if legacy := reference.catalog().get("legacy_references", {}).get(key):
            # The page redirects a former composite task to the activity that documents it now.
            key, legacy_key = legacy["activity"], key
        context = detail_context(request, key, legacy_key)
        document = {
            name: value
            for name, value in context["reference_document"].items()
            if name not in {"xml", "sources"}
        }
        return Response(
            {
                **document,
                "destinations": [
                    {name: row[name] for name in ("label", "url", "enabled", "allowed")}
                    for row in context["reference_destinations"]
                ],
                "has_diagram": bool(reference.diagram(key)),
                "legacy_reference": context["legacy_reference"],
                "ancestors": [_ref(row) for row in context["ancestors"]],
                "children": [_ref(row) for row in context["children"]],
                "linked_processes": [
                    {"id": process.pk, "code": process.code, "name": process.name, "unit": str(process.unit)}
                    for process in context["linked_processes"]
                ],
                "execution_monitoring_key": context["execution_monitoring_key"],
                "counted_by_volume": context["counted_by_volume"],
            }
        )
