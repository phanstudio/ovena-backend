from __future__ import annotations

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from accounts.serializers import InS
from accounts.services.penalties import check_identity_banned
from accounts.services.profiles import PROFILE_CUSTOMER, has_profile
from authflow.services import (
    OTPInvalidError,
    request_email_otp,
    request_phone_otp,
    verify,
    verify_phonenumber,
)
from authflow.services.jwt import issue_jwt_for_user, issue_jwt_for_user_with_plan
from common.otp import ActionOTPService, OTPPurpose, sign_otp_purpose
from common.phone.utils import get_phone_number
from common.views import (
    BaseAuthenticatedAPIView,
    BaseBusinessAdminAPIView,
    OvenaBaseAPIView,
)

User = get_user_model()

# ─── Purpose-Scoped Base OTP Sender & Validator Views ────────────────────────


class BaseOTPSendView(OvenaBaseAPIView):
    """
    Reusable base view for sending purpose-scoped, HMAC-signed OTPs.
    Every subclass MUST declare `otp_purpose` (from `OTPPurpose`).
    """

    permission_classes = [AllowAny]
    allow_suspended = True
    otp_purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP

    def request_data(self, vd):
        raise NotImplementedError("Subclasses must implement request_data(vd).")

    def post(self, request):
        vd = self.get_validated_data()
        return self.request_data(vd)


class BaseOTPVerifyView(OvenaBaseAPIView):
    """
    Reusable base view for verifying purpose-scoped, HMAC-signed OTPs.
    Every subclass MUST declare `otp_purpose` matching its paired sender.
    """

    permission_classes = [AllowAny]
    allow_suspended = True
    otp_purpose: str = OTPPurpose.AUTH_LOGIN_SIGNUP
    unidentified_id_lookup: str = ""

    def verify_payload(self, vd, request=None):
        sig = (request.data.get("otp_signature") if request is not None else None) or vd.get(
            "otp_signature"
        )
        try:
            identifier = self.verfiy_function(vd, signature=sig)
        except OTPInvalidError as e:
            return None, Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return identifier, None

    def verfiy_function(self, vd, signature: str | None = None):
        return verify(
            vd["otp_code"],
            vd[self.unidentified_id_lookup],
            purpose=self.otp_purpose,
            signature=signature,
        )

    def send_response(self, identifier):
        raise NotImplementedError("Subclasses must implement send_response(identifier).")

    def post(self, request):
        vd = self.get_validated_data()
        identifier, error = self.verify_payload(vd, request=request)
        if error:
            return error
        return self.send_response(identifier)


# Keep legacy names as aliases pointing to the new centralized base classes
SendOptMixin = BaseOTPSendView
VerifyOtpMixin = BaseOTPVerifyView


class SendPhoneOTPMixin(BaseOTPSendView):
    serializer_class = InS.PhonenumberSendOptSerializer
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP

    def request_data(self, vd):
        phone = get_phone_number(vd["phone_number"])
        if self.otp_purpose == OTPPurpose.AUTH_LOGIN_SIGNUP and check_identity_banned(
            phone=str(phone)
        ):
            return Response(
                {"error": "This phone number is restricted from accessing the platform."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if getattr(settings, "OTP_MOCK_SMS", False):
            sent_at = timezone.now()
            mock_pin_id = "98765433456789976"
            return Response(
                {
                    "detail": "OTP sent.",
                    "sent_at": sent_at.strftime("%b %d, %Y %H:%M:%S %Z"),
                    "pin_id": mock_pin_id,
                    "purpose": self.otp_purpose,
                    "otp_signature": sign_otp_purpose(self.otp_purpose, phone, mock_pin_id),
                }
            )

        return request_phone_otp(phone, purpose=self.otp_purpose)


class SendEmailMixin(BaseOTPSendView):
    serializer_class = InS.EmailOptSendSerializer
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP

    def request_data(self, vd):
        email = str(vd["email"]).strip().lower()
        if self.otp_purpose == OTPPurpose.AUTH_LOGIN_SIGNUP and check_identity_banned(
            email=email
        ):
            return Response(
                {"error": "This email address is restricted from accessing the platform."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return request_email_otp(email, purpose=self.otp_purpose)


class VerifyPhoneOTPMixin(BaseOTPVerifyView):
    """
    Verifies phone OTP strictly within `otp_purpose`, creates user if not exists,
    and returns JWT tokens (for AUTH_LOGIN_SIGNUP).
    """

    serializer_class = InS.PhonenumberOptSerializer
    unidentified_id_lookup = "phone_number"
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP

    def verfiy_function(self, vd, signature: str | None = None):
        phone = get_phone_number(vd[self.unidentified_id_lookup])
        if getattr(settings, "OTP_MOCK_SMS", False):
            return vd[self.unidentified_id_lookup]
        verify_phonenumber(
            vd["otp_code"],
            phone,
            vd["pin_id"],
            purpose=self.otp_purpose,
            signature=signature,
        )
        return vd[self.unidentified_id_lookup]

    def send_response(self, identifier):
        if check_identity_banned(phone=str(identifier)):
            return Response(
                {"error": "This phone number is restricted from accessing the platform."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user, _created = User.objects.get_or_create(
            phone_number=identifier,
            defaults={"phone_number": identifier},
        )

        needs_registration = not has_profile(user, PROFILE_CUSTOMER)
        if needs_registration:
            token = issue_jwt_for_user(
                user, active_profile=None, resolve_default_profile=False
            )
        else:
            token = issue_jwt_for_user_with_plan(user, active_profile=PROFILE_CUSTOMER)

        return Response(
            {
                "message": "OTP verified successfully",
                "refresh": token["refresh"],
                "access": token["access"],
                "is_new_user": needs_registration,
                "needs_registration": needs_registration,
                "prefill": {
                    "email": user.email,
                    "phone_number": (
                        get_phone_number(user.phone_number) if user.phone_number else None
                    ),
                },
            },
            status=status.HTTP_200_OK,
        )


class VerifyEmailMixin(BaseOTPVerifyView):
    serializer_class = InS.EmailOptSerializer
    unidentified_id_lookup = "email"
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP

    def send_response(self, _identifier):
        return Response({"detail": "email verified"}, status=status.HTTP_200_OK)


# ─── Public Auth OTP Endpoints (Login / Signup ONLY) ─────────────────────────


class SendPhoneOTPView(SendPhoneOTPMixin):
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP


class SendEmailOTPView(SendEmailMixin):
    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP


class VerifyPhoneOTPView(VerifyPhoneOTPMixin):
    """Verifies login/signup phone OTP, creates user if needed, and issues JWTs."""

    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP


class VerifyEmailOTPView(VerifyEmailMixin):
    """Verifies login/signup email OTP, creates user if needed, and issues JWTs."""

    otp_purpose = OTPPurpose.AUTH_LOGIN_SIGNUP

    def send_response(self, identifier):
        normalized_email = str(identifier).strip().lower()
        if check_identity_banned(email=normalized_email):
            return Response(
                {"error": "This email address is restricted from accessing the platform."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user = User.objects.filter(email__iexact=normalized_email).first()
        if not user:
            user = User.objects.create(email=normalized_email)

        needs_registration = not has_profile(user, PROFILE_CUSTOMER)
        if needs_registration:
            token = issue_jwt_for_user(
                user, active_profile=None, resolve_default_profile=False
            )
        else:
            token = issue_jwt_for_user_with_plan(user, active_profile=PROFILE_CUSTOMER)

        return Response(
            {
                "message": "OTP verified successfully",
                "refresh": token["refresh"],
                "access": token["access"],
                "is_new_user": needs_registration,
                "needs_registration": needs_registration,
                "prefill": {
                    "email": user.email,
                    "phone_number": (
                        get_phone_number(user.phone_number) if user.phone_number else None
                    ),
                },
            },
            status=status.HTTP_200_OK,
        )


# ─── Dedicated Non-Login OTP Sender / Validator Pairs ────────────────────────


class PassWordResetSendView(BaseOTPSendView):
    """
    POST /api/accounts/password-reset/send/
    Sends a password-reset-scoped OTP (cannot be replayed into login/signup).
    """

    serializer_class = InS.PasswordResetSendSerializer
    otp_purpose = OTPPurpose.PASSWORD_RESET

    def request_data(self, vd):
        return request_email_otp(
            str(vd["email"]).strip().lower(), purpose=self.otp_purpose
        )


class SendEmailForRegistration(BaseBusinessAdminAPIView, SendEmailMixin):
    """
    POST /api/accounts/onboard/send-email-otp/
    Authenticated business admin onboarding email OTP sender.
    """

    otp_purpose = OTPPurpose.ONBOARDING_VERIFY


class VerifyEmailForRegistration(BaseBusinessAdminAPIView, VerifyEmailMixin):
    """
    POST /api/accounts/onboard/verify-email-otp/
    Authenticated business admin onboarding email OTP validator.
    """

    otp_purpose = OTPPurpose.ONBOARDING_VERIFY


class ActionOTPSendSerializer(serializers.Serializer):
    purpose = serializers.ChoiceField(choices=sorted(OTPPurpose.ACTION_PURPOSES))
    channel = serializers.ChoiceField(choices=["email", "phone", "auto"], default="auto")
    target = serializers.CharField(required=False, allow_blank=True, default="")


# class SendActionOTPView(BaseAuthenticatedAPIView):
#     """
#     POST /api/accounts/otp/action/send/
#     Authenticated sender for non-login action OTPs (actor_intent, pin_reset,
#     onboarding_verify, business_action, bank_change, change_phone, change_email).
#     Strictly rejects `auth_login_signup`.
#     """

#     serializer_class = ActionOTPSendSerializer

#     def post(self, request):
#         vd = self.get_validated_data()
#         purpose = vd["purpose"]
#         channel = vd["channel"]
#         user = request.user

#         # Default target to the authenticated user's verified email/phone unless changing contact
#         if purpose in (OTPPurpose.CHANGE_PHONE, OTPPurpose.CHANGE_EMAIL):
#             target = (vd.get("target") or "").strip()
#             if not target:
#                 return Response(
#                     {"error": f"'target' is required for purpose '{purpose}'."},
#                     status=status.HTTP_400_BAD_REQUEST,
#                 )
#             resolved_channel = "phone" if purpose == OTPPurpose.CHANGE_PHONE else "email"
#             sig = ActionOTPService.send(
#                 channel=resolved_channel, identifier=target, purpose=purpose
#             )
#             return Response(
#                 {
#                     "detail": "Action OTP sent.",
#                     "purpose": purpose,
#                     "channel_used": resolved_channel,
#                     "otp_signature": sig,
#                 }
#             )

#         phone_num = get_phone_number(user.phone_number) if user.phone_number else None
#         email_addr = user.email or None

#         if channel == "email":
#             if not email_addr:
#                 return Response(
#                     {"error": "No email address on account."},
#                     status=status.HTTP_400_BAD_REQUEST,
#                 )
#             sig = ActionOTPService.send(
#                 channel="email", identifier=email_addr, purpose=purpose
#             )
#             return Response(
#                 {
#                     "detail": "Action OTP sent.",
#                     "purpose": purpose,
#                     "channel_used": "email",
#                     "otp_signature": sig,
#                 }
#             )

#         if channel == "phone":
#             if not phone_num:
#                 return Response(
#                     {"error": "No phone number on account."},
#                     status=status.HTTP_400_BAD_REQUEST,
#                 )
#             sig = ActionOTPService.send(
#                 channel="phone", identifier=phone_num, purpose=purpose
#             )
#             return Response(
#                 {
#                     "detail": "Action OTP sent.",
#                     "purpose": purpose,
#                     "channel_used": "phone",
#                     "otp_signature": sig,
#                 }
#             )

#         delivery = ActionOTPService.send_with_fallback(
#             phone_number=phone_num,
#             email=email_addr,
#             purpose=purpose,
#         )
#         return Response(
#             {
#                 "detail": "Action OTP sent.",
#                 "purpose": delivery["purpose"],
#                 "channel_used": delivery["channel_used"],
#                 "fallback": delivery["fallback"],
#                 "otp_signature": delivery["signature"],
#             }
#         )
