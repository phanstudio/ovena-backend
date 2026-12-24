from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BasePaymentClient(ABC):
    """Common interface for Checkout and Payout payment gateways."""

    provider_name: str = ""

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
    def list_banks(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def verify_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass
