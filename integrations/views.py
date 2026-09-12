from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.translation import gettext
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import BackgroundJob
from integrations.models import GLPIConnection, WebhookEvent


@csrf_exempt
@require_POST
def glpi_webhook(request: HttpRequest, connection_id) -> HttpResponse:
    connection = GLPIConnection.objects.filter(pk=connection_id, enabled=True).first()
    if not connection or not connection.webhook_secret:
        return JsonResponse({"error": gettext("Connection unavailable.")}, status=404)

    # Sem o desafio GET de outras convenções (Slack/Twitter): ele devolvia
    # HMAC(secret, dados_do_chamador) sem autenticação e virava oráculo de
    # assinatura para este mesmo POST. O GLPI 11 não o utiliza.
    timestamp = request.headers.get("X-GLPI-Timestamp", "")
    if not timestamp:
        return JsonResponse({"error": gettext("Missing Timestamp.")}, status=400)
    try:
        sent_at = datetime.fromtimestamp(int(timestamp), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return JsonResponse({"error": gettext("Invalid Timestamp.")}, status=400)
    if abs((datetime.now(tz=UTC) - sent_at).total_seconds()) > 300:
        return JsonResponse({"error": gettext("Webhook expired.")}, status=401)
    signature = request.headers.get("X-GLPI-Signature", "")
    supplied = signature.removeprefix("sha256=")
    signed_content = request.body + timestamp.encode()
    expected = hmac.new(
        connection.webhook_secret.encode(),
        signed_content,
        hashlib.sha256,
    ).hexdigest()
    if not supplied.isascii() or not hmac.compare_digest(supplied.lower(), expected):
        return JsonResponse({"error": gettext("Invalid signature.")}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": gettext("Invalid JSON.")}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": gettext("The payload must be a JSON object.")}, status=400)
    configured_item_type = request.GET.get("itemtype") or request.headers.get("X-GLPI-Itemtype")
    if configured_item_type:
        payload["itemtype"] = configured_item_type
    delivery_id = request.headers.get("X-GLPI-Delivery") or str(
        payload.get("delivery_id") or hashlib.sha256(request.body + timestamp.encode()).hexdigest()
    )
    if len(delivery_id) > 255:
        return JsonResponse({"error": gettext("Very long delivery I.D.")}, status=400)
    # ponytail: delivery_id vem do header/payload, confiável só pós-assinatura;
    # replay com IDs distintos cabe na janela de 5 min do timestamp e o processamento
    # refaz o refetch canônico (idempotente). Dedupe por hash do corpo se virar abuso.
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
