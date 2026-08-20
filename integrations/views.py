from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import BackgroundJob
from integrations.models import GLPIConnection, WebhookEvent


@csrf_exempt
@require_POST
def glpi_webhook(request: HttpRequest, connection_id) -> JsonResponse:
    connection = GLPIConnection.objects.filter(pk=connection_id, enabled=True).first()
    if not connection or not connection.webhook_secret:
        return JsonResponse({"error": "Conexão indisponível."}, status=404)
    signature = request.headers.get("X-GLPI-Signature", "")
    supplied = signature.removeprefix("sha256=")
    expected = hmac.new(connection.webhook_secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not supplied or not hmac.compare_digest(supplied.lower(), expected.lower()):
        return JsonResponse({"error": "Assinatura inválida."}, status=401)
    timestamp = request.headers.get("X-GLPI-Timestamp")
    if timestamp:
        try:
            sent_at = datetime.fromtimestamp(int(timestamp), tz=UTC)
        except (ValueError, OverflowError, OSError):
            return JsonResponse({"error": "Timestamp inválido."}, status=400)
        if abs((datetime.now(tz=UTC) - sent_at).total_seconds()) > 300:
            return JsonResponse({"error": "Webhook expirado."}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "O payload deve ser um objeto JSON."}, status=400)
    delivery_id = request.headers.get("X-GLPI-Delivery") or str(
        payload.get("delivery_id") or hashlib.sha256(request.body).hexdigest()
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
