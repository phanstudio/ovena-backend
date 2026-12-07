from django.urls import include, path
from rest_framework.routers import DefaultRouter

from support_center import views

router = DefaultRouter()
router.register("support/tickets", views.AppAdminSupportTicketViewSet, basename="app-admin-tickets")

urlpatterns = [
    path(
        "support/tickets/<str:pk>/assign/",
        views.AppAdminSupportAssignView.as_view(),
        name="app-admin-ticket-assign",
    ),
    path("", include(router.urls)),
]
