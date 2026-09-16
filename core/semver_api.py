from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from core.semver import validate


def require_semver(data, field="semver"):
    try:
        value = serializers.CharField(required=True, max_length=80, trim_whitespace=False).run_validation(
            data.get(field, serializers.empty)
        )
    except serializers.ValidationError as exc:
        raise serializers.ValidationError({field: exc.detail}) from exc
    try:
        validate(value)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({field: exc.messages}) from exc
    return value


class SemVerSerializerMixin:
    def get_fields(self):
        fields = super().get_fields()
        names = ["semver", "draft_semver"]
        if self.Meta.model._meta.label_lower == "governance.itemversion":
            names.append("label")
        for name in names:
            field = fields.get(name)
            if field is not None and not field.read_only:
                field.trim_whitespace = False
        return fields
