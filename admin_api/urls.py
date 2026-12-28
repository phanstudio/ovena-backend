from django.urls import path, include
from admin_api import views
from accounts.views import (
    jwt_views,
    PasswordResetView, PassWordResetSendView, ChangePasswordView
)
import payments.views as pay_views
from .extended_urls.orders import order_endpoints
from .extended_urls.analytics import analytics_endpoints
from .extended_urls.marketing import marketing_endpoints

token_urls = [
    path("rotate-token/", jwt_views.RotateTokenView.as_view(), name="rotate-token"),
    path("refresh/", jwt_views.RefreshTokenView.as_view(), name="refresh"),
    path("logout/", jwt_views.LogoutView.as_view(), name="logout"), # for 
]

urlpatterns = [
    path("profile/", views.UserProfileView.as_view(), name="app-admin-profile"),
    path("profile/update/", views.UpdateAppAdmin.as_view(), name="app-admin-update"),
    path("login/", views.AdminLoginView.as_view(), name="app-admin-login"),

    # dashboard + stats
    path("dashboard/stats/", views.AdminDashboardStatsView.as_view(), name="admin-dashboard-stats"),
    path("finance/dashboard/", views.AdminFinanceDashboardView.as_view(), name="admin-finance-dashboard"),

    # user management
    path("users/", views.AdminUserListView.as_view(), name="admin-users"),
    path("users/<int:user_id>/", views.AdminUserDetailView.as_view(), name="admin-user-detail"),
    path("users/<int:user_id>/status/", views.AdminUserStatusView.as_view(), name="admin-user-status"),
    path("users/<int:user_id>/reset-password/", views.AdminUserPasswordResetView.as_view(), name="admin-user-reset-password"),
    path("users/<int:user_id>/credit-wallet/", views.AdminCustomerWalletCreditView.as_view(), name="admin-user-credit-wallet"),

    # employee management
    path("employees/drivers/", views.AdminDriverListView.as_view(), name="admin-drivers"),
    path("employees/drivers/<int:driver_id>/", views.AdminDriverDetailView.as_view(), name="admin-driver-detail"),
    path("employees/drivers/<int:driver_id>/contact/", views.AdminDriverContactView.as_view(), name="admin-driver-contact"),
    path("employees/drivers/<int:driver_id>/onboarding/review/", views.AdminDriverOnboardingReviewView.as_view(), name="admin-driver-onboarding-review"),
    path("employees/drivers/<int:driver_id>/approve/", views.ApproveDriverView.as_view(), name="admin-driver-approve"),
    path("employees/drivers/<int:driver_id>/status/", views.AdminDriverStatusView.as_view(), name="admin-driver-status"),
    path("employees/drivers/<int:driver_id>/documents/", views.AdminDriverDocumentListView.as_view(), name="admin-driver-documents"),
    path("employees/drivers/<int:driver_id>/documents/<int:document_id>/", views.AdminDriverDocumentDetailView.as_view(), name="admin-driver-document-detail"),
    path("employees/drivers/<int:driver_id>/documents/<int:document_id>/review/", views.AdminDriverDocumentReviewView.as_view(), name="admin-driver-document-review"),
    path("employees/businesses/", views.AdminBusinessListView.as_view(), name="admin-businesses"),
    path("employees/businesses/<int:business_id>/", views.AdminBusinessUpdateView.as_view(), name="admin-business-update"),
    path("employees/businesses/<int:business_id>/status/", views.AdminBusinessStatusView.as_view(), name="admin-business-status"),
    path("employees/businesses/<int:business_id>/commission/", views.AdminBusinessCommissionView.as_view(), name="admin-business-commission"),
    path("employees/businesses/<int:business_id>/images/", views.AdminBusinessImagesManageView.as_view(), name="admin-business-images"),
    path("employees/businesses/<int:business_id>/withdrawals/freeze/", views.AdminBusinessWithdrawalFreezeView.as_view(), name="admin-business-withdrawals-freeze"),
    path("employees/businesses/<int:business_id>/withdrawals/unfreeze/", views.AdminBusinessWithdrawalUnfreezeView.as_view(), name="admin-business-withdrawals-unfreeze"),
    path("employees/businesses/pin-resets/", views.AdminBusinessPinResetListView.as_view(), name="admin-business-pin-resets"),
    path("employees/businesses/pin-resets/<int:request_id>/review/", views.AdminBusinessPinResetReviewView.as_view(), name="admin-business-pin-reset-review"),

    # image management
    path("images/", views.AdminImageListCreateView.as_view(), name="admin-images"),
    path("images/stats/", views.AdminImageStatsView.as_view(), name="admin-images-stats"),
    path("images/bulk-delete/", views.AdminImageBulkDeleteView.as_view(), name="admin-images-bulk-delete"),
    path("images/cleanup-orphans/", views.AdminImageCleanupOrphansView.as_view(), name="admin-images-cleanup-orphans"),
    path("images/<uuid:asset_id>/", views.AdminImageDetailView.as_view(), name="admin-image-detail"),

    # withdrawals system
    path("withdrawals/", views.AdminWithdrawalListView.as_view(), name="admin-withdrawals"),
    path("withdrawals/<uuid:withdrawal_id>/", views.AdminWithdrawalDetailView.as_view(), name="admin-withdrawal-detail"),
    path("withdrawals/<uuid:withdrawal_id>/retry/", views.AdminWithdrawalRetryView.as_view(), name="admin-withdrawal-retry"),
    path("withdrawals/<uuid:withdrawal_id>/mark-paid/", views.AdminWithdrawalMarkPaidView.as_view(), name="admin-withdrawal-mark-paid"),
    path("withdrawals/<uuid:withdrawal_id>/mark-failed/", views.AdminWithdrawalMarkFailedView.as_view(), name="admin-withdrawal-mark-failed"),
    path("withdrawals/batch/execute/", views.AdminWithdrawalBatchExecuteView.as_view(), name="admin-withdrawals-batch-execute"),
    path("withdrawals/reconcile/", views.AdminWithdrawalReconcileView.as_view(), name="admin-withdrawals-reconcile"),

    # penalties, suspensions, multi-account identity bans & appeals
    path("penalties/", views.AdminPenaltyListCreateView.as_view(), name="admin-penalties"),
    path("penalties/<int:penalty_id>/void/", views.AdminPenaltyVoidView.as_view(), name="admin-penalty-void"),
    path("suspensions/", views.AdminSuspensionListCreateView.as_view(), name="admin-suspensions"),
    path("suspensions/<int:suspension_id>/lift/", views.AdminSuspensionLiftView.as_view(), name="admin-suspension-lift"),
    path("identity-bans/", views.AdminIdentityBanListCreateView.as_view(), name="admin-identity-bans"),
    path("identity-bans/<int:cluster_id>/lift/", views.AdminIdentityBanLiftView.as_view(), name="admin-identity-ban-lift"),
    path("appeals/", views.AdminAppealListView.as_view(), name="admin-appeals"),
    path("appeals/<int:appeal_id>/review/", views.AdminAppealReviewView.as_view(), name="admin-appeal-review"),

    # notifications
    path("notifications/", views.AdminNotificationListView.as_view(), name="admin-notifications"),
    path("notifications/send/", views.AdminSendNotificationView.as_view(), name="admin-notifications-send"),

    # system settings
    path("settings/", views.AdminSystemSettingsView.as_view(), name="admin-system-settings"),
    path("payments/gateways/", views.AdminPaymentGatewayConfigView.as_view(), name="admin-payment-gateways"),

    # banks
    path("banks/sync/", pay_views.SyncBanks.as_view(), name="list-banks"),

    path("", include(token_urls)),
    path("password-reset/", PasswordResetView.as_view(), name="password-reset"),
    path("password-reset/send/", PassWordResetSendView.as_view(), name="password-reset-send"),
    path("change-password/", ChangePasswordView.as_view(), name="change-password"),
    path("coupons/", include("coupons_discount.external_urls.admin")),
    path("", include("support_center.urls.admin")),
    path("referrals/", include("referrals.admin_urls")),
    path("", include("payments.subscriptions.urls.admin")),
    path("", include(order_endpoints)),
    path("", include(analytics_endpoints)),
    path("", include(marketing_endpoints)),
    path("points/", include("points.external_urls.admin")),
    path("tags/", include("menu.external_urls.admin")),
    path("", include("notifications.urls.admin")),
]
