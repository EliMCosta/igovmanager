from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.translation import gettext
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import BackgroundJob
from core.security_events import security_event
from integrations.glpi import validate_external_id
from integrations.models import GLPIConnection, GLPIWebhookSubscription, WebhookEvent

MAX_WEBHOOK_BODY_BYTES = 1024 * 1024


@csrf_exempt
@require_POST
def glpi_webhook(request: HttpRequest, connection_id, subscription_id=None) -> HttpResponse:
    connection = GLPIConnection.objects.filter(pk=connection_id, enabled=True).first()
    subscription = None
    if subscription_id:
        subscription = GLPIWebhookSubscription.objects.filter(
            pk=subscription_id,
            connection_id=connection_id,
            enabled=True,
        ).first()
    secret = subscription.secret if subscription else (connection.webhook_secret if connection else "")
    if not connection or not secret or (subscription_id and not subscription):
        return JsonResponse({"error": gettext("Connection unavailable.")}, status=404)

    def rejected(message, reason, status):
        security_event("WEBHOOK_REJECTED", request=request, reason=reason, status=status)
        return JsonResponse({"error": message}, status=status)

    if len(request.body) > MAX_WEBHOOK_BODY_BYTES:
        return rejected(gettext("Webhook payload exceeds the size limit."), "payload_too_large", 413)

    # No GET challenge: it returned HMAC(secret, caller_data) without authentication,
    # creating a signing oracle for this POST endpoint. GLPI 11 does not use it.
    timestamp = request.headers.get("X-GLPI-Timestamp", "")
    if not timestamp:
        return rejected(gettext("Missing timestamp."), "missing_timestamp", 400)
    try:
        sent_at = datetime.fromtimestamp(int(timestamp), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return rejected(gettext("Invalid timestamp."), "invalid_timestamp", 400)
    if abs((datetime.now(tz=UTC) - sent_at).total_seconds()) > 300:
        return rejected(gettext("Webhook expired."), "expired_timestamp", 401)
    signature = request.headers.get("X-GLPI-Signature", "")
    supplied = signature.removeprefix("sha256=")
    signed_content = request.body + timestamp.encode()
    expected = hmac.new(
        secret.encode(),
        signed_content,
        hashlib.sha256,
    ).hexdigest()
    if not supplied.isascii() or not hmac.compare_digest(supplied.lower(), expected):
        return rejected(gettext("Invalid signature."), "invalid_signature", 401)
    from core.parsers import load_bounded_json

    try:
        payload = load_bounded_json(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return JsonResponse({"error": gettext("Invalid JSON.")}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": gettext("The payload must be a JSON object.")}, status=400)
    if request.GET.get("itemtype") or request.headers.get("X-GLPI-Itemtype"):
        return rejected("Unsigned item type overrides are not accepted.", "unsigned_routing", 400)
    if subscription:
        if payload.get("itemtype") not in (None, subscription.item_type):
            return rejected("Item type conflicts with subscription.", "routing_conflict", 400)
        payload["itemtype"] = subscription.item_type
    if payload.get("itemtype") not in dict(GLPIWebhookSubscription._meta.get_field("item_type").choices):
        return rejected("A supported signed itemtype is required.", "invalid_item_type", 400)
    embedded = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    raw_id = next(
        (
            candidate
            for candidate in (payload.get("id"), payload.get("item_id"), embedded.get("id"))
            if candidate not in (None, "")
        ),
        "",
    )
    if type(raw_id) is int:
        raw_id = str(raw_id)
    try:
        validate_external_id(raw_id)
    except ValidationError:
        return rejected("A valid numeric external identifier is required.", "invalid_external_id", 400)
    if len(request.headers.get("X-GLPI-Delivery", "")) > 255:
        return rejected("Delivery identifier is too long.", "invalid_delivery_id", 400)
    digest = hashlib.sha256(signed_content).hexdigest()
    delivery_id = f"{subscription.pk if subscription else 'body'}:{digest}"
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
