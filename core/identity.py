from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import pre_save
from django.utils.translation import gettext


def validate_identifiers(instance):
    for name, original in instance.__dict__.get("_original_identifiers", {}).items():
        field = instance._meta.get_field(name)
        if field.to_python(getattr(instance, name)) != field.to_python(original):
            raise ValidationError({name: gettext("The identifier of an existing record is unchangeable.")})


def remember_identifier(instance, name):
    state = instance.__dict__.get("_state")
    if state is not None and not state.adding and name in instance.__dict__:
        originals = instance.__dict__.setdefault("_original_identifiers", {})
        originals.setdefault(name, instance.__dict__[name])


class ImmutableIdentityModel(models.Model):
    """Preserve persisted identifiers, including instances returned by bulk_create()."""

    class Meta:
        abstract = True

    def __setattr__(self, name, value):
        if name in {self._meta.pk.attname, "id"}:
            remember_identifier(self, name)
        super().__setattr__(name, value)

    def save_base(self, *args, **kwargs):
        validate_identifiers(self)
        return super().save_base(*args, **kwargs)


class PreservedIdentifierAttribute(DeferredAttribute):
    """Track identifiers on Django-owned models that cannot inherit our base model."""

    def __set__(self, instance, value):
        remember_identifier(instance, self.field.attname)
        instance.__dict__[self.field.attname] = value


def validate_framework_identifiers(sender, instance, **kwargs):
    validate_identifiers(instance)


def protect_framework_identifiers(apps):
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or issubclass(model, ImmutableIdentityModel):
            continue
        field = model._meta.pk
        setattr(model, field.attname, PreservedIdentifierAttribute(field))
        pre_save.connect(
            validate_framework_identifiers,
            sender=model,
            dispatch_uid=f"immutable_identifiers:{model._meta.label_lower}",
        )
