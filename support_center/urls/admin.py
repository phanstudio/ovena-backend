from django.urls import path, include
from support_center import views
from rest_framework.routers import DefaultRouter

router = DefaultRouter()
router.register("support/tickets", views.AppAdminSupportTicketViewSet, basename="app-admin-tickets")

urlpatterns = [
    path("support/ticket/<int:pk>/assign", views.AppAdminSupportAssignView.as_view(), name="app-admin-ticket-assign"),
    path("", include(router.urls))
]
