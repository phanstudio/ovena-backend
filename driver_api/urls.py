from django.urls import include, path
from driver_api import views
from ratings.views import DriverRatingsView

urlpatterns = [
    path("dashboard/", views.DriverDashboardView.as_view(), name="driver-dashboard"),
    path("profile/", views.DriverProfileView.as_view(), name="driver-profile"),
    path("availability/", views.DriverAvailabilityView.as_view(), name="driver-availability"),
    path("", include("support_center.urls.driver")),
    path("", include("notifications.urls.driver")),
    path("earnings/summary/", views.DriverEarningsSummaryView.as_view(), name="driver-earnings-summary"),
    path("earnings/today/", views.DriverTodayEarningsView.as_view(), name="driver-earnings-today"),
    path("earnings/history/", views.DriverEarningsHistoryView.as_view(), name="driver-earnings-history"),
    path("withdrawals/eligibility/", views.DriverWithdrawEligibilityView.as_view(), name="driver-withdrawals-eligibility"),
    path("withdrawals/", views.DriverWithdrawListCreateView.as_view(), name="driver-withdrawals"),
    path("withdrawals/<uuid:withdrawal_id>/", views.DriverWithdrawDetailView.as_view(), name="driver-withdrawal-detail"),
    path("analysis/performance/", views.DriverAnalysisPerformanceView.as_view(), name="driver-analysis-performance"),
    path("ratings/", DriverRatingsView.as_view(), name="driver-ratings"),
    path("status/", views.DriverIsApprovedView.as_view(), name="driver_is_approved")
]
