from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.core.exceptions import ValidationError
from django.db import connections
from django.db.models.signals import m2m_changed, post_delete, post_migrate, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils.translation import gettext

from .access_control import ensure_access_catalog
from .audit import audit_actor_id, audit_request_id, audit_source, serialize_instance
from .mfa import apply_deferred_totp_verification
from .models import (
    CONFIGURATION_CAPABILITIES,
    AccessRole,
    AuditEvent,
    AuthenticationThrottle,
    BackgroundJob,
    Capability,
    Notification,
    OrganizationUnit,
    Position,
    Role,
    TotpCredential,
    TotpEnrollmentAuthorization,
    UserIdentity,
)


@receiver(post_save, sender=get_user_model())
def ensure_user_identity_metadata(sender, instance, created=False, raw=False, **kwargs):
    if created and not raw:
        UserIdentity.objects.get_or_create(user=instance)


@receiver(pre_save, sender=get_user_model())
def note_activation_change(sender, instance, raw=False, update_fields=None, **kwargs):
    # A login saves last_login only: no change of who answers, so no rescan of the held assignments.
    instance._activation_changed = (
        not raw
        and instance.pk is not None
        and (update_fields is None or "is_active" in update_fields)
        and sender.objects.filter(pk=instance.pk).exclude(is_active=instance.is_active).exists()
    )


@receiver(post_save, sender=get_user_model())
def resync_held_assignments(sender, instance, created=False, raw=False, **kwargs):
    """An occupant (de)activated changes who answers for their position's assignments."""
    if (
        not created
        and not raw
        and getattr(instance, "_activation_changed", False)
        and Position.objects.filter(occupant=instance).exists()
    ):
        from .holders import resync_positions

        resync_positions()


@receiver(pre_save, sender=OrganizationUnit)
def note_unit_move(sender, instance, raw=False, **kwargs):
    instance._parent_moved = (
        not raw
        and instance.pk is not None
        and sender.objects.filter(pk=instance.pk).exclude(parent_id=instance.parent_id).exists()
    )


@receiver(post_save, sender=OrganizationUnit)
def resync_after_unit_move(sender, instance, created=False, raw=False, **kwargs):
    """A unit moved changes the line a vacant seat passes up."""
    if not created and not raw and getattr(instance, "_parent_moved", False):
        from .holders import resync_positions

        resync_positions()


@receiver(post_migrate)
def restore_immutable_access_catalog(sender, app_config, using="default", **kwargs):
    if (
        app_config.label == "core"
        and Capability._meta.db_table in connections[using].introspection.table_names()
    ):
        ensure_access_catalog()


@receiver(m2m_changed, sender=AccessRole.capabilities.through)
def validate_role_capabilities(sender, instance, action, reverse, pk_set, **kwargs):
    if action in {"pre_add", "pre_remove", "pre_clear"} and not reverse:
        from .sod import lock_access_changes

        lock_access_changes()
    if action == "pre_add" and not reverse and instance.pk == Role.ADMIN and pk_set:
        invalid = {
            value
            for value in pk_set
            if value not in CONFIGURATION_CAPABILITIES and not str(value).startswith("settings.")
        }
        if invalid:
            raise ValidationError(
                gettext("The administrator role can only contain configuration permissions.")
            )
    if action in {"pre_add", "pre_remove"} and not reverse and pk_set:
        # ModelForms and serializers validate the final set as well, but the
        # relation is public and is frequently changed directly by imports or
        # administration scripts.  Enforce the read prerequisite at that
        # boundary too, including when a read capability is removed.
        from .permissions import missing_read_capabilities, missing_read_message

        current = set(instance.capabilities.values_list("code", flat=True))
        values = {str(value) for value in pk_set}
        if action == "pre_add":
            current.update(values)
        else:
            current.difference_update(values)
        missing = missing_read_capabilities(current)
        if missing:
            raise ValidationError(missing_read_message(missing))


def _request_metadata(request) -> dict[str, str]:
    if request is None:
        return {}
    from .auth_throttle import client_address

    address = client_address(request)
    return {
        "path": request.path[:500],
        "remote_address": "" if address == "unknown" else address[:64],
    }


@receiver(user_logged_in)
def audit_login(sender, request, user, **kwargs) -> None:
    import logging

    from .security_events import security_event
    from .sessions import start_session

    start_session(request)
    apply_deferred_totp_verification(request, user)
    security_event(
        "AUTH_LOGIN",
        request=request,
        reason="login_succeeded",
        status=200,
        actor=user,
        level=logging.INFO,
    )
    AuditEvent.append(
        action="AUTH_LOGIN",
        object_type="auth.user",
        object_id=str(user.pk),
        actor=user,
        source="API" if request and request.path.startswith("/api/") else "WEB",
        request_id=getattr(request, "request_id", None),
        metadata=_request_metadata(request),
    )


@receiver(user_logged_out)
def audit_logout(sender, request, user, **kwargs) -> None:
    import logging

    from .security_events import security_event

    authenticated_user = user if user and getattr(user, "is_authenticated", False) else None
    security_event(
        "AUTH_LOGOUT",
        request=request,
        reason="logout",
        status=200,
        actor=authenticated_user,
        level=logging.INFO,
    )
    AuditEvent.append(
        action="AUTH_LOGOUT",
        object_type="auth.user",
        object_id=str(authenticated_user.pk) if authenticated_user else "",
        actor=authenticated_user,
        source="API" if request and request.path.startswith("/api/") else "WEB",
        request_id=getattr(request, "request_id", None),
        metadata=_request_metadata(request),
    )


@receiver(user_login_failed)
def audit_login_failure(sender, credentials, request, **kwargs) -> None:
    from .security_events import security_event

    username = str(credentials.get("username") or credentials.get("email") or "")[:150]
    security_event("AUTH_LOGIN_FAILED", request=request, reason="invalid_credentials", status=401)
    AuditEvent.append(
        action="AUTH_LOGIN_FAILED",
        object_type="auth.user",
        # object_id is varchar(64); the whole typed name stays in metadata.
        object_id=username[:64],
        source="API" if request and request.path.startswith("/api/") else "WEB",
        request_id=getattr(request, "request_id", None),
        metadata={**_request_metadata(request), "username": username},
    )


def should_audit(instance) -> bool:
    if type(instance).__module__ == "__fake__":  # historical models inside migrations
        return False
    if isinstance(
        instance,
        (
            AuditEvent,
            AuthenticationThrottle,
            BackgroundJob,
            Notification,
            TotpCredential,
            TotpEnrollmentAuthorization,
        ),
    ):
        return False
    # Catalog source rows and reconciliation compatibility rows are audited in atomic
    # import/reconciliation batches rather than hundreds of thousands of per-row events.
    if instance._meta.label_lower in {
        "governance.acquisitioncatalogitem",
        "governance.acquisitionclassification",
        "governance.acquisitioncompatibility",
    }:
        return False
    # Process monitoring projections cite the audit event they derive from.
    if instance._meta.label_lower in {
        "governance.processdefinition",
        "governance.processexecution",
        "governance.activityoccurrence",
        "governance.processevent",
        "governance.operationalevent",
        # Engine tokens: the instance and its incidents carry the audited history.
        "governance.processtoken",
        "governance.processsubscription",
    }:
        return False
    if instance._meta.model_name in {"topologyreachability", "importrow", "globalsearchentry"}:
        return False
    if instance._meta.app_label == "compliance" and instance._meta.model_name.startswith("scf"):
        return False
    if instance._meta.app_label == "auth":
        return instance._meta.model_name in {
            "user",
            "group",
            "user_groups",
            "user_user_permissions",
            "group_permissions",
        }
    return instance._meta.app_label in {
        "core",
        "governance",
        "compliance",
        "integrations",
        "work",
    }


@receiver(pre_save)
def capture_before(sender, instance, raw=False, **kwargs):
    if raw or not should_audit(instance) or instance._state.adding:
        return
    if sender is get_user_model():
        # Postgres key-locks a user row on any username write, and a pending event's actor FK check
        # waits on that lock at COMMIT: take the audit lock first so neither waits on the other.
        AuditEvent.lock_trail()
    previous = sender.objects.select_for_update(of=("self",)).filter(pk=instance.pk).first()
    instance._audit_before = serialize_instance(previous) if previous else {}


@receiver(post_save)
def audit_save(sender, instance, created=False, raw=False, **kwargs):
    from .permissions import invalidate_capability_snapshot

    invalidate_capability_snapshot(instance)
    from .module_access import invalidate_module_availability

    invalidate_module_availability(instance)
    if raw or not should_audit(instance):
        return
    user_model = get_user_model()
    actor_id = audit_actor_id.get()
    actor = user_model.objects.filter(pk=actor_id).first() if actor_id else None
    AuditEvent.append(
        action="CREATE" if created else "UPDATE",
        object_type=f"{instance._meta.app_label}.{instance._meta.model_name}",
        object_id=str(instance.pk),
        actor=actor,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        before=getattr(instance, "_audit_before", {}),
        after=serialize_instance(instance),
    )


@receiver(pre_delete, sender=get_user_model())
def lock_trail_before_user_delete(sender, **kwargs):
    # A user DELETE key-locks the row too; same order as capture_before.
    AuditEvent.lock_trail()


@receiver(post_delete)
def audit_delete(sender, instance, **kwargs):
    from .permissions import invalidate_capability_snapshot

    invalidate_capability_snapshot(instance)
    from .module_access import invalidate_module_availability

    invalidate_module_availability(instance)
    if not should_audit(instance):
        return
    user_model = get_user_model()
    actor_id = audit_actor_id.get()
    actor = user_model.objects.filter(pk=actor_id).first() if actor_id else None
    AuditEvent.append(
        action="DELETE",
        object_type=f"{instance._meta.app_label}.{instance._meta.model_name}",
        object_id=str(instance.pk),
        actor=actor,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        before=serialize_instance(instance),
    )


@receiver(m2m_changed)
def audit_many_to_many(sender, instance, action, reverse, model, pk_set, **kwargs):
    if action in {"post_add", "post_remove", "post_clear"}:
        from .permissions import invalidate_capability_snapshot

        invalidate_capability_snapshot(instance)
    if action not in {"post_add", "post_remove", "post_clear"} or not should_audit(instance):
        return
    user_model = get_user_model()
    actor_id = audit_actor_id.get()
    actor = user_model.objects.filter(pk=actor_id).first() if actor_id else None
    AuditEvent.append(
        action=f"M2M_{action.removeprefix('post_').upper()}",
        object_type=f"{instance._meta.app_label}.{instance._meta.model_name}",
        object_id=str(instance.pk),
        actor=actor,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        metadata={
            "related_model": f"{model._meta.app_label}.{model._meta.model_name}",
            "related_ids": sorted(str(value) for value in (pk_set or [])),
            "reverse": reverse,
            "through": sender._meta.label_lower,
        },
    )
