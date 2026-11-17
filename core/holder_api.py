"""API side of assignments to a position or a role (core.holders) and of record visibility (core.visibility).

``<field>_holder`` reads as {"value", "label"} and is written as "position:<uuid>" or "role:<code>:<unit uuid>";
writing the person field instead clears it. Services get the picked person or Holder as ``<field>``.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .holder_forms import holder_value, parse_holder
from .holders import resolved_user_id
from .models import Holder


@extend_schema_field(
    {
        "type": "object",
        "nullable": True,
        "properties": {"value": {"type": "string"}, "label": {"type": "string", "readOnly": True}},
        "description": 'Written as "position:<uuid>" or "role:<code>:<unit uuid>".',
    }
)
class HolderField(serializers.Field):
    def __init__(self, *, roles=True, **kwargs):
        self.roles = roles
        kwargs.setdefault("help_text", '"position:<uuid>" or "role:<code>:<unit uuid>"')
        super().__init__(**kwargs)

    def to_representation(self, value):
        return {"value": holder_value(value), "label": str(value)} if value else None

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = data.get("value", "")
        try:
            return parse_holder(data, roles=self.roles)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class HolderSerializerMixin:
    """Adds ``<name>_holder`` beside each person field in ``holder_fields``; positions only for the names in
    ``holder_without_roles``. A field in ``holder_required`` (or required on the model serializer) needs a
    person or a holder on create and can't be cleared."""

    holder_fields: tuple = ()
    holder_without_roles: tuple = ()
    holder_required: tuple = ()

    def get_fields(self):
        fields = super().get_fields()
        self._required_holders = set()
        for name in self.holder_fields:
            if name not in fields or fields[name].read_only:
                continue
            if fields[name].required or name in self.holder_required:
                self._required_holders.add(name)
            fields[name].required = False
            fields[name].allow_null = True
            fields[f"{name}_holder"] = HolderField(
                required=False,
                allow_null=True,
                roles=name not in self.holder_without_roles,
            )
        return fields

    def validate(self, attrs):
        # Swapped first: the validators after this one see the picked person or Holder as ``name``.
        required = getattr(self, "_required_holders", ())
        for name in self.holder_fields:
            key = f"{name}_holder"
            cleared = key in attrs and attrs[key] is None
            holder = attrs.pop(key, None)
            if holder is not None:
                attrs[name] = holder
            elif cleared and name not in attrs:
                attrs[name] = None  # {"<name>_holder": null} clears the assignment
            if name in required and (
                (self.instance is None and not attrs.get(name)) or (name in attrs and attrs[name] is None)
            ):
                raise serializers.ValidationError(
                    {name: serializers.Field.default_error_messages["required"]}
                )
        return super().validate(attrs)

    def _assignee_fields(self, validated_data):
        for name in self.holder_fields:
            if name not in validated_data:
                continue
            value = validated_data[name]
            holder = value if isinstance(value, Holder) else None
            validated_data[f"{name}_holder"] = holder
            if holder is not None:
                person = resolved_user_id(holder)
                validated_data[name] = get_user_model().objects.filter(pk=person).first() if person else None
        return validated_data

    def create(self, validated_data):
        return super().create(self._assignee_fields(validated_data))

    def update(self, instance, validated_data):
        return super().update(instance, self._assignee_fields(validated_data))


class HolderListField(serializers.ListField):
    child = HolderField()

    def get_attribute(self, instance):
        manager = getattr(instance, self.source, None)
        return list(manager.all()) if getattr(instance, "pk", None) and manager is not None else []


class VisibilitySerializerMixin(serializers.Serializer):
    """``visibility``, ``visible_units``, ``team_users`` come from the model; ``team_holders`` takes the
    same strings as ``HolderField``."""

    team_holders = HolderListField(required=False)

    def validate(self, attrs):
        from .visibility import visibility_problem

        attrs = super().validate(attrs)
        visibility = attrs.get("visibility", getattr(self.instance, "visibility", None))
        units = attrs.get("visible_units")
        if units is None and self.instance is not None:
            units = list(self.instance.visible_units.all())
        if problem := visibility_problem(visibility, units):
            raise serializers.ValidationError(problem)
        return attrs


def set_value(instance, field: str, value) -> None:
    """``setattr`` that understands assignment fields: a Holder or a person (clearing any holder)."""
    if isinstance(value, Holder) or hasattr(type(instance), f"{field}_holder"):
        from .holders import set_assignee

        set_assignee(instance, field, value)
    else:
        setattr(instance, field, value)
