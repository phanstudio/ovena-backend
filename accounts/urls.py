from django.urls import path, include
from .views import (
    VerifyPhoneOTPView, UserProfileView, DeleteAccountView, Delete2AccountView,
    OAuthExchangeView, RegisterCustomer, UpdateCustomer, LinkApproveView,
    jwt_views, SendEmailOTPView, VerifyEmailOTPView, SendPhoneOTPView,
    PasswordResetView, BusinessAdminLoginView, DriverLoginView, LinkRequestCreateView, 
    StaffLoginView, PassWordResetSendView, ChangePasswordView, 
    AppAdminRequestCreateView, AppAdminApproveView
)
from .views import driver_reg_views
from .views import business_reg_views
from .views import security_views
from .views import penalty_views
from .views import otp_views
from image.views import BatchGenerateBusinessURLView

token_urls = [
    path("rotate-token/", jwt_views.RotateTokenView.as_view(), name="rotate-token"),
    path("refresh/", jwt_views.RefreshTokenView.as_view(), name="refresh"),
    path("logout/", jwt_views.LogoutView.as_view(), name="logout"), # for 
    path("login/", jwt_views.LogInView.as_view(), name="login"),
    path("health/", jwt_views.Health.as_view(), name="health"),
]

account_urls = [
    path("business/admin-login/", BusinessAdminLoginView.as_view(), name="business-admin-login"),
    path("driver-login/", DriverLoginView.as_view(), name="driver-login"),
    path("staff-login/", StaffLoginView.as_view(), name="staff-login"),
    path("password-reset/", PasswordResetView.as_view(), name="password-reset"),
    path("password-reset/send/", PassWordResetSendView.as_view(), name="password-reset-send"),
    path("change-password/", ChangePasswordView.as_view(), name="change-password")
]

buisness_onboarding_urls = [
    # make sure you send otp before
    path("admin/", business_reg_views.RegisterBAdmin.as_view(), name="register-businessadmin"),
    path("phase1/", business_reg_views.RestaurantPhase1RegisterView.as_view(), name="business-register-phase1"),
    path("phase2/", business_reg_views.RestaurantPhase2OnboardingView.as_view(), name="business-register-phase2"),
    path("phase3/", business_reg_views.RegisterMenusPhase3View.as_view(), name="business-register-menus-ob"),
    path("batch-gen-url/", BatchGenerateBusinessURLView.as_view(), name="business-batch-generate-url"),
    path("status/", business_reg_views.BusinessOnboardingStatusView.as_view(), name="business-onboard-status"),
    path("send-email-otp/", otp_views.SendEmailForRegistration.as_view(), name="business-onboard-send-email-otp"),
    path("verify-email-otp/", otp_views.VerifyEmailForRegistration.as_view(), name="business-onboard-verify-email-otp"),
]

driver_onboarding_urls = [
    # Progress overview — call this on app open to know where driver left off
    path("status/", driver_reg_views.OnboardingStatusView.as_view(), name="onboarding-status"),

    # Phase endpoints — all PUT, idempotent, re-editable until submitted
    path("phase/1/", driver_reg_views.OnboardingPhase1View.as_view(), name="onboarding-phase-1"),
    path("phase/2/", driver_reg_views.OnboardingPhase2View.as_view(), name="onboarding-phase-2"),
    path("phase/3/", driver_reg_views.OnboardingPhase3View.as_view(), name="onboarding-phase-3"),
    path("phase/4/", driver_reg_views.OnboardingPhase4View.as_view(), name="onboarding-phase-4"),
]

linked_user_urls = [
    path("approval/", LinkApproveView.as_view(), name="linked-user-approval"),
    path("request/", LinkRequestCreateView.as_view(), name="linked-user-request-create"),
]

app_admin_user_urls = [
    path("approval/", AppAdminApproveView.as_view(), name="app-admin-approval"),
    path("request/", AppAdminRequestCreateView.as_view(), name="app-admin-request-create"),
]

urlpatterns = [
    path("send-otp/", SendPhoneOTPView.as_view(), name="send-otp"),
    path("verify-otp/", VerifyPhoneOTPView.as_view(), name="verify-otp"),
    
    path("register-user/", RegisterCustomer.as_view(), name="register-user"),
    path("oauth/exchange/", OAuthExchangeView.as_view(), name="oauth-exchange"),
    path("profile/", UserProfileView.as_view(), name="user-profile"),
    path("customer/update/", UpdateCustomer.as_view(), name="user-update"),
    path("profile/delete/", DeleteAccountView.as_view(), name="user-delete"),
    path("profile/delete2/", Delete2AccountView.as_view(), name="user-delete2"),

    path("send-email-otp/", SendEmailOTPView.as_view(), name="send-email-otp"),
    path("verify-email-otp/", VerifyEmailOTPView.as_view(), name="verify-email-otp"),
    # path("otp/action/send/", otp_views.SendActionOTPView.as_view(), name="action-otp-send"),

    path("", include(token_urls)),
    path("onboard/", include(buisness_onboarding_urls)),
    path("onboard/driver/", include(driver_onboarding_urls)),
    path("", include(account_urls)),
    path("linked/", include(linked_user_urls)),
    path("admin/", include(app_admin_user_urls)),

    # ── Security Guards (Guarded Phone & Email Updates) ─────────────
    path("security/change-phone/request/", security_views.RequestChangePhoneView.as_view(), name="security-change-phone-request"),
    path("security/change-phone/confirm/", security_views.ConfirmChangePhoneView.as_view(), name="security-change-phone-confirm"),
    path("security/change-email/request/", security_views.RequestChangeEmailView.as_view(), name="security-change-email-request"),
    path("security/change-email/confirm/", security_views.ConfirmChangeEmailView.as_view(), name="security-change-email-confirm"),
    path("security/set-password/", security_views.SetPasswordView.as_view(), name="security-set-password"),

    # ── Customer Transaction PIN Full CRUD ─────────────────────────
    path("customer/pin/status/", security_views.CustomerPinStatusView.as_view(), name="customer-pin-status"),
    path("customer/pin/set/", security_views.CustomerSetPinView.as_view(), name="customer-pin-set"),
    path("customer/pin/change/", security_views.CustomerChangePinView.as_view(), name="customer-pin-change"),
    path("customer/pin/reset/request/", security_views.CustomerResetPinRequestView.as_view(), name="customer-pin-reset-request"),
    path("customer/pin/reset/confirm/", security_views.CustomerResetPinConfirmView.as_view(), name="customer-pin-reset-confirm"),

    # ── Penalties & Appeals (accessible even when suspended) ────────
    path("penalties/me/", penalty_views.MyPenaltyStatusView.as_view(), name="my-penalty-status"),
    path("appeals/me/", penalty_views.MyAppealsView.as_view(), name="my-appeals"),
]
