from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from .audit import audit_actor_id, audit_request_id, audit_source, serialize_instance
from .mfa import apply_deferred_totp_verification
from .models import (
    AuditEvent,
    BackgroundJob,
    Notification,
    TotpCredential,
    TotpEnrollmentAuthorization,
)


def _request_metadata(request) -> dict[str, str]:
    if request is None:
        return {}
    return {
        "path": request.path[:500],
        "remote_address": request.META.get("REMOTE_ADDR", "")[:64],
    }


@receiver(user_logged_in)
def audit_login(sender, request, user, **kwargs) -> None:
    apply_deferred_totp_verification(request, user)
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
    authenticated_user = user if user and getattr(user, "is_authenticated", False) else None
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
    username = str(credentials.get("username") or credentials.get("email") or "")[:150]
    AuditEvent.append(
        action="AUTH_LOGIN_FAILED",
        object_type="auth.user",
        object_id=username,
        source="API" if request and request.path.startswith("/api/") else "WEB",
        request_id=getattr(request, "request_id", None),
        metadata={**_request_metadata(request), "username": username},
    )


def should_audit(instance) -> bool:
    if isinstance(
        instance,
        (AuditEvent, BackgroundJob, Notification, TotpCredential, TotpEnrollmentAuthorization),
    ):
        return False
    if instance._meta.model_name in {"topologyreachability", "importrow"}:
        return False
    if instance._meta.app_label == "compliance" and instance._meta.model_name.startswith("scf"):
        return False
    return instance._meta.app_label in {"core", "governance", "compliance", "integrations"}


@receiver(pre_save)
def capture_before(sender, instance, raw=False, **kwargs):
    if raw or not should_audit(instance) or instance._state.adding:
        return
    previous = sender.objects.filter(pk=instance.pk).first()
    instance._audit_before = serialize_instance(previous) if previous else {}


@receiver(post_save)
def audit_save(sender, instance, created=False, raw=False, **kwargs):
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


@receiver(post_delete)
def audit_delete(sender, instance, **kwargs):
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
