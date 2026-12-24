from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import Any


class BasePaymentClient(ABC):
    """Common polymorphic interface for Checkout and Payout payment gateways."""

    provider_name: str = ""
    requires_transfer_recipient: bool = False

    @abstractmethod
    def get_callback_url(self) -> str:
        """Return the configured redirect/callback URL for this provider."""
        pass

    def is_destination_ready(self, account: Any) -> bool:
        """Return True when the payout account has all required details for this provider."""
        if not account:
            return False
        if self.requires_transfer_recipient:
            return bool(account.get_recipient_code())
        return bool(
            getattr(account, "bank_code", "")
            and getattr(account, "bank_account_number", "")
            and getattr(account, "bank_account_name", "")
        )

    @abstractmethod
    def initialize_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def verify_transaction(self, reference: str) -> dict[str, Any]:
        pass

    @abstractmethod
    def initiate_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def bulk_transfer(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def verify_transfer(self, reference: str) -> dict[str, Any]:
        pass

    @abstractmethod
    def fetch_transfer(self, transfer_code: str) -> dict[str, Any]:
        pass

    @abstractmethod
    def execute_realtime_payout(self, withdrawal: Any) -> str:
        """Dispatch a single withdrawal and return the provider transfer code."""
        pass

    @abstractmethod
    def execute_batch_payout(self, withdrawals: list[Any], run_date: date) -> list[dict[str, Any]]:
        """
        Dispatch a batch of withdrawals and return normalized per-item results:
        [{"withdrawal": w, "transfer_code": str, "failed": bool, "reason": str}]
        """
        pass

    @abstractmethod
    def fetch_payout_for_reconciliation(self, withdrawal: Any) -> dict[str, Any]:
        """
        Fetch remote payout state normalized for reconciliation:
        {
            "amount_kobo": int,
            "status": str,
            "recipient_matches": bool,
            "local_recipient": str,
            "provider_recipient": str,
        }
        """
        pass

    @abstractmethod
    def list_banks(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def verify_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass
