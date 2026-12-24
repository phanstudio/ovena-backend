from __future__ import annotations

from typing import Any

from django.conf import settings

SUPPORTED_PROVIDERS = ("paystack", "korapay")
SUBSCRIPTIONS_PROVIDER = "paystack"

PLATFORM_CONFIG_CHECKOUT_KEY = "payment_checkout_provider"
PLATFORM_CONFIG_PAYOUT_KEY = "payment_payout_provider"

GATEWAY_CAPABILITIES: dict[str, dict[str, bool]] = {
    "paystack": {
        "checkout": True,
        "payouts": True,
        "subscriptions": True,
        "saved_cards": True,
    },
    "korapay": {
        "checkout": True,
        "payouts": True,
        "subscriptions": False,
        "saved_cards": False,
    },
}


def detect_key_mode(key: str | None) -> str:
    """Detect whether an API key is live, test, unconfigured, or unknown."""
    raw = (key or "").strip()
    if not raw:
        return "unconfigured"
    lowered = raw.lower()
    if lowered.startswith(("sk_live_", "pk_live_")):
        return "live"
    if lowered.startswith(("sk_test_", "pk_test_")):
        return "test"
    return "unknown"


def mask_key(key: str | None) -> str:
    """Mask an API key for admin-only diagnostics. Never expose raw keys."""
    raw = (key or "").strip()
    if not raw:
        return ""
    if len(raw) <= 12:
        return f"{raw[:4]}****"
    prefix_len = 8 if raw.lower().startswith(("sk_live_", "sk_test_", "pk_live_", "pk_test_")) else 6
    return f"{raw[:prefix_len]}****{raw[-4:]}"


def _read_platform_config(key: str, default: str) -> str:
    try:
        from payments.models import PlatformConfig

        val = PlatformConfig.get(key, default=None)
        if val:
            normalized = str(val).strip().lower()
            if normalized in SUPPORTED_PROVIDERS:
                return normalized
    except Exception:
        # Safe during migrations / early startup before DB is ready
        pass
    return (default or "paystack").strip().lower()


def get_active_checkout_provider() -> str:
    default = getattr(settings, "PAYMENT_CHECKOUT_PROVIDER", "paystack")
    provider = _read_platform_config(PLATFORM_CONFIG_CHECKOUT_KEY, default)
    return provider if provider in SUPPORTED_PROVIDERS else "paystack"


def get_active_payout_provider() -> str:
    default = getattr(settings, "PAYMENT_PAYOUT_PROVIDER", "paystack")
    provider = _read_platform_config(PLATFORM_CONFIG_PAYOUT_KEY, default)
    return provider if provider in SUPPORTED_PROVIDERS else "paystack"


def _provider_keys(provider: str) -> tuple[str, str]:
    if provider == "paystack":
        return (
            getattr(settings, "PAYSTACK_SECRET_KEY", "") or "",
            getattr(settings, "PAYSTACK_PUBLIC_KEY", "") or "",
        )
    if provider == "korapay":
        return (
            getattr(settings, "KORAPAY_SECRET_KEY", "") or "",
            getattr(settings, "KORAPAY_PUBLIC_KEY", "") or "",
        )
    raise ValueError(f"Unsupported payment provider: {provider}")


def is_provider_configured(provider: str) -> bool:
    if provider not in SUPPORTED_PROVIDERS:
        return False
    secret_key, _ = _provider_keys(provider)
    return bool(secret_key.strip())


def get_gateway_status(provider: str, *, include_admin_details: bool = True) -> dict[str, Any]:
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported payment provider: {provider}")

    secret_key, public_key = _provider_keys(provider)
    secret_mode = detect_key_mode(secret_key)
    public_mode = detect_key_mode(public_key)
    configured = bool(secret_key.strip())

    mode_mismatch = (
        secret_mode in ("live", "test")
        and public_mode in ("live", "test")
        and secret_mode != public_mode
    )

    if provider == "paystack":
        callback_url = getattr(settings, "PAYSTACK_CALLBACK_URL", "")
        webhook_url = getattr(settings, "PAYSTACK_WEBHOOK_URL", "") or "/api/webhooks/paystack/"
    else:
        callback_url = getattr(settings, "KORAPAY_CALLBACK_URL", "")
        webhook_url = getattr(settings, "KORAPAY_WEBHOOK_URL", "") or "/api/webhooks/korapay/"

    payload: dict[str, Any] = {
        "provider": provider,
        "configured": configured,
        "mode": secret_mode,
        "capabilities": dict(GATEWAY_CAPABILITIES[provider]),
    }

    if include_admin_details:
        payload.update(
            {
                "secret_key_mode": secret_mode,
                "public_key_mode": public_mode,
                "mode_mismatch": mode_mismatch,
                "secret_key_preview": mask_key(secret_key),
                "public_key_preview": mask_key(public_key),
                "webhook_url": webhook_url,
                "callback_url": callback_url,
            }
        )

    return payload


def get_payment_gateway_config(*, include_admin_details: bool = True) -> dict[str, Any]:
    checkout_provider = get_active_checkout_provider()
    payout_provider = get_active_payout_provider()

    gateways = {
        p: get_gateway_status(p, include_admin_details=include_admin_details)
        for p in SUPPORTED_PROVIDERS
    }

    if not include_admin_details:
        return {
            "default_checkout_provider": checkout_provider,
            "subscriptions_provider": SUBSCRIPTIONS_PROVIDER,
            "checkout_gateways": [
                {
                    "provider": g["provider"],
                    "configured": g["configured"],
                    "mode": g["mode"],
                }
                for g in gateways.values()
                if g["capabilities"].get("checkout")
            ],
        }

    warnings: list[str] = []
    for name, info in gateways.items():
        if info.get("mode_mismatch"):
            warnings.append(
                f"{name} has mismatched key modes (secret={info['secret_key_mode']}, public={info['public_key_mode']})."
            )

    if not gateways[checkout_provider]["configured"]:
        warnings.append(f"Active checkout provider '{checkout_provider}' is not configured.")
    if not gateways[payout_provider]["configured"]:
        warnings.append(f"Active payout provider '{payout_provider}' is not configured.")

    checkout_mode = gateways[checkout_provider]["mode"]
    payout_mode = gateways[payout_provider]["mode"]
    if checkout_mode in ("live", "test") and payout_mode in ("live", "test") and checkout_mode != payout_mode:
        warnings.append(
            f"Mode mismatch between checkout ({checkout_provider}={checkout_mode}) and payouts ({payout_provider}={payout_mode})."
        )

    return {
        "active_routing": {
            "default_checkout_provider": checkout_provider,
            "payout_provider": payout_provider,
            "subscriptions_provider": SUBSCRIPTIONS_PROVIDER,
        },
        "gateways": gateways,
        "warnings": warnings,
    }


def set_active_providers(
    *,
    checkout_provider: str | None = None,
    payout_provider: str | None = None,
) -> dict[str, str]:
    from payments.models import PlatformConfig

    updated: dict[str, str] = {}

    if checkout_provider is not None:
        normalized = checkout_provider.strip().lower()
        if normalized not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported checkout provider: {checkout_provider}")
        if not is_provider_configured(normalized):
            raise ValueError(f"Cannot activate checkout provider '{normalized}': credentials are not configured.")
        PlatformConfig.objects.update_or_create(
            key=PLATFORM_CONFIG_CHECKOUT_KEY,
            defaults={
                "value": normalized,
                "description": "Default checkout payment gateway provider",
            },
        )
        updated["default_checkout_provider"] = normalized

    if payout_provider is not None:
        normalized = payout_provider.strip().lower()
        if normalized not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported payout provider: {payout_provider}")
        if not is_provider_configured(normalized):
            raise ValueError(f"Cannot activate payout provider '{normalized}': credentials are not configured.")
        PlatformConfig.objects.update_or_create(
            key=PLATFORM_CONFIG_PAYOUT_KEY,
            defaults={
                "value": normalized,
                "description": "Active payout/withdrawal payment gateway provider",
            },
        )
        updated["payout_provider"] = normalized

    return updated
