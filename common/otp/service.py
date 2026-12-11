"""
Multi-channel OTP dispatch service with automated carrier fallback,
plus separated AuthOTPService (login/signup) and ActionOTPService (security/transactional).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import logging

from common.otp.base import OTPManager, OTPPurpose
from common.otp.exceptions import OTPDeliveryError, OTPInvalidError

logger = logging.getLogger(__name__)


class BaseMultiChannelOTPService(ABC):
    """
    Abstract base service defining the contract for multi-channel / multi-cast OTP delivery.
    """

    @classmethod
    @abstractmethod
    def send_with_fallback(
        cls,
        phone_number: str | None,
        email: str | None,
        prefer_email: bool = False,
        *,
        purpose: str = OTPPurpose.ACTOR_INTENT,
    ) -> dict:
        """
        Deliver OTP across channels with automated fallback capability.
        Returns:
            {"channel_used": str, "fallback": bool, "purpose": str, "signature": str}
        """
        pass


class MultiChannelOTPService(BaseMultiChannelOTPService):
    """
    High-level OTP delivery service that coordinates channel fallback policies
    while enforcing strict OTP purpose scoping.
    """

    @classmethod
    def send_with_fallback(
        cls,
        phone_number: str | None,
        email: str | None,
        prefer_email: bool = False,
        *,
        purpose: str = OTPPurpose.ACTOR_INTENT,
    ) -> dict:
        norm_purpose = OTPPurpose.normalize(purpose)

        if prefer_email and email:
            sig = OTPManager.send(channel="email", identifier=email, purpose=norm_purpose)
            return {
                "channel_used": "email",
                "fallback": False,
                "purpose": norm_purpose,
                "signature": sig,
            }

        if phone_number:
            try:
                sig = OTPManager.send(
                    channel="phone", identifier=phone_number, purpose=norm_purpose
                )
                return {
                    "channel_used": "phone",
                    "fallback": False,
                    "purpose": norm_purpose,
                    "signature": sig,
                }
            except (OTPDeliveryError, Exception) as exc:
                logger.warning(
                    "SMS delivery failed for %s (purpose=%s), falling back to email: %s",
                    phone_number,
                    norm_purpose,
                    exc,
                )
                if email:
                    sig = OTPManager.send(
                        channel="email", identifier=email, purpose=norm_purpose
                    )
                    return {
                        "channel_used": "email",
                        "fallback": True,
                        "purpose": norm_purpose,
                        "signature": sig,
                    }
                raise exc

        if email:
            sig = OTPManager.send(channel="email", identifier=email, purpose=norm_purpose)
            return {
                "channel_used": "email",
                "fallback": False,
                "purpose": norm_purpose,
                "signature": sig,
            }

        raise ValueError("Neither phone number nor email was provided for OTP delivery.")


class AuthOTPService:
    """
    Dedicated OTP facade for public login/signup flows ONLY (`auth_login_signup`).
    Enforces IdentityBan checks before sending and guarantees auth OTPs stay
    isolated from all transactional/security actions.
    """

    PURPOSE = OTPPurpose.AUTH_LOGIN_SIGNUP

    @classmethod
    def check_not_banned(cls, *, phone: str | None = None, email: str | None = None) -> None:
        from accounts.services.penalties import check_identity_banned

        if check_identity_banned(phone=phone, email=email):
            raise PermissionError("This identity is restricted from accessing the platform.")

    @classmethod
    def send_email(cls, email: str) -> str:
        cls.check_not_banned(email=email)
        return OTPManager.send(channel="email", identifier=email, purpose=cls.PURPOSE)

    @classmethod
    def send_phone_external(cls, phone_number: str) -> tuple[str, str]:
        cls.check_not_banned(phone=phone_number)
        return OTPManager.deliver_sms_externally(phone_number, purpose=cls.PURPOSE)

    @classmethod
    def verify_email(cls, otp_code: str, expected_email: str, *, signature: str | None = None) -> str:
        identifier = OTPManager.verify(
            otp_code=otp_code,
            purpose=cls.PURPOSE,
            expected_signature=signature,
        )
        if str(identifier).strip().lower() != str(expected_email).strip().lower():
            raise OTPInvalidError("Invalid OTP")
        return identifier

    @classmethod
    def verify_phone_external(
        cls,
        otp_code: str,
        expected_phone: str,
        pin_id: str,
        *,
        signature: str | None = None,
    ) -> str:
        identifier = OTPManager.verify_externally(
            pin_id,
            code=otp_code,
            purpose=cls.PURPOSE,
            expected_signature=signature,
        )
        if str(identifier).strip() != str(expected_phone).strip():
            raise OTPInvalidError("Invalid OTP")
        return identifier


class ActionOTPService:
    """
    Dedicated OTP facade for non-login actions (password reset, phone/email change,
    PIN reset, actor intent, business actions, bank changes, onboarding verify).
    Rejects `auth_login_signup` to prevent cross-domain misuse.
    """

    @classmethod
    def _validate_action_purpose(cls, purpose: str) -> str:
        norm = OTPPurpose.normalize(purpose)
        if norm not in OTPPurpose.ACTION_PURPOSES:
            raise ValueError(
                f"Purpose '{norm}' is not an action OTP purpose. Use AuthOTPService for login/signup."
            )
        return norm

    @classmethod
    def send(cls, *, channel: str, identifier: str, purpose: str) -> str:
        norm = cls._validate_action_purpose(purpose)
        return OTPManager.send(channel=channel, identifier=identifier, purpose=norm)

    @classmethod
    def send_with_fallback(
        cls,
        *,
        phone_number: str | None,
        email: str | None,
        purpose: str,
        prefer_email: bool = False,
    ) -> dict:
        norm = cls._validate_action_purpose(purpose)
        return MultiChannelOTPService.send_with_fallback(
            phone_number=phone_number,
            email=email,
            prefer_email=prefer_email,
            purpose=norm,
        )

    @classmethod
    def send_phone_external(cls, phone_number: str, *, purpose: str) -> tuple[str, str]:
        norm = cls._validate_action_purpose(purpose)
        return OTPManager.deliver_sms_externally(phone_number, purpose=norm)

    @classmethod
    def verify(
        cls,
        *,
        otp_code: str,
        purpose: str,
        expected_identifier: str | None = None,
        signature: str | None = None,
    ):
        norm = cls._validate_action_purpose(purpose)
        identifier = OTPManager.verify(
            otp_code=otp_code,
            purpose=norm,
            expected_signature=signature,
        )
        if expected_identifier is not None:
            if str(identifier).strip().lower() != str(expected_identifier).strip().lower():
                raise OTPInvalidError("Invalid OTP")
        return identifier

    @classmethod
    def verify_phone_external(
        cls,
        *,
        otp_code: str,
        expected_phone: str,
        pin_id: str,
        purpose: str,
        signature: str | None = None,
    ) -> str:
        norm = cls._validate_action_purpose(purpose)
        identifier = OTPManager.verify_externally(
            pin_id,
            code=otp_code,
            purpose=norm,
            expected_signature=signature,
        )
        if str(identifier).strip() != str(expected_phone).strip():
            raise OTPInvalidError("Invalid OTP")
        return identifier
