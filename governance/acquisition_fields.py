"""Monetary storage with currency validation performed by the owning record."""

from django.db import models

from core.fields import MoneyField
from core.localization import validate_money


class AcquisitionMoneyField(MoneyField):
    """Reuse monetary forms/storage without assuming the installation currency."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._validators = [validator for validator in self._validators if validator is not validate_money]

    def get_db_prep_save(self, value, connection):
        return models.DecimalField.get_db_prep_save(self, value, connection)
