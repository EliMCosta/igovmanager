"""Authenticated encryption for recoverable application credentials."""

from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models

PREFIX = "v1:"


@lru_cache(maxsize=4)
def _build_key_ring(keys: tuple[str, ...]) -> MultiFernet:
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in keys])
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ImproperlyConfigured("Invalid credential encryption key ring") from exc


def key_ring():
    keys = settings.CREDENTIAL_ENCRYPTION_KEYS
    if not keys:
        raise ImproperlyConfigured("CREDENTIAL_ENCRYPTION_KEYS is required")
    return _build_key_ring(tuple(keys))


def encrypt(value: str) -> str:
    return PREFIX + key_ring().encrypt(value.encode()).decode("ascii") if value else ""


def decrypt(value: str) -> str:
    if not value:
        return ""
    try:
        if not value.startswith(PREFIX):
            raise InvalidToken
        return key_ring().decrypt(value[len(PREFIX) :].encode("ascii")).decode()
    except (InvalidToken, UnicodeError) as exc:
        raise ImproperlyConfigured("Credential ciphertext could not be authenticated") from exc


class EncryptedTextField(models.TextField):
    """Keep plaintext in Python; authenticate every database read and encrypt every write."""

    def from_db_value(self, value, expression, connection):
        return decrypt(value) if value is not None else None

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value) if value is not None else None
