"""Tests for Korapay checkout, payouts, webhooks, callbacks, and Payment Config Gateway."""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
import requests
from django.test import RequestFactory, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from menu.serializers.order import PaymentMethodSerializer, PaymentRetrySerializer
from payments.callback.korapay import korapay_callback
from payments.integrations.config import (
    detect_key_mode,
    get_active_checkout_provider,
    get_active_payout_provider,
    get_payment_gateway_config,
    mask_key,
    set_active_providers,
)
from payments.integrations.errors import PermanentPaymentError, TemporaryPaymentError
from payments.integrations.korapay import (
    KorapayAPIError,
    KorapayClient,
    KorapayRequestError,
    classify_korapay_error,
    kobo_to_naira,
    naira_to_kobo,
)
from payments.webhooks import korapay as korapay_webhooks


# ---------------------------------------------------------------------------
# Pure Unit Tests (no DB required)
# ---------------------------------------------------------------------------


def test_kobo_naira_conversions():
    assert kobo_to_naira(50000) == 500.0
    assert kobo_to_naira(12345) == 123.45
    assert naira_to_kobo(500.0) == 50000
    assert naira_to_kobo("123.45") == 12345
    assert naira_to_kobo(None) == 0


def test_key_mode_detection_and_masking():
    assert detect_key_mode("sk_live_abc123456789") == "live"
    assert detect_key_mode("pk_live_abc123456789") == "live"
    assert detect_key_mode("sk_test_abc123456789") == "test"
    assert detect_key_mode("pk_test_abc123456789") == "test"
    assert detect_key_mode("") == "unconfigured"
    assert detect_key_mode("custom_key") == "unknown"

    masked = mask_key("sk_test_1234567890abcd")
    assert masked.startswith("sk_test_")
    assert masked.endswith("abcd")
    assert "1234567890" not in masked
    assert mask_key("") == ""


@override_settings(
    PAYSTACK_SECRET_KEY="sk_live_paystack123456",
    PAYSTACK_PUBLIC_KEY="pk_live_paystack123456",
    KORAPAY_SECRET_KEY="sk_test_korapay123456",
    KORAPAY_PUBLIC_KEY="pk_live_korapay123456",
    PAYMENT_CHECKOUT_PROVIDER="paystack",
    PAYMENT_PAYOUT_PROVIDER="korapay",
)
def test_gateway_config_admin_vs_public_redaction(monkeypatch):
    # Avoid DB query in PlatformConfig during pure unit test
    monkeypatch.setattr(
        "payments.integrations.config._read_platform_config",
        lambda _k, default: default,
    )

    admin_cfg = get_payment_gateway_config(include_admin_details=True)
    assert admin_cfg["gateways"]["paystack"]["mode"] == "live"
    assert admin_cfg["gateways"]["paystack"]["configured"] is True
    assert admin_cfg["gateways"]["korapay"]["mode"] == "test"
    assert admin_cfg["gateways"]["korapay"]["mode_mismatch"] is True
    assert "sk_test_" in admin_cfg["gateways"]["korapay"]["secret_key_preview"]
    assert len(admin_cfg["warnings"]) >= 2  # key mismatch + checkout/payout mode mismatch

    public_cfg = get_payment_gateway_config(include_admin_details=False)
    serialized = json.dumps(public_cfg)
    assert "secret_key_preview" not in serialized
    assert "public_key_preview" not in serialized
    assert "sk_test_" not in serialized
    assert "sk_live_" not in serialized
    assert public_cfg["subscriptions_provider"] == "paystack"
    assert len(public_cfg["checkout_gateways"]) == 2


def test_korapay_error_classification():
    assert isinstance(classify_korapay_error(KorapayRequestError("timed out")), TemporaryPaymentError)
    assert isinstance(
        classify_korapay_error(KorapayAPIError("Server error", status_code=503)),
        TemporaryPaymentError,
    )
    assert isinstance(
        classify_korapay_error(KorapayAPIError("Invalid bank account", status_code=400)),
        PermanentPaymentError,
    )


def test_korapay_client_initialize_and_disburse_payloads(monkeypatch):
    captured = []

    class FakeResponse:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    def fake_request(self, method, url, json=None, params=None, headers=None, timeout=None):
        captured.append((method, url, json, params, headers))
        if url.endswith("/charges/initialize"):
            return FakeResponse(
                200,
                {
                    "status": True,
                    "message": "Charge created",
                    "data": {
                        "reference": json["reference"],
                        "checkout_url": "https://checkout.korapay.com/KPY-123/pay",
                    },
                },
            )
        if url.endswith("/transactions/disburse"):
            return FakeResponse(
                200,
                {
                    "status": True,
                    "message": "Transfer initiated",
                    "data": {"reference": json["reference"], "status": "processing"},
                },
            )
        if url.endswith("/misc/banks"):
            return FakeResponse(200, {"status": True, "data": [{"code": "058", "name": "GTBank"}]})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(requests.Session, "request", fake_request)

    kc = KorapayClient(
        secret_key="sk_test_kora_secret",
        public_key="pk_test_kora_public",
        base_url="https://api.korapay.com/merchant/api/v1",
    )

    init_resp = kc.initialize_transaction(
        {
            "amount": 250000,
            "email": "buyer@example.com",
            "reference": "SALE_ABC123",
            "callback_url": "https://example.com/callback",
            "metadata": {"sale_reference": "SALE_ABC123", "order_id": "42"},
        }
    )
    assert init_resp["data"]["authorization_url"] == "https://checkout.korapay.com/KPY-123/pay"
    assert captured[0][2]["amount"] == 2500.0
    assert captured[0][4]["Authorization"] == "Bearer sk_test_kora_secret"

    disburse_resp = kc.initiate_transfer(
        {
            "amount": 100000,
            "reference": "wd_test_1",
            "bank_code": "058",
            "account_number": "0123456789",
            "account_name": "Jane Doe",
            "email": "jane@example.com",
            "reason": "Driver payout",
        }
    )
    assert disburse_resp["data"]["status"] == "processing"
    assert captured[1][2]["destination"]["amount"] == 1000.0
    assert captured[1][2]["destination"]["bank_account"]["bank"] == "058"

    kc.list_banks({"country_code": "NG"})
    assert captured[2][4]["Authorization"] == "Bearer pk_test_kora_public"


def test_korapay_batch_strategy_single_loops_disburse_and_isolates_failures(monkeypatch):
    from datetime import date
    import uuid

    disburse_calls = []

    def fake_initiate_transfer(self, payload):
        disburse_calls.append(payload)
        if payload["account_number"] == "0000000000":
            raise KorapayAPIError("Invalid bank account", status_code=400)
        return {"status": True, "data": {"reference": payload["reference"]}}

    monkeypatch.setattr(KorapayClient, "initiate_transfer", fake_initiate_transfer)

    w1 = SimpleNamespace(
        id=uuid.uuid4(),
        amount=100000,
        provider_transfer_ref="wd_single_1",
        paystack_transfer_ref="",
        destination_bank_code="044",
        destination_account_number="1704448806",
        destination_account_name="Good User",
        user=SimpleNamespace(email="good@example.com"),
    )
    w2 = SimpleNamespace(
        id=uuid.uuid4(),
        amount=200000,
        provider_transfer_ref="wd_single_2",
        paystack_transfer_ref="",
        destination_bank_code="044",
        destination_account_number="0000000000",
        destination_account_name="Bad User",
        user=SimpleNamespace(email="bad@example.com"),
    )

    kc = KorapayClient(secret_key="sk_test_kora", public_key="pk_test_kora")
    with override_settings(KORAPAY_BATCH_STRATEGY="single"):
        outcomes = kc.execute_batch_payout([w1, w2], date(2026, 12, 28))

    assert len(disburse_calls) == 2
    assert outcomes[0]["withdrawal"] is w1
    assert outcomes[0]["failed"] is False
    assert outcomes[0]["transfer_code"] == "wd_single_1"
    assert outcomes[1]["withdrawal"] is w2
    assert outcomes[1]["failed"] is True
    assert "Invalid bank account" in outcomes[1]["reason"]


def test_korapay_batch_strategy_normal_calls_bulk_transfer(monkeypatch):
    from datetime import date
    import uuid

    bulk_calls = []

    def fake_bulk_transfer(self, payload):
        bulk_calls.append(payload)
        return {"status": True, "data": {"batch_reference": payload["batch_reference"]}}

    monkeypatch.setattr(KorapayClient, "bulk_transfer", fake_bulk_transfer)

    w1 = SimpleNamespace(
        id=uuid.uuid4(),
        amount=100000,
        provider_transfer_ref="wd_bulk_1",
        destination_bank_code="044",
        destination_account_number="1704448806",
        destination_account_name="Bulk User",
        user=SimpleNamespace(email="bulk@example.com"),
    )

    kc = KorapayClient(secret_key="sk_test_kora", public_key="pk_test_kora")
    with override_settings(KORAPAY_BATCH_STRATEGY="normal"):
        outcomes = kc.execute_batch_payout([w1], date(2026, 12, 28))

    assert len(bulk_calls) == 1
    assert len(bulk_calls[0]["transfers"]) == 1
    assert outcomes[0]["failed"] is False
    assert outcomes[0]["transfer_code"].startswith("BATCH_20261228_")


def test_korapay_batch_strategy_invalid_raises():
    from datetime import date

    kc = KorapayClient(secret_key="sk_test_kora", public_key="pk_test_kora")
    with override_settings(KORAPAY_BATCH_STRATEGY="bogus"):
        with pytest.raises(ValueError, match="Invalid KORAPAY_BATCH_STRATEGY"):
            kc.execute_batch_payout([], date(2026, 12, 28))


@override_settings(KORAPAY_SECRET_KEY="sk_test_webhook_secret")
def test_korapay_webhook_signature_verification():
    body = {
        "event": "charge.success",
        "data": {"reference": "SALE_123", "amount": 5000, "status": "success"},
    }
    raw_data = json.dumps(body["data"], separators=(",", ":")).encode("utf-8")
    sig = hmac.new(b"sk_test_webhook_secret", raw_data, hashlib.sha256).hexdigest()

    assert korapay_webhooks._verify_signature(body, sig) is True
    assert korapay_webhooks._verify_signature(body, "bad_sig") is False


def test_order_payment_and_retry_serializers_accept_korapay():
    s1 = PaymentMethodSerializer(data={"method": "korapay"})
    assert s1.is_valid(), s1.errors

    s2 = PaymentRetrySerializer(data={"order_id": 10, "method": "korapay"})
    assert s2.is_valid(), s2.errors


def test_korapay_callback_redirects(monkeypatch):
    rf = RequestFactory()

    class FakeClient:
        def verify_transaction(self, ref):
            return {"status": True, "data": {"status": "success" if ref == "OK" else "failed"}}

    monkeypatch.setattr("payments.callback.korapay.get_payment_client", lambda _p: FakeClient())

    r_ok = korapay_callback(rf.get("/api/payments/korapay/callback/?reference=OK"))
    assert r_ok.status_code == 302
    assert r_ok["Location"] == "/payment-success/"

    r_fail = korapay_callback(rf.get("/api/payments/korapay/callback/?reference=FAIL"))
    assert r_fail.status_code == 302
    assert r_fail["Location"] == "/payment-failed/"


# ---------------------------------------------------------------------------
# Django DB Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@override_settings(
    PAYSTACK_SECRET_KEY="sk_test_paystack",
    KORAPAY_SECRET_KEY="sk_test_korapay",
)
def test_korapay_webhook_charge_success_and_replay():
    from payments import views as payment_views
    from payments.models import PaystackWebhookLog, Sale, User

    payer = User.objects.create_user(email="buyer_kora@example.com", password="x")
    owner = User.objects.create_user(email="owner_kora@example.com", password="x")
    sale = Sale.objects.create(
        reference="SALE_KORA_001",
        provider_reference="SALE_KORA_001",
        payment_source=Sale.SOURCE_KORAPAY,
        payer=payer,
        business_owner=owner,
        total_amount=500000,
        status="pending",
    )

    body = {
        "event": "charge.success",
        "data": {
            "reference": "SALE_KORA_001",
            "amount": 5000.0,
            "status": "success",
            "payment_method": "bank_transfer",
        },
    }
    raw_bytes = json.dumps(body).encode("utf-8")
    sig = hmac.new(
        b"sk_test_korapay",
        json.dumps(body["data"], separators=(",", ":")).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    factory = APIRequestFactory()
    req = factory.post(
        "/api/webhooks/korapay/",
        data=raw_bytes,
        content_type="application/json",
        HTTP_X_KORAPAY_SIGNATURE=sig,
    )
    res = payment_views.korapay_webhook_view(req)
    assert res.status_code == 200

    sale.refresh_from_db()
    assert sale.status == "in_escrow"
    assert PaystackWebhookLog.objects.filter(provider="korapay", processed=True).count() == 1

    # Replay must return 200 without duplicating log
    req2 = factory.post(
        "/api/webhooks/korapay/",
        data=raw_bytes,
        content_type="application/json",
        HTTP_X_KORAPAY_SIGNATURE=sig,
    )
    res2 = payment_views.korapay_webhook_view(req2)
    assert res2.status_code == 200
    assert res2.data["detail"] == "Webhook already processed"


@pytest.mark.django_db
@override_settings(
    PAYSTACK_SECRET_KEY="sk_test_paystack",
    KORAPAY_SECRET_KEY="sk_test_korapay",
)
def test_set_active_providers_and_bank_code_mapping():
    from payments.models import Bank

    bank = Bank.objects.create(
        country="nigeria",
        code="999992",
        korapay_code="100004",
        name="OPay",
        slug="opay",
    )
    assert bank.get_code_for_provider("paystack") == "999992"
    assert bank.get_code_for_provider("korapay") == "100004"

    set_active_providers(checkout_provider="korapay", payout_provider="korapay")
    assert get_active_checkout_provider() == "korapay"
    assert get_active_payout_provider() == "korapay"


@pytest.mark.django_db
@override_settings(
    PAYSTACK_SECRET_KEY="sk_test_paystack",
    KORAPAY_SECRET_KEY="",
)
def test_set_active_providers_rejects_unconfigured():
    with pytest.raises(ValueError, match="not configured"):
        set_active_providers(payout_provider="korapay")
