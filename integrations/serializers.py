from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from integrations.models import ExternalMapping, GLPIConnection


class GLPIConnectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = GLPIConnection
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "access_token",
            "refresh_token",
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
        for key, value in attrs.items():
            setattr(instance, key, value)
        try:
            instance.full_clean(validate_unique=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return attrs


class ExternalMappingSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalMapping
        fields = "__all__"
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
