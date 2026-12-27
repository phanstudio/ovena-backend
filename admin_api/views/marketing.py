from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response

from admin_api.models import AppAdmin
from admin_api.serializers import (
    CampaignPerformanceQuerySerializer,
    CouponUsageQuerySerializer,
    ReferralLeaderboardQuerySerializer,
)
from admin_api.services import (
    get_campaign_performance,
    get_coupon_usage,
    get_referral_leaderboard,
    resolve_period,
)
from common.pagination import StandardResultsSetPagination

from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin

MARKETING_ALLOWED_ROLES = {
    AppAdmin.Role.OWNER,
    AppAdmin.Role.MANAGER,
    AppAdmin.Role.ADMIN,
    AppAdmin.Role.OPERATIONS,
    AppAdmin.Role.FINANCE,
    AppAdmin.Role.MARKETING,
    AppAdmin.Role.SUPERVISOR,
}


class _BaseAdminMarketingView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    allowed_roles = MARKETING_ALLOWED_ROLES
    pagination_class = StandardResultsSetPagination

    def _paginate_list(self, rows: list[dict], *, extra: dict | None = None):
        page = self.paginate_queryset(rows)
        if page is not None:
            response = self.get_paginated_response(page)
            if extra:
                for key, value in extra.items():
                    response.data[key] = value
            return response
        payload = {"results": rows}
        if extra:
            payload.update(extra)
        return Response(payload)


@extend_schema(
    parameters=[ReferralLeaderboardQuerySerializer],
    responses={200: OpenApiTypes.OBJECT},
)
class AdminReferralLeaderboardView(_BaseAdminMarketingView):
    """
    GET /api/admin/marketing/referral-leaderboard/
    Paginated referral leaderboard ranked by clean conversions.
    """
    serializer_class = ReferralLeaderboardQuerySerializer

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        serializer = ReferralLeaderboardQuerySerializer(data=request.query_params.dict())
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        window = resolve_period(
            period=vd.get("period", "all"),
            from_date=vd.get("from_date"),
            to_date=vd.get("to_date"),
        )
        rows = get_referral_leaderboard(window, role=vd.get("role"))
        return self._paginate_list(
            rows,
            extra={
                "period": {
                    "label": window.label,
                    "start": window.start.isoformat() if window.start else None,
                    "end": window.end.isoformat(),
                }
            },
        )


@extend_schema(
    parameters=[CampaignPerformanceQuerySerializer],
    responses={200: OpenApiTypes.OBJECT},
)
class AdminCampaignPerformanceView(_BaseAdminMarketingView):
    """
    GET /api/admin/marketing/campaign-performance/
    Company/coupon campaign performance: reach, conversions, rates, revenue, and status.
    """
    serializer_class = CampaignPerformanceQuerySerializer

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        serializer = CampaignPerformanceQuerySerializer(data=request.query_params.dict())
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        window = resolve_period(
            period=vd.get("period", "all"),
            from_date=vd.get("from_date"),
            to_date=vd.get("to_date"),
        )
        summary, rows = get_campaign_performance(
            window,
            status_filter=vd.get("status"),
            scope=vd.get("scope"),
            is_reward=vd.get("is_reward"),
            business_id=vd.get("business_id"),
        )
        return self._paginate_list(
            rows,
            extra={
                "period": {
                    "label": window.label,
                    "start": window.start.isoformat() if window.start else None,
                    "end": window.end.isoformat(),
                },
                "summary": summary,
            },
        )


@extend_schema(
    parameters=[CouponUsageQuerySerializer],
    responses={200: OpenApiTypes.OBJECT},
)
class AdminCouponUsageView(_BaseAdminMarketingView):
    """
    GET /api/admin/marketing/coupon-usage/
    Paginated coupon usage vs max_uses breakdown.
    """
    serializer_class = CouponUsageQuerySerializer

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        serializer = CouponUsageQuerySerializer(data=request.query_params.dict())
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        rows = get_coupon_usage(
            status_filter=vd.get("status"),
            scope=vd.get("scope"),
            is_reward=vd.get("is_reward"),
            business_id=vd.get("business_id"),
        )
        return self._paginate_list(rows)
