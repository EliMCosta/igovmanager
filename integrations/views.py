from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.models import BackgroundJob
from integrations.models import GLPIConnection, WebhookEvent


@csrf_exempt
@require_http_methods(["GET", "POST"])
def glpi_webhook(request: HttpRequest, connection_id) -> HttpResponse:
    connection = GLPIConnection.objects.filter(pk=connection_id, enabled=True).first()
    if not connection or not connection.webhook_secret:
        return JsonResponse({"error": "Conexão indisponível."}, status=404)
    if request.method == "GET":
        crc_token = request.GET.get("crc_token", "")
        if not crc_token:
            return JsonResponse({"error": "Desafio CRC ausente."}, status=400)
        challenge = hmac.new(
            connection.webhook_secret.encode(),
            crc_token.encode(),
            hashlib.sha256,
        ).hexdigest()
        return HttpResponse(challenge, content_type="text/plain")

    timestamp = request.headers.get("X-GLPI-Timestamp", "")
    if timestamp:
        try:
            sent_at = datetime.fromtimestamp(int(timestamp), tz=UTC)
        except (ValueError, OverflowError, OSError):
            return JsonResponse({"error": "Timestamp inválido."}, status=400)
        if abs((datetime.now(tz=UTC) - sent_at).total_seconds()) > 300:
            return JsonResponse({"error": "Webhook expirado."}, status=401)
    signature = request.headers.get("X-GLPI-Signature", "")
    supplied = signature.removeprefix("sha256=")
    signed_content = request.body + timestamp.encode()
    expected = hmac.new(
        connection.webhook_secret.encode(),
        signed_content,
        hashlib.sha256,
    ).hexdigest()
    if not supplied or not hmac.compare_digest(supplied.lower(), expected.lower()):
        return JsonResponse({"error": "Assinatura inválida."}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "O payload deve ser um objeto JSON."}, status=400)
    configured_item_type = request.GET.get("itemtype") or request.headers.get("X-GLPI-Itemtype")
    if configured_item_type:
        payload["itemtype"] = configured_item_type
    delivery_id = request.headers.get("X-GLPI-Delivery") or str(
        payload.get("delivery_id")
        or hashlib.sha256(request.body + timestamp.encode()).hexdigest()
    )
    if len(delivery_id) > 255:
        return JsonResponse({"error": "Identificador de entrega muito longo."}, status=400)
    with transaction.atomic():
        event, created = WebhookEvent.objects.get_or_create(
            connection=connection,
            delivery_id=delivery_id,
            defaults={"payload": payload},
        )
        if created:
            BackgroundJob.enqueue(
                "glpi.process_webhook",
                {"event_id": event.pk},
                unique_key=f"glpi-webhook:{connection.pk}:{delivery_id}",
                priority=20,
            )
    return JsonResponse({"accepted": True, "duplicate": not created}, status=202)
