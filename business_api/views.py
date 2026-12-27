from django.conf import settings
from django.db import transaction
from django.db.models import Avg, Count, DecimalField, Sum, IntegerField, Value
from django.db.models.functions import Coalesce, TruncDay, TruncWeek, TruncHour
from django.utils import timezone
from django.shortcuts import get_object_or_404

from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.generics import GenericAPIView
from common.serializers import DetailResponseSerializer, EmptySerializer

from rest_framework.exceptions import PermissionDenied, NotFound
from rest_framework.pagination import LimitOffsetPagination

from accounts.models import (
    Branch, BranchOperatingHours,
    BusinessAdmin, PrimaryAgent,
    BusinessPayoutAccount, User, 
    BusinessSubscription,
    BusinessPinResetRequest,
    PrimaryAgentAction,
)
from accounts.serializers import InS as acInS
from business_api.serializers import InS, OpS

from authflow.services import OTPManager, OTPInvalidError
from common.otp import OTPPurpose
from authflow.authentication import CustomBAdminAuth, CustomBusinessAgentsAuth, CustomBStaffAuth
from authflow.permissions import IsBusinessAdmin, IsBusinessAgent, IsBusinessStaff, HasFeature, IsNotSuspended
from authflow.features import ON_BANNER, ON_CAROUSEL

from payments.idempotency import (
    IdempotencyConflictError,
    begin_idempotent_request,
    save_idempotent_response,
)
from payments.models import LedgerEntry, Withdrawal
from payments.payouts.services import (
    create_withdrawal_request, get_balance_summary,
    evaluate_eligibility, MINIMUM_BY_ROLE,
)
from payments.payouts.constants import (
    DAILY_WITHDRAWAL_LIMIT_AMOUNT,
)
from payments.services.base import ensure_valid_cred
from payments.integrations.paystack.errors import PaystackAPIError
from payments.payouts.tasks import process_withdrawal

from menu.models import Order, OrderItem
from ratings.models import BranchRating
from common.phone.utils import get_phone_number
from addresses.utils import checkset_location
from image.views import ImageMixin
from image.mixin import S3ImageManagedMixin, BulkS3ImageManagedMixin
from image.models import ImageAsset
from image.sync import register_asset_for_field
from image.utils import get_image

from abc import ABC
import msgpack
import zlib
from datetime import datetime, timedelta
from drf_spectacular.utils import extend_schema  # type: ignore
from accounts.models import record_primary_agent_history
from common.views import (
    BaseBusinessAdminAPIView,
    BaseBusinessAgentBranchAPIView,
    BaseBusinessStaffAPIView,
    StandardLimitOffsetPagination,
)
from accounts.services.security_guards import set_security_cooldown
from admin_api.models import AppAdmin
from common.phone.utils import get_phone_number
from notifications.services import notify_user

# Backward-compatible aliases for legacy misspelled names
AbstractBuStAdBranchView = BaseBusinessAgentBranchAPIView
businessLimitOffsetPagination = StandardLimitOffsetPagination
BaseBuisAdminAPIView = BaseBusinessAdminAPIView
BaseBusiStaffAPIView = BaseBusinessStaffAPIView

def _decimal_sum(field_name: str):
    return Coalesce(
        Sum(field_name),
        0,
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )


def _resolve_period(validated_data):
    range_key = validated_data.get("range", "30d")
    now = timezone.now()

    if range_key == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, now
    if range_key == "7d":
        return now - timedelta(days=7), now
    if range_key == "30d":
        return now - timedelta(days=30), now

    start = timezone.make_aware(
        datetime.combine(validated_data["from_date"], datetime.min.time())
    )
    end = timezone.make_aware(
        datetime.combine(validated_data["to_date"], datetime.max.time())
    )
    return start, end


def _delivered_orders_queryset(business_admin: BusinessAdmin):
    return (
        Order.objects.filter(
            branch__business=business_admin.business, status="delivered"
        )
        .select_related("branch", "sale")
        .annotate(effective_at=Coalesce("delivered_at", "created_at"))
    )


def _filter_period(queryset, start, end, field_name="effective_at"):
    filters = {}
    if start is not None:
        filters[f"{field_name}__gte"] = start
    if end is not None:
        filters[f"{field_name}__lte"] = end
    return queryset.filter(**filters)


def _resolve_branch(request, branch_id=None):
    user = request.user

    actor_type = request.actor_type

    # Admin path
    if actor_type == "admin":
        if not branch_id:
            raise PermissionDenied("branch_id required for admin")

        branch = Branch.objects.filter(
            id=branch_id, business=user.business_admin.business
        ).first()

        if not branch:
            raise PermissionDenied("Invalid branch")

        return branch

    # Staff path
    if actor_type == "staff":
        agent = user.primary_agent

        if not agent or agent.revoked:
            raise PermissionDenied("Invalid staff account")

        return agent.branch

    raise PermissionDenied("Unauthorized")


def _select_trunc(start, end):
    delta = end - start

    if delta <= timedelta(days=1):
        return TruncHour

    if delta <= timedelta(days=60):
        return TruncDay

    return TruncWeek


def encode_dict(data: dict) -> bytes:
    packed = msgpack.packb(data, use_bin_type=True)
    return zlib.compress(packed)


def decode_dict(data: bytes) -> dict:
    unpacked = zlib.decompress(data)
    return msgpack.unpackb(unpacked, raw=False)

class SendVerifyView(BaseBuisAdminAPIView):
    otp_purpose = OTPPurpose.BUSINESS_ACTION

    def send(self, vd, identifier, channel: str = "phone"):
        data = encode_dict(vd)
        code = OTPManager.send_blank(data, purpose=self.otp_purpose)
        OTPManager.send_code(channel, identifier, code, purpose=self.otp_purpose)
        return code


class BranchCreateUpdateView(BaseBuisAdminAPIView):
    serializer_class = acInS.BranchInputSerializer

    @extend_schema(
        request=acInS.BranchInputSerializer,
        responses={201: OpS.BuisnessResponse},
        description="Create a new branch with operating hours.",
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        branch_data = serializer.validated_data
        buisness_admin = self.get_buisnessadmn(request)

        with transaction.atomic():
            # Branches + operating hours
            branch = Branch.objects.create(
                business_id=buisness_admin.business.id,
                name=branch_data["name"],
                address=branch_data.get("address", "unknown"),
                location=checkset_location(branch_data),
                delivery_method=branch_data.get("delivery_method", "instant"),
                pre_order_open_period=branch_data.get("pre_order_open_period"),
                final_order_time=branch_data.get("final_order_time"),
            )

            hours_data = branch_data.get("operating_hours", [])
            BranchOperatingHours.objects.bulk_create(
                [
                    BranchOperatingHours(
                        branch=branch,
                        day=h["day"],
                        open_time=h["open_time"],
                        close_time=h["close_time"],
                        is_closed=h.get("is_closed", False),
                    )
                    for h in hours_data
                ],
            )

        return Response({"detail": "branch created."}, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=InS.BranchInputSerializer,
        responses={200: OpS.BuisnessResponse},
        description="Update branch details.",
    )
    def patch(self, request):
        serializer = InS.BranchInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        branch_data = serializer.validated_data
        buisness_admin = self.get_buisnessadmn(request)

        update_data = {
            k: v
            for k, v in branch_data.items()
            if k not in ["id", "latitude", "longitude"]
        }

        if "latitude" in branch_data and "longitude" in branch_data:
            update_data["location"] = checkset_location(branch_data)

        updated = Branch.objects.filter(
            business_id=buisness_admin.business.id, id=branch_data["id"]
        ).update(**update_data)

        if not updated:
            return Response({"detail": "Branch not found"}, status=404)

        return Response({"detail": "branch updated."}, status=status.HTTP_200_OK)


class BranchListView(BaseBuisAdminAPIView):
    pagination_class = businessLimitOffsetPagination
    serializer_class = OpS.BranchlistSerializer

    def get(self, request):
        buisness_admin = self.get_buisnessadmn(request)
        qs = Branch.objects.filter(business=buisness_admin.business.id).order_by(
            "-created_at"
        )
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response(
            {
                "detail": "Branches",
                "data": OpS.BranchlistSerializer(page, many=True).data,
            }
        )


# @extend_schema(
#     responses={200: OpS.BuisnessResponse},
# )
# class StaffRevokeView(BaseBuisAdminAPIView):
#     serializer_class = InS.StaffRevokedSerializer

#     def post(self, request):
#         serializer = self.get_serializer(data=request.data)
#         serializer.is_valid(raise_exception=True)
#         vd = serializer.validated_data
#         PrimaryAgent.objects.filter(id=vd["agent_id"]).update(
#             revoked=vd["revoked"], revoked_at=timezone.now() if vd["revoked"] else None
#         )  # after a while we want to delete it. also add a revoked at
#         action = "revoked" if vd["revoked"] else "unrevoked"
#         return Response({"detail": f"agent {action}"})


@extend_schema(
    responses={200: OpS.BuisnessResponse},
)
class StaffRevokeView(BaseBuisAdminAPIView):
    serializer_class = InS.StaffRevokedSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        with transaction.atomic():
            agent = (
                PrimaryAgent.objects
                .select_for_update()
                .filter(id=vd["agent_id"])
                .first()
            )

            if not agent:
                return Response(
                    {"detail": "Agent not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            business_admin = self.get_buisnessadmn(request)

            agent.revoked = vd["revoked"]
            agent.revoked_at = timezone.now() if vd["revoked"] else None
            agent.save(update_fields=["revoked", "revoked_at"])

            action = (
                PrimaryAgentAction.REVOKED if vd["revoked"] else PrimaryAgentAction.UNREVOKED
            )
            record_primary_agent_history(
                branch=agent.branch,
                user=agent.user,
                primary_agent=agent,
                device_name=agent.device_name,
                name=agent.name,
                action=action,
                created_by=business_admin,
            )

        action_label = "revoked" if vd["revoked"] else "unrevoked"
        return Response({"detail": f"agent {action_label}"})


@extend_schema(responses=OpS.PrimaryAgentBranchSerializer)
class StaffListView(BaseBuisAdminAPIView):
    pagination_class = businessLimitOffsetPagination

    def get(self, request):
        buisness_admin = self.get_buisnessadmn(request)

        qs = (
            PrimaryAgent.objects.select_related("branch", "user")
            .filter(branch__business=buisness_admin.business, revoked=False)
            .order_by("-created_at")
        )

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)

        serializer = OpS.PrimaryAgentBranchSerializer(page, many=True)
        return paginator.get_paginated_response(
            {"detail": "Primary agents", "data": serializer.data}
        )


@extend_schema(responses={204: None})
class DeleteBranchView(BaseBuisAdminAPIView):
    serializer_class = EmptySerializer
    def delete(self, request, branch_id):
        buisness_admin = self.get_buisnessadmn(request)
        Branch.objects.filter(id=branch_id, business=buisness_admin.business).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BuisnessAdminUpdateView(SendVerifyView):
    serializer_class = InS.AdminUpdateSerializer

    def patch(self, request):
        user: User = request.user
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        if "phone_number" in vd:
            vd["phone_number"] = get_phone_number(vd["phone_number"])
        
        code = self.send(vd, user.email, "email")

        return Response(
            {"detail": f"User update request sent. The code: {code} while it is down"}
        )


class BuisnessAdminUpdateReceiverView(BaseBuisAdminAPIView):
    serializer_class = InS.RecieverSerializer

    def post(self, request):
        user: User = request.user
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        try:
            identifier = OTPManager.verify(
                otp_code=vd["otp_code"], purpose=OTPPurpose.BUSINESS_ACTION
            )
            vaild_data = decode_dict(identifier)
        except OTPInvalidError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        
        update_fields = []

        if "full_name" in vaild_data:
            BusinessAdmin.objects.filter(user=user).update(name=vaild_data["full_name"])

        if "phone_number" in vaild_data:
            user.phone_number = vaild_data["phone_number"]
            update_fields.append("phone_number")

        if "email" in vaild_data:
            user.email = vaild_data["email"]
            update_fields.append("email")

        if update_fields:
            user.save(update_fields=update_fields)

        return Response({"detail": "User updated."})


class BuisnessUpdateView(BaseBuisAdminAPIView, ImageMixin, BulkS3ImageManagedMixin):
    serializer_class = InS.BusinessUpdateSerializer

    def patch(self, request):
        user: User = request.user
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        
        serializer = self.get_serializer(
            business,
            data=request.data,
            partial=True
        )
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        from accounts.services.passwords import check_profile_password
        from accounts.services.profiles import PROFILE_BUSINESS_ADMIN

        if not check_profile_password(user, PROFILE_BUSINESS_ADMIN, vd["password"]):
            return Response(
                {"detail": "Password is incorrect"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        business_image = request.FILES.get("business_image")
        business_logo = request.FILES.get("business_logo")

        save_kwargs = {}
        dims = {}

        try:
            if business_image:
                dims["business_image"] = self.validate_image(business_image)
                save_kwargs["business_image"] = business_image

            if business_logo:
                dims["business_logo"] = self.validate_image(business_logo)
                save_kwargs["business_logo"] = business_logo
        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                if save_kwargs:
                    self.update_image_field(business, save_kwargs, False)
                updated_business = serializer.save(**save_kwargs)
                for field_name, file_obj in save_kwargs.items():
                    purpose = (
                        ImageAsset.PURPOSE_BUSINESS_IMAGE
                        if field_name == "business_image"
                        else ImageAsset.PURPOSE_BUSINESS_LOGO
                    )
                    w, h = dims[field_name]
                    register_asset_for_field(
                        updated_business,
                        field_name,
                        purpose=purpose,
                        storage_alias=ImageAsset.STORAGE_PUBLIC,
                        uploaded_by=user,
                        business=updated_business,
                        content_type=getattr(file_obj, "content_type", "") or "",
                        file_size=getattr(file_obj, "size", 0) or 0,
                        width=w,
                        height=h,
                        original_filename=getattr(file_obj, "name", "") or "",
                    )

            return Response(
                {"detail": "Business updated successfully."},
                status=status.HTTP_200_OK,
            )

        except Exception:
            return Response(
                {"detail": "Failed to upload images."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class BuisnessDetailView(BaseBuisAdminAPIView):
    serializer_class = InS.BusinessDetailSerializer

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        
        serializer = self.get_serializer(
            business,
        )
        return Response(serializer.data, status.HTTP_200_OK)


class BranchOperatingHoursView(AbstractBuStAdBranchView):
    @extend_schema(
        responses=acInS.BranchOperatingHoursSerializer,
        description="Update branch details.",
    )
    def get(self, request, *args, **kwargs):
        hours = BranchOperatingHours.objects.filter(branch=self.branch).order_by("day")
        serializer = acInS.BranchOperatingHoursSerializer(hours, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=acInS.BranchOperatingHoursSerializer,
        responses={200: OpS.BuisnessResponse},
        description="Update branch details.",
    )
    def put(self, request, *args, **kwargs):
        serializer = acInS.BranchOperatingHoursSerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            BranchOperatingHours.objects.filter(branch=self.branch).delete()
            BranchOperatingHours.objects.bulk_create(
                [
                    BranchOperatingHours(branch=self.branch, **h)
                    for h in serializer.validated_data
                ]
            )

        return Response({"detail": "Operating hours updated."})


# i can add celery to close automatically; #:attention
class BranchClosedView(AbstractBuStAdBranchView):
    serializer_class = acInS.BranchClosedSerializer
    # @extend_schema(
    #     responses=acInS.BranchOperatingHoursSerializer,
    #     description="Update branch details."
    # )
    def get(self, request, *args, **kwargs):
        today = datetime.today().weekday()  # 0=Mon, 6=Sun

        hour = BranchOperatingHours.objects.filter(
            branch=self.branch, day=today
        ).first()

        if not hour:
            return Response({"detail": "No operating hours set."}, status=404)

        return Response({"day": today, "is_closed": hour.is_closed})

    def patch(self, request, *args, **kwargs):
        serializer = acInS.BranchClosedSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        closed = vd["is_closed"]
        # today = vd["day"]

        today = datetime.today().weekday()  # 0=Mon, 6=Sun

        updated = BranchOperatingHours.objects.filter(
            branch=self.branch, day=today
        ).update(is_closed=closed)

        if updated == 0:
            return Response(
                {"detail": "No operating hours found for this day."}, status=404
            )

        return Response({"detail": "Operating hours updated."})


class BranchClosedAllView(BaseBuisAdminAPIView):
    serializer_class = acInS.BranchClosedSerializer
    def patch(self, request, *args, **kwargs):
        serializer = acInS.BranchClosedSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        closed = vd["is_closed"]

        business = self.get_buisnessadmn().business
        today = datetime.today().weekday()  # 0=Mon, 6=Sun

        updated = BranchOperatingHours.objects.filter(
            branch__business=business, day=today
        ).update(is_closed=closed)

        if updated == 0:
            return Response(
                {"detail": "No operating hours found for this day."}, status=404
            )

        return Response({"detail": "All branches closed for the day."})


class RestaurantPaymentView(SendVerifyView):
    serializer_class = acInS.RestaurantPaymentSerializer
    def get(self, request):
        user = request.user
        try:
            admin = user.business_admin
        except BusinessAdmin.DoesNotExist:
            return Response({"detail": "Forbidden."}, status=status.HTTP_403_FORBIDDEN)

        try:
            payment: BusinessPayoutAccount = admin.business.payout
        except BusinessPayoutAccount.DoesNotExist:
            return Response(
                {"detail": "No payment info set."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(
            {
                "bank": payment.bank_name,
                # "bank_code": payment.bank_code,
                "account_number": payment.bank_account_number,
                "account_name": payment.bank_account_name,
                "bvn": payment.bvn or "",
            }
        )

    def put(self, request):
        user = request.user
        serializer = acInS.RestaurantPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        code = self.send(vd, user.email, "email")
        return Response(
            {"detail": f"Payment info updated. The code: {code} while it is down"}
        )


class RestaurantPaymentReceiverView(BaseBuisAdminAPIView):
    serializer_class = InS.RecieverSerializer

    def post(self, request):
        user: User = request.user
        admin = user.business_admin
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        try:
            identifier = OTPManager.verify(
                otp_code=vd["otp_code"], purpose=OTPPurpose.BUSINESS_ACTION
            )
            vaild_data = decode_dict(identifier)
        except OTPInvalidError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        BusinessPayoutAccount.objects.update_or_create(
            business=admin.business,
            defaults={
                "bank_name": vaild_data["bank"],
                "bank_code": vaild_data.get("bank_code", ""),
                "bank_account_number": vaild_data["account_number"],
                "bank_account_name": vaild_data["account_name"],
                "bvn": vaild_data["bvn"][-4:],
                "paystack_recipient_code": "",
            },
        )
        return Response({"detail": "Payment info updated."})


class BusinessWalletWithdrawalRequestSerializer(serializers.Serializer):
    amount_kobo = serializers.IntegerField(min_value=1)
    strategy = serializers.ChoiceField(choices=["batch", "realtime"], required=False)
    transaction_pin = serializers.CharField(required=False, allow_blank=True)


class UpdateBusinessImagesSerializer(serializers.Serializer):
    business_image = serializers.ImageField(required=False)
    business_logo = serializers.ImageField(required=False)


class BusinessBannerManageSerializer(serializers.Serializer):
    business_banner = serializers.CharField(required=False, allow_blank=True)


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class BusinessWalletBalanceView(BaseBuisAdminAPIView):
    serializer_class = EmptySerializer

    def get(self, request):
        return Response(
            get_balance_summary(str(request.user.id), role="business_owner")
        )


class BusinessWalletWithdrawalView(BaseBuisAdminAPIView):
    serializer_class = BusinessWalletWithdrawalRequestSerializer
    def post(self, request):
        business_admin = get_object_or_404(BusinessAdmin, user=request.user)
        amount_kobo = request.data.get("amount_kobo")
        idempotency_key = request.headers.get("Idempotency-Key")
        strategy = request.data.get(
            "strategy", getattr(settings, "PAYMENTS_PAYOUT_STRATEGY_DEFAULT", "batch")
        )
        request_id = request.headers.get("X-Request-ID", "")
        transaction_pin = str(request.data.get("transaction_pin", "")).strip()

        if not amount_kobo:
            return Response(
                {"error": "amount_kobo is required"}, status=status.HTTP_400_BAD_REQUEST
            )
        if not idempotency_key:
            return Response(
                {"error": "Idempotency-Key header is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not business_admin.has_transaction_pin:
            return Response(
                {"error": "No transaction_pin saved"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if (
            business_admin.has_transaction_pin
            and not business_admin.check_transaction_pin(transaction_pin)
        ):
            return Response(
                {"error": "Valid transaction_pin is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            row, has_response = begin_idempotent_request(
                scope="business_withdrawal_request",
                actor_id=str(request.user.id),
                key=idempotency_key,
                payload=request.data,
            )
            if has_response:
                return Response(row.response_snapshot, status=status.HTTP_200_OK)

            withdrawal, created = create_withdrawal_request(
                user_id=str(request.user.id),
                amount_kobo=int(amount_kobo),
                idempotency_key=idempotency_key,
                strategy=strategy,
                request_id=request_id,
                role="business_owner",
            )

            response_payload = {
                "success": True,
                "withdrawal_id": str(withdrawal.id),
                "amount_ngn": withdrawal.amount / 100,
                "status": withdrawal.status,
                "strategy": strategy,
                "message": "Withdrawal request queued"
                if created
                else "Duplicate request; existing withdrawal returned",
            }

            if strategy == "realtime":
                process_withdrawal.delay(str(withdrawal.id))
                response_payload["message"] = (
                    "Withdrawal request accepted and queued for realtime processing"
                )

            save_idempotent_response(row, response_payload)
            return Response(
                response_payload,
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        except IdempotencyConflictError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class BuisnessWithdrawEligibilityView(BaseBuisAdminAPIView):
    serializer_class = DetailResponseSerializer
    def get(self, request):
        decision = evaluate_eligibility(
            user=request.user,
            amount_kobo=MINIMUM_BY_ROLE.get("business_owner"),
            role="business_owner",
        )
        payload = {
            "eligible": decision.eligible,
            "minimum_amount": decision.minimum_amount_kobo / 100,
            "max_amount": DAILY_WITHDRAWAL_LIMIT_AMOUNT / 100,
            "available_balance": decision.available_balance_kobo / 100,
            "checks": decision.checks,
        }
        return Response({"detail": "Withdrawal eligibility", "data": payload})


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class BusinessWalletWithdrawalHistoryView(BaseBuisAdminAPIView):
    serializer_class = EmptySerializer

    def get(self, request):
        withdrawals = (
            Withdrawal.objects.filter(user=request.user)
            .order_by("-requested_at")
            .values(
                "id",
                "amount",
                "status",
                "batch_date",
                "requested_at",
                "completed_at",
                "failure_reason",
            )
        )
        return Response(list(withdrawals))


class BusinessDashboardView(BaseBuisAdminAPIView):
    serializer_class = InS.BusinessMetricsQuerySerializer

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        start, end = _resolve_period(serializer.validated_data)

        all_orders = _delivered_orders_queryset(business_admin)
        filtered_orders = _filter_period(all_orders, start, end)
        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today_orders = _filter_period(all_orders, today_start, timezone.now())

        all_totals = all_orders.aggregate(
            amount_made=_decimal_sum("items_total"), sales_count=Count("id")
        )  # this should be subtotal sha not grand because it includes the discount
        today_totals = today_orders.aggregate(
            today_sales=_decimal_sum("items_total"), sales_count=Count("id")
        )
        shipment_totals = filtered_orders.aggregate(
            amount=_decimal_sum("items_total"), count=Count("id")
        )

        # total_orders_filtered = filtered_orders.aggregate(count=Count("id"), amount=_decimal_sum("items_total"))
        # shipment_totals_filtered = filtered_orders.aggregate(count=Count("id"), amount=_decimal_sum("items_total"))

        # total shipment filtered, total order filtered

        data = {
            "username": business_admin.name
            or request.user.email
            or get_phone_number(request.user.phone_number)
            or "",
            "today_sales": today_totals["today_sales"],
            "today_sales_count": today_totals["sales_count"],
            "amount_made": all_totals["amount_made"],
            "sales_count": all_totals["sales_count"],
            "total_shipment": {
                "filter": serializer.validated_data["range"],
                "count": shipment_totals["count"],
                "amount": shipment_totals["amount"],
            },
            # "total_orders": {
            #     "filter": serializer.validated_data["range"],
            #     "count": total_orders_filtered["count"],
            #     "amount": total_orders_filtered["amount"],
            # },
            # "total_shipments": {
            #     "filter": serializer.validated_data["range"],
            #     "count": shipment_totals_filtered["count"],
            #     "amount": shipment_totals_filtered["amount"],
            # },
            "has_transaction_pin": business_admin.has_transaction_pin,
        }
        return Response({"detail": "Business dashboard", "data": data})


class BusinessStaffDashboardView(BaseBusiStaffAPIView):
    serializer_class = InS.BusinessMetricsQuerySerializer

    def get(self, request):
        business_staff = self.get_business_staff(request)
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        start, end = _resolve_period(serializer.validated_data)

        all_orders = (
            Order.objects.filter(
                branch=business_staff.branch, status="delivered"
            )
            .select_related("branch", "sale")
            .annotate(effective_at=Coalesce("delivered_at", "created_at"))
        )
        filtered_orders = _filter_period(all_orders, start, end)
        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today_orders = _filter_period(all_orders, today_start, timezone.now())

        today_totals = today_orders.aggregate(
            today_sales=_decimal_sum("items_total"), sales_count=Count("id")
        )
        shipment_totals = filtered_orders.aggregate(
            amount=_decimal_sum("items_total"), count=Count("id")
        )

        total_orders_filtered = filtered_orders.aggregate(count=Count("id"), amount=_decimal_sum("items_total"))

        data = {
            "username": business_staff.name
            or request.user.email
            or get_phone_number(request.user.phone_number)
            or "",
            "today_sales": today_totals["today_sales"],
            "today_sales_count": today_totals["sales_count"],
            "total_shipment": {
                "filter": serializer.validated_data["range"],
                "count": shipment_totals["count"],
                "amount": shipment_totals["amount"],
            },
            "total_orders": {
                "filter": serializer.validated_data["range"],
                "count": total_orders_filtered["count"],
                "amount": total_orders_filtered["amount"],
            },
        }
        return Response({"detail": "Business Staff dashboard", "data": data})


class BusinessStoreAnalysisView(BaseBuisAdminAPIView):
    serializer_class = InS.BusinessMetricsQuerySerializer

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        start, end = _resolve_period(serializer.validated_data)

        orders = _filter_period(_delivered_orders_queryset(business_admin), start, end)
        revenue_entries = _filter_period(
            LedgerEntry.objects.filter(
                user=request.user, role="business_owner", type="credit"
            ).exclude(notes__startswith="Release hold for failed withdrawal"),
            start,
            end,
            field_name="created_at",
        )
        reviews = _filter_period(
            BranchRating.objects.filter(branch__business=business_admin.business),
            start,
            end,
            field_name="created_at",
        )

        total_used = "items_total"

        order_totals = orders.aggregate(
            total_orders_amount=_decimal_sum(total_used),
            subtotal_amount=_decimal_sum("subtotal"),
            discount_amount=_decimal_sum("discount_total"),
            orders_count=Count("id"),
        )
        revenue_kobo = (
            revenue_entries.aggregate(total=Coalesce(Sum("amount"), 0))["total"] or 0
        )
        reviews_totals = reviews.aggregate(
            average_rating=Coalesce(Avg("stars"), 0.0),
            reviews_count=Count("id"),
        )
        top_branch = (
            orders.values("branch_id", "branch__name")
            .annotate(
                total_orders=Count("id"),
                total_amount=_decimal_sum(total_used),  # we need to add the discounts
            )
            .order_by("-total_amount", "-total_orders", "branch__name")
            .first()
        )
        _trunc = _select_trunc(start, end)
        trend = list(
            orders.annotate(bucket=_trunc("effective_at"))
            .values("bucket")
            .annotate(
                amount=_decimal_sum(total_used),
                orders_count=Count("id"),
            )
            .order_by("bucket")
        )

        top_product = (
            OrderItem.objects.filter(order__in=orders)
            .values("menu_item_id", "menu_item__custom_name")
            .annotate(
                total_quantity=Coalesce(
                    Sum("quantity"), Value(0), output_field=IntegerField()
                ),
                total_revenue=Coalesce(
                    Sum("line_total"),
                    Value(0),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                order_count=Count("order", distinct=True),
            )
            .order_by("-total_revenue", "-total_quantity")
            .first()
        )

        data = {
            "filters": serializer.validated_data,
            "revenue_breakdown": {
                "total_revenue_kobo": revenue_kobo,
                "total_revenue_ngn": revenue_kobo / 100,
                "total_orders_amount": order_totals["total_orders_amount"],
                "subtotal_amount": order_totals["subtotal_amount"],
                "discount_amount": order_totals["discount_amount"],
                "orders_count": order_totals["orders_count"],
            },
            "reviews": {
                "average_rating": round(
                    float(reviews_totals["average_rating"] or 0), 2
                ),
                "count": reviews_totals["reviews_count"],
            },
            "topseller_branch": {
                "branch_id": top_branch["branch_id"] if top_branch else None,
                "branch_name": top_branch["branch__name"] if top_branch else None,
                "orders_count": top_branch["total_orders"] if top_branch else 0,
                "amount": top_branch["total_amount"] if top_branch else 0,
            },
            "top_product": {
                "menu_item_id": top_product["menu_item_id"] if top_product else None,
                "name": top_product["menu_item__custom_name"] if top_product else None,
                "quantity_sold": top_product["total_quantity"] if top_product else 0,
                "revenue": top_product["total_revenue"] if top_product else 0,
                "orders": top_product["order_count"] if top_product else 0,
            },
            "trend_revenue": [
                {
                    "date": row["bucket"],
                    "amount": row["amount"],
                    "orders_count": row["orders_count"],
                }
                for row in trend
            ],
        }
        return Response({"detail": "Store analysis", "data": data})


class BusinessTransactionPinView(BaseBuisAdminAPIView):
    serializer_class = InS.AdminTransactionPinSerializer

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        return Response(
            {
                "detail": "Transaction pin status",
                "data": {
                    "has_transaction_pin": business_admin.has_transaction_pin,
                },
            }
        )

    def post(self, request):
        business_admin = self.get_buisnessadmn(request)
        serializer = self.get_serializer(
            data=request.data, context={"business_admin": business_admin}
        )
        serializer.is_valid(raise_exception=True)
        business_admin.set_transaction_pin(serializer.validated_data["pin"])
        business_admin.save(update_fields=["transaction_pin_hash"])
        return Response(
            {
                "detail": "Transaction pin saved",
                "data": {
                    "has_transaction_pin": True,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class BusinessPinResetRequestView(BaseBuisAdminAPIView):
    """
    GET  /api/business/wallet/transaction-pin/reset/request/ -> Check latest PIN reset request status.
    POST /api/business/wallet/transaction-pin/reset/request/ -> Submit 2-step admin-verified PIN reset request.
    """

    serializer_class = InS.BusinessPinResetRequestInputSerializer

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        latest = (
            BusinessPinResetRequest.objects.filter(business_admin=business_admin)
            .order_by("-created_at")
            .first()
        )
        if not latest:
            return Response({"detail": "No PIN reset request found", "data": None})

        if latest.status == BusinessPinResetRequest.STATUS_APPROVED and not latest.is_approval_valid:
            latest.status = BusinessPinResetRequest.STATUS_EXPIRED
            latest.save(update_fields=["status", "updated_at"])

        return Response(
            {
                "detail": "PIN reset request status",
                "data": {
                    "id": latest.id,
                    "status": latest.status,
                    "contact_phone": latest.contact_phone,
                    "contact_confirmed": latest.contact_confirmed,
                    "reviewer_note": latest.reviewer_note,
                    "expires_at": latest.expires_at,
                    "created_at": latest.created_at,
                },
            }
        )

    def post(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        if not business:
            return Response(
                {"error": "No business associated with this account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vd = self.get_validated_data()

        existing = (
            BusinessPinResetRequest.objects.filter(
                business_admin=business_admin,
                status__in=[
                    BusinessPinResetRequest.STATUS_PENDING,
                    BusinessPinResetRequest.STATUS_APPROVED,
                ],
            )
            .order_by("-created_at")
            .first()
        )
        if existing:
            if existing.status == BusinessPinResetRequest.STATUS_APPROVED and not existing.is_approval_valid:
                existing.status = BusinessPinResetRequest.STATUS_EXPIRED
                existing.save(update_fields=["status", "updated_at"])
            else:
                return Response(
                    {
                        "error": f"You already have an active PIN reset request (status: {existing.status}).",
                        "request_id": existing.id,
                        "status": existing.status,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        contact_phone = get_phone_number(request.user) or str(business.phone_number or "")
        reset_req = BusinessPinResetRequest.objects.create(
            business_admin=business_admin,
            business=business,
            reason=vd.get("reason", ""),
            contact_phone=contact_phone,
        )

        # 1. Immediately alert the Business Admin so they are aware of the request
        try:
            notify_user(
                user=request.user,
                title="Transaction PIN Reset Requested",
                body=(
                    "A transaction PIN reset request has been submitted for your business account. "
                    "An Ovena admin will contact you on your registered phone number before approving. "
                    "If you did not initiate this request, contact support immediately to freeze withdrawals."
                ),
                notification_type="security",
                payload={"request_id": reset_req.id, "type": "business_pin_reset_requested"},
            )
        except Exception:
            pass

        # 2. Notify AppAdmins with the verified contact number and call-first instruction
        admin_roles = [
            AppAdmin.Role.ADMIN,
            AppAdmin.Role.OWNER,
            AppAdmin.Role.SUPERVISOR,
            AppAdmin.Role.OPERATIONS,
            AppAdmin.Role.FINANCE,
        ]
        for app_admin in AppAdmin.objects.select_related("user").filter(
            role__in=admin_roles, user__is_active=True
        ):
            try:
                notify_user(
                    user=app_admin.user,
                    title="Business PIN Reset Request — Contact Required",
                    body=(
                        f"{business.business_name} requested a transaction PIN reset. "
                        f"Contact the business admin at {contact_phone or 'their registered number'} "
                        f"first to verify identity before approving."
                    ),
                    notification_type="security",
                    payload={
                        "request_id": reset_req.id,
                        "business_id": business.id,
                        "contact_phone": contact_phone,
                        "type": "admin_business_pin_reset_review",
                    },
                )
            except Exception:
                pass

        return Response(
            {
                "detail": (
                    "PIN reset request submitted. An admin will contact you on your registered phone "
                    "number to verify your identity before approving."
                ),
                "data": {
                    "id": reset_req.id,
                    "status": reset_req.status,
                    "contact_phone": reset_req.contact_phone,
                    "created_at": reset_req.created_at,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class BusinessPinResetConfirmView(BaseBuisAdminAPIView):
    """
    POST /api/business/wallet/transaction-pin/reset/confirm/
    Step 2: Set a new transaction PIN after AppAdmin approval.
    Enforces/refreshes a 24-hour withdrawal cooldown.
    """

    serializer_class = InS.BusinessPinResetConfirmInputSerializer

    def post(self, request):
        

        business_admin = self.get_buisnessadmn(request)
        vd = self.get_validated_data()

        reset_req = (
            BusinessPinResetRequest.objects.filter(
                business_admin=business_admin,
                status=BusinessPinResetRequest.STATUS_APPROVED,
            )
            .order_by("-reviewed_at", "-created_at")
            .first()
        )
        if not reset_req:
            return Response(
                {
                    "error": (
                        "No approved PIN reset request found. Submit a reset request and wait "
                        "for admin verification first."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if not reset_req.is_approval_valid:
            reset_req.status = BusinessPinResetRequest.STATUS_EXPIRED
            reset_req.save(update_fields=["status", "updated_at"])
            return Response(
                {"error": "Your approved PIN reset request has expired. Please submit a new request."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            business_admin.set_transaction_pin(vd["pin"])
            business_admin.save(update_fields=["transaction_pin_hash"])

            reset_req.status = BusinessPinResetRequest.STATUS_COMPLETED
            reset_req.completed_at = timezone.now()
            reset_req.save(update_fields=["status", "completed_at", "updated_at"])

        set_security_cooldown(
            request.user,
            hours=24,
            reason="Business transaction PIN reset completed",
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        return Response(
            {
                "detail": (
                    "Transaction PIN reset successfully. A 24-hour security cooldown has been "
                    "applied to withdrawals."
                ),
                "data": {
                    "has_transaction_pin": True,
                    "withdrawal_cooldown_hours": 24,
                },
            },
            status=status.HTTP_200_OK,
        )


class BusinessTransactionHistoryView(BaseBuisAdminAPIView):
    serializer_class = InS.BusinessTransactionHistoryQuerySerializer
    pagination_class = businessLimitOffsetPagination

    def get(self, request):
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        start, end = _resolve_period(vd)

        items = []
        transaction_type = vd.get("transaction_type", "all")
        withdrawal_status = vd.get("withdrawal_status", "").strip()

        if transaction_type in {"all", "credit", "debit", "reversal"}:
            ledger_qs = _filter_period(
                LedgerEntry.objects.filter(user=request.user, role="business_owner"),
                start,
                end,
                field_name="created_at",
            )
            if transaction_type != "all":
                ledger_qs = ledger_qs.filter(type=transaction_type)

            for entry in ledger_qs.order_by("-created_at"):
                amount_kobo = int(entry.amount)
                items.append(
                    {
                        "id": str(entry.id),
                        "source": "ledger",
                        "transaction_type": entry.type,
                        "status": "posted",
                        "amount_kobo": abs(amount_kobo),
                        "signed_amount_kobo": amount_kobo,
                        "amount_ngn": abs(amount_kobo) / 100,
                        "reference": str(entry.sale_id) if entry.sale_id else "",
                        "description": entry.notes,
                        "created_at": entry.created_at,
                    }
                )

        if transaction_type in {"all", "withdrawal"}:
            withdrawals = _filter_period(
                Withdrawal.objects.filter(user=request.user),
                start,
                end,
                field_name="requested_at",
            )
            if withdrawal_status:
                withdrawals = withdrawals.filter(status=withdrawal_status)

            for withdrawal in withdrawals.order_by("-requested_at"):
                amount_kobo = int(withdrawal.amount)
                items.append(
                    {
                        "id": str(withdrawal.id),
                        "source": "withdrawal",
                        "transaction_type": "withdrawal",
                        "status": withdrawal.status,
                        "amount_kobo": amount_kobo,
                        "signed_amount_kobo": -amount_kobo,
                        "amount_ngn": amount_kobo / 100,
                        "reference": withdrawal.transfer_reference,
                        "provider": withdrawal.provider,
                        "description": withdrawal.failure_reason
                        or "Withdrawal request",
                        "created_at": withdrawal.requested_at,
                    }
                )

        items.sort(key=lambda item: item["created_at"], reverse=True)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(items, request)
        return paginator.get_paginated_response(
            {"detail": "Transaction history", "data": page}
        )


class UpdateBusinessImagesView(BaseBuisAdminAPIView, ImageMixin, BulkS3ImageManagedMixin):
    serializer_class = UpdateBusinessImagesSerializer
    
    def patch(self, request):
        business_admin = self.get_buisnessadmn(request)
        restaurant = business_admin.business

        business_image = request.FILES.get("business_image")
        business_logo = request.FILES.get("business_logo")

        if not business_image and not business_logo:
            return Response(
                {
                    "detail":
                    "At least one image must be uploaded."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        save_kwargs = {}
        dims = {}

        try:
            with transaction.atomic():
                if business_image:
                    dims["business_image"] = self.validate_image(business_image)
                    save_kwargs["business_image"] = business_image

                if business_logo:
                    dims["business_logo"] = self.validate_image(business_logo)
                    save_kwargs["business_logo"] = business_logo

                self.update_image_field(restaurant, save_kwargs)

                for field_name, file_obj in save_kwargs.items():
                    purpose = (
                        ImageAsset.PURPOSE_BUSINESS_IMAGE
                        if field_name == "business_image"
                        else ImageAsset.PURPOSE_BUSINESS_LOGO
                    )
                    w, h = dims[field_name]
                    register_asset_for_field(
                        restaurant,
                        field_name,
                        purpose=purpose,
                        storage_alias=ImageAsset.STORAGE_PUBLIC,
                        uploaded_by=request.user,
                        business=restaurant,
                        content_type=getattr(file_obj, "content_type", "") or "",
                        file_size=getattr(file_obj, "size", 0) or 0,
                        width=w,
                        height=h,
                        original_filename=getattr(file_obj, "name", "") or "",
                    )

            return Response(
                {"detail": "Images updated successfully."},
                status=status.HTTP_200_OK,
            )

        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except Exception:
            return Response(
                {"detail": "Failed to upload images."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class BuisnessBannerManageView(BaseBuisAdminAPIView):
    permission_classes = [HasFeature]
    required_feature = ON_BANNER
    serializer_class = BusinessBannerManageSerializer

    def post(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        
        serializer = self.get_serializer(
            business,
            data=request.data,
            partial=True
        )
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        business_banner = vd.get("business_banner")
        
        try:
            subscription, created = BusinessSubscription.objects.update_or_create(
                business=business,
                defaults={
                    "banner_info": business_banner,
                }
            )
            return Response(
                {"detail": "Business banner created successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to create banner."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def delete(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        
        try:
            sub = BusinessSubscription.objects.filter(business=business).first()
            if sub:
                if not sub.carousel_image:
                    sub.delete()
                else:
                    sub.banner_info = None
                    sub.save(update_fields=["banner_info"])
            return Response(
                {"detail": "Business banner deleted successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to delete banner."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def patch(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        serializer = self.get_serializer(
            business,
            data=request.data,
            partial=True
        )
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        business_banner = vd.get("business_banner")
        
        try:
            BusinessSubscription.objects.filter(business=business).update(
                banner_info = business_banner
            )
            return Response(
                {"detail": "Business banner updated successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to upload banner."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business

        try:
            banner = BusinessSubscription.objects.filter(business=business).values(
                "banner_info"
            ).first()
            return Response(
                {"banner": banner},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to upload banner."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class BuisnessCarouselManageView(BaseBuisAdminAPIView, ImageMixin, S3ImageManagedMixin):
    serializer_class = InS.BusinessUpdateSerializer
    # permission_classes = [HasFeature]
    # required_feature = ON_CAROUSEL

    def get_image(self, request, image_name):
        image = request.FILES.get(image_name)

        if not image:
            return None, None, Response({
                    "detail": "At least one image must be uploaded."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        try:
            dims = self.validate_image(image)
        except ValueError as e:
            return None, None, Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        return image, dims, None

    def _register_carousel_asset(self, sub, file_obj, dims, user, business):
        w, h = dims
        register_asset_for_field(
            sub,
            "carousel_image",
            purpose=ImageAsset.PURPOSE_BUSINESS_CAROUSEL,
            storage_alias=ImageAsset.STORAGE_PUBLIC,
            uploaded_by=user,
            business=business,
            content_type=getattr(file_obj, "content_type", "") or "",
            file_size=getattr(file_obj, "size", 0) or 0,
            width=w,
            height=h,
            original_filename=getattr(file_obj, "name", "") or "",
        )

    def post(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business

        business_carousel, dims, error = self.get_image(request, "business_carousel")

        if error:
            return error
        
        try:
            with transaction.atomic():
                sub = BusinessSubscription.objects.filter(business=business).first()
                if sub is None:
                    sub = BusinessSubscription.objects.create(
                        business=business,
                        carousel_image=business_carousel,
                    )
                else:
                    self.update_image_field(sub, "carousel_image", business_carousel)
                self._register_carousel_asset(sub, business_carousel, dims, request.user, business)

            return Response(
                {"detail": "Business carousel created successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to create carousel."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def delete(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business
        
        try:
            with transaction.atomic():
                sub = BusinessSubscription.objects.filter(business=business).first()
                if sub:
                    if not sub.banner_info:
                        self.delete_image_field(sub, "carousel_image", False)
                        sub.delete()
                    else:
                        self.delete_image_field(sub, "carousel_image")
            
            return Response(
                {"detail": "Asset attached to 'carousel_image' successfully removed."}, 
                status=status.HTTP_204_NO_CONTENT
            )

        except Exception:
            return Response(
                {"detail": "Failed to delete carousel."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def patch(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business

        business_carousel, dims, error = self.get_image(request, "business_carousel")
        if error:
            return error
        
        try:
            sub = BusinessSubscription.objects.filter(business=business).first()
            if not sub:
                return Response(
                    {"detail": "Business carousel not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            with transaction.atomic():
                self.update_image_field(sub, "carousel_image", business_carousel)
                self._register_carousel_asset(sub, business_carousel, dims, request.user, business)
            return Response(
                {"detail": "Business carousel updated successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception:
            return Response(
                {"detail": "Failed to upload carousel."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def get(self, request):
        business_admin = self.get_buisnessadmn(request)
        business = business_admin.business

        carousel = BusinessSubscription.objects.filter(business=business).only(
            "carousel_image"
        ).first()
        return Response(
            {"carousel_image": get_image(carousel.carousel_image) if carousel else None},
            status=status.HTTP_200_OK,
        )
