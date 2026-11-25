"""Signed, idempotent release dispatch and callbacks."""

import hashlib
import hmac
import json
import ssl
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, HttpResponseNotAllowed, JsonResponse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny

from core.jobs import job_handler
from core.localization import thaw_text
from core.outbound import pinned_request, resolve_destination
from core.security_events import security_event
from governance.release_models import DeploymentState, DeploymentTarget, ItemVersion
from governance.services.artifacts import check_artifact, verified_artifact
from governance.services.releases import (
    EXECUTE_CAP,
    ROLLBACK_CAP,
    event,
    lock_releases,
    project_catalog,
    readiness,
    refusal_recipe,
    require,
    stage_versions,
    state_map,
    validate_rollback,
)
from integrations.release_models import ReleaseCallback, ReleaseExecution
from integrations.security import normalized_origin


class CallbackItemSerializer(serializers.Serializer):
    item_key = serializers.CharField()
    version_id = serializers.UUIDField(allow_null=True)
    status = serializers.ChoiceField(choices=["SUCCEEDED", "FAILED"])
    evidence = serializers.CharField(max_length=8000)


class CallbackInputSerializer(serializers.Serializer):
    schema_version = serializers.ChoiceField(choices=[1, 2])
    operation_id = serializers.UUIDField()
    event_id = serializers.CharField(max_length=120)
    sequence = serializers.IntegerField(min_value=1)
    status = serializers.ChoiceField(choices=["RUNNING", "SUCCEEDED", "FAILED"])
    items = CallbackItemSerializer(many=True, required=False)


class CallbackAcknowledgementSerializer(serializers.Serializer):
    accepted = serializers.BooleanField(required=False)
    duplicate = serializers.BooleanField(required=False)
    ignored = serializers.BooleanField(required=False)
    reason = serializers.CharField(required=False)


SIGNED_HEADERS = [
    OpenApiParameter(
        "X-GovTIC-Timestamp",
        str,
        OpenApiParameter.HEADER,
        required=True,
        description=gettext_lazy("Unix timestamp; 300-second tolerance."),
    ),
    OpenApiParameter(
        "X-GovTIC-Signature",
        str,
        OpenApiParameter.HEADER,
        required=True,
        description=gettext_lazy(
            "sha256=HMAC-SHA256(secret, timestamp + '.' + exact body). To download GET, use the URL path as body."
        ),
    ),
]


def validate_endpoint(endpoint, *, resolve=True):
    origin = normalized_origin(endpoint)
    allowed = {normalized_origin(value) for value in settings.RELEASE_ALLOWED_ORIGINS}
    private = {normalized_origin(value) for value in settings.RELEASE_ALLOWED_PRIVATE_ORIGINS}
    if origin not in allowed | private:
        raise ValidationError(gettext("The origin of the executor is not authorized by the operation."))
    if resolve:
        return resolve_destination(endpoint, allowed=allowed, private=private)


def signature(secret, body, timestamp):
    if not secret:
        raise ValueError("An empty secret cannot sign a release request.")
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


MAX_RELEASE_RESPONSE_BYTES = 1024 * 1024


def _cancel_queued_execution(operation, exc):
    stage = operation.stage
    recipe = refusal_recipe(exc)
    operation.state = "CANCELLED"
    operation.error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    operation.save()
    stage.state = operation.bindings["previous_stage_state"] if operation.action != "DEPLOY" else "BLOCKED"
    stage.blocker, stage.blocker_i18n = operation.error, recipe
    stage.save()
    event(stage.release, None, "BLOCKED", thaw_text(recipe, operation.error), stage)
    return {"state": operation.state}


def _validate_queued_execution(operation, *, resolve_dns=False):
    stage = operation.stage
    require(
        operation.requested_by,
        EXECUTE_CAP if operation.action in {"DEPLOY", "ACTIVATE"} else ROLLBACK_CAP,
        "execute",
        stage.unit_id,
    )
    if operation.executor.manual:
        raise ValidationError(gettext("Manual executors are confirmed by people, not dispatched."))
    validate_endpoint(operation.executor.endpoint, resolve=resolve_dns)

    for item in operation.payload.get("items", []):
        if item.get("version_id"):
            version = ItemVersion.objects.filter(pk=item["version_id"]).first()
            if version is None:
                raise ValidationError(gettext("Artifact unavailable."))
            check_artifact(
                version,
                actor=operation.requested_by,
                automatic=True,
            )
    if not operation.executor.enabled:
        raise ValidationError(gettext("Executor disabled."))
    if operation.action == "DEPLOY":
        report = readiness(stage, execution=True, actor=operation.requested_by)
        if report["blockers"]:
            raise ValidationError(report["blockers"])
        if report["bindings"] != operation.bindings:
            raise ValidationError(gettext("The facilities have changed since the operation was cleared."))
    elif operation.action in {"ACTIVATE", "DEACTIVATE"}:
        from governance.services.release_activation import validate_activation

        validate_activation(stage, operation.requested_by, operation.action)
    else:
        if operation.bindings.get("automatic_policy"):
            from governance.services.service_management import authorization_blockers

            policy = stage.change.policy if stage.change_id else None
            if (
                not policy
                or str(policy.pk) != operation.bindings["automatic_policy"]
                or not policy.automatic_rollback
            ):
                raise ValidationError(gettext("Automatic rollback has not been authorized."))
            errors = authorization_blockers(stage.change, operation.requested_by)
            if errors:
                raise ValidationError(errors)
        validate_rollback(stage, operation.requested_by)


def _dispatch_attempts_exhausted() -> bool:
    from core.models import BackgroundJob
    from core.telemetry import job_id

    current_id = job_id.get()
    if not current_id:
        return False
    job = BackgroundJob.objects.filter(pk=current_id).only("attempts", "max_attempts").first()
    return bool(job and job.attempts >= job.max_attempts)


def _cancel_queued_by_id(execution_id, exc):
    with transaction.atomic():
        lock_releases()
        operation = (
            ReleaseExecution.objects.select_for_update(of=("self", "stage", "stage__release"))
            .select_related("stage__release", "executor", "requested_by")
            .get(pk=execution_id)
        )
        if operation.state != "QUEUED":
            return {"state": operation.state}
        return _cancel_queued_execution(operation, exc)


@job_handler("release.dispatch")
def dispatch_release(payload):
    with transaction.atomic():
        lock_releases()
        operation = (
            ReleaseExecution.objects.select_for_update(of=("self", "stage", "stage__release"))
            .select_related("stage__release", "executor", "requested_by")
            .get(pk=payload["execution_id"])
        )
        if operation.state != "QUEUED":
            # A recovered worker never assumes that a sent operation did not run.
            return {"state": operation.state}
        try:
            _validate_queued_execution(operation, resolve_dns=False)
        except (PermissionDenied, ValidationError) as exc:
            return _cancel_queued_execution(operation, exc)
        endpoint = operation.executor.endpoint

    try:
        address = validate_endpoint(endpoint)
    except OSError:
        if _dispatch_attempts_exhausted():
            _cancel_queued_by_id(
                payload["execution_id"],
                ValidationError(
                    gettext("Executor address could not be resolved after the maximum number of attempts.")
                ),
            )
        raise
    except ValidationError as exc:
        if isinstance(exc.__cause__, OSError):
            if _dispatch_attempts_exhausted():
                _cancel_queued_by_id(
                    payload["execution_id"],
                    ValidationError(
                        gettext(
                            "Executor address could not be resolved after the maximum number of attempts."
                        )
                    ),
                )
            raise exc.__cause__ from exc
        return _cancel_queued_by_id(payload["execution_id"], exc)

    try:
        ssl_context = ssl.create_default_context(cafile=settings.RELEASE_CA_BUNDLE or None)
    except (ssl.SSLError, OSError):
        return _cancel_queued_by_id(
            payload["execution_id"],
            ValidationError(gettext("Invalid TLS CA bundle configuration for release dispatch.")),
        )

    with transaction.atomic():
        lock_releases()
        operation = (
            ReleaseExecution.objects.select_for_update(of=("self", "stage", "stage__release"))
            .select_related("stage__release", "executor", "requested_by")
            .get(pk=payload["execution_id"])
        )
        if operation.state != "QUEUED":
            return {"state": operation.state}
        stage = operation.stage
        try:
            _validate_queued_execution(operation, resolve_dns=False)
            if operation.executor.endpoint != endpoint:
                raise ValidationError(gettext("The facilities have changed since the operation was cleared."))
        except (PermissionDenied, ValidationError) as exc:
            return _cancel_queued_execution(operation, exc)
        operation.state, operation.dispatched_at = "RUNNING", timezone.now()
        operation.deadline = timezone.now() + timedelta(minutes=operation.executor.timeout_minutes)
        operation.save()
        stage.actual_start = stage.actual_start or timezone.now()
        stage.save()
        body = json.dumps(operation.payload, sort_keys=True, separators=(",", ":")).encode()
        secret = operation.executor.secret

    timestamp = str(int(time.time()))
    pinned_url, host_headers, extensions = pinned_request(endpoint, address)
    try:
        with httpx.Client(timeout=30, verify=ssl_context, follow_redirects=False, trust_env=False) as client:
            with client.stream(
                "POST",
                pinned_url,
                extensions=extensions,
                content=body,
                headers={
                    **host_headers,
                    "Accept-Encoding": "identity",
                    "Content-Type": "application/json",
                    "Idempotency-Key": str(operation.pk),
                    "X-GovTIC-Timestamp": timestamp,
                    "X-GovTIC-Signature": signature(secret, body, timestamp),
                },
            ) as streamed:
                declared_length = streamed.headers.get("Content-Length")
                if declared_length:
                    try:
                        if int(declared_length) > MAX_RELEASE_RESPONSE_BYTES:
                            raise httpx.RemoteProtocolError("Executor response exceeds the 1 MiB size limit.")
                    except ValueError as exc:
                        raise httpx.RemoteProtocolError("Executor returned invalid Content-Length.") from exc
                received = 0
                for chunk in streamed.iter_bytes():
                    received += len(chunk)
                    if received > MAX_RELEASE_RESPONSE_BYTES:
                        raise httpx.RemoteProtocolError("Executor response exceeds the 1 MiB size limit.")
                status_code = streamed.status_code
        if status_code not in {200, 202}:
            raise ValidationError(
                format_lazy(
                    gettext_lazy("Executor replied HTTP {value0}; confirm the result before proceeding."),
                    value0=f"{status_code}",
                )
            )
    except (httpx.HTTPError, ValidationError, ssl.SSLError, OSError) as exc:
        with transaction.atomic():
            lock_releases()
            operation = (
                ReleaseExecution.objects.select_for_update(of=("self", "stage"))
                .select_related("stage__release")
                .get(pk=operation.pk)
            )
            if operation.state == "RUNNING":
                operation.state = "VERIFYING"
                failure = (
                    thaw_text(refusal_recipe(exc), "")
                    if isinstance(exc, ValidationError)
                    else gettext_lazy("Communication failure; execution may have been received.")
                )
                operation.error = str(failure)
                operation.save(update_fields=["state", "error", "updated_at"])
                operation.stage.state = "VERIFYING"
                operation.stage.save(update_fields=["state", "updated_at"])
                event(operation.stage.release, None, "VERIFYING", failure, operation.stage)
    return {"state": operation.state, "operation_id": str(operation.pk)}


@transaction.atomic
def apply_callback(*, execution_id, data, digest, actor=None):
    lock_releases()
    operation = (
        ReleaseExecution.objects.select_for_update()
        .select_related("stage__release", "stage__target")
        .get(pk=execution_id)
    )
    if not isinstance(data, dict) or set(data) - {
        "schema_version",
        "operation_id",
        "event_id",
        "sequence",
        "status",
        "items",
    }:
        raise ValidationError(gettext("Invalid callback."))
    if data.get("schema_version") != operation.payload.get("schema_version", 1) or data.get(
        "operation_id"
    ) != str(operation.pk):
        raise ValidationError(gettext("Invalid contract version or operation."))
    event_id, sequence, status = data.get("event_id"), data.get("sequence"), data.get("status")
    if (
        not isinstance(event_id, str)
        or not event_id.strip()
        or len(event_id) > 120
        or type(sequence) is not int
        or not 0 < sequence < 2**63
        or status not in {"RUNNING", "SUCCEEDED", "FAILED"}
    ):
        raise ValidationError(gettext("Invalid identification, sequence or status."))
    prior = operation.callbacks.filter(event_id=event_id).first()
    if prior:
        if prior.digest != digest:
            raise ValidationError(gettext("The event identifier has already been used for other content."))
        return {"duplicate": True}
    if sequence <= operation.last_sequence:
        return {"ignored": True, "reason": "stale_sequence"}
    if operation.state not in {"RUNNING", "VERIFYING"}:
        raise ValidationError(gettext("The operation does not accept new results."))
    items = data.get("items", [])
    if status in {"SUCCEEDED", "FAILED"}:
        expected = {item["item_key"]: item for item in operation.payload["items"]}
        if (
            not isinstance(items, list)
            or len(items) != len(expected)
            or any(not isinstance(row, dict) for row in items)
        ):
            raise ValidationError(gettext("The final result must confirm each item of the operation."))
        if len({row.get("item_key") for row in items}) != len(expected):
            raise ValidationError(gettext("Duplicate items in the result."))
        for row in items:
            item = expected.get(row.get("item_key"))
            if (
                not item
                or set(row) - {"item_key", "version_id", "status", "evidence"}
                or row.get("status") not in {"SUCCEEDED", "FAILED"}
                or row.get("version_id") != item["version_id"]
            ):
                raise ValidationError(gettext("Item, version or result incompatible with the operation."))
            if (
                not isinstance(row.get("evidence"), str)
                or not row["evidence"].strip()
                or len(row["evidence"]) > 8000
            ):
                raise ValidationError(gettext("Report textual evidence of up to 8000 characters per item."))
        all_success = all(row["status"] == "SUCCEEDED" for row in items)
        if (status == "SUCCEEDED") != all_success:
            raise ValidationError(gettext("The aggregate result does not match the results of the items."))
    elif items:
        raise ValidationError(gettext("Results per item are sent in the final confirmation."))
    ReleaseCallback.objects.create(execution=operation, event_id=event_id, sequence=sequence, digest=digest)
    operation.last_sequence = sequence
    if status == "RUNNING":
        operation.state = "RUNNING"
        operation.deadline = timezone.now() + timedelta(minutes=operation.executor.timeout_minutes)
        operation.stage.state = "RUNNING"
        operation.stage.save()
        operation.save()
        return {"accepted": True}
    if operation.action in {"ACTIVATE", "DEACTIVATE"}:
        from governance.services.release_activation import finish_activation

        return finish_activation(operation, data, actor=actor)
    stage = operation.stage
    versions = {v.target_key: v for v in stage_versions(stage)}
    current = state_map(stage.target)
    restored_versions = []
    for result in items:
        if result["status"] != "SUCCEEDED":
            continue
        key = result["item_key"]
        row = current.get(key) or DeploymentState(
            target_environment=stage.target, **versions[key].target_values()
        )
        row.installed_id = result["version_id"]
        if operation.action == "ROLLBACK":
            row.available_id = operation.bindings["restore"][key]["available"] or None
            if row.available:
                restored_versions.append(row.available)
        row.confirmed_by, row.confirmed_at = actor or operation.requested_by, timezone.now()
        row.confirmation_notes = result["evidence"]
        row.save()
    operation.state, operation.result, operation.completed_at = status, data, timezone.now()
    operation.error = ""
    operation.save()
    stage.actual_end = timezone.now()
    stage.state = (
        ("ROLLED_BACK" if operation.action == "ROLLBACK" else "DEPLOYED")
        if status == "SUCCEEDED"
        else "FAILED"
    )
    stage.save()
    if (
        operation.action == "ROLLBACK"
        and stage.target.environment == "PRODUCTION"
        and stage.target.audience in DeploymentTarget.GENERAL_AUDIENCES
    ):
        project_catalog(restored_versions)
    event(stage.release, actor, stage.state, gettext_lazy("Result confirmed by the executor."), stage)
    from governance.services.service_management import queue_execution_evidence

    queue_execution_evidence(operation)
    if stage.change_id:
        from governance.services.service_management import consolidate_change

        consolidate_change(stage.change)
    return {"accepted": True}


@transaction.atomic
def resolve_execution(*, actor, stage, status, notes, performed_by="", performed_at=None):
    """An operator confirms a VERIFYING execution: a lost executor callback or a manual deployment.

    ``performed_by``/``performed_at`` record who deployed outside the system and when.
    """
    lock_releases()
    if status not in {"SUCCEEDED", "FAILED"} or not notes.strip():
        raise ValidationError(gettext("Enter the confirmed result and its evidence."))
    operation = (
        ReleaseExecution.objects.select_for_update(of=("self", "stage", "stage__release"))
        .select_related("stage__release", "stage__target", "executor")
        .filter(stage=stage, state="VERIFYING")
        .first()
    )
    if not operation:
        raise ValidationError(gettext("There is no execution awaiting confirmation for this stage."))
    stage = operation.stage
    require(
        actor,
        EXECUTE_CAP if operation.action in {"DEPLOY", "ACTIVATE"} else ROLLBACK_CAP,
        "execute",
        stage.unit_id,
    )
    performed_by = performed_by.strip()
    if operation.executor.manual and (not performed_by or not performed_at):
        raise ValidationError(gettext("Enter who performed the deployment and when."))
    if len(performed_by) > 200:
        raise ValidationError(gettext("The performer's name is too long."))
    data = {
        "schema_version": operation.payload.get("schema_version", 1),
        "operation_id": str(operation.pk),
        "event_id": f"operator:{uuid4()}",
        "sequence": operation.last_sequence + 1,
        "status": status,
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item["version_id"],
                "status": status,
                "evidence": notes,
            }
            for item in operation.payload.get("items", [])
        ],
    }
    if performed_at:
        if timezone.is_naive(performed_at):
            performed_at = timezone.make_aware(performed_at)
        if operation.dispatched_at and performed_at < operation.dispatched_at:
            raise ValidationError(gettext("The execution date cannot be earlier than the dispatch."))
        # A rollback may run after the window; a deployment must happen inside it.
        latest = timezone.now() if operation.action == "ROLLBACK" else min(timezone.now(), stage.planned_end)
        if not stage.planned_start <= performed_at <= latest:
            raise ValidationError(
                gettext(
                    "The execution date must fall within the authorized window and cannot be in the future."
                )
            )
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    result = apply_callback(execution_id=operation.pk, data=data, digest=digest, actor=actor)
    if performed_by or performed_at:
        operation.refresh_from_db()
        operation.result["performed"] = {
            "by": performed_by,
            "at": performed_at.isoformat() if performed_at else "",
        }
        operation.save()
        if performed_at:
            operation.stage.actual_end = performed_at
            operation.stage.save()
    return result


@extend_schema(
    request=CallbackInputSerializer,
    responses={202: CallbackAcknowledgementSerializer},
    parameters=SIGNED_HEADERS,
    auth=[],
    tags=[gettext("Releases")],
)
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def release_callback(request, execution_id):
    operation = ReleaseExecution.objects.select_related("executor").filter(pk=execution_id).first()
    # A manual executor has no secret: only the operator confirms its executions.
    if not operation or operation.executor.manual or not operation.executor.secret:
        return JsonResponse({"error": gettext("Operation unavailable.")}, status=404)
    if len(request.body) > 1024 * 1024:
        return JsonResponse({"error": gettext("Callback's out of line.")}, status=413)
    timestamp = request.headers.get("X-GovTIC-Timestamp", "")
    try:
        if abs(int(time.time()) - int(timestamp)) > 300:
            raise ValueError
    except ValueError:
        security_event(
            "RELEASE_SIGNATURE_REJECTED", request=request, reason="invalid_signature_or_timestamp", status=401
        )
        return JsonResponse({"error": gettext("Timestamp invalid or expired.")}, status=401)
    provided = request.headers.get("X-GovTIC-Signature", "")
    expected = signature(operation.executor.secret, request.body, timestamp)
    if not provided.isascii() or not hmac.compare_digest(provided, expected):
        security_event(
            "RELEASE_SIGNATURE_REJECTED", request=request, reason="invalid_signature_or_timestamp", status=401
        )
        return JsonResponse({"error": gettext("Invalid signature.")}, status=401)
    try:
        result = apply_callback(
            execution_id=execution_id,
            data=json.loads(request.body),
            digest=hashlib.sha256(request.body).hexdigest(),
        )
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": gettext("Invalid JSON.")}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages}, status=409)
    return JsonResponse(result, status=202)


@extend_schema(
    responses={(200, "application/octet-stream"): bytes},
    parameters=SIGNED_HEADERS,
    auth=[],
    tags=[gettext("Releases")],
)
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def release_artifact(request, execution_id, version_id):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    operation = (
        ReleaseExecution.objects.select_related("executor")
        .filter(pk=execution_id, state__in=["RUNNING", "VERIFYING"])
        .first()
    )
    if (
        not operation
        or operation.executor.manual
        or not operation.executor.secret
        or str(version_id) not in {item["version_id"] for item in operation.payload.get("items", [])}
    ):
        return JsonResponse({"error": gettext("Artifact unavailable.")}, status=404)
    stamp = request.headers.get("X-GovTIC-Timestamp", "")
    provided = request.headers.get("X-GovTIC-Signature", "")
    try:
        valid = abs(int(time.time()) - int(stamp)) <= 300
    except ValueError:
        valid = False
    if (
        not valid
        or not provided.isascii()
        or not hmac.compare_digest(
            provided, signature(operation.executor.secret, request.path.encode(), stamp)
        )
    ):
        security_event(
            "RELEASE_SIGNATURE_REJECTED", request=request, reason="invalid_signature_or_timestamp", status=401
        )
        return JsonResponse({"error": gettext("Invalid signature.")}, status=401)
    version = ItemVersion.objects.filter(pk=version_id).first()
    if version is None:
        return JsonResponse({"error": gettext("Artifact unavailable.")}, status=404)
    artifact = version.guiding_revision if version.guiding_revision_id else version
    if not artifact.file:
        return JsonResponse({"error": gettext("This version has no file.")}, status=404)
    try:
        snapshot = verified_artifact(version, actor=operation.requested_by, request=request)
    except ValidationError:
        return JsonResponse({"error": "Artifact integrity verification failed."}, status=409)
    download = FileResponse(
        snapshot,
        as_attachment=True,
        filename=artifact.original_name or Path(artifact.file.name).name or "artifact",
        content_type="application/octet-stream",
    )
    download["Cache-Control"] = "private, no-store"
    download["X-Content-Type-Options"] = "nosniff"
    return download
