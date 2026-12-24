from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import requests
from django.conf import settings

from payments.integrations.base import BasePaymentClient
from payments.integrations.korapay.errors import KorapayAPIError, KorapayRequestError


def kobo_to_naira(amount_kobo: int) -> float:
    """Convert integer kobo to a 2-decimal-place Naira numeric value for Korapay."""
    naira = (Decimal(int(amount_kobo)) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return float(naira)


def naira_to_kobo(amount_naira: Any) -> int:
    """Convert a Naira decimal/float/string amount from Korapay back to integer kobo."""
    if amount_naira is None or amount_naira == "":
        return 0
    kobo = (Decimal(str(amount_naira)) * Decimal("100")).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(kobo)


class KorapayClient(BasePaymentClient):
    """HTTP client for Korapay (Kora) Checkout, Payouts, and Bank APIs."""

    provider_name = "korapay"

    def __init__(
        self,
        secret_key: str | None = None,
        public_key: str | None = None,
        base_url: str | None = None,
        timeout: int = 20,
    ):
        self.secret_key = (
            secret_key if secret_key is not None else getattr(settings, "KORAPAY_SECRET_KEY", "")
        )
        self.public_key = (
            public_key if public_key is not None else getattr(settings, "KORAPAY_PUBLIC_KEY", "")
        )
        self.base_url = (
            base_url or getattr(settings, "KORAPAY_BASE_URL", "https://api.korapay.com/merchant/api/v1")
        ).rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()

    def _headers(self, *, use_public_key: bool = False) -> dict[str, str]:
        token = self.public_key if use_public_key else self.secret_key
        if not token:
            key_name = "KORAPAY_PUBLIC_KEY" if use_public_key else "KORAPAY_SECRET_KEY"
            raise KorapayAPIError(f"{key_name} is not configured")
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        use_public_key: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            resp = self._session.request(
                method=method.upper(),
                url=url,
                json=json_body,
                params=params,
                headers=self._headers(use_public_key=use_public_key),
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise KorapayRequestError(str(exc)) from exc

        try:
            body = resp.json()
        except ValueError as exc:
            if resp.status_code >= 500:
                raise KorapayRequestError(f"Korapay HTTP {resp.status_code}: {resp.text[:200]}") from exc
            raise KorapayAPIError(
                message=f"Unexpected non-JSON response from Korapay (HTTP {resp.status_code})",
                status_code=resp.status_code,
            ) from exc

        if resp.status_code >= 500:
            raise KorapayRequestError(
                body.get("message") or f"Korapay server error (HTTP {resp.status_code})"
            )

        if not isinstance(body, dict):
            raise KorapayRequestError("Unexpected response type from Korapay")

        if resp.status_code >= 400 or not body.get("status"):
            message = body.get("message") or f"Korapay request failed (HTTP {resp.status_code})"
            raise KorapayAPIError(message=message, status_code=resp.status_code, payload=body)

        return body

    def initialize_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        Initialize a Korapay Checkout Redirect charge.
        Accepts normalized payload (amount in kobo, email, reference, metadata, callback_url).
        Returns normalized response with data.authorization_url + data.checkout_url + data.reference.
        """
        amount_kobo = payload["amount"]
        email = payload["email"]
        reference = payload["reference"]
        customer_name = payload.get("customer_name") or email.split("@")[0]

        redirect_url = (
            payload.get("redirect_url")
            or payload.get("callback_url")
            or getattr(settings, "KORAPAY_CALLBACK_URL", "")
        )
        notification_url = payload.get("notification_url") or getattr(settings, "KORAPAY_WEBHOOK_URL", "")

        body: dict[str, Any] = {
            "amount": kobo_to_naira(amount_kobo),
            "currency": payload.get("currency", "NGN"),
            "reference": reference,
            "narration": payload.get("narration") or f"Payment {reference}",
            "customer": {
                "name": customer_name,
                "email": email,
            },
            "merchant_bears_cost": payload.get("merchant_bears_cost", False),
        }
        if redirect_url:
            body["redirect_url"] = redirect_url
        if notification_url:
            body["notification_url"] = notification_url
        if payload.get("metadata"):
            # Korapay metadata supports flat key/value pairs (max 5 keys or string values);
            # send compact stringified top-level identifiers for safe acceptance.
            raw_meta = payload["metadata"]
            safe_meta = {}
            for k in ("sale_reference", "order_id", "order_number", "business_owner_id", "driver_id"):
                if k in raw_meta and raw_meta[k] is not None:
                    safe_meta[k] = str(raw_meta[k])
            if safe_meta:
                body["metadata"] = safe_meta

        resp = self._request("POST", "/charges/initialize", json_body=body)
        data = dict(resp.get("data") or {})
        checkout_url = data.get("checkout_url", "")
        data.setdefault("authorization_url", checkout_url)
        data.setdefault("reference", reference)
        return {**resp, "data": data}

    def verify_transaction(self, reference: str) -> dict[str, Any]:
        resp = self._request("GET", f"/charges/{reference}")
        data = dict(resp.get("data") or {})
        if "amount" in data:
            data["amount_kobo"] = naira_to_kobo(data.get("amount"))
        return {**resp, "data": data}

    def initiate_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        Initiate a single Korapay bank payout.
        Expects amount in kobo, reference, bank_code, account_number, account_name, email, reason.
        """
        amount_kobo = payload["amount"]
        reference = payload["reference"]
        customer_name = payload.get("account_name") or payload.get("customer_name") or "Recipient"
        customer_email = payload.get("email") or getattr(settings, "DEFAULT_PAYMENT_EMAIL", "payouts@ovena.app")

        body = {
            "reference": reference,
            "destination": {
                "type": "bank_account",
                "amount": kobo_to_naira(amount_kobo),
                "currency": payload.get("currency", "NGN"),
                "narration": payload.get("reason") or payload.get("narration") or f"Withdrawal {reference}",
                "bank_account": {
                    "bank": payload["bank_code"],
                    "account": payload["account_number"],
                },
                "customer": {
                    "name": customer_name,
                    "email": customer_email,
                },
            },
        }
        resp = self._request("POST", "/transactions/disburse", json_body=body)
        data = dict(resp.get("data") or {})
        data.setdefault("reference", reference)
        return {**resp, "data": data}

    def bulk_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        Initiate a Korapay bulk bank disbursement.
        Expects batch_reference, description, currency, and transfers list (each with amount in kobo).
        """
        default_email = getattr(settings, "DEFAULT_PAYMENT_EMAIL", "payouts@ovena.app")
        payouts = []
        for item in payload.get("transfers", []):
            payouts.append(
                {
                    "reference": item["reference"],
                    "amount": kobo_to_naira(item["amount"]),
                    "type": "bank_account",
                    "narration": item.get("reason") or item.get("narration") or "Batch payout",
                    "bank_account": {
                        "bank": item["bank_code"],
                        "account": item["account_number"],
                    },
                    "customer": {
                        "name": item.get("account_name") or "Recipient",
                        "email": item.get("email") or default_email,
                    },
                }
            )

        body = {
            "batch_reference": payload["batch_reference"],
            "description": payload.get("description") or f"Batch payout {payload['batch_reference']}",
            "merchant_bears_cost": payload.get("merchant_bears_cost", True),
            "currency": payload.get("currency", "NGN"),
            "payouts": payouts,
        }
        return self._request("POST", "/transactions/disburse/bulk", json_body=body)

    def verify_transfer(self, reference: str) -> dict[str, Any]:
        resp = self._request("GET", f"/transactions/disburse/{reference}")
        data = dict(resp.get("data") or {})
        if "amount" in data:
            data["amount_kobo"] = naira_to_kobo(data.get("amount"))
        return {**resp, "data": data}

    def fetch_transfer(self, transfer_code: str) -> dict[str, Any]:
        return self.verify_transfer(transfer_code)

    def list_banks(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        params = {"countryCode": (payload or {}).get("country_code", "NG")}
        return self._request("GET", "/misc/banks", params=params, use_public_key=True)

    def verify_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = {
            "bank": payload["bank_code"],
            "account": payload["account_number"],
        }
        return self._request("POST", "/misc/banks/resolve", json_body=body)
