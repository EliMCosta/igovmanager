from __future__ import annotations

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.encryption import EncryptedTextField
from core.identity import ImmutableIdentityModel
from core.models import TimeStampedUUIDModel
from integrations.identifiers import ExternalNumber


class GLPIVersion(models.TextChoices):
    V10 = "10", gettext_lazy("GLPI 10 (legacy API)")
    V11 = "11", gettext_lazy("GLPI 11 (API v2.3)")


class SyncDirection(models.TextChoices):
    READ_ONLY = "READ_ONLY", gettext_lazy("Read only")
    BIDIRECTIONAL = "BIDIRECTIONAL", gettext_lazy("Bidirectional")


class SyncState(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    SYNCED = "SYNCED", gettext_lazy("Synced")
    CONFLICT = "CONFLICT", gettext_lazy("Conflict")
    ERROR = "ERROR", gettext_lazy("Error")


class GLPIConnection(TimeStampedUUIDModel):
    operational_unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Operational projection unit"),
    )
    operational_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Operational projection owner"),
    )
    name = models.CharField(max_length=120, unique=True, verbose_name=gettext_lazy("Name"))
    base_url = models.URLField(verbose_name=gettext_lazy("GLPI base address"))
    # No default: the issuing country is a deployment choice. Rows created before keep "BR".
    supplier_tax_country = models.CharField(max_length=2, verbose_name=gettext_lazy("Supplier tax country"))
    version = models.CharField(
        max_length=4, choices=GLPIVersion.choices, verbose_name=gettext_lazy("GLPI version")
    )
    api_version = models.CharField(max_length=12, default="v2.3", verbose_name=gettext_lazy("API version"))
    direction = models.CharField(
        max_length=20,
        choices=SyncDirection.choices,
        default=SyncDirection.READ_ONLY,
        verbose_name=gettext_lazy("Target direction"),
    )
    enabled = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    verify_tls = models.BooleanField(default=True, verbose_name=gettext_lazy("Validate TLS certificate"))
    sync_interval_minutes = models.PositiveSmallIntegerField(
        default=15,
        validators=[MinValueValidator(1)],
        verbose_name=gettext_lazy("Synchronization interval (minutes)"),
    )
    app_token = EncryptedTextField(max_length=255, blank=True, verbose_name=gettext_lazy("Application token"))
    user_token = EncryptedTextField(max_length=255, blank=True, verbose_name=gettext_lazy("User token"))
    client_id = models.CharField(
        max_length=255, blank=True, verbose_name=gettext_lazy("OAuth client identifier")
    )
    client_secret = EncryptedTextField(
        max_length=255, blank=True, verbose_name=gettext_lazy("OAuth customer secret")
    )
    oauth_username = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("OAuth user"))
    oauth_password = EncryptedTextField(
        max_length=255, blank=True, verbose_name=gettext_lazy("Password OAuth")
    )
    access_token = EncryptedTextField(blank=True, verbose_name=gettext_lazy("Access token"))
    refresh_token = EncryptedTextField(blank=True, verbose_name=gettext_lazy("Refresh token"))
    token_expires_at = models.DateTimeField(
        null=True, blank=True, verbose_name=gettext_lazy("Token expires at")
    )
    webhook_secret = EncryptedTextField(
        max_length=255, blank=True, verbose_name=gettext_lazy("Webhook secret")
    )
    last_sync_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Last sync at"))
    # Start of the last run that read every operational type completely; the incremental watermark.
    operational_synced_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True, verbose_name=gettext_lazy("Last error"))
    # Transactional lease replacing PostgreSQL session advisory locks (PgBouncer-safe).
    sync_lock_token = models.CharField(max_length=64, blank=True, default="", editable=False)
    sync_locked_until = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = gettext_lazy("Glpi connection")
        verbose_name_plural = gettext_lazy("Glpi connections")
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(sync_interval_minutes__gte=1),
                name="glpi_sync_interval_positive",
            )
        ]

    def clean(self) -> None:
        from django.core.exceptions import ValidationError

        if bool(self.operational_unit_id) != bool(self.operational_owner_id):
            raise ValidationError(gettext("Operational integration requires both a unit and an owner."))
        if self.operational_owner_id:
            from core.models import CapabilityCode
            from core.permissions import has_action_capability

            if not self.operational_owner.is_active or not has_action_capability(
                self.operational_owner,
                CapabilityCode.SERVICES_MANAGE,
                "create",
                unit_id=str(self.operational_unit_id),
            ):
                raise ValidationError(
                    gettext(
                        "The operational owner must have service management permission in the selected unit."
                    )
                )

        if not self.verify_tls:
            raise ValidationError({"verify_tls": gettext("TLS certificate verification cannot be disabled.")})
        from integrations.security import validate_configured_base_url

        validate_configured_base_url(self.base_url)
        from core.localization import validate_tax_identity

        validate_tax_identity("", self.supplier_tax_country, country_field="supplier_tax_country")

        if self.version == GLPIVersion.V10 and (not self.user_token or not self.app_token):
            raise ValidationError(gettext("GLPI 10 requires App-Token and User-Token."))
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
                gettext(
                    "GLPI 11 requires OAuth2 and App-Token/User-Token for the features still available only in the legacy API."
                )
            )
        if self.version == GLPIVersion.V11 and self.api_version != "v2.3":
            raise ValidationError(
                {"api_version": gettext("GLPI 11 integration uses the high level v2.3 API.")}
            )

    def __str__(self) -> str:
        return self.name


class ExternalEntityType(models.TextChoices):
    PROBLEM = "PROBLEM", gettext_lazy("Problem")
    CI = "CI", gettext_lazy("Configuration item")
    TICKET = "TICKET", gettext_lazy("Ticket")
    CHANGE = "CHANGE", gettext_lazy("Change")
    SUPPLIER = "SUPPLIER", gettext_lazy("Supplier")


class ExternalMapping(TimeStampedUUIDModel):
    connection = models.ForeignKey(
        GLPIConnection,
        on_delete=models.CASCADE,
        related_name="mappings",
        verbose_name=gettext_lazy("Connection"),
    )
    entity_type = models.CharField(
        max_length=20, choices=ExternalEntityType.choices, verbose_name=gettext_lazy("Entity type")
    )
    external_type = models.CharField(
        max_length=80,
        help_text=gettext_lazy("Itemtype/endpoint of origin in GLPI."),
        verbose_name=gettext_lazy("External type"),
    )
    external_id = models.CharField(max_length=120, verbose_name=gettext_lazy("External id"))
    local_id = models.UUIDField(null=True, blank=True, verbose_name=gettext_lazy("Local id"))
    state = models.CharField(
        max_length=12,
        choices=SyncState.choices,
        default=SyncState.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    baseline_local = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Baseline local"))
    baseline_external = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Baseline external")
    )
    conflict = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Conflict"))
    # Durable decision/readback state; deliberately absent from public serializers.
    reconciliation = models.JSONField(default=dict, db_default={}, blank=True, editable=False)
    # Transactional lease replacing PostgreSQL session advisory locks (PgBouncer-safe).
    reconciliation_lock_token = models.CharField(max_length=64, blank=True, default="", editable=False)
    reconciliation_locked_until = models.DateTimeField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True, verbose_name=gettext_lazy("Last error"))
    last_synced_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Last synced at"))

    class Meta:
        verbose_name = gettext_lazy("External mapping")
        verbose_name_plural = gettext_lazy("External mappings")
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
        indexes = [
            models.Index(fields=["connection", "state"], name="mapping_connection_state_idx"),
            models.Index("connection", "external_type", ExternalNumber(), name="glpi_mapping_number_idx"),
        ]

    def mark_synced(self, local_payload: dict, external_payload: dict) -> None:
        self.state = SyncState.SYNCED
        self.baseline_local = local_payload
        self.baseline_external = external_payload
        self.conflict = {}
        self.last_error = ""
        self.last_synced_at = timezone.now()
        self.save(
            update_fields=[
                "state",
                "baseline_local",
                "baseline_external",
                "conflict",
                "reconciliation",
                "last_error",
                "last_synced_at",
                "updated_at",
            ]
        )


def webhook_secret():
    import secrets

    return secrets.token_urlsafe(48)


class GLPIWebhookSubscription(TimeStampedUUIDModel):
    connection = models.ForeignKey(
        GLPIConnection, on_delete=models.CASCADE, related_name="webhook_subscriptions"
    )
    item_type = models.CharField(
        max_length=80,
        choices=[
            (value, value)
            for value in (
                "Computer",
                "NetworkEquipment",
                "Appliance",
                "Software",
                "Supplier",
                "Ticket",
                "Change",
                "Problem",
            )
        ],
    )
    secret = EncryptedTextField(default=webhook_secret, editable=False)
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["connection", "item_type"], name="unique_glpi_subscription_type")
        ]


class WebhookState(models.TextChoices):
    RECEIVED = "RECEIVED", gettext_lazy("Received")
    PROCESSED = "PROCESSED", gettext_lazy("Processed")
    FAILED = "FAILED", gettext_lazy("Failed")


class WebhookEvent(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    connection = models.ForeignKey(
        GLPIConnection,
        on_delete=models.PROTECT,
        related_name="webhook_events",
        verbose_name=gettext_lazy("Connection"),
    )
    delivery_id = models.CharField(max_length=255, verbose_name=gettext_lazy("Delivery id"))
    received_at = models.DateTimeField(auto_now_add=True, verbose_name=gettext_lazy("Received at"))
    payload = models.JSONField(verbose_name=gettext_lazy("Payload"))
    state = models.CharField(
        max_length=12,
        choices=WebhookState.choices,
        default=WebhookState.RECEIVED,
        verbose_name=gettext_lazy("Status"),
    )
    processed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Processed at"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))

    class Meta:
        verbose_name = gettext_lazy("Webhook event")
        verbose_name_plural = gettext_lazy("Webhook events")
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "delivery_id"], name="uniq_webhook_delivery")
        ]


from .operational_models import (  # noqa: E402, F401
    OperationalRecord,
    OperationalReferral,
    OperationalRule,
    OperationalUpdate,
)
from .release_models import (  # noqa: E402, F401
    ReleaseCallback,
    ReleaseExecution,
    ReleaseExecutor,
)
