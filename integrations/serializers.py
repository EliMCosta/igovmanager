from copy import copy

from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from django.utils.translation import gettext
from rest_framework import serializers

from integrations.models import ExternalMapping, GLPIConnection, GLPIWebhookSubscription
from integrations.security import (
    endpoint_identity_changed,
    required_secret_fields,
    source_access_changed,
)


class ReconciliationInputSerializer(serializers.Serializer):
    choice = serializers.ChoiceField(choices=["local", "external"])
    confirmed = serializers.BooleanField(required=True)

    def validate_confirmed(self, value):
        if not value:
            raise serializers.ValidationError(gettext("Confirm the conciliation explicitly."))
        return value


class GLPIConnectionSerializer(serializers.ModelSerializer):
    secret_fields = {
        "app_token",
        "user_token",
        "client_secret",
        "oauth_password",
        "webhook_secret",
    }

    class Meta:
        model = GLPIConnection
        exclude = ["access_token", "refresh_token", "sync_lock_token", "sync_locked_until"]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "token_expires_at",
            "last_sync_at",
            "last_error",
        ]
        extra_kwargs = {
            "app_token": {"write_only": True},
            "user_token": {"write_only": True},
            "client_secret": {"write_only": True},
            "oauth_password": {"write_only": True},
            "webhook_secret": {"write_only": True},
        }

    def validate(self, attrs):
        instance = self.instance or GLPIConnection()
        endpoint_changed = bool(self.instance and endpoint_identity_changed(self.instance, attrs))
        if self.instance:
            if endpoint_changed:
                required = required_secret_fields(attrs.get("version", self.instance.version))
                if self.instance.webhook_secret:
                    required.add("webhook_secret")
                missing = sorted(key for key in required if not attrs.get(key))
                if missing:
                    raise serializers.ValidationError(
                        {
                            key: gettext(
                                "Retype this secret by changing the destination or connection policy."
                            )
                            for key in missing
                        }
                    )
                for key in self.secret_fields - required:
                    attrs.setdefault(key, "")
            else:
                for key in self.secret_fields:
                    if key in attrs and not attrs[key]:
                        attrs.pop(key)
        candidate = copy(instance)
        for key, value in attrs.items():
            setattr(candidate, key, value)
        try:
            candidate.full_clean(validate_unique=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return attrs

    def update(self, instance, validated_data):
        if source_access_changed(instance, validated_data):
            instance.access_token = ""
            instance.refresh_token = ""
            instance.token_expires_at = None
            instance.operational_synced_at = None
        return super().update(instance, validated_data)


class ExternalMappingSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalMapping
        exclude = ["reconciliation", "reconciliation_lock_token", "reconciliation_locked_until"]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "connection",
            "entity_type",
            "external_type",
            "external_id",
            "local_id",
            "state",
            "baseline_local",
            "baseline_external",
            "conflict",
            "last_error",
            "last_synced_at",
        ]


class GLPIWebhookSubscriptionSerializer(serializers.ModelSerializer):
    webhook_url = serializers.SerializerMethodField()

    def get_webhook_url(self, obj) -> str:
        return reverse("integrations:glpi-subscription-webhook", args=[obj.connection_id, obj.pk])

    class Meta:
        model = GLPIWebhookSubscription
        fields = ["id", "connection", "item_type", "enabled", "webhook_url"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        if self.instance and any(
            attrs.get(field, getattr(self.instance, field)) != getattr(self.instance, field)
            for field in ("connection", "item_type")
        ):
            raise serializers.ValidationError("Subscription connection and item type are immutable.")
        return attrs


class WebhookProvisioningSerializer(GLPIWebhookSubscriptionSerializer):
    secret = serializers.CharField(read_only=True)

    class Meta(GLPIWebhookSubscriptionSerializer.Meta):
        fields = [*GLPIWebhookSubscriptionSerializer.Meta.fields, "secret"]


class WebhookSecretSerializer(serializers.Serializer):
    secret = serializers.CharField(read_only=True)
