from django.urls import path
from payments import views
from .callback import korapay, paystack

urlpatterns = [
    # Wallet
    path("wallet/balance/",            views.WalletBalanceView.as_view(),     name="wallet-balance"),
    path("wallet/withdraw/",           views.RequestWithdrawalView.as_view(),  name="wallet-withdraw"),
    path("wallet/withdrawals/",        views.WithdrawalHistoryView.as_view(), name="wallet-history"),

    # Payment Gateway Config (Client-safe read-only)
    path("payments/config/",           views.PaymentGatewayPublicConfigView.as_view(), name="payment-gateway-config"),

    # Webhooks
    path("webhooks/paystack/",         views.PaystackWebhookView.as_view(),   name="paystack-webhook"),
    path("webhooks/korapay/",          views.KorapayWebhookView.as_view(),    name="korapay-webhook"),

    # Callbacks
    path("payments/paystack/callback/", paystack.paystack_callback,           name="paystack-callback"),
    path("payments/korapay/callback/",  korapay.korapay_callback,             name="korapay-callback"),

    # Banks
    path("banks/",                     views.ListBanks.as_view(),             name="list-banks"),

    # Admin Withdrawal Review & Resolution
    path("admin/withdrawals/<uuid:withdrawal_id>/review/", views.AdminReviewWithdrawalView.as_view(), name="admin-withdrawal-review"),
]
