from __future__ import annotations

import hashlib
import hmac
import secrets
import string
import time

import requests
from django.conf import settings
from django.core.cache import cache

from common.mail.services import send_otp_email
from common.phone.services import (
    OTP_EXPIRY_MINUTES,
    send_otp_sms,
    send_regular_sms,
    verify_otp,
    PIN_LENGTH,
)
from .exceptions import (
    OTPDeliveryError,
    OTPError,
    OTPGenerationError,
    OTPInvalidError,
    OTPRateLimitError,
)


class OTPPurpose:
    """
    Strict purpose namespaces separating Auth (login/signup) OTPs from
    transactional / security action OTPs. Codes minted for one purpose
    are cryptographically signed and namespaced so they can NEVER be
    verified under another purpose.
    """

    # Public Auth domain (login / signup)
    AUTH_LOGIN_SIGNUP = "auth_login_signup"

    # Non-login Action / Security domains
    PASSWORD_RESET = "password_reset"
    CHANGE_PHONE = "change_phone"
    CHANGE_EMAIL = "change_email"
    PIN_RESET = "pin_reset"
    ACTOR_INTENT = "actor_intent"
    BUSINESS_ACTION = "business_action"
    BANK_CHANGE = "bank_change"
    ONBOARDING_VERIFY = "onboarding_verify"
    STAFF_LINK = "staff_link"
    ADMIN_INVITE = "admin_invite"

    AUTH_PURPOSES = frozenset({AUTH_LOGIN_SIGNUP})
    ACTION_PURPOSES = frozenset(
        {
            PASSWORD_RESET,
            CHANGE_PHONE,
            CHANGE_EMAIL,
            PIN_RESET,
            ACTOR_INTENT,
            BUSINESS_ACTION,
            BANK_CHANGE,
            ONBOARDING_VERIFY,
            STAFF_LINK,
            ADMIN_INVITE,
        }
    )
    ALL_PURPOSES = AUTH_PURPOSES | ACTION_PURPOSES

    @classmethod
    def normalize(cls, purpose: str | None) -> str:
        if not purpose:
            raise ValueError("OTP purpose is required.")
        p = str(purpose).strip().lower()
        if p not in cls.ALL_PURPOSES:
            raise ValueError(
                f"Unknown OTP purpose '{purpose}'. Allowed: {sorted(cls.ALL_PURPOSES)}"
            )
        return p


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _generate_code(length: int = 6) -> str:
    return "".join(secrets.choice(string.digits) for _ in range(length))


def _identifier_fingerprint(identifier) -> str:
    if isinstance(identifier, (bytes, bytearray)):
        return hashlib.sha256(bytes(identifier)).hexdigest()
    return str(identifier).strip().lower()


def _rate_limit_key(purpose: str, channel: str, identifier) -> str:
    fp = _identifier_fingerprint(identifier)
    return f"otp_rate:{purpose}:{channel}:{fp}"


def _lookup_key(purpose: str, code: str) -> str:
    return f"otp_lookup:{purpose}:{code}"


def _external_lookup_key(purpose: str, pin_id: str) -> str:
    return f"otp_ext:{purpose}:{pin_id}"


def sign_otp_purpose(purpose: str, identifier, token_part: str) -> str:
    """
    Generate an HMAC-SHA256 signature binding (purpose, identifier, code/pin_id)
    using Django's SECRET_KEY so validators cryptographically verify sender purpose.
    """
    norm_purpose = OTPPurpose.normalize(purpose)
    fp = _identifier_fingerprint(identifier)
    msg = f"{norm_purpose}:{fp}:{token_part}".encode("utf-8")
    key = str(settings.SECRET_KEY).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify_otp_purpose_signature(
    signature: str, *, purpose: str, identifier, token_part: str
) -> bool:
    if not signature:
        return False
    expected = sign_otp_purpose(purpose, identifier, token_part)
    return hmac.compare_digest(str(signature), expected)


# ─── Core OTP Manager ────────────────────────────────────────────────────────


class OTPManager:
    """
    Purpose-scoped, HMAC-signed, channel-aware OTP system.

    Storage strategy
    ----------------
    Internal OTPs:
        otp_lookup:<purpose>:<code>  -> {"identifier": ..., "purpose": ..., "sig": ...}

    External SMS OTPs (e.g. Termii pin_id):
        otp_ext:<purpose>:<pin_id>   -> {"identifier": ..., "purpose": ..., "sig": ...}

    Rate limiting is per-(purpose, channel, identifier), so public auth OTP
    traffic can never exhaust authenticated security/action OTP quotas.
    """

    CHANNELS = ("email", "phone")

    # ── Public API ────────────────────────────────────────────────────────────

    @classmethod
    def send(
        cls,
        channel: str,
        identifier: str,
        *,
        purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
    ) -> str:
        """
        Rate-limit, generate, sign, store, and deliver an OTP for `purpose`.
        Returns the purpose HMAC signature so callers may optionally surface it.
        """
        if channel not in cls.CHANNELS:
            raise ValueError(
                f"Unknown OTP channel '{channel}'. Choose from {cls.CHANNELS}."
            )
        norm_purpose = OTPPurpose.normalize(purpose)
        cls._enforce_rate_limit(norm_purpose, channel, identifier)
        code, signature = cls._mint_and_store(identifier, purpose=norm_purpose)

        if channel == "email":
            cls._deliver_email(identifier, code)
        elif channel == "phone":
            cls._deliver_sms(identifier, code)
        return signature

    @classmethod
    def send_code(
        cls,
        channel: str,
        identifier: str,
        code: str,
        *,
        purpose: str = OTPPurpose.BUSINESS_ACTION,
    ) -> None:
        """
        Deliver an already-minted code (e.g. from `send_blank`) over a channel.
        """
        if channel not in cls.CHANNELS:
            raise ValueError(
                f"Unknown OTP channel '{channel}'. Choose from {cls.CHANNELS}."
            )
        norm_purpose = OTPPurpose.normalize(purpose)
        cls._enforce_rate_limit(norm_purpose, channel, identifier)

        if channel == "email":
            cls._deliver_email(identifier, code)
        elif channel == "phone":
            cls._deliver_sms(identifier, code)

    @staticmethod
    def send_blank(
        identifier,
        *,
        purpose: str = OTPPurpose.BUSINESS_ACTION,
    ) -> str:
        """
        Mint and store a purpose-signed OTP for an arbitrary payload (e.g. encoded dict bytes)
        without delivering it yet; caller delivers via `send_code`.
        """
        norm_purpose = OTPPurpose.normalize(purpose)
        OTPManager._enforce_rate_limit(norm_purpose, "none", identifier)
        code, _signature = OTPManager._mint_and_store(identifier, purpose=norm_purpose)
        return code

    @staticmethod
    def verify(
        otp_code: str,
        *,
        purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
        expected_signature: str | None = None,
    ):
        """
        Verify a code strictly within `purpose` and validate its HMAC purpose signature.
        Returns the stored identifier (str or bytes) on success.
        Raises OTPInvalidError if wrong, expired, or issued for a different purpose.
        """
        norm_purpose = OTPPurpose.normalize(purpose)
        key = _lookup_key(norm_purpose, str(otp_code))
        lock_key = f"{key}:lock"

        if not cache.add(lock_key, "1", timeout=10):
            raise OTPInvalidError("OTP is invalid or has expired.")

        try:
            payload = cache.get(key)
            if not payload:
                raise OTPInvalidError("OTP is invalid or has expired.")

            if not isinstance(payload, dict) or payload.get("purpose") != norm_purpose:
                raise OTPInvalidError("OTP is invalid for this action.")

            identifier = payload.get("identifier")
            stored_sig = payload.get("sig", "")
            if not verify_otp_purpose_signature(
                stored_sig,
                purpose=norm_purpose,
                identifier=identifier,
                token_part=str(otp_code),
            ):
                raise OTPInvalidError("OTP signature verification failed.")

            if expected_signature and not hmac.compare_digest(
                str(expected_signature), stored_sig
            ):
                raise OTPInvalidError("OTP signature mismatch.")

            cache.delete(key)
            return identifier
        finally:
            cache.delete(lock_key)

    # ── Rate limiting ─────────────────────────────────────────────────────────

    @staticmethod
    def _enforce_rate_limit(purpose: str, channel: str, identifier) -> None:
        now = int(time.time())
        key = _rate_limit_key(purpose, channel, identifier)
        window = settings.RATE_LIMIT_WINDOW
        max_sends = settings.MAX_OTP_SENDS

        attempts: list[int] = cache.get(key, [])
        attempts = [t for t in attempts if now - t < window]

        if len(attempts) >= max_sends:
            raise OTPRateLimitError(
                f"Too many OTP requests on channel '{channel}'. "
                f"Try again in {window // 60} minutes."
            )

        attempts.append(now)
        cache.set(key, attempts, timeout=window)

    # ── Code generation & storage ─────────────────────────────────────────────

    @staticmethod
    def _mint_and_store(identifier, *, purpose: str) -> tuple[str, str]:
        norm_purpose = OTPPurpose.normalize(purpose)
        for _ in range(5):
            code = _generate_code(PIN_LENGTH)
            key = _lookup_key(norm_purpose, code)
            sig = sign_otp_purpose(norm_purpose, identifier, code)
            record = {
                "identifier": identifier,
                "purpose": norm_purpose,
                "sig": sig,
            }
            if cache.add(key, record, timeout=settings.OTP_EXPIRY):
                return code, sig
        raise OTPGenerationError(
            "Could not generate a unique OTP after 5 attempts. Please try again."
        )

    # ── Delivery ──────────────────────────────────────────────────────────────

    @staticmethod
    def _deliver_email(email: str, code: str) -> None:
        try:
            send_otp_email(email, code, round(settings.OTP_EXPIRY / 60))
        except Exception as exc:
            raise OTPDeliveryError(
                f"Failed to send OTP email to {email}: {exc}"
            ) from exc

    @staticmethod
    def _deliver_sms(phone_number: str, code: str) -> None:
        sms = f"Your verification code is {code}. Valid for {OTP_EXPIRY_MINUTES} minutes."
        try:
            send_regular_sms(phone_number, sms)
        except requests.RequestException as exc:
            raise OTPDeliveryError(
                f"Failed to send OTP SMS to {phone_number}: {exc}"
            ) from exc

    # ── External SMS Delivery (Termii pin_id with purpose binding) ────────────

    @classmethod
    def deliver_sms_externally(
        cls,
        phone_number: str,
        *,
        purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
    ) -> tuple[str, str]:
        """
        Send SMS OTP via external provider and store a signed purpose binding
        under `otp_ext:<purpose>:<pin_id>` so validators reject cross-purpose replay.
        Returns (pin_id, purpose_signature).
        """
        norm_purpose = OTPPurpose.normalize(purpose)
        cls._enforce_rate_limit(norm_purpose, "phone", phone_number)
        try:
            pin_id = send_otp_sms(phone_number)
        except requests.RequestException as exc:
            raise OTPDeliveryError(
                f"Failed to send OTP SMS to {phone_number}: {exc}"
            ) from exc

        sig = sign_otp_purpose(norm_purpose, phone_number, str(pin_id))
        cache.set(
            _external_lookup_key(norm_purpose, str(pin_id)),
            {
                "identifier": str(phone_number),
                "purpose": norm_purpose,
                "sig": sig,
            },
            timeout=settings.OTP_EXPIRY,
        )
        return str(pin_id), sig

    @classmethod
    def verify_externally(
        cls,
        otp_id: str,
        code: str,
        *,
        purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
        expected_signature: str | None = None,
    ) -> str:
        """
        Verify an external SMS OTP pin_id strictly against its signed purpose binding.
        """
        norm_purpose = OTPPurpose.normalize(purpose)
        ext_key = _external_lookup_key(norm_purpose, str(otp_id))
        binding = cache.get(ext_key)
        if not isinstance(binding, dict) or binding.get("purpose") != norm_purpose:
            raise OTPInvalidError("OTP is invalid, expired, or does not match this action.")

        stored_sig = binding.get("sig", "")
        if not verify_otp_purpose_signature(
            stored_sig,
            purpose=norm_purpose,
            identifier=binding.get("identifier"),
            token_part=str(otp_id),
        ):
            raise OTPInvalidError("OTP signature verification failed.")

        if expected_signature and not hmac.compare_digest(
            str(expected_signature), stored_sig
        ):
            raise OTPInvalidError("OTP signature mismatch.")

        try:
            verified, identifier = verify_otp(otp_id, code)
            if verified:
                cache.delete(ext_key)
                return identifier
            raise requests.RequestException("Provider returned unverified")
        except requests.RequestException:
            raise OTPInvalidError("OTP is invalid or has expired.")
