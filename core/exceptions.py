from django.core.exceptions import PermissionDenied


class LifecyclePermissionDenied(PermissionDenied):
    """The record's lifecycle prevents an otherwise authorized operation."""

    denied_kind = "lifecycle"
