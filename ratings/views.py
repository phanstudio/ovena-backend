from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.generics import ListAPIView

from menu.models import Order
from .models import DriverRating, BranchRating
from .serializers import (
    SubmitOrderRatingsSerializer,
    DriverRatingReadSerializer,
    BranchRatingReadSerializer,
)
from .services import RatingService
from common.customer.view import BaseCustomerAPIView
from business_api.views import BaseBusiStaffAPIView
from driver_api.views import BaseDriverAPIView
from points.tasks import award_order_rated_task

class SubmitOrderRatingsView(BaseCustomerAPIView):
    serializer_class = SubmitOrderRatingsSerializer
    def post(self, request):
        s = self.get_serializer(data=request.data)
        s.is_valid(raise_exception=True)

        order = get_object_or_404(
            Order.objects.select_related("driver", "branch"),
            id=s.validated_data["order_id"],
        )
        # rater = request.user.customerprofile
        #:attention add rating check for cancled and payed; or type of cancel
        rater = self.get_customer_profile(request)

        if order.orderer != rater:
            return Response({"detail": "You cannot rate this order."}, status=status.HTTP_403_FORBIDDEN)

        if getattr(order, "status", None) not in ("delivered", "completed"):
            return Response({"detail": "You can only rate after delivery."}, status=status.HTTP_400_BAD_REQUEST)
        
        already_rated_order = (
            DriverRating.objects.filter(order=order, rater=rater).exists()
            or BranchRating.objects.filter(order=order, rater=rater).exists()
        )

        driver_payload = s.validated_data.get("driver")
        if order.picked_up_by_user or order.driver == None:
            driver_payload = None

        results = RatingService.submit_for_order(
            order=order,
            rater=rater,
            driver_payload=driver_payload,
            branch_payload=s.validated_data.get("branch"),
        )

        payload = {}
        if results.get("driver_rating"):
            payload["driver_rating"] = DriverRatingReadSerializer(results["driver_rating"]).data
        if results.get("branch_rating"):
            payload["branch_rating"] = BranchRatingReadSerializer(results["branch_rating"]).data

        if not already_rated_order and (results.get("branch_rating") or results.get("driver_rating")):
            if results.get("branch_rating"):
                rating_type = "branch"
                rating_id = results["branch_rating"].id
            else:
                rating_type = "driver"
                rating_id = results["driver_rating"].id
            idempotency_key = f"order-rated:{order.id}:{rater.id}"
            rater_user_id = str(rater.user_id)
            rating_id_str = str(rating_id)
            transaction.on_commit(
                lambda: award_order_rated_task.delay(
                    rater_user_id,
                    rating_id=rating_id_str,
                    idempotency_key=idempotency_key,
                    rating_type=rating_type,
                )
            )

        return Response(payload, status=status.HTTP_200_OK)

class MyDriverRatingsView(BaseCustomerAPIView, ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = DriverRatingReadSerializer

    def get_queryset(self):
        rater = self.get_customer_profile(self.request)
        return DriverRating.objects.filter(rater=rater).select_related("driver", "order").order_by("-created_at")

class MyBranchRatingsView(BaseCustomerAPIView, ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = BranchRatingReadSerializer

    def get_queryset(self):
        rater = self.get_customer_profile(self.request)
        return BranchRating.objects.filter(rater=rater).select_related("branch", "order").order_by("-created_at")

class DriverRatingsView(BaseDriverAPIView, ListAPIView):
    serializer_class = DriverRatingReadSerializer

    def get_queryset(self):
        driver = self.get_driver(self.request)
        return DriverRating.objects.filter(driver=driver).select_related("driver", "order").order_by("-created_at")

class BranchRatingsView(BaseBusiStaffAPIView, ListAPIView):
    serializer_class = BranchRatingReadSerializer

    def get_queryset(self):
        primaryagent = self.get_business_staff(self.request)
        return BranchRating.objects.filter(branch=primaryagent.branch).select_related("branch", "order").order_by("-created_at")
