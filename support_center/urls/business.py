from rest_framework.routers import DefaultRouter

from support_center import views

router = DefaultRouter()
router.register("support/tickets", views.BusinessSupportTicketViewSet, basename="business-tickets")
router.register(
    "support/staff/tickets",
    views.BusinessStaffSupportTicketViewSet,
    basename="business-staff-tickets",
)
urlpatterns = router.urls
