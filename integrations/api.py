from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import decorators, permissions, response, serializers, status, viewsets

from core.models import AuditEvent, CapabilityCode
from core.permissions import has_action_capability
from integrations.models import ExternalMapping, GLPIConnection, GLPIWebhookSubscription, webhook_secret
from integrations.serializers import (
    ExternalMappingSerializer,
    GLPIConnectionSerializer,
    GLPIWebhookSubscriptionSerializer,
    ReconciliationInputSerializer,
    WebhookProvisioningSerializer,
    WebhookSecretSerializer,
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
        if operation == "rotate":
            return has_action_capability(
                request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "update", unit_id=""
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

    def perform_update(self, serializer):
        with transaction.atomic():
            AuditEvent.lock_trail()
            locked = GLPIConnection.objects.select_for_update().get(pk=serializer.instance.pk)
            revalidated = self.get_serializer(locked, data=serializer.initial_data, partial=serializer.partial)
            revalidated.is_valid(raise_exception=True)
            serializer.instance = revalidated.save()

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


class GLPIWebhookSubscriptionViewSet(viewsets.ModelViewSet):
    queryset = GLPIWebhookSubscription.objects.select_related("connection").order_by(
        "connection_id", "item_type"
    )
    serializer_class = GLPIWebhookSubscriptionSerializer
    permission_classes = [AdminIntegrationPermission]

    @extend_schema(request=GLPIWebhookSubscriptionSerializer, responses={201: WebhookProvisioningSerializer})
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        connection = serializer.validated_data["connection"]
        try:
            with transaction.atomic():
                AuditEvent.lock_trail()
                GLPIConnection.objects.select_for_update().get(pk=connection.pk)
                item = serializer.save()
                AuditEvent.append(
                    action="GLPI_WEBHOOK_SUBSCRIPTION_CREATED",
                    actor=request.user,
                    source="API",
                    object_type=item._meta.label_lower,
                    object_id=str(item.pk),
                    metadata={"connection": str(connection.pk), "item_type": item.item_type},
                )
        except IntegrityError as exc:
            raise serializers.ValidationError(
                {"item_type": gettext("A subscription already exists for this item type.")}
            ) from exc
        return response.Response(
            {**self.get_serializer(item).data, "secret": item.secret},
            status=201,
            headers={"Cache-Control": "private, no-store"},
        )

    @extend_schema(request=None, responses=WebhookSecretSerializer)
    @decorators.action(detail=True, methods=["post"])
    def rotate(self, request, pk=None):
        with transaction.atomic():
            AuditEvent.lock_trail()
            item = GLPIWebhookSubscription.objects.select_for_update().get(pk=self.get_object().pk)
            item.secret = webhook_secret()
            item.save(update_fields=["secret", "updated_at"])
            AuditEvent.append(
                action="GLPI_WEBHOOK_SECRET_ROTATED",
                actor=request.user,
                source="API",
                object_type=item._meta.label_lower,
                object_id=str(item.pk),
                metadata={"connection": str(item.connection_id), "item_type": item.item_type},
            )
        return response.Response({"secret": item.secret}, headers={"Cache-Control": "private, no-store"})
