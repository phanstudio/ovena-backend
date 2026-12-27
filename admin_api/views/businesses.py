from datetime import timedelta
from decimal import Decimal
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.exceptions import NotFound

from accounts.models import Business, Branch, BusinessPinResetRequest
from payments.models import PlatformConfig
from admin_api.models import AppAdmin
from admin_api.serializers import (
    AdminBusinessListSerializer,
    AdminBusinessUpdateSerializer,
    AdminBusinessStatusSerializer,
    AdminBusinessCommissionSerializer,
    AdminBusinessPinResetListSerializer,
    AdminBusinessPinResetReviewSerializer,
    AdminBusinessWithdrawalFreezeSerializer,
    AdminBusinessWithdrawalUnfreezeSerializer,
)
from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin
from accounts.models import Suspension
from accounts.services.penalties import suspend_target
from accounts.services.security_guards import set_security_cooldown
from notifications.services import notify_user


class AdminBusinessListView(BaseAppAdminAPIView, ListAPIView):
    """
    GET /api/admin/employees/businesses/
    List businesses with branch counts, onboarding status, and search filters.
    """
    serializer_class = AdminBusinessListSerializer

    def get_queryset(self):
        qs = (
            Business.objects.select_related("admin__user")
            .annotate(branches_count=Count("branches", distinct=True))
            .order_by("-created_at")
        )

        q = (self.request.query_params.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(business_name__icontains=q)
                | Q(email__icontains=q)
                | Q(phone_number__icontains=q)
            )

        onboarding = (
            (self.request.query_params.get("onboarding_complete") or "").strip().lower()
        )
        if onboarding in {"true", "false"}:
            qs = qs.filter(onboarding_complete=(onboarding == "true"))

        return qs


class AdminBusinessUpdateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin): #:misleading_name 
    """
    PATCH /api/admin/employees/businesses/<business_id>/
    Update business onboarding status (review completion).
    """
    allowed_roles = {AppAdmin.Role.SUPERVISOR, AppAdmin.Role.ADMIN, AppAdmin.Role.OPERATIONS, AppAdmin.Role.OWNER}
    serializer_class = AdminBusinessUpdateSerializer

    def patch(self, request, business_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)

        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        vd = self.validate_serializer(request.data)
        updated_fields = []
        if "onboarding_complete" in vd:
            business.onboarding_complete = vd["onboarding_complete"]
            updated_fields.append("onboarding_complete")

        if updated_fields:
            business.save(update_fields=updated_fields)

        return Response(
            {
                "detail": "Business updated",
                "business": AdminBusinessListSerializer(business).data,
            }
        )


class AdminBusinessStatusView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/businesses/<business_id>/status/
    Actions: approve, suspend, activate, feature, unfeature, hide, unhide.
    """
    allowed_roles = {AppAdmin.Role.SUPERVISOR, AppAdmin.Role.ADMIN, AppAdmin.Role.OPERATIONS, AppAdmin.Role.OWNER}
    serializer_class = AdminBusinessStatusSerializer

    def post(self, request, business_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        vd = self.validate_serializer(request.data)
        action = vd["action"]
        reason = vd.get("reason", "")

        from accounts.models import Suspension
        from accounts.services.penalties import lift_suspension, suspend_target

        suspension_id = None
        if action == "approve":
            business.onboarding_complete = True
            business.save(update_fields=["onboarding_complete"])
            Branch.objects.filter(business=business).update(is_active=True, is_accepting_orders=True)
        elif action == "suspend":
            susp = suspend_target(
                scope=Suspension.SCOPE_BUSINESS,
                business=business,
                level=Suspension.LEVEL_TEMPORARY,
                reason=reason or "Business suspended by admin",
                issued_by=request.user,
            )
            suspension_id = susp.id
        elif action == "hide":
            Branch.objects.filter(business=business).update(is_active=False, is_accepting_orders=False)
        elif action == "activate":
            for susp in Suspension.objects.filter(
                business=business,
                scope=Suspension.SCOPE_BUSINESS,
                lifted_at__isnull=True,
            ):
                lift_suspension(
                    suspension=susp,
                    lifted_by=request.user,
                    reason=reason or "Business reactivated by admin",
                    reactivate_branches=True,
                )
            Branch.objects.filter(business=business).update(is_active=True, is_accepting_orders=True)
        elif action == "unhide":
            Branch.objects.filter(business=business).update(is_active=True, is_accepting_orders=True)
        elif action == "feature":
            PlatformConfig.objects.update_or_create(
                key=f"featured_business_{business.id}",
                defaults={"value": "true", "description": f"Featured status for {business.business_name}"}
            )
        elif action == "unfeature":
            PlatformConfig.objects.filter(key=f"featured_business_{business.id}").delete()

        return Response({
            "detail": f"Action '{action}' executed for business {business.id}",
            "business_id": business.id,
            "business_name": business.business_name,
            "onboarding_complete": business.onboarding_complete,
            "suspension_id": suspension_id,
            "reason": reason,
        })


class AdminBusinessCommissionView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET, POST /api/admin/employees/businesses/<business_id>/commission/
    View or override custom commission rate for a specific business/restaurant.
    """
    allowed_roles = {AppAdmin.Role.FINANCE, AppAdmin.Role.ADMIN, AppAdmin.Role.OWNER, AppAdmin.Role.OPERATIONS}
    serializer_class = AdminBusinessCommissionSerializer

    def get(self, request, business_id: int):
        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        cfg = PlatformConfig.objects.filter(key=f"commission_business_{business.id}").first()
        rate = cfg.value if cfg else PlatformConfig.get("restaurant_commission_percent", default="10.0")

        return Response({
            "business_id": business.id,
            "business_name": business.business_name,
            "commission_rate": Decimal(rate),
            "is_custom": bool(cfg),
        })

    def post(self, request, business_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        vd = self.validate_serializer(request.data)
        rate = str(vd["commission_rate"])

        PlatformConfig.objects.update_or_create(
            key=f"commission_business_{business.id}",
            defaults={"value": rate, "description": f"Custom commission for {business.business_name}"}
        )

        return Response({
            "detail": "Commission rate updated",
            "business_id": business.id,
            "commission_rate": vd["commission_rate"],
        })


class AdminBusinessPinResetListView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin, ListAPIView):
    """
    GET /api/admin/employees/businesses/pin-resets/?status=pending&business_id=
    List business transaction PIN reset requests with the registered phone number
    and a reminder to contact the business admin before approving.
    """

    allowed_roles = {
        AppAdmin.Role.FINANCE,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminBusinessPinResetListSerializer

    def get_queryset(self):
        qs = BusinessPinResetRequest.objects.select_related(
            "business", "business_admin__user", "reviewed_by"
        ).order_by("-created_at")

        status_q = (self.request.query_params.get("status") or "").strip().lower()
        if status_q:
            qs = qs.filter(status=status_q)

        business_id = (self.request.query_params.get("business_id") or "").strip()
        if business_id.isdigit():
            qs = qs.filter(business_id=int(business_id))

        return qs

    def list(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, self.allowed_roles)
        return super().list(request, *args, **kwargs)


class AdminBusinessPinResetReviewView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/businesses/pin-resets/<request_id>/review/
    Approve (requires contact_confirmed=True + applies 24h withdrawal cooldown)
    or reject (optionally freezing business withdrawals if infiltration is suspected).
    """

    allowed_roles = {
        AppAdmin.Role.FINANCE,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminBusinessPinResetReviewSerializer

    def post(self, request, request_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)

        reset_req = (
            BusinessPinResetRequest.objects.select_related(
                "business", "business_admin__user"
            )
            .filter(id=request_id)
            .first()
        )
        if not reset_req:
            raise NotFound("PIN reset request not found")

        if reset_req.status != BusinessPinResetRequest.STATUS_PENDING:
            return Response(
                {"error": f"Cannot review request in '{reset_req.status}' status."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vd = self.get_validated_data()
        decision = vd["decision"]
        now = timezone.now()

        reset_req.reviewed_by = request.user
        reset_req.reviewer_note = vd.get("reviewer_note", "")
        reset_req.contact_confirmed = bool(vd.get("contact_confirmed", False))
        reset_req.reviewed_at = now

        suspension_id = None
        if decision == "approved":
            reset_req.status = BusinessPinResetRequest.STATUS_APPROVED
            reset_req.expires_at = now + timedelta(hours=24)
            reset_req.save(
                update_fields=[
                    "status",
                    "reviewed_by",
                    "reviewer_note",
                    "contact_confirmed",
                    "reviewed_at",
                    "expires_at",
                    "updated_at",
                ]
            )
            set_security_cooldown(
                reset_req.business_admin.user,
                hours=24,
                reason="Business transaction PIN reset approved by admin",
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            try:
                notify_user(
                    user=reset_req.business_admin.user,
                    title="Transaction PIN Reset Approved",
                    body=(
                        "Your transaction PIN reset request has been approved. You have 24 hours "
                        "to set your new PIN. A 24-hour security cooldown is active on withdrawals."
                    ),
                    notification_type="security",
                    payload={"request_id": reset_req.id, "type": "business_pin_reset_approved"},
                )
            except Exception:
                pass
        else:
            reset_req.status = BusinessPinResetRequest.STATUS_REJECTED
            reset_req.save(
                update_fields=[
                    "status",
                    "reviewed_by",
                    "reviewer_note",
                    "contact_confirmed",
                    "reviewed_at",
                    "updated_at",
                ]
            )
            if vd.get("freeze_withdrawals"):
                susp = suspend_target(
                    scope=Suspension.SCOPE_BUSINESS,
                    business=reset_req.business,
                    level=Suspension.LEVEL_RESTRICTED,
                    restrictions=[Suspension.RESTRICTION_NO_WITHDRAWALS],
                    reason=vd.get("reviewer_note")
                    or "Withdrawals frozen following unauthorized PIN reset report",
                    issued_by=request.user,
                    revoke_tokens=bool(vd.get("revoke_tokens", False)),
                )
                suspension_id = susp.id
            try:
                notify_user(
                    user=reset_req.business_admin.user,
                    title="Transaction PIN Reset Rejected",
                    body=(
                        "Your transaction PIN reset request was rejected."
                        + (
                            " Withdrawals have been frozen on your business account for security."
                            if suspension_id
                            else ""
                        )
                    ),
                    notification_type="security",
                    payload={"request_id": reset_req.id, "type": "business_pin_reset_rejected"},
                )
            except Exception:
                pass

        return Response(
            {
                "detail": f"PIN reset request {decision}",
                "request": AdminBusinessPinResetListSerializer(reset_req).data,
                "withdrawal_suspension_id": suspension_id,
            }
        )


class AdminBusinessWithdrawalFreezeView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/businesses/<business_id>/withdrawals/freeze/
    Immediately freeze/ban withdrawals for a business (e.g. suspected infiltration
    or business admin complaint) without necessarily shutting down order operations.
    """

    allowed_roles = {
        AppAdmin.Role.FINANCE,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminBusinessWithdrawalFreezeSerializer

    def post(self, request, business_id: int):
        from accounts.models import Suspension
        from accounts.services.penalties import suspend_target

        self._require_app_admin_roles(request, self.allowed_roles)
        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        vd = self.get_validated_data()
        susp = suspend_target(
            scope=Suspension.SCOPE_BUSINESS,
            business=business,
            level=Suspension.LEVEL_RESTRICTED,
            restrictions=[Suspension.RESTRICTION_NO_WITHDRAWALS],
            reason=vd["reason"],
            issued_by=request.user,
            duration_days=vd.get("duration_days"),
            expires_at=vd.get("expires_at"),
            revoke_tokens=bool(vd.get("revoke_tokens", False)),
        )

        return Response(
            {
                "detail": "Business withdrawals frozen",
                "business_id": business.id,
                "business_name": business.business_name,
                "suspension_id": susp.id,
                "restrictions": susp.restrictions,
                "expires_at": susp.expires_at,
            },
            status=status.HTTP_201_CREATED,
        )


class AdminBusinessWithdrawalUnfreezeView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/businesses/<business_id>/withdrawals/unfreeze/
    Lift active withdrawal-freeze restrictions on a business.
    """

    allowed_roles = {
        AppAdmin.Role.FINANCE,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminBusinessWithdrawalUnfreezeSerializer

    def post(self, request, business_id: int):
        from accounts.models import Suspension
        from accounts.services.penalties import lift_suspension

        self._require_app_admin_roles(request, self.allowed_roles)
        business = Business.objects.filter(id=business_id).first()
        if not business:
            raise NotFound("Business not found")

        vd = self.get_validated_data()
        reason = vd.get("reason") or "Business withdrawals unfrozen by admin"

        lifted_ids = []
        active_suspensions = Suspension.objects.filter(
            business=business,
            scope=Suspension.SCOPE_BUSINESS,
            level=Suspension.LEVEL_RESTRICTED,
            lifted_at__isnull=True,
        )
        for susp in active_suspensions:
            if Suspension.RESTRICTION_NO_WITHDRAWALS in (susp.restrictions or []):
                lift_suspension(
                    suspension=susp,
                    lifted_by=request.user,
                    reason=reason,
                )
                lifted_ids.append(susp.id)

        return Response(
            {
                "detail": "Business withdrawals unfrozen" if lifted_ids else "No active withdrawal freeze found",
                "business_id": business.id,
                "lifted_suspension_ids": lifted_ids,
            }
        )
