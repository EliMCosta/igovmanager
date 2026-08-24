from rest_framework import decorators, permissions, response, status, viewsets

from core.models import BackgroundJob, CapabilityCode
from core.permissions import has_role
from integrations.glpi import client_for, close_client
from integrations.models import ExternalMapping, GLPIConnection, SyncDirection, SyncState
from integrations.serializers import ExternalMappingSerializer, GLPIConnectionSerializer
from integrations.sync import SYNC_RESOURCES


class AdminIntegrationPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return has_role(
                request.user,
                CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
                CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                unit_id="",
            )
        return has_role(request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, unit_id="")


class GLPIConnectionViewSet(viewsets.ModelViewSet):
    queryset = GLPIConnection.objects.all()
    serializer_class = GLPIConnectionSerializer
    permission_classes = [AdminIntegrationPermission]

    @decorators.action(detail=True, methods=["post"])
    def sync(self, request, pk=None):
        connection = self.get_object()
        if not connection.enabled:
            return response.Response(
                {"detail": "A conexão está desabilitada."},
                status=status.HTTP_409_CONFLICT,
            )
        job, _ = BackgroundJob.enqueue(
            "glpi.sync_connection",
            {"connection_id": str(connection.pk)},
            unique_key=f"glpi-api:{connection.pk}:{request.request_id}",
            priority=20,
        )
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)

    @decorators.action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        connection = self.get_object()
        client = client_for(connection)
        try:
            client.list(SYNC_RESOURCES[0][1], start=0, limit=1)
        except Exception as exc:
            connection.last_error = str(exc)[:8000]
            connection.save(update_fields=["last_error", "updated_at"])
            return response.Response(
                {"detail": "Não foi possível autenticar ou consultar o GLPI."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        finally:
            close_client(client)
        connection.last_error = ""
        connection.save(update_fields=["last_error", "updated_at"])
        return response.Response({"connected": True})


class ExternalMappingViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ExternalMapping.objects.select_related("connection")
    serializer_class = ExternalMappingSerializer
    permission_classes = [AdminIntegrationPermission]

    @decorators.action(detail=True, methods=["post"])
    def reconcile(self, request, pk=None):
        if not has_role(
            request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, unit_id=""
        ):
            return response.Response({"detail": "Sem permissão."}, status=status.HTTP_403_FORBIDDEN)
        mapping = self.get_object()
        choice = request.data.get("choice")
        confirmed = request.data.get("confirmed") in {True, "true", "True", "1"}
        if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
            return response.Response(
                {"detail": "Informe local ou external para um mapeamento em conflito."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not confirmed:
            return response.Response(
                {"detail": "Confirme explicitamente a conciliação."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if choice == "local" and mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
            return response.Response(
                {"detail": "Conexões somente leitura não podem enviar dados ao GLPI."},
                status=status.HTTP_409_CONFLICT,
            )
        job, _ = BackgroundJob.enqueue(
            "glpi.reconcile_mapping",
            {"mapping_id": str(mapping.pk), "choice": choice},
            unique_key=f"glpi-reconcile:{mapping.pk}:{mapping.updated_at.isoformat()}:{choice}",
            priority=15,
        )
        return response.Response({"job_id": job.pk}, status=status.HTTP_202_ACCEPTED)
