from django.urls import path

from admin_api.views import marketing as views

marketing_endpoints = [
    path("marketing/referral-leaderboard/", views.AdminReferralLeaderboardView.as_view(), name="admin-marketing-referral-leaderboard"),
    path("marketing/campaign-performance/", views.AdminCampaignPerformanceView.as_view(), name="admin-marketing-campaign-performance"),
    path("marketing/coupon-usage/", views.AdminCouponUsageView.as_view(), name="admin-marketing-coupon-usage"),
]
