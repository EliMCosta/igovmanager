from decimal import Decimal

from babel.numbers import NumberFormatError, parse_decimal
from django import forms
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import get_language

from core.localization import money_quantum, validate_money


class MoneyFormField(forms.DecimalField):
    def prepare_value(self, value):
        # Stored with four places; show the currency's own (220000,00, not 220000,0000).
        if isinstance(value, Decimal) and value.is_finite():
            quantum = money_quantum()
            if value == value.quantize(quantum):
                value = value.quantize(quantum)
        return super().prepare_value(value)

    def to_python(self, value):
        if isinstance(value, str) and value.strip():
            try:
                value = parse_decimal(
                    value.strip(), locale=(get_language() or "en").replace("-", "_"), strict=True
                )
            # Babel re-formats in the 28-digit decimal context: oversized amounts raise InvalidOperation.
            except (NumberFormatError, ArithmeticError) as exc:
                raise ValidationError(self.error_messages["invalid"], code="invalid") from exc
        return super().to_python(value)


class MoneyField(models.DecimalField):
    """A monetary amount in the installation's configured currency."""

    def __init__(self, *args, **kwargs):
        validators = list(kwargs.pop("validators", ()))
        if validate_money not in validators:
            validators.append(validate_money)
        super().__init__(*args, validators=validators, **kwargs)

    def get_db_prep_save(self, value, connection):
        if value is not None and not hasattr(value, "as_sql"):
            validate_money(value)
        return super().get_db_prep_save(value, connection)

    def formfield(self, **kwargs):
        return super().formfield(form_class=MoneyFormField, localize=True, **kwargs)
