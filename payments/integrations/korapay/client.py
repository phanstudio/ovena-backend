from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import requests
from django.conf import settings

from payments.integrations.base import BasePaymentClient
from payments.integrations.korapay.errors import KorapayAPIError, KorapayRequestError

logger = logging.getLogger(__name__)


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
    requires_transfer_recipient = False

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

    def get_callback_url(self) -> str:
        return getattr(settings, "KORAPAY_CALLBACK_URL", "")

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

    def execute_realtime_payout(self, withdrawal: Any) -> str:
        transfer_ref = withdrawal.provider_transfer_ref or withdrawal.paystack_transfer_ref
        payload = {
            "amount": int(withdrawal.amount),
            "reference": transfer_ref,
            "bank_code": withdrawal.destination_bank_code,
            "account_number": withdrawal.destination_account_number,
            "account_name": withdrawal.destination_account_name,
            "email": getattr(withdrawal.user, "email", ""),
            "reason": f"Withdrawal {withdrawal.id}",
        }
        result = self.initiate_transfer(payload).get("data", {})
        return result.get("reference") or transfer_ref or ""

    def execute_batch_payout(self, withdrawals: list[Any], run_date) -> list[dict[str, Any]]:
        strategy = settings.KORAPAY_BATCH_STRATEGY.strip().lower()
        if strategy not in ("single", "normal"):
            raise ValueError(
                f"Invalid KORAPAY_BATCH_STRATEGY={strategy!r}. Expected 'single' or 'normal'."
            )

        if strategy == "single":
            outcomes: list[dict[str, Any]] = []
            for w in withdrawals:
                try:
                    transfer_code = self.execute_realtime_payout(w)
                    outcomes.append(
                        {
                            "withdrawal": w,
                            "transfer_code": transfer_code,
                            "failed": False,
                            "reason": "",
                        }
                    )
                except KorapayAPIError as exc:
                    logger.warning(
                        "payments.korapay.batch_single.rejected",
                        extra={"withdrawal_id": str(w.id), "error": str(exc)},
                    )
                    outcomes.append(
                        {
                            "withdrawal": w,
                            "transfer_code": "",
                            "failed": True,
                            "reason": str(exc),
                        }
                    )
                except Exception as exc:
                    # Unknown network/5xx outcome: leave in processing for reconciliation
                    logger.exception(
                        "payments.korapay.batch_single.outcome_unknown",
                        extra={"withdrawal_id": str(w.id), "error": str(exc)},
                    )
                    outcomes.append(
                        {
                            "withdrawal": w,
                            "transfer_code": "",
                            "failed": False,
                            "reason": "",
                        }
                    )
            return outcomes

        batch_ref = f"BATCH_{run_date.strftime('%Y%m%d')}_{withdrawals[0].id.hex[:8]}"
        transfers = [
            {
                "amount": int(w.amount),
                "reference": w.provider_transfer_ref,
                "bank_code": w.destination_bank_code,
                "account_number": w.destination_account_number,
                "account_name": w.destination_account_name,
                "email": getattr(w.user, "email", ""),
                "reason": f"Batch payout {run_date.isoformat()}",
            }
            for w in withdrawals
        ]
        result = self.bulk_transfer(
            {
                "batch_reference": batch_ref,
                "description": f"Batch payout {run_date.isoformat()}",
                "currency": "NGN",
                "transfers": transfers,
            }
        )
        batch_data = result.get("data") or {}
        batch_code = batch_data.get("batch_reference") or batch_ref
        return [
            {
                "withdrawal": w,
                "transfer_code": batch_code,
                "failed": False,
                "reason": "",
            }
            for w in withdrawals
        ]

    def fetch_payout_for_reconciliation(self, withdrawal: Any) -> dict[str, Any]:
        lookup = withdrawal.provider_transfer_ref or withdrawal.provider_transfer_code
        data = self.verify_transfer(lookup).get("data", {})
        amount_kobo = data.get("amount_kobo")
        if amount_kobo is None:
            amount_kobo = naira_to_kobo(data.get("amount"))

        dest = data.get("destination") or data.get("bank_account") or {}
        bank_acct = dest.get("bank_account") if isinstance(dest.get("bank_account"), dict) else dest
        provider_acct = (bank_acct.get("account_number") or bank_acct.get("account") or "").strip()
        local_acct = withdrawal.destination_account_number
        recipient_matches = not (local_acct and provider_acct and provider_acct != local_acct)
        return {
            "amount_kobo": amount_kobo,
            "status": data.get("status", ""),
            "recipient_matches": recipient_matches,
            "local_recipient": local_acct,
            "provider_recipient": provider_acct,
        }

    def list_banks(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        params = {"countryCode": (payload or {}).get("country_code", "NG")}
        return self._request("GET", "/misc/banks", params=params, use_public_key=True)

    def verify_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = {
            "bank": payload["bank_code"],
            "account": payload["account_number"],
        }
        return self._request("POST", "/misc/banks/resolve", json_body=body)
