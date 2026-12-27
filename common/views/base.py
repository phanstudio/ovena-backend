from __future__ import annotations

from abc import ABC

from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.generics import GenericAPIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.models import (
    Branch,
    BusinessAdmin,
    CustomerProfile,
    DriverProfile,
    PrimaryAgent,
    User,
)
from authflow.authentication import (
    CustomAppAdminAuth,
    CustomBAdminAuth,
    CustomBStaffAuth,
    CustomBusinessAgentsAuth,
    CustomCustomerAuth,
    CustomDriverAuth,
    CustomJWtAuth,
)
from authflow.permissions import (
    IsAppAdmin,
    IsBusinessAdmin,
    IsBusinessAgent,
    IsBusinessStaff,
    IsCustomer,
    IsDriver,
    IsDriverWithoutApproval,
    IsNotSuspended,
)
from common.utils.deprecation import emit_deprecation_warning
from rest_framework.permissions import AllowAny


def extract_request_auth(request) -> dict | None:
    """Return mapping-like request.auth claims if present, else None."""
    auth = getattr(request, "auth", None)
    return auth if (auth is not None and hasattr(auth, "get")) else None


def extract_active_profile(request) -> str | None:
    """Return active_profile from JWT auth claims or request attribute."""
    auth = extract_request_auth(request)
    return (auth.get("active_profile") if auth else None) or getattr(
        request, "active_profile", None
    )


class StandardLimitOffsetPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


class OvenaBaseAPIView(GenericAPIView):
    """
    Canonical root APIView for Ovena endpoints.

    Built-in capabilities:
    - `get_validated_data(...)` / `validate_serializer(...)`: single-line DRF serializer validation.
    - `allow_suspended`: defaults to False, automatically enforcing `IsNotSuspended`
      for authenticated operational endpoints unless a subclass explicitly opts out
      (e.g., support tickets, FAQs, penalty/appeal views).
    """

    allow_suspended: bool = False

    def get_permissions(self):
        perms = super().get_permissions()
        if not self.allow_suspended and self._requires_suspension_check(perms):
            perms.append(IsNotSuspended())
        return perms

    @staticmethod
    def _requires_suspension_check(perms) -> bool:
        if any(isinstance(p, (IsNotSuspended, AllowAny)) for p in perms):
            return False
        return bool(perms)

    def get_request_auth(self, request=None) -> dict | None:
        return extract_request_auth(request or self.request)

    def get_active_profile(self, request=None) -> str | None:
        return extract_active_profile(request or self.request)

    def get_validated_data(
        self,
        data=None,
        *,
        instance=None,
        partial: bool = False,
        context: dict | None = None,
    ):
        serializer_class = self.get_serializer_class()
        if not serializer_class:
            raise AssertionError(
                f"{self.__class__.__name__} must define serializer_class"
            )

        kwargs = {
            "data": self.request.data if data is None else data,
            "partial": partial,
            "context": context if context is not None else self.get_serializer_context(),
        }
        if instance is not None:
            kwargs["instance"] = instance

        serializer = serializer_class(**kwargs)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    # Standard alias matching existing admin_api convention
    validate_serializer = get_validated_data

    def get_verifed_data(self, request=None):
        """Deprecated alias for `get_validated_data()`."""
        emit_deprecation_warning(
            f"{self.__class__.__name__}.get_verifed_data",
            "Use get_validated_data() instead.",
            remove_after="2027-01-01",
        )
        data = request.data if request is not None else None
        return self.get_validated_data(data=data)


class BaseAuthenticatedAPIView(OvenaBaseAPIView):
    """
    Any authenticated active-profile user (Customer, Driver, BusinessAdmin,
    BusinessStaff, or AppAdmin). Allows suspended users by default so it can
    serve account status, penalty inspection, appeal submission, and action OTPs.
    """

    authentication_classes = [CustomJWtAuth]
    permission_classes = [IsAuthenticated]
    allow_suspended = True


class BaseActiveAuthenticatedAPIView(BaseAuthenticatedAPIView):
    """
    Any authenticated active-profile user (Customer, Driver, BusinessAdmin,
    BusinessStaff, or AppAdmin). Doesn't allows suspended users by default so it can
    serve account status, penalty inspection, appeal submission, and action OTPs.
    """
    allow_suspended = False


class BasePublicAPIView(OvenaBaseAPIView):
    """
    Canonical base view for public / unauthenticated endpoints (health, token
    refresh/rotation, public webhooks, etc.).
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    allow_suspended = True


class BasePublicCustomerAPIView(BasePublicAPIView):
    """Public customer-facing storefront/catalog endpoints."""


class BasePublicDriverAPIView(BasePublicAPIView):
    """Public driver-facing endpoints (e.g. pre-auth onboarding)."""


class BasePublicBusinessAPIView(BasePublicAPIView):
    """Public business-facing endpoints (e.g. pre-auth registration)."""


class BaseCustomerAPIView(OvenaBaseAPIView):
    authentication_classes = [CustomCustomerAuth]
    permission_classes = [IsCustomer, IsNotSuspended]

    def get_customer_profile(self, request) -> CustomerProfile:
        try:
            return request.user.customer_profile
        except CustomerProfile.DoesNotExist:
            raise NotFound("Customer profile not found")


class BaseDriverAPIView(OvenaBaseAPIView):
    authentication_classes = [CustomDriverAuth]
    permission_classes = [IsDriver, IsNotSuspended]

    def get_driver(self, request) -> DriverProfile:
        try:
            return request.user.driver_profile
        except DriverProfile.DoesNotExist:
            raise NotFound("Driver profile not found")


class BaseDriverUnapprovedAPIView(OvenaBaseAPIView):
    """
    Driver base view for onboarding and support endpoints that must remain
    accessible before driver approval (and while suspended).
    """

    authentication_classes = [CustomDriverAuth]
    permission_classes = [IsDriverWithoutApproval]
    allow_suspended = True

    def get_driver(self, request) -> DriverProfile:
        try:
            return request.user.driver_profile
        except DriverProfile.DoesNotExist:
            raise NotFound("Driver profile not found")


class BaseBusinessAdminAPIView(OvenaBaseAPIView):
    authentication_classes = [CustomBAdminAuth]
    permission_classes = [IsBusinessAdmin, IsNotSuspended]

    def get_business_admin(self, request) -> BusinessAdmin:
        try:
            return request.user.business_admin
        except BusinessAdmin.DoesNotExist:
            raise NotFound("Business admin profile not found")

    def get_buisnessadmn(self, request) -> BusinessAdmin:
        """Deprecated misspelled alias for `get_business_admin()`."""
        emit_deprecation_warning(
            f"{self.__class__.__name__}.get_buisnessadmn",
            "Use get_business_admin() instead.",
            remove_after="2027-01-01",
        )
        return self.get_business_admin(request)


class BaseBusinessStaffAPIView(OvenaBaseAPIView):
    authentication_classes = [CustomBStaffAuth]
    permission_classes = [IsBusinessStaff, IsNotSuspended]

    def get_business_staff(self, request) -> PrimaryAgent:
        try:
            return request.user.primary_agent
        except PrimaryAgent.DoesNotExist:
            raise NotFound("Business staff profile not found")

    def get_branch_staff(self, request):
        user = request.user
        if isinstance(user, User):
            try:
                return user.primary_agent.branch, None
            except PrimaryAgent.DoesNotExist:
                pass
        return None, Response(
            {"detail": "user is not a restaurant employee"},
            status=status.HTTP_404_NOT_FOUND,
        )


def resolve_business_agent_branch(request, branch_id=None) -> Branch:
    user = request.user
    actor_type = getattr(request, "actor_type", None)

    if actor_type == "admin":
        if not branch_id:
            raise PermissionDenied("branch_id required for admin")
        branch = Branch.objects.filter(
            id=branch_id, business=user.business_admin.business
        ).first()
        if not branch:
            raise PermissionDenied("Invalid branch")
        return branch

    if actor_type == "staff":
        agent = getattr(user, "primary_agent", None)
        if not agent or agent.revoked:
            raise PermissionDenied("Invalid staff account")
        return agent.branch

    raise PermissionDenied("Unauthorized")


class BaseBusinessAgentBranchAPIView(OvenaBaseAPIView, ABC):
    authentication_classes = [CustomBusinessAgentsAuth]
    permission_classes = [IsBusinessAgent, IsNotSuspended]

    branch: Branch | None = None

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        branch_id = kwargs.get("branch_id")
        self.branch = resolve_business_agent_branch(request, branch_id)


class AppAdminRoleGuardMixin:
    """Reusable AppAdmin sub-role guard for sensitive admin actions."""

    allowed_roles: set[str] = set()

    def _require_app_admin_roles(self, request, roles: set[str]):
        try:
            app_admin = request.user.app_admin
        except Exception:
            raise PermissionDenied("App admin profile not found")
        if app_admin.role not in roles:
            raise PermissionDenied("Insufficient privileges for this action")


class BaseAppAdminAPIView(OvenaBaseAPIView):
    authentication_classes = [CustomAppAdminAuth]
    permission_classes = [IsAppAdmin]
    pagination_class = StandardLimitOffsetPagination
    allow_suspended = True  # AppAdmin management console uses explicit IsAppAdmin / role guards

    def get_app_admin(self, request):
        from admin_api.models import AppAdmin

        try:
            return request.user.app_admin
        except AppAdmin.DoesNotExist:
            raise NotFound("App admin profile not found")
