from __future__ import annotations

from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from accounts.models import Appeal, BanCluster, Business, Penalty, Suspension, User
from accounts.serializers.penalties import (
    AdminAppealReviewSerializer,
    AdminMultiAccountBanSerializer,
    AdminPenaltyCreateSerializer,
    AdminSuspensionCreateSerializer,
    AppealSerializer,
    BanClusterSerializer,
    PenaltySerializer,
    SuspensionSerializer,
)
from accounts.services.penalties import (
    issue_multi_account_ban,
    issue_penalty,
    lift_ban_cluster,
    lift_suspension,
    review_appeal,
    suspend_target,
    void_penalty,
)
from admin_api.models import AppAdmin
from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin

class AdminReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True)


class AdminPenaltyListCreateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET  /api/admin/penalties/   -> List penalties (filterable by user_id, role, is_active)
    POST /api/admin/penalties/   -> Issue a new penalty strike (auto-evaluates thresholds)
    """

    allowed_roles = {
        AppAdmin.Role.SUPPORT,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminPenaltyCreateSerializer

    def get(self, request):
        qs = Penalty.objects.all().order_by("-created_at")
        user_id = request.query_params.get("user_id")
        role = request.query_params.get("role")
        is_active = request.query_params.get("is_active")
        if user_id:
            qs = qs.filter(user_id=user_id)
        if role:
            qs = qs.filter(role=role.strip().lower())
        if is_active in {"true", "false"}:
            qs = qs.filter(is_active=(is_active == "true"))
        return Response({"results": PenaltySerializer(qs[:100], many=True).data})

    def post(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        vd = self.validate_serializer(request.data)

        user = User.objects.filter(id=vd["user_id"]).first()
        if not user:
            raise NotFound("User not found.")

        business = None
        if vd.get("business_id"):
            business = Business.objects.filter(id=vd["business_id"]).first()
            if not business:
                raise NotFound("Business not found.")

        penalty, auto_suspension = issue_penalty(
            user=user,
            role=vd["role"],
            reason=vd["reason"],
            points=vd["points"],
            category=vd["category"],
            issued_by=request.user,
            issuer_type=Penalty.ISSUER_ADMIN,
            business=business,
            expires_at=vd.get("expires_at"),
            evidence_asset_ids=vd.get("evidence_asset_ids") or None,
        )

        return Response(
            {
                "detail": "Penalty issued successfully",
                "penalty": PenaltySerializer(penalty).data,
                "triggered_suspension": (
                    SuspensionSerializer(auto_suspension).data
                    if auto_suspension
                    else None
                ),
            },
            status=status.HTTP_201_CREATED,
        )


class AdminPenaltyVoidView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/penalties/<penalty_id>/void/
    """
    serializer_class = AdminReasonSerializer

    allowed_roles = {
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }

    def post(self, request, penalty_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        penalty = Penalty.objects.filter(id=penalty_id).first()
        if not penalty:
            raise NotFound("Penalty not found.")

        reason = (request.data.get("reason") or "").strip()
        void_penalty(penalty=penalty, voided_by=request.user, reason=reason)
        return Response(
            {
                "detail": "Penalty voided",
                "penalty": PenaltySerializer(penalty).data,
            }
        )


class AdminSuspensionListCreateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET  /api/admin/suspensions/  -> List suspensions
    POST /api/admin/suspensions/  -> Issue profile, account-wide, or business-wide suspension
    """

    allowed_roles = {
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminSuspensionCreateSerializer

    def get(self, request):
        qs = Suspension.objects.all().order_by("-created_at")
        user_id = request.query_params.get("user_id")
        business_id = request.query_params.get("business_id")
        scope = request.query_params.get("scope")
        active_only = (request.query_params.get("active") or "").lower()

        if user_id:
            qs = qs.filter(user_id=user_id)
        if business_id:
            qs = qs.filter(business_id=business_id)
        if scope:
            qs = qs.filter(scope=scope.strip().lower())
        if active_only == "true":
            qs = qs.filter(lifted_at__isnull=True)

        return Response({"results": SuspensionSerializer(qs[:100], many=True).data})

    def post(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        vd = self.validate_serializer(request.data)

        user = None
        if vd.get("user_id"):
            user = User.objects.filter(id=vd["user_id"]).first()
            if not user:
                raise NotFound("User not found.")

        business = None
        if vd.get("business_id"):
            business = Business.objects.filter(id=vd["business_id"]).first()
            if not business:
                raise NotFound("Business not found.")

        susp = suspend_target(
            scope=vd["scope"],
            level=vd["level"],
            reason=vd["reason"],
            user=user,
            role=vd.get("role") or None,
            business=business,
            issued_by=request.user,
            restrictions=vd.get("restrictions"),
            duration_days=vd.get("duration_days"),
            expires_at=vd.get("expires_at"),
            revoke_tokens=vd.get("revoke_tokens", False),
        )

        return Response(
            {
                "detail": "Suspension created successfully",
                "suspension": SuspensionSerializer(susp).data,
            },
            status=status.HTTP_201_CREATED,
        )


class AdminSuspensionLiftView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/suspensions/<suspension_id>/lift/
    """
    serializer_class = AdminReasonSerializer

    allowed_roles = {
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }

    def post(self, request, suspension_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        susp = Suspension.objects.filter(id=suspension_id).first()
        if not susp:
            raise NotFound("Suspension not found.")

        reason = (request.data.get("reason") or "").strip()
        lift_suspension(suspension=susp, lifted_by=request.user, reason=reason)
        return Response(
            {
                "detail": "Suspension lifted",
                "suspension": SuspensionSerializer(susp).data,
            }
        )


class AdminIdentityBanListCreateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET  /api/admin/identity-bans/  -> List multi-account BanClusters
    POST /api/admin/identity-bans/  -> Issue a multi-account / cross-identity ban
    """

    allowed_roles = {
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminMultiAccountBanSerializer

    def get(self, request):
        clusters = BanCluster.objects.prefetch_related("identity_bans", "suspensions").order_by(
            "-created_at"
        )[:100]
        return Response({"results": BanClusterSerializer(clusters, many=True).data})

    def post(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        vd = self.validate_serializer(request.data)

        result = issue_multi_account_ban(
            reason=vd["reason"],
            issued_by=request.user,
            user_ids=vd.get("user_ids"),
            phones=vd.get("phones"),
            emails=vd.get("emails"),
            bvns=vd.get("bvns"),
            nins=vd.get("nins"),
            bank_accounts=vd.get("bank_accounts"),
            device_ids=vd.get("device_ids"),
            level=vd["level"],
            expires_at=vd.get("expires_at"),
            revoke_tokens=vd.get("revoke_tokens", True),
        )

        return Response(
            {
                "detail": "Multi-account identity ban issued",
                "cluster": BanClusterSerializer(result["cluster"]).data,
                "affected_user_ids": result["affected_user_ids"],
                "suspensions_created": len(result["suspensions"]),
                "identity_bans_created": len(result["identity_bans"]),
            },
            status=status.HTTP_201_CREATED,
        )


class AdminIdentityBanLiftView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/identity-bans/<cluster_id>/lift/
    """
    serializer_class = AdminReasonSerializer

    allowed_roles = {
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }

    def post(self, request, cluster_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        cluster = BanCluster.objects.filter(id=cluster_id).first()
        if not cluster:
            raise NotFound("Ban cluster not found.")

        reason = (request.data.get("reason") or "").strip()
        lift_ban_cluster(cluster=cluster, lifted_by=request.user, reason=reason)
        return Response(
            {
                "detail": "Ban cluster lifted",
                "cluster": BanClusterSerializer(cluster).data,
            }
        )


class AdminAppealListView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET /api/admin/appeals/  -> List appeals (?status=pending)
    """
    serializer_class = AppealSerializer

    allowed_roles = {
        AppAdmin.Role.SUPPORT,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        qs = Appeal.objects.all().order_by("-submitted_at")
        status_filter = (request.query_params.get("status") or "").strip().lower()
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response({"results": AppealSerializer(qs[:100], many=True).data})


class AdminAppealReviewView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/appeals/<appeal_id>/review/
    """

    allowed_roles = {
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminAppealReviewSerializer

    def post(self, request, appeal_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        appeal = Appeal.objects.filter(id=appeal_id).first()
        if not appeal:
            raise NotFound("Appeal not found.")

        vd = self.validate_serializer(request.data)
        review_appeal(
            appeal=appeal,
            reviewer=request.user,
            decision=vd["decision"],
            notes=vd.get("notes", ""),
            void_penalties=vd.get("void_penalties", False),
        )
        return Response(
            {
                "detail": f"Appeal {appeal.status}",
                "appeal": AppealSerializer(appeal).data,
            }
        )
