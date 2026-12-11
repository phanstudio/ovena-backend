from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from drf_spectacular.utils import extend_schema
from admin_api.serializers import (
    LoginResponseSerializer,
    AppAdminLoginSerializer,
    UserSerializer,
    AppAdminProfileSerializer,
    UpdateAppAdminSerializer,
)
from accounts.views.account_views import LoginView
from accounts.services.profiles import PROFILE_APP_ADMIN

from common.views import (
    AppAdminRoleGuardMixin as _AppAdminRoleGuardMixin,
    BaseAppAdminAPIView,
    StandardLimitOffsetPagination as AdminPagination,
)


@extend_schema(responses={200: LoginResponseSerializer}, auth=[])
class AdminLoginView(LoginView):
    permission_classes = [AllowAny]
    serializer_class = AppAdminLoginSerializer

    def get_profile_type(self):
        return PROFILE_APP_ADMIN


class UserProfileView(BaseAppAdminAPIView):
    def get(self, request):
        user = request.user
        return Response(
            {
                "user": UserSerializer(user).data,
                "profile": AppAdminProfileSerializer(user.app_admin).data,
            }
        )


class UpdateAppAdmin(BaseAppAdminAPIView):
    def patch(self, request):
        serializer = UpdateAppAdminSerializer(
            instance=request.user.app_admin,
            data=request.data,
            context={"user": request.user},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"detail": "Profile updated successfully"},
            status=status.HTTP_200_OK,
        )
