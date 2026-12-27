from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from drf_spectacular.utils import extend_schema
from common.serializers import DetailResponseSerializer
from admin_api.serializers import (
    AdminLoginResponseSerializer,
    AdminUserProfileResponseSerializer,
    AppAdminLoginSerializer,
    UpdateAppAdminSerializer,
)
from accounts.views.account_views import LoginView
from accounts.services.profiles import PROFILE_APP_ADMIN

from common.views import (
    AppAdminRoleGuardMixin as _AppAdminRoleGuardMixin,
    BaseAppAdminAPIView,
    StandardLimitOffsetPagination as AdminPagination,
)


@extend_schema(responses={200: AdminLoginResponseSerializer}, auth=[])
class AdminLoginView(LoginView):
    permission_classes = [AllowAny]
    serializer_class = AppAdminLoginSerializer

    def get_profile_type(self):
        return PROFILE_APP_ADMIN


class UserProfileView(BaseAppAdminAPIView):
    serializer_class = AdminUserProfileResponseSerializer

    def get(self, request):
        app_admin = self.get_app_admin(request)
        serializer = self.get_serializer({"user": request.user, "profile": app_admin})
        return Response(serializer.data)


@extend_schema(responses={200: DetailResponseSerializer})
class UpdateAppAdmin(BaseAppAdminAPIView):
    serializer_class = UpdateAppAdminSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "request", None) is not None:
            context["user"] = self.request.user
        return context

    def patch(self, request):
        app_admin = self.get_app_admin(request)
        serializer = self.get_serializer(
            instance=app_admin,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"detail": "Profile updated successfully"},
            status=status.HTTP_200_OK,
        )
