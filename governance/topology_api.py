"""Read API of the topology consumer x dependency matrix page, answering whoever reads the page."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, response, viewsets

from core.api import navigation_read
from governance.management_views.topology import filter_topology_matrix


def node_ref(node):
    return {"id": str(node.pk), "label": node.label, "kind": node.kind, "kind_label": node.get_kind_display()}


class TopologyMatrixViewSet(viewsets.ViewSet):
    """Rows are processes and business services, columns CIs and contracts; a cell is a transitive dependency."""

    # The page's read rule; within it, the reader's topology scope decides which nodes appear.
    permission_classes = [navigation_read("topology")]

    @extend_schema(
        parameters=[
            OpenApiParameter("consumer", str, description="Process or business service name contains"),
            OpenApiParameter("dependency", str, description="CI or contract name contains"),
            OpenApiParameter(
                "kind",
                str,
                enum=["CI", "CONTRACT"],
                many=True,
                style="form",
                explode=True,
                description="Dependency types; repeat the parameter to combine types with OR",
            ),
            OpenApiParameter("scope_unit", str, description="Optional analysis unit: all or a unit UUID"),
            OpenApiParameter("scope_mode", str, enum=["own", "subtree"]),
            OpenApiParameter("scope_content", str, enum=["all", "local", "institutional"]),
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def list(self, request, *args, **kwargs):
        matrix, _filters = filter_topology_matrix(request.user, request.query_params)
        return response.Response(
            {
                "dependencies": [node_ref(node) for node in matrix["dependencies"]],
                **{
                    key: [{**node_ref(row["node"]), "cells": row["cells"]} for row in matrix[key]]
                    for key in ("processes", "services")
                },
                "truncated": matrix["truncated"],
            }
        )

    @extend_schema(
        parameters=[
            OpenApiParameter("consumer", str),
            OpenApiParameter("dependency", str),
            OpenApiParameter("kind", str, enum=["CI", "CONTRACT"], many=True, style="form", explode=True),
        ],
        responses={200: OpenApiTypes.BINARY},
    )
    @decorators.action(detail=False, methods=["get"], url_path=r"export\.csv")
    def export(self, request):
        """The page's own CSV export: its checks and its file."""
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        from rest_framework.exceptions import PermissionDenied

        from governance.management_views.topology import build_topology_matrix_export

        try:
            return build_topology_matrix_export(
                request.user,
                request.query_params,
                getattr(request._request, "analysis_scope", None),
            )
        except DjangoPermissionDenied as exc:
            raise PermissionDenied from exc
