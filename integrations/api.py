from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import decorators, permissions, response, status, viewsets

from core.models import CapabilityCode
from core.permissions import has_action_capability
from integrations.models import ExternalMapping, GLPIConnection
from integrations.serializers import (
    ExternalMappingSerializer,
    GLPIConnectionSerializer,
    ReconciliationInputSerializer,
)
from integrations.services import request_connection_sync, request_mapping_reconciliation, test_connection


class AdminIntegrationPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        operation = getattr(view, "action", "")
        if getattr(view, "requires_synced_data_permission", False):
            if operation == "reconcile":
                return has_action_capability(
                    request.user,
                    CapabilityCode.SYNCED_DATA_MANAGE,
                    "execute",
                    unit_id="",
                )
            return has_action_capability(
                request.user,
                CapabilityCode.SYNCED_DATA_VIEW,
                "read",
                unit_id="",
            )
        if operation in {"sync", "test", "reconcile"}:
            return has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                "execute",
                unit_id="",
            )
        if request.method in permissions.SAFE_METHODS:
            return has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
                "read",
                unit_id="",
            ) or has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                "read",
                unit_id="",
            )
        action = (
            "create" if request.method == "POST" else "delete" if request.method == "DELETE" else "update"
        )
        return has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
            action,
            unit_id="",
        )


class GLPIConnectionViewSet(viewsets.ModelViewSet):
    queryset = GLPIConnection.objects.all()
    serializer_class = GLPIConnectionSerializer
    permission_classes = [AdminIntegrationPermission]

    @decorators.action(detail=True, methods=["post"])
    def sync(self, request, pk=None):
        connection = self.get_object()
        try:
            job = request_connection_sync(connection, request_id=request.request_id)
        except ValidationError as exc:
            return response.Response({"detail": exc.messages[0]}, status=status.HTTP_409_CONFLICT)
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)

    @decorators.action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        connection = self.get_object()
        try:
            test_connection(connection, actor=request.user)
        except ValidationError as exc:
            return response.Response({"detail": exc.messages[0]}, status=status.HTTP_400_BAD_REQUEST)
        return response.Response({"connected": True})


class ExternalMappingViewSet(viewsets.ReadOnlyModelViewSet):
    requires_synced_data_permission = True
    queryset = ExternalMapping.objects.select_related("connection")
    serializer_class = ExternalMappingSerializer
    permission_classes = [AdminIntegrationPermission]

    @extend_schema(request=ReconciliationInputSerializer)
    @decorators.action(detail=True, methods=["post"])
    def reconcile(self, request, pk=None):
        if not has_action_capability(
            request.user,
            CapabilityCode.SYNCED_DATA_MANAGE,
            "execute",
            unit_id="",
        ):
            return response.Response({"detail": gettext("No permission.")}, status=status.HTTP_403_FORBIDDEN)
        mapping = self.get_object()
        payload = ReconciliationInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        choice = payload.validated_data["choice"]
        try:
            job = request_mapping_reconciliation(mapping, choice=choice)
        except ValidationError as exc:
            return response.Response(
                {"detail": exc.messages[0]},
                status=(
                    status.HTTP_400_BAD_REQUEST if exc.code == "invalid_choice" else status.HTTP_409_CONFLICT
                ),
            )
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)
