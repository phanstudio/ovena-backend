from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from admin_api.models import AppAdmin
from admin_api.serializers import AdminSalesStatementEntrySerializer, PeriodQuerySerializer
from admin_api.services import (
    export_sales_statement_csv,
    get_most_ordered_food,
    get_operational_health,
    get_sales_and_order_statement,
    get_sales_statement_entries_queryset,
    get_top_businesses,
    get_top_customers,
    get_top_riders,
    resolve_period,
)
from common.pagination import StandardResultsSetPagination

from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin

ANALYTICS_ALLOWED_ROLES = {
    AppAdmin.Role.OWNER,
    AppAdmin.Role.MANAGER,
    AppAdmin.Role.ADMIN,
    AppAdmin.Role.OPERATIONS,
    AppAdmin.Role.FINANCE,
    AppAdmin.Role.MARKETING,
    AppAdmin.Role.SUPERVISOR,
}


class _BaseAdminAnalyticsView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    allowed_roles = ANALYTICS_ALLOWED_ROLES
    pagination_class = StandardResultsSetPagination
    serializer_class = PeriodQuerySerializer

    def _parse_period_params(self, request, *, default_period: str = "1m"):
        params = {
            "period": request.query_params.get("period") or default_period,
        }
        if request.query_params.get("from_date"):
            params["from_date"] = request.query_params.get("from_date")
        if request.query_params.get("to_date"):
            params["to_date"] = request.query_params.get("to_date")
        if request.query_params.get("branch_id"):
            params["branch_id"] = request.query_params.get("branch_id")
        if request.query_params.get("business_id"):
            params["business_id"] = request.query_params.get("business_id")

        serializer = PeriodQuerySerializer(data=params)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        window = resolve_period(
            period=vd.get("period"),
            from_date=vd.get("from_date"),
            to_date=vd.get("to_date"),
        )
        return window, vd.get("branch_id"), vd.get("business_id")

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


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminSalesOrderAnalysisView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/sales-orders/
    Bank-statement style sales & order analysis for daily, 1w, 1m, 6m, 1y, or custom periods.
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, branch_id, business_id = self._parse_period_params(request, default_period="1m")
        data = get_sales_and_order_statement(
            window,
            branch_id=branch_id,
            business_id=business_id,
        )
        return Response(data)


class AdminSalesStatementView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/sales-statement/
    Paginated order-level bank statement rows, or CSV download via ?export=csv.
    """
    serializer_class = AdminSalesStatementEntrySerializer

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, branch_id, business_id = self._parse_period_params(request, default_period="1m")
        status_filter = (request.query_params.get("status") or "").strip().lower() or None

        qs = get_sales_statement_entries_queryset(
            window,
            branch_id=branch_id,
            business_id=business_id,
            status_filter=status_filter,
        )

        if (request.query_params.get("export") or "").strip().lower() == "csv":
            return export_sales_statement_csv(qs, window)

        page = self.paginate_queryset(qs)
        period_meta = {
            "label": window.label,
            "start": window.start.isoformat() if window.start else None,
            "end": window.end.isoformat(),
            "granularity": window.granularity,
        }
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data["period"] = period_meta
            return response

        serializer = self.get_serializer(qs, many=True)
        return Response({"period": period_meta, "results": serializer.data})


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminMostOrderedFoodView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/most-ordered-food/
    Paginated ranking of most ordered food items.
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, branch_id, business_id = self._parse_period_params(request, default_period="1m")
        rows = get_most_ordered_food(
            window,
            branch_id=branch_id,
            business_id=business_id,
        )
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


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminOperationalHealthView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/operational-health/
    Numeric operational health metrics only (delivery times & order status counts).
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, _, _ = self._parse_period_params(request, default_period="1m")
        return Response(get_operational_health(window))


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminTopRidersView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/top-riders/?period=1m&sort_by=deliveries|earnings|rating
    Paginated top riders leaderboard.
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, _, _ = self._parse_period_params(request, default_period="1m")
        sort_by = (request.query_params.get("sort_by") or "deliveries").strip().lower()
        if sort_by not in {"deliveries", "earnings", "rating"}:
            raise ValidationError({"sort_by": "Must be one of: deliveries, earnings, rating."})
        rows = get_top_riders(window, sort_by=sort_by)
        return self._paginate_list(
            rows,
            extra={
                "sort_by": sort_by,
                "period": {
                    "label": window.label,
                    "start": window.start.isoformat() if window.start else None,
                    "end": window.end.isoformat(),
                },
            },
        )


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminTopCustomersView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/top-customers/?period=1m&sort_by=spend|orders
    Paginated top customers leaderboard.
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, _, _ = self._parse_period_params(request, default_period="1m")
        sort_by = (request.query_params.get("sort_by") or "spend").strip().lower()
        if sort_by not in {"spend", "orders"}:
            raise ValidationError({"sort_by": "Must be one of: spend, orders."})
        rows = get_top_customers(window, sort_by=sort_by)
        return self._paginate_list(
            rows,
            extra={
                "sort_by": sort_by,
                "period": {
                    "label": window.label,
                    "start": window.start.isoformat() if window.start else None,
                    "end": window.end.isoformat(),
                },
            },
        )


@extend_schema(parameters=[PeriodQuerySerializer], responses={200: OpenApiTypes.OBJECT})
class AdminTopBusinessesView(_BaseAdminAnalyticsView):
    """
    GET /api/admin/analytics/top-businesses/?period=1m&sort_by=revenue|orders|rating
    Paginated top businesses leaderboard.
    """

    def get(self, request):
        self._require_app_admin_roles(request, self.allowed_roles)
        window, _, _ = self._parse_period_params(request, default_period="1m")
        sort_by = (request.query_params.get("sort_by") or "revenue").strip().lower()
        if sort_by not in {"revenue", "orders", "rating"}:
            raise ValidationError({"sort_by": "Must be one of: revenue, orders, rating."})
        rows = get_top_businesses(window, sort_by=sort_by)
        return self._paginate_list(
            rows,
            extra={
                "sort_by": sort_by,
                "period": {
                    "label": window.label,
                    "start": window.start.isoformat() if window.start else None,
                    "end": window.end.isoformat(),
                },
            },
        )
