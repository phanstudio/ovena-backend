from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

from django.conf import settings
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from menu.payment_handlers import order_fail, order_update
from payments.integrations.korapay.client import naira_to_kobo
from payments.models import PaystackWebhookLog, Sale, Withdrawal
from payments.observability.metrics import increment, observe_ms
from payments.payouts.services import (
    mark_withdrawal_failed,
    mark_withdrawal_paid,
    mark_withdrawal_reversed,
)

logger = logging.getLogger(__name__)

TRANSFER_EVENTS = {"transfer.success", "transfer.failed", "transfer.reversed"}


def _load_body(payload_bytes: bytes, parsed_body: dict[str, Any] | None) -> dict[str, Any]:
    if parsed_body is not None:
        return parsed_body
    if not payload_bytes:
        return {}
    return json.loads(payload_bytes.decode("utf-8"))


def _verify_signature(body: dict[str, Any], signature: str) -> bool:
    """
    Verify Korapay webhook signature (`X-Korapay-Signature`).
    Korapay computes HMAC-SHA256 over the JSON-encoded `data` object using KORAPAY_SECRET_KEY.
    """
    secret = (getattr(settings, "KORAPAY_SECRET_KEY", "") or "").encode("utf-8")
    if not secret or not signature:
        return False

    data_obj = body.get("data")
    if data_obj is None:
        return False

    # Try compact JSON first (standard JS JSON.stringify), then spaced JSON as fallback
    for separators in ((",", ":"), (", ", ": ")):
        serialized = json.dumps(data_obj, separators=separators, ensure_ascii=False).encode("utf-8")
        computed = hmac.new(secret, serialized, hashlib.sha256).hexdigest()
        if hmac.compare_digest(computed, signature):
            return True

    return False


def _event_keys(body: dict[str, Any], payload_bytes: bytes) -> tuple[str, str, str, str]:
    event_type = body.get("event", "unknown")
    data = body.get("data") or {}
    ref = str(data.get("reference") or data.get("payment_reference") or "")
    event_id = str(data.get("id") or "")
    raw = payload_bytes or json.dumps(body, sort_keys=True).encode("utf-8")
    event_hash = hashlib.sha256(b"korapay:" + raw).hexdigest()
    return event_type, ref, event_id, event_hash


def _find_payment_withdrawal(reference: str) -> Withdrawal | None:
    if not reference:
        return None
    return (
        Withdrawal.objects.filter(
            Q(provider_transfer_ref=reference)
            | Q(paystack_transfer_ref=reference)
            | Q(provider_transfer_code=reference)
        )
        .first()
    )


def _record_webhook_lag(body: dict[str, Any], event_type: str) -> None:
    data = body.get("data") or {}
    raw_time = data.get("paid_at") or data.get("created_at") or data.get("createdAt")
    if not raw_time:
        return
    event_time = parse_datetime(str(raw_time))
    if not event_time:
        return
    if timezone.is_naive(event_time):
        event_time = timezone.make_aware(event_time, timezone.utc)
    lag_ms = max((timezone.now() - event_time).total_seconds() * 1000.0, 0.0)
    observe_ms("payments.webhook.processing_lag_ms", lag_ms, tags={"event": event_type, "provider": "korapay"})


def _normalize_charge_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize Korapay charge webhook `data` into the shape expected by `order_update`/`order_fail`."""
    ref = data.get("reference") or data.get("payment_reference") or ""
    return {
        "reference": ref,
        "amount": naira_to_kobo(data.get("amount")),
        "status": data.get("status", ""),
        "channel": data.get("payment_method") or data.get("channel") or "korapay",
        "gateway_response": data.get("message") or data.get("failure_reason") or data.get("status") or "",
    }


def process_korapay_event(body: dict[str, Any]) -> None:
    event = (body.get("event") or "").strip().lower()
    data = body.get("data") or {}

    if event == "charge.success":
        normalized = _normalize_charge_data(data)
        order_update(normalized)
        ref = normalized["reference"]
        if ref:
            Sale.objects.filter(
                Q(provider_reference=ref) | Q(reference=ref)
            ).update(
                status="in_escrow",
                updated_at=timezone.now(),
            )
        return

    if event == "charge.failed":
        normalized = _normalize_charge_data(data)
        order_fail(normalized)
        return

    if event in TRANSFER_EVENTS:
        reference = str(data.get("reference") or "")
        reason = data.get("message") or data.get("failure_reason") or "Korapay transfer failed"
        payment_withdrawal = _find_payment_withdrawal(reference=reference)
        if payment_withdrawal:
            if event == "transfer.success":
                mark_withdrawal_paid(payment_withdrawal)
            elif event == "transfer.reversed":
                mark_withdrawal_reversed(payment_withdrawal, reason=reason)
            else:
                mark_withdrawal_failed(payment_withdrawal, reason=reason)
        return

    logger.info("[KORAPAY WEBHOOK] Unhandled event: %s", event)


def handle_korapay_webhook(
    *,
    payload_bytes: bytes,
    signature: str,
    parsed_body: dict[str, Any] | None = None,
    request_id: str = "",
) -> tuple[int, str]:
    try:
        body = _load_body(payload_bytes=payload_bytes, parsed_body=parsed_body)
    except Exception:
        return 400, "Invalid JSON"

    event_type, ref, event_id, event_hash = _event_keys(body=body, payload_bytes=payload_bytes)
    is_valid = _verify_signature(body=body, signature=signature)

    increment("payments.webhook.received_total", tags={"event": event_type, "provider": "korapay"})
    _record_webhook_lag(body=body, event_type=event_type)

    logger.info(
        "payments.webhook.korapay.received",
        extra={
            "request_id": request_id,
            "provider": "korapay",
            "provider_ref": ref,
            "event_type": event_type,
            "event_id": event_id,
        },
    )

    try:
        webhook_log, created = PaystackWebhookLog.objects.get_or_create(
            event_hash=event_hash,
            defaults={
                "provider": "korapay",
                "event_type": event_type,
                "event_id": event_id,
                "paystack_reference": ref,
                "payload": body,
                "signature_valid": is_valid,
            },
        )
    except IntegrityError:
        webhook_log = PaystackWebhookLog.objects.filter(event_hash=event_hash).first()
        created = False

    if not created and webhook_log and webhook_log.processed:
        increment("payments.webhook.replay_total", tags={"event": event_type, "provider": "korapay"})
        return 200, "Webhook already processed"

    if not is_valid:
        if webhook_log and not webhook_log.signature_valid:
            webhook_log.error_reason = "Invalid signature"
            webhook_log.save(update_fields=["error_reason"])
        increment("payments.webhook.invalid_signature_total", tags={"event": event_type, "provider": "korapay"})
        return 400, "Invalid webhook signature"

    try:
        process_korapay_event(body)
        if webhook_log:
            webhook_log.processed = True
            webhook_log.processed_at = timezone.now()
            webhook_log.error_reason = ""
            webhook_log.save(update_fields=["processed", "processed_at", "error_reason"])

        increment("payments.webhook.processed_total", tags={"event": event_type, "provider": "korapay"})
    except Exception as exc:
        logger.error("[KORAPAY WEBHOOK] Error processing %s: %s", event_type, exc)
        if webhook_log:
            webhook_log.error_reason = str(exc)
            webhook_log.save(update_fields=["error_reason"])
        increment("payments.webhook.error_total", tags={"event": event_type, "provider": "korapay"})

    return 200, "Webhook processed"
