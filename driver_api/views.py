from datetime import date as date_cls
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema # type: ignore
from common.serializers import EmptySerializer

from accounts.models import DriverAvailability
from driver_api.serializers import (
    AnalysisPerformanceQuerySerializer,
    DriverAvailabilityUpdateSerializer,
    DriverDailyEarningsSerializer,
    DriverDashboardSerializer,
    DriverProfileSerializer,
    EarningsSummarySerializer,
    LedgerEntrySerializer,
    WithdrawalEligibilitySerializer,
    WithdrawalRequestCreateSerializer,
    WithdrawalRequestSerializer,
)
from driver_api.services import (
    create_withdrawal_request,
    daily_earnings,
    earnings_summary,
    evaluate_withdrawal_eligibility,
    parse_range,
    performance_metrics,
    sync_wallet_from_ledger,
)
from driver_api.tasks import process_withdrawal_request
from payments.models import LedgerEntry, Withdrawal
from support_center.services import get_driver_open_ticket_count
from authflow.services.phone_number import get_phone_number
from notifications.services import get_unread_count
from common.views import BaseDriverAPIView


class DriverLimitOffsetPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


class DriverDashboardView(BaseDriverAPIView):
    @extend_schema(responses=DriverDashboardSerializer)
    def get(self, request):
        driver = self.get_driver(request)
        wallet = sync_wallet_from_ledger(driver)
        active_order = None
        if driver.current_order_id:
            order = driver.current_order
            active_order = {
                "id": order.id,
                "order_number": order.order_number,
                "status": order.status,
                "created_at": order.created_at,
            }
        payload = {
            "profile": {
                "id": driver.id,
                "first_name": driver.first_name,
                "last_name": driver.last_name,
                "rating": driver.avg_rating,
                "total_deliveries": driver.total_deliveries,
                "is_online": driver.is_online,
                "is_available": driver.is_available,
                "referral_code": driver.referral_code,
            },
            "wallet": {
                "current_balance": wallet.current_balance,
                "available_balance": wallet.available_balance,
                "pending_balance": wallet.pending_balance,
                "today_earned": daily_earnings(driver)["total_earned"],
            },
            "active_order": active_order,
            "unread_notifications": get_unread_count(request.user),
            "open_tickets": get_driver_open_ticket_count(driver),
        }
        return Response({"detail": "Driver dashboard loaded", "data": payload})


class DriverProfileView(BaseDriverAPIView): # delete later
    @extend_schema(responses=DriverProfileSerializer)
    def get(self, request):
        driver = self.get_driver(request)
        creds = getattr(driver, "driver_creds", None)
        payload = {
            "first_name": driver.first_name,
            "last_name": driver.last_name,
            "gender": driver.gender, 
            "birth_date": driver.birth_date, # mfr
            "residential_address": driver.residential_address, # mfr
            "phone_number": get_phone_number(request.user) or "", # mfr
            "email": request.user.email or "", # mfr
            "vehicle_make": driver.vehicle_make or "",
            "vehicle_type": driver.vehicle_type or "",
            "vehicle_number": driver.vehicle_number or "", # mark for removal
            "drivers_license": creds.drivers_license if creds else "",
            "drivers_license_expiry": (
                creds.drivers_license_expiry.isoformat()
                if (creds and creds.drivers_license_expiry)
                else None
            ),
            "is_drivers_license_expired": (
                creds.is_drivers_license_expired if creds else None
            ),
            # add sincee joined
            # succesdelivery percent
            # number of deliveries
        }
        return Response({"detail": "Driver profile fetched", "data": payload})

    @extend_schema(request=DriverProfileSerializer, responses=DriverProfileSerializer)
    def patch(self, request):
        driver = self.get_driver(request)
        serializer = DriverProfileSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        user_updates = []
        for field in ["phone_number", "email"]:
            if field in vd:
                setattr(request.user, field, vd[field])
                user_updates.append(field)
        if user_updates:
            request.user.save(update_fields=user_updates)

        driver_updates = []
        for field in [
            "first_name",
            "last_name",
            "gender",
            "birth_date",
            "residential_address",
            "vehicle_make",
            "vehicle_type",
            "vehicle_number",
        ]:
            if field in vd:
                setattr(driver, field, vd[field])
                driver_updates.append(field)
        if driver_updates:
            driver.save(update_fields=driver_updates)

        return self.get(request)


class DriverAvailabilityView(BaseDriverAPIView):
    serializer_class = DriverAvailabilityUpdateSerializer

    @extend_schema(request=DriverAvailabilityUpdateSerializer, responses={200: OpenApiTypes.OBJECT})
    def put(self, request):
        driver = self.get_driver(request)
        serializer = DriverAvailabilityUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        updates = []
        if "is_online" in vd:
            driver.is_online = vd["is_online"]
            updates.append("is_online")
        if "is_available" in vd:
            driver.is_available = vd["is_available"]
            updates.append("is_available")
        if updates:
            driver.last_location_update = timezone.now()
            updates.append("last_location_update")
            driver.save(update_fields=updates)

        if "schedule" in vd:
            DriverAvailability.objects.filter(driver=driver).delete()
            DriverAvailability.objects.bulk_create(
                [DriverAvailability(driver=driver, weekday=s["weekday"], time_mask=s["time_mask"]) for s in vd["schedule"]]
            )

        schedule = DriverAvailability.objects.filter(driver=driver).order_by("weekday")
        return Response(
            {
                "detail": "Availability updated",
                "data": {
                    "is_online": driver.is_online,
                    "is_available": driver.is_available,
                    "schedule": [{"weekday": s.weekday, "time_mask": s.time_mask} for s in schedule],
                },
            }
        )


class DriverEarningsSummaryView(BaseDriverAPIView):
    serializer_class = EarningsSummarySerializer

    def get(self, request):
        driver = self.get_driver(request)
        range_key = request.query_params.get("range", "30d")
        start, end = parse_range(range_key)
        data = earnings_summary(driver=driver, start=start, end=end)
        return Response({"detail": "Earnings summary", "data": EarningsSummarySerializer(data).data})


class DriverTodayEarningsView(BaseDriverAPIView):
    """
    GET /api/driver/earnings/today/?date=YYYY-MM-DD
    Returns the driver's earnings and completed delivery count for today
    (or for the specified local date).
    """

    serializer_class = DriverDailyEarningsSerializer

    def get(self, request):
        driver = self.get_driver(request)
        raw_date = (request.query_params.get("date") or "").strip()
        target_date = None
        if raw_date:
            try:
                target_date = date_cls.fromisoformat(raw_date)
            except ValueError:
                return Response(
                    {"error": "Invalid date format. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        data = daily_earnings(driver=driver, target_date=target_date)
        return Response(
            {
                "detail": "Daily earnings",
                "data": self.get_serializer(data).data,
            }
        )


@extend_schema(responses=LedgerEntrySerializer(many=True))
class DriverEarningsHistoryView(BaseDriverAPIView):
    pagination_class = DriverLimitOffsetPagination
    serializer_class = LedgerEntrySerializer

    def get(self, request):
        driver = self.get_driver(request)
        qs = LedgerEntry.objects.filter(user=driver.user, role="driver").order_by("-created_at")
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response({"detail": "Earnings history", "data": LedgerEntrySerializer(page, many=True).data})


class DriverWithdrawEligibilityView(BaseDriverAPIView):
    serializer_class = WithdrawalEligibilitySerializer
    def get(self, request):
        driver = self.get_driver(request)
        decision = evaluate_withdrawal_eligibility(driver=driver)
        payload = {
            "eligible": decision.eligible,
            "minimum_amount": decision.minimum_amount,
            "max_amount": decision.max_amount,
            "available_balance": decision.available_balance,
            "checks": decision.checks,
        }
        return Response({"detail": "Withdrawal eligibility", "data": WithdrawalEligibilitySerializer(payload).data})


class DriverWithdrawListCreateView(BaseDriverAPIView):
    pagination_class = DriverLimitOffsetPagination
    serializer_class = WithdrawalRequestCreateSerializer

    @extend_schema(responses=WithdrawalRequestSerializer(many=True))
    def get(self, request):
        driver = self.get_driver(request)
        qs = Withdrawal.objects.filter(user=driver.user).order_by("-requested_at")
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response({"detail": "Withdrawal requests", "data": WithdrawalRequestSerializer(page, many=True).data})

    @transaction.atomic
    def post(self, request):
        driver = self.get_driver(request)
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            return Response({"detail": "Idempotency-Key header is required"}, status=status.HTTP_400_BAD_REQUEST)

        serializer = WithdrawalRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        withdrawal, created = create_withdrawal_request(
            driver=driver,
            amount=serializer.validated_data["amount"],
            idempotency_key=idempotency_key,
        )
        if created and withdrawal.status in {"pending_batch", "processing"}:
            process_withdrawal_request(withdrawal)

        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(
            {
                "detail": "Withdrawal request created" if created else "Duplicate request; existing withdrawal returned",
                "data": WithdrawalRequestSerializer(withdrawal).data,
            },
            status=status_code,
        )


class DriverWithdrawDetailView(BaseDriverAPIView):
    serializer_class = WithdrawalRequestSerializer
    def get(self, request, withdrawal_id):
        driver = self.get_driver(request)
        withdrawal = get_object_or_404(Withdrawal, id=withdrawal_id, user=driver.user)
        return Response({"detail": "Withdrawal detail", "data": WithdrawalRequestSerializer(withdrawal).data})


@extend_schema(
    parameters=[AnalysisPerformanceQuerySerializer],
    responses=dict
)
class DriverAnalysisPerformanceView(BaseDriverAPIView):
    def get(self, request):
        driver = self.get_driver(request)
        params = {
            "range": request.query_params.get("range", "30d"),
            "from_date": request.query_params.get("from"),
            "to_date": request.query_params.get("to"),
            "granularity": request.query_params.get("granularity", "day"),
        }
        serializer = AnalysisPerformanceQuerySerializer(data=params)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        start, end = parse_range(
            vd["range"],
            from_date=vd.get("from_date"),
            to_date=vd.get("to_date"),
        )
        data = performance_metrics(
            driver=driver,
            start=start,
            end=end,
            granularity=vd.get("granularity", "day"),
        )
        return Response({"detail": "Performance analysis", "data": data})


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class DriverIsApprovedView(BaseDriverAPIView):
    serializer_class = EmptySerializer
    def get(self, request):
        driver = self.get_driver(request)
        data = {
            "is_approved": request.user.is_approved,
            "id": driver.id,
            "full_name": driver.full_name,
            "days_taken_for_approval": "4",
        }
        return Response({"detail": "Approval Status", "data": data}, status=status.HTTP_200_OK)
