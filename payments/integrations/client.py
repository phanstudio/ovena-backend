from __future__ import annotations

from .config import get_active_checkout_provider, get_active_payout_provider
from .korapay.client import KorapayClient
from .paystack.client import PaystackClient

_CLIENT_REGISTRY = {
    "paystack": PaystackClient,
    "korapay": KorapayClient,
}


def get_payment_client(provider: str | None = None, *, purpose: str = "checkout"):
    """
    Factory returning the configured payment client for the requested provider.
    - If `provider` is omitted, resolves the active provider for `purpose`
      ("checkout", "payout", or "subscriptions").
    """
    if provider is None:
        if purpose == "payout":
            provider = get_active_payout_provider()
        elif purpose == "subscriptions":
            provider = "paystack"
        else:
            provider = get_active_checkout_provider()

    normalized = str(provider).strip().lower()
    client_cls = _CLIENT_REGISTRY.get(normalized)
    if client_cls is None:
        raise ValueError(f"Unknown payment provider: {provider}")
    return client_cls()
