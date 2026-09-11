from __future__ import annotations

from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from core.identity import ImmutableIdentityModel
from core.models import TimeStampedUUIDModel


class GLPIVersion(models.TextChoices):
    V10 = "10", "GLPI 10 (API legada)"
    V11 = "11", "GLPI 11 (API v2.3)"


class SyncDirection(models.TextChoices):
    READ_ONLY = "READ_ONLY", "Somente leitura"
    BIDIRECTIONAL = "BIDIRECTIONAL", "Bidirecional"


class SyncState(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    SYNCED = "SYNCED", "Sincronizado"
    CONFLICT = "CONFLICT", "Conflito"
    ERROR = "ERROR", "Erro"


class GLPIConnection(TimeStampedUUIDModel):
    name = models.CharField(max_length=120, unique=True)
    base_url = models.URLField()
    version = models.CharField(max_length=4, choices=GLPIVersion.choices)
    api_version = models.CharField(max_length=12, default="v2.3")
    direction = models.CharField(
        max_length=20,
        choices=SyncDirection.choices,
        default=SyncDirection.READ_ONLY,
    )
    enabled = models.BooleanField(default=True)
    verify_tls = models.BooleanField(default=True)
    sync_interval_minutes = models.PositiveSmallIntegerField(default=15, validators=[MinValueValidator(1)])
    app_token = models.CharField(max_length=255, blank=True)
    user_token = models.CharField(max_length=255, blank=True)
    client_id = models.CharField(max_length=255, blank=True)
    client_secret = models.CharField(max_length=255, blank=True)
    oauth_username = models.CharField(max_length=255, blank=True)
    oauth_password = models.CharField(max_length=255, blank=True)
    access_token = models.TextField(blank=True)
    refresh_token = models.TextField(blank=True)
    token_expires_at = models.DateTimeField(null=True, blank=True)
    webhook_secret = models.CharField(max_length=255, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(sync_interval_minutes__gte=1),
                name="glpi_sync_interval_positive",
            )
        ]

    def clean(self) -> None:
        from django.core.exceptions import ValidationError

        from integrations.security import validate_configured_base_url

        validate_configured_base_url(self.base_url)

        if self.version == GLPIVersion.V10 and (not self.user_token or not self.app_token):
            raise ValidationError("GLPI 10 exige App-Token e User-Token.")
        if self.version == GLPIVersion.V11 and not all(
            [
                self.client_id,
                self.client_secret,
                self.oauth_username,
                self.oauth_password,
                self.app_token,
                self.user_token,
            ]
        ):
            raise ValidationError(
                "GLPI 11 exige OAuth2 e App-Token/User-Token para os recursos ainda "
                "disponíveis somente na API legada."
            )
        if self.version == GLPIVersion.V11 and self.api_version != "v2.3":
            raise ValidationError({"api_version": "A integração com GLPI 11 usa a API de alto nível v2.3."})

    def __str__(self) -> str:
        return self.name


class ExternalEntityType(models.TextChoices):
    CI = "CI", "Item de configuração"
    TICKET = "TICKET", "Chamado"
    CHANGE = "CHANGE", "Mudança"
    SUPPLIER = "SUPPLIER", "Fornecedor"
    CONTRACT = "CONTRACT", "Contrato"
    CONTRACT_CI = "CONTRACT_CI", "Associação contrato–CI"


class ExternalMapping(TimeStampedUUIDModel):
    connection = models.ForeignKey(GLPIConnection, on_delete=models.CASCADE, related_name="mappings")
    entity_type = models.CharField(max_length=20, choices=ExternalEntityType.choices)
    external_type = models.CharField(max_length=80, help_text="Itemtype/endpoint de origem no GLPI.")
    external_id = models.CharField(max_length=120)
    local_id = models.UUIDField(null=True, blank=True)
    state = models.CharField(max_length=12, choices=SyncState.choices, default=SyncState.PENDING)
    baseline_local = models.JSONField(default=dict, blank=True)
    baseline_external = models.JSONField(default=dict, blank=True)
    conflict = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["connection", "entity_type", "external_type", "external_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_type", "external_id"],
                name="uniq_external_mapping",
            ),
            models.UniqueConstraint(
                fields=["connection", "entity_type", "local_id"],
                condition=models.Q(local_id__isnull=False),
                name="uniq_local_mapping",
            ),
            models.UniqueConstraint(
                fields=["entity_type", "local_id"],
                condition=models.Q(local_id__isnull=False),
                name="uniq_external_local_owner",
            ),
        ]
        indexes = [models.Index(fields=["connection", "state"], name="mapping_connection_state_idx")]

    def mark_synced(self, local_payload: dict, external_payload: dict) -> None:
        self.state = SyncState.SYNCED
        self.baseline_local = local_payload
        self.baseline_external = external_payload
        self.conflict = {}
        self.last_error = ""
        self.last_synced_at = timezone.now()
        self.save()


class WebhookState(models.TextChoices):
    RECEIVED = "RECEIVED", "Recebido"
    PROCESSED = "PROCESSED", "Processado"
    FAILED = "FAILED", "Falhou"


class WebhookEvent(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True)
    connection = models.ForeignKey(GLPIConnection, on_delete=models.PROTECT, related_name="webhook_events")
    delivery_id = models.CharField(max_length=255)
    received_at = models.DateTimeField(auto_now_add=True)
    payload = models.JSONField()
    state = models.CharField(max_length=12, choices=WebhookState.choices, default=WebhookState.RECEIVED)
    processed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "delivery_id"], name="uniq_webhook_delivery")
        ]

from .release_models import (  # noqa: E402, F401
    ReleaseCallback,
    ReleaseExecution,
    ReleaseExecutor,
)
