from django.urls import path

from admin_api.views import analytics as views

analytics_endpoints = [
    path("analytics/sales-orders/", views.AdminSalesOrderAnalysisView.as_view(), name="admin-analytics-sales-orders"),
    path("analytics/sales-statement/", views.AdminSalesStatementView.as_view(), name="admin-analytics-sales-statement"),
    path("analytics/most-ordered-food/", views.AdminMostOrderedFoodView.as_view(), name="admin-analytics-most-ordered-food"),
    path("analytics/operational-health/", views.AdminOperationalHealthView.as_view(), name="admin-analytics-operational-health"),
    path("analytics/top-riders/", views.AdminTopRidersView.as_view(), name="admin-analytics-top-riders"),
    path("analytics/top-customers/", views.AdminTopCustomersView.as_view(), name="admin-analytics-top-customers"),
    path("analytics/top-businesses/", views.AdminTopBusinessesView.as_view(), name="admin-analytics-top-businesses"),
]
