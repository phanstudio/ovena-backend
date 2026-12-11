import time
from django.utils import timezone
import secrets
import string
from .otp import (
    OTPManager,
    OTPPurpose,
    OTPError,
    OTPRateLimitError,
    OTPDeliveryError,
    OTPInvalidError,
)
from rest_framework.response import Response
from django.db import IntegrityError
from .delivery import hash_phrase


def start_time() -> float:
    return time.perf_counter()


def calculate_time(start):
    duration = time.perf_counter() - start
    print(f"View took {duration:.4f} seconds")


def mint_driver_pin(order):
    digits = string.digits

    for _ in range(5):  # small retry cap
        code = "".join(secrets.choice(digits) for _ in range(6))

        try:
            order.driver_number = code
            order.save(update_fields=["driver_number"])
            return code

        except IntegrityError:
            continue

    raise Exception("Failed to generate unique PIN")


# When driver verifies:
#:old broken
def verify_resturant_otp(order, otp):
    hashed = hash_phrase(str(otp))
    driver_hash = hash_phrase(str(order.driver_number))
    return hashed == driver_hash


# ── Sending (views / tasks) ───────────────────────────────────────────────────


def request_otp(channel: str, identifier, *, purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP):
    try:
        signature = OTPManager.send(channel=channel, identifier=identifier, purpose=purpose)
        sent_at = timezone.now()
        return Response(
            {
                "detail": "OTP sent.",
                "sent_at": sent_at.strftime("%b %d, %Y %H:%M:%S %Z"),
                "purpose": OTPPurpose.normalize(purpose),
                "otp_signature": signature,
            }
        )
    except OTPRateLimitError as e:
        return Response({"error": str(e)}, status=429)
    except OTPDeliveryError as e:
        return Response({"error": str(e)}, status=502)
    except OTPError as e:
        return Response({"error": str(e)}, status=500)


def request_email_otp(email: str, *, purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP):
    return request_otp(channel="email", identifier=email, purpose=purpose)


def request_phone_otp(phone, external=True, *, purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP):
    if not external:
        return request_otp(channel="phone", identifier=phone, purpose=purpose)
    try:
        pin_id, signature = OTPManager.deliver_sms_externally(phone, purpose=purpose)
        sent_at = timezone.now()
        return Response(
            {
                "detail": "OTP sent.",
                "sent_at": sent_at.strftime("%b %d, %Y %H:%M:%S %Z"),
                "pin_id": pin_id,
                "purpose": OTPPurpose.normalize(purpose),
                "otp_signature": signature,
            }
        )
    except OTPRateLimitError as e:
        return Response({"error": str(e)}, status=429)
    except OTPDeliveryError as e:
        return Response({"error": str(e)}, status=502)
    except OTPError as e:
        return Response({"error": str(e)}, status=500)


# ── Verifying (purpose-scoped & signature-checked) ────────────────────────────


def verify(
    otp_code,
    unverified_id,
    *,
    purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
    signature: str | None = None,
):
    """
    Verifies unverified identifiers with a purpose-scoped, HMAC-signed OTP code.
    """
    identifier = OTPManager.verify(
        otp_code=otp_code,
        purpose=purpose,
        expected_signature=signature,
    )
    if str(unverified_id).strip().lower() != str(identifier).strip().lower():
        raise OTPInvalidError("Invalid OTP")
    return identifier


def verify_phonenumber(
    otp_code,
    unverified_id,
    pin_id,
    *,
    purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP,
    signature: str | None = None,
):
    """
    Verifies unverified phone numbers against an external SMS pin_id bound to `purpose`.
    """
    identifier = OTPManager.verify_externally(
        pin_id,
        code=otp_code,
        purpose=purpose,
        expected_signature=signature,
    )
    if str(unverified_id).strip() != str(identifier).strip():
        raise OTPInvalidError("Invalid OTP")
    return identifier
