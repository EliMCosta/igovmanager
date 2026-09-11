"""Signed, idempotent release dispatch and callbacks."""

import hashlib
import hmac
import ipaddress
import json
import socket
import time
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny

from core.jobs import job_handler
from governance.release_models import DeploymentState
from governance.services.releases import (
    EXECUTE_CAP,
    ROLLBACK_CAP,
    event,
    lock_releases,
    project_catalog,
    readiness,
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
    schema_version = serializers.ChoiceField(choices=[1])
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
        description="Unix timestamp; tolerância de 300 segundos.",
    ),
    OpenApiParameter(
        "X-GovTIC-Signature",
        str,
        OpenApiParameter.HEADER,
        required=True,
        description="sha256=HMAC-SHA256(secret, timestamp + '.' + corpo exato). Para download GET, usar o caminho da URL como corpo.",
    ),
]


def validate_endpoint(endpoint, *, resolve=True):
    origin = normalized_origin(endpoint)
    allowed = {normalized_origin(value) for value in settings.RELEASE_ALLOWED_ORIGINS}
    private = {normalized_origin(value) for value in settings.RELEASE_ALLOWED_PRIVATE_ORIGINS}
    if origin not in allowed | private:
        raise ValidationError("A origem do executor não está autorizada pela operação.")
    if resolve:
        parsed = urlsplit(endpoint)
        try:
            addresses = {
                ipaddress.ip_address(item[4][0])
                for item in socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
            }
        except (OSError, ValueError) as exc:
            raise ValidationError("Não foi possível resolver o executor autorizado.") from exc
        if not addresses or (origin not in private and any(not address.is_global for address in addresses)):
            raise ValidationError("O executor resolveu para uma rede não autorizada.")


def signature(secret, body, timestamp):
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


@job_handler("release.dispatch")
def dispatch_release(payload):
    with transaction.atomic():
        lock_releases()
        operation = (
            ReleaseExecution.objects.select_for_update()
            .select_related("stage__release", "executor", "requested_by")
            .get(pk=payload["execution_id"])
        )
        if operation.state != "QUEUED":
            # A recovered worker never assumes that a sent operation did not run.
            return {"state": operation.state}
        stage = operation.stage
        try:
            require(
                operation.requested_by,
                EXECUTE_CAP if operation.action == "DEPLOY" else ROLLBACK_CAP,
                "execute",
                stage.unit_id,
            )
            validate_endpoint(operation.executor.endpoint)
            if not operation.executor.enabled:
                raise ValidationError("Executor desativado.")
            if operation.action == "DEPLOY":
                report = readiness(stage, execution=True, actor=operation.requested_by)
                if report["blockers"]:
                    raise ValidationError(report["blockers"])
                if report["bindings"] != operation.bindings:
                    raise ValidationError("As dependências mudaram desde a autorização da operação.")
            else:
                validate_rollback(stage, operation.requested_by)
        except (PermissionDenied, ValidationError) as exc:
            operation.state = "CANCELLED"
            operation.error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            operation.save()
            stage.state = (
                operation.bindings["previous_stage_state"] if operation.action == "ROLLBACK" else "BLOCKED"
            )
            stage.blocker = operation.error
            stage.save()
            event(stage.release, None, "BLOCKED", operation.error, stage)
            return {"state": operation.state}
        operation.state, operation.dispatched_at = "RUNNING", timezone.now()
        operation.deadline = timezone.now() + timedelta(minutes=operation.executor.timeout_minutes)
        operation.save()
        stage.actual_start = stage.actual_start or timezone.now()
        stage.save()
        body = json.dumps(operation.payload, sort_keys=True, separators=(",", ":")).encode()
        endpoint, secret = operation.executor.endpoint, operation.executor.secret
    timestamp = str(int(time.time()))
    try:
        response = httpx.post(
            endpoint,
            content=body,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": str(operation.pk),
                "X-GovTIC-Timestamp": timestamp,
                "X-GovTIC-Signature": signature(secret, body, timestamp),
            },
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        )
        if response.status_code not in {200, 202}:
            raise ValidationError(
                f"Executor respondeu HTTP {response.status_code}; confirme o resultado antes de prosseguir."
            )
    except (httpx.HTTPError, ValidationError) as exc:
        with transaction.atomic():
            lock_releases()
            operation.refresh_from_db()
            if operation.state == "RUNNING":
                operation.state = "VERIFYING"
                operation.error = (
                    str(exc)
                    if isinstance(exc, ValidationError)
                    else "Falha de comunicação; a execução pode ter sido recebida."
                )
                operation.save()
                operation.stage.state = "VERIFYING"
                operation.stage.save()
                event(operation.stage.release, None, "VERIFYING", operation.error, operation.stage)
    return {"state": operation.state, "operation_id": str(operation.pk)}


@transaction.atomic
def apply_callback(*, execution_id, data, digest):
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
        raise ValidationError("Callback inválido.")
    if data.get("schema_version") != 1 or data.get("operation_id") != str(operation.pk):
        raise ValidationError("Versão de contrato ou operação inválida.")
    event_id, sequence, status = data.get("event_id"), data.get("sequence"), data.get("status")
    if (
        not isinstance(event_id, str)
        or not event_id.strip()
        or len(event_id) > 120
        or type(sequence) is not int
        or not 0 < sequence < 2**63
        or status not in {"RUNNING", "SUCCEEDED", "FAILED"}
    ):
        raise ValidationError("Identificação, sequência ou estado inválido.")
    prior = operation.callbacks.filter(event_id=event_id).first()
    if prior:
        if prior.digest != digest:
            raise ValidationError("O identificador do evento já foi usado para outro conteúdo.")
        return {"duplicate": True}
    if sequence <= operation.last_sequence:
        return {"ignored": True, "reason": "stale_sequence"}
    if operation.state not in {"RUNNING", "VERIFYING"}:
        raise ValidationError("A operação não aceita novos resultados.")
    items = data.get("items", [])
    if status in {"SUCCEEDED", "FAILED"}:
        expected = {item["item_key"]: item for item in operation.payload["items"]}
        if (
            not isinstance(items, list)
            or len(items) != len(expected)
            or any(not isinstance(row, dict) for row in items)
        ):
            raise ValidationError("O resultado final deve confirmar cada item da operação.")
        if len({row.get("item_key") for row in items}) != len(expected):
            raise ValidationError("Itens duplicados no resultado.")
        for row in items:
            item = expected.get(row.get("item_key"))
            if (
                not item
                or set(row) - {"item_key", "version_id", "status", "evidence"}
                or row.get("status") not in {"SUCCEEDED", "FAILED"}
                or row.get("version_id") != item["version_id"]
            ):
                raise ValidationError("Item, versão ou resultado incompatível com a operação.")
            if (
                not isinstance(row.get("evidence"), str)
                or not row["evidence"].strip()
                or len(row["evidence"]) > 8000
            ):
                raise ValidationError("Informe evidência textual de até 8000 caracteres por item.")
        all_success = all(row["status"] == "SUCCEEDED" for row in items)
        if (status == "SUCCEEDED") != all_success:
            raise ValidationError("O resultado agregado não corresponde aos resultados dos itens.")
    elif items:
        raise ValidationError("Resultados por item são enviados na confirmação final.")
    ReleaseCallback.objects.create(execution=operation, event_id=event_id, sequence=sequence, digest=digest)
    operation.last_sequence = sequence
    if status == "RUNNING":
        operation.state = "RUNNING"
        operation.deadline = timezone.now() + timedelta(minutes=operation.executor.timeout_minutes)
        operation.stage.state = "RUNNING"
        operation.stage.save()
        operation.save()
        return {"accepted": True}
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
        row.confirmed_by, row.confirmed_at = operation.requested_by, timezone.now()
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
        and stage.target.audience == "Geral"
    ):
        project_catalog(restored_versions)
    event(stage.release, None, stage.state, "Resultado confirmado pelo executor.", stage)
    return {"accepted": True}


@extend_schema(
    request=CallbackInputSerializer,
    responses={202: CallbackAcknowledgementSerializer},
    parameters=SIGNED_HEADERS,
    auth=[],
    tags=["Releases"],
)
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def release_callback(request, execution_id):
    operation = ReleaseExecution.objects.select_related("executor").filter(pk=execution_id).first()
    if not operation:
        return JsonResponse({"error": "Operação indisponível."}, status=404)
    if len(request.body) > 1024 * 1024:
        return JsonResponse({"error": "Callback excede o limite."}, status=413)
    timestamp = request.headers.get("X-GovTIC-Timestamp", "")
    try:
        if abs(int(time.time()) - int(timestamp)) > 300:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Timestamp inválido ou expirado."}, status=401)
    provided = request.headers.get("X-GovTIC-Signature", "")
    expected = signature(operation.executor.secret, request.body, timestamp)
    if not provided.isascii() or not hmac.compare_digest(provided, expected):
        return JsonResponse({"error": "Assinatura inválida."}, status=401)
    try:
        result = apply_callback(
            execution_id=execution_id,
            data=json.loads(request.body),
            digest=hashlib.sha256(request.body).hexdigest(),
        )
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "JSON inválido."}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages}, status=409)
    return JsonResponse(result, status=202)


@extend_schema(
    responses={(200, "application/octet-stream"): bytes},
    parameters=SIGNED_HEADERS,
    auth=[],
    tags=["Releases"],
)
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def release_artifact(request, execution_id, version_id):
    from django.http import FileResponse, HttpResponseNotAllowed

    from governance.release_models import ItemVersion

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    operation = (
        ReleaseExecution.objects.select_related("executor")
        .filter(pk=execution_id, state__in=["RUNNING", "VERIFYING"])
        .first()
    )
    if not operation or str(version_id) not in {
        item["version_id"] for item in operation.payload.get("items", [])
    }:
        return JsonResponse({"error": "Artefato indisponível."}, status=404)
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
        return JsonResponse({"error": "Assinatura inválida."}, status=401)
    version = ItemVersion.objects.get(pk=version_id)
    artifact = version.guiding_revision if version.guiding_revision_id else version
    if not artifact.file:
        return JsonResponse({"error": "Esta versão não possui arquivo."}, status=404)
    return FileResponse(
        artifact.file.open("rb"),
        as_attachment=True,
        filename=artifact.original_name,
        content_type="application/octet-stream",
    )
