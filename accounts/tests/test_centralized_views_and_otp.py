import warnings
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import (
    Business,
    BusinessAdmin,
    CustomerProfile,
    DriverProfile,
    Suspension,
    User,
)
from accounts.services.penalties import suspend_target
from accounts.services.profiles import PROFILE_CUSTOMER, PROFILE_DRIVER
from accounts.services.suspensions import set_suspended
from accounts.views.jwt_views import LogInView
from accounts.views.otp_views import (
    PassWordResetSendView,
    SendActionOTPView,
    SendEmailOTPView,
    SendPhoneOTPView,
    VerifyEmailOTPView,
    VerifyPhoneOTPView,
)
from authflow.authentication import CustomCustomerAuth, CustomJWtAuth
from authflow.services.jwt import (
    check_suspension,
    issue_jwt_for_user,
    refresh_jwt_tokens,
)
from common.otp import (
    ActionOTPService,
    AuthOTPService,
    OTPInvalidError,
    OTPManager,
    OTPPurpose,
    OTPRateLimitError,
    verify_otp_purpose_signature,
)
from common.views import (
    BaseAuthenticatedAPIView,
    BaseBusinessAdminAPIView,
    BaseCustomerAPIView,
    BaseDriverAPIView,
)


class _DummySerializer(serializers.Serializer):
    name = serializers.CharField(min_length=2)


class _OperationalCustomerView(BaseCustomerAPIView):
    serializer_class = _DummySerializer

    def post(self, request):
        vd = self.get_validated_data()
        return Response({"ok": True, "name": vd["name"]})


class _AllowSuspendedCustomerView(BaseCustomerAPIView):
    allow_suspended = True
    serializer_class = _DummySerializer

    def post(self, request):
        vd = self.get_validated_data()
        return Response({"ok": True, "name": vd["name"]})


@pytest.fixture
def customer_user(db):
    user = User.objects.create_user(
        email="central_cust@example.com",
        phone_number="+2348077771111",
        is_active=True,
        is_approved=True,
    )
    CustomerProfile.objects.create(user=user, name="Central Customer")
    return user


@pytest.mark.django_db(transaction=True)
class TestCentralizedBaseViews:
    def test_get_validated_data_and_allow_suspended_toggle(self, customer_user):
        factory = APIRequestFactory()
        tokens = issue_jwt_for_user(customer_user, active_profile=PROFILE_CUSTOMER)
        auth_header = f"Bearer {tokens['access']}"

        # 1. Validated data works on operational view
        req = factory.post(
            "/test/",
            {"name": "Ada"},
            format="json",
            HTTP_AUTHORIZATION=auth_header,
        )
        res = _OperationalCustomerView.as_view()(req)
        assert res.status_code == 200
        assert res.data == {"ok": True, "name": "Ada"}

        # 2. Invalid payload rejected cleanly by get_validated_data
        bad_req = factory.post(
            "/test/",
            {"name": "A"},
            format="json",
            HTTP_AUTHORIZATION=auth_header,
        )
        bad_res = _OperationalCustomerView.as_view()(bad_req)
        assert bad_res.status_code == 400

        # 3. Suspend customer -> operational view blocked (403), allow_suspended=True view still allowed (200)
        suspend_target(
            scope=Suspension.SCOPE_PROFILE,
            user=customer_user,
            role=PROFILE_CUSTOMER,
            level=Suspension.LEVEL_TEMPORARY,
            reason="Abuse",
        )
        req_blocked = factory.post(
            "/test/",
            {"name": "Ada"},
            format="json",
            HTTP_AUTHORIZATION=auth_header,
        )
        assert _OperationalCustomerView.as_view()(req_blocked).status_code == 403

        req_allowed = factory.post(
            "/test/",
            {"name": "Ada"},
            format="json",
            HTTP_AUTHORIZATION=auth_header,
        )
        assert _AllowSuspendedCustomerView.as_view()(req_allowed).status_code == 200


@pytest.mark.django_db(transaction=True)
class TestSignedPurposeScopedOTP:
    def setup_method(self):
        cache.clear()

    def test_cross_purpose_otp_replay_is_blocked(self):
        sent_codes = []

        def fake_send_email(email, code, expiry_mins):
            sent_codes.append(code)

        with patch("common.otp.base.send_otp_email", side_effect=fake_send_email):
            sig = ActionOTPService.send(
                channel="email",
                identifier="alice@example.com",
                purpose=OTPPurpose.PASSWORD_RESET,
            )

        assert len(sent_codes) == 1
        code = sent_codes[0]
        assert verify_otp_purpose_signature(
            sig,
            purpose=OTPPurpose.PASSWORD_RESET,
            identifier="alice@example.com",
            token_part=code,
        )

        # Replay into AUTH_LOGIN_SIGNUP MUST fail!
        with pytest.raises(OTPInvalidError):
            AuthOTPService.verify_email(code, "alice@example.com")

        # Replay into another action purpose (PIN_RESET) MUST fail!
        with pytest.raises(OTPInvalidError):
            ActionOTPService.verify(
                otp_code=code,
                purpose=OTPPurpose.PIN_RESET,
                expected_identifier="alice@example.com",
            )

        # Verifying under the matching purpose + signature succeeds
        verified = ActionOTPService.verify(
            otp_code=code,
            purpose=OTPPurpose.PASSWORD_RESET,
            expected_identifier="alice@example.com",
            signature=sig,
        )
        assert verified == "alice@example.com"

    def test_action_otp_service_rejects_auth_purpose(self):
        with pytest.raises(ValueError):
            ActionOTPService.send(
                channel="email",
                identifier="bob@example.com",
                purpose=OTPPurpose.AUTH_LOGIN_SIGNUP,
            )

    def test_rate_limits_are_isolated_per_purpose(self):
        with patch("common.otp.base.send_otp_email"):
            for _ in range(3):
                AuthOTPService.send_email("rate@example.com")

            # 4th auth OTP is rate limited
            with pytest.raises(OTPRateLimitError):
                AuthOTPService.send_email("rate@example.com")

            # Action OTP (PIN_RESET) for the same email is NOT blocked by auth flood!
            sig = ActionOTPService.send(
                channel="email",
                identifier="rate@example.com",
                purpose=OTPPurpose.PIN_RESET,
            )
            assert sig

    def test_external_sms_pin_id_is_bound_to_purpose(self):
        with patch("common.otp.base.send_otp_sms", return_value="TERMI-PIN-001"), patch(
            "common.otp.base.verify_otp", return_value=(True, "+2348012340000")
        ):
            pin_id, sig = OTPManager.deliver_sms_externally(
                "+2348012340000", purpose=OTPPurpose.ONBOARDING_VERIFY
            )
            assert pin_id == "TERMI-PIN-001"

            # Replaying onboarding pin_id into auth login MUST fail!
            with pytest.raises(OTPInvalidError):
                OTPManager.verify_externally(
                    pin_id, "654321", purpose=OTPPurpose.AUTH_LOGIN_SIGNUP
                )

            # Matching purpose succeeds
            verified = OTPManager.verify_externally(
                pin_id,
                "654321",
                purpose=OTPPurpose.ONBOARDING_VERIFY,
                expected_signature=sig,
            )
            assert verified == "+2348012340000"

    def test_send_phone_otp_restores_real_sms_when_mock_false(self):
        factory = APIRequestFactory()
        with override_settings(OTP_MOCK_SMS=False), patch(
            "common.otp.base.send_otp_sms", return_value="REAL-PIN-999"
        ) as mock_sms:
            req = factory.post(
                "/api/accounts/send-otp/",
                {"phone_number": "+2348088881111"},
                format="json",
            )
            res = SendPhoneOTPView.as_view()(req)
            assert res.status_code == 200
            assert res.data["pin_id"] == "REAL-PIN-999"
            assert res.data["purpose"] == OTPPurpose.AUTH_LOGIN_SIGNUP
            assert "otp_signature" in res.data
            mock_sms.assert_called_once()

    def test_authenticated_send_action_otp_endpoint(self, customer_user):
        client = APIClient()
        tokens = issue_jwt_for_user(customer_user, active_profile=PROFILE_CUSTOMER)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        with patch("common.otp.base.send_otp_email"):
            # Rejects auth_login_signup
            bad = client.post(
                "/api/accounts/otp/action/send/",
                {"purpose": OTPPurpose.AUTH_LOGIN_SIGNUP, "channel": "email"},
                format="json",
            )
            assert bad.status_code == 400

            # Accepts valid action purpose
            ok = client.post(
                "/api/accounts/otp/action/send/",
                {"purpose": OTPPurpose.ACTOR_INTENT, "channel": "email"},
                format="json",
            )
            assert ok.status_code == 200
            assert ok.data["purpose"] == OTPPurpose.ACTOR_INTENT
            assert "otp_signature" in ok.data


@pytest.mark.django_db(transaction=True)
class TestLegacyJWTSignOutAndDeprecations:
    def test_legacy_access_token_without_penalty_or_active_profile_forces_signout(
        self, customer_user
    ):
        factory = APIRequestFactory()

        # Raw SimpleJWT token missing both active_profile and penalty claims
        legacy_refresh = RefreshToken.for_user(customer_user)
        legacy_access = str(legacy_refresh.access_token)

        req = factory.get("/", HTTP_AUTHORIZATION=f"Bearer {legacy_access}")
        with pytest.raises(AuthenticationFailed) as exc_info:
            CustomCustomerAuth().authenticate(req)
        assert exc_info.value.get_codes() == "token_legacy_signout"

        # Even CustomJWtAuth directly rejects legacy tokens
        with pytest.raises(AuthenticationFailed) as exc_info2:
            CustomJWtAuth().authenticate(req)
        assert exc_info2.value.get_codes() == "token_legacy_signout"

    def test_legacy_refresh_token_forces_signout_and_blacklists(self, customer_user):
        legacy_refresh = RefreshToken.for_user(customer_user)
        with pytest.raises(AuthenticationFailed) as exc_info:
            refresh_jwt_tokens(str(legacy_refresh))
        assert exc_info.value.get_codes() == "token_legacy_signout"

    def test_login_view_disabled_when_debug_false_and_deprecated_when_debug_true(
        self, customer_user
    ):
        factory = APIRequestFactory()

        with override_settings(DEBUG=False):
            req = factory.post(
                "/api/accounts/login/",
                {"email": customer_user.email},
                format="json",
            )
            res = LogInView.as_view()(req)
            assert res.status_code == 404

        with override_settings(DEBUG=True), warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            req = factory.post(
                "/api/accounts/login/",
                {"email": customer_user.email},
                format="json",
            )
            res = LogInView.as_view()(req)
            assert res.status_code == 200
            assert res["X-Deprecated"] == "true"
            assert any(issubclass(item.category, DeprecationWarning) for item in w)

    def test_deprecated_helpers_emit_deprecation_warning(self, customer_user):
        refresh = RefreshToken.for_user(customer_user)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            check_suspension(customer_user, PROFILE_CUSTOMER, refresh)
            set_suspended(customer_user.id, PROFILE_CUSTOMER, False)
            dep_warnings = [x for x in w if issubclass(x.category, DeprecationWarning)]
            assert len(dep_warnings) >= 2
