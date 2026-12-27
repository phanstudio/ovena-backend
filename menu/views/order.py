from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.generics import GenericAPIView
from common.serializers import EmptySerializer
from common.views import BaseBusinessStaffAPIView
from django.shortcuts import get_object_or_404
from django.conf import settings
from django.utils import timezone
from datetime import timedelta
from django.db.models import Prefetch
from payments.services.sale_service import complete_service, assign_driver

from accounts.models import User, CustomerProfile
from authflow.authentication import (
    CustomBStaffAuth,
)
from authflow.permissions import IsBusinessStaff, IsNotSuspended
from authflow.services import verify_delivery_phrase, mint_driver_pin

from menu.models import Order, OrderEvent, OrderItem, DriverProfile, OrderStatus
from menu.pagifications import StandardResultsSetPagination
from menu.websocket_utils import (
    notify_order_created,
    notify_order_ready,
    notify_order_confirmed,
    notify_order_delivered,
    notify_order_picked_up,
    notify_on_the_way,
    notify_order_pickup_ready,
    notify_payment_completed,
)
from menu.tasks import (
    # check_branch_confirmation_timeout, #:old
    find_and_assign_driver,
    check_payment_timeout,
)
import logging
from menu.payment_services import initialize_order_sale
from django.db import transaction
from menu.serializers import OrderCreateSerializer, PaymentRetrySerializer, PaymentMethodSerializer
from referrals.services import convert_referral_for_customer, convert_referral_for_driver
from driver_api.services import ledger_credit_for_delivered_order
from common.customer.view import BaseCustomerAPIView
from driver_api.views import BaseDriverAPIView
from addresses.serializers import LocationGetSerializer
from addresses.utils import make_point
from support_center.services import Role
from support_center.tasks import create_system_ticket
from common.mail.services import send_order_thankyou_email
from points.tasks import award_referred_first_order_task
from payments.integrations.errors import TemporaryPaymentError, PermanentPaymentError
from menu.services.order_cancel import cancel_order, ACTORS
from points.service import pay_order_with_points, InsufficientPoints


logger = logging.getLogger(__name__)
# add atomcity #:priority
MAX_INIT_RETRIES = 3
RETRY_DELAYS = [2, 5]  # seconds between automatic attempts


def log_created_order(order, user, payment_url):
    # log + websocket + timeout (same as you already do)
    OrderEvent.objects.create(
        order=order,
        event_type="created",
        actor_type="customer",
        actor_id=user.customer_profile.id,
        new_status=OrderStatus.PAYMENT_PENDING,
        metadata={
            "items_count": order.items.count(), 
            "payment_url": payment_url,
        },
    )

    notify_order_created(order)

    #:old #:broken
    # check_branch_confirmation_timeout.apply_async(
    #     args=[order.id], countdown=settings.BRANCH_CONFIRMATION_TIMEOUT
    # )


def create_payment(order, provider: str | None = None):
    """
    Initializes payment for an order.
    Raises PermanentPaymentError / TemporaryPaymentError on failure.
    Never returns a Response — that's the view's job.
    """
    last_exc = None
    retry_attempts = 0

    for attempt in range(MAX_INIT_RETRIES):
        try:
            sale_result = initialize_order_sale(order, provider=provider)
            break
        except PermanentPaymentError:
            raise  # don't waste retries on bad input/auth
        except TemporaryPaymentError as exc:
            last_exc = exc
            retry_attempts += 1

            if attempt == MAX_INIT_RETRIES - 1:
                order.payment_retry_count = retry_attempts
                order.last_payment_attempt = timezone.now()
                order.save(update_fields=["payment_retry_count", "last_payment_attempt"])
                raise
            # time.sleep(RETRY_DELAYS[attempt])
    else:
        raise last_exc

    order.payment_retry_count = retry_attempts
    order.last_payment_attempt = timezone.now()
    
    order.status = OrderStatus.PAYMENT_PENDING
    order.sale_id = sale_result["sale_id"]
    order.save(
        update_fields=[
            "status",
            "sale",
            "payment_retry_count", 
            "last_payment_attempt"
        ]
    )

    check_payment_timeout.apply_async(
        args=[order.id], countdown=settings.PAYMENT_TIMEOUT
    )

    logger.info("Order %s sale initialized via payments service", order.id)
    return sale_result["payment_url"]


def send_thank_you_email(order:Order):
    profile = (
            CustomerProfile.objects
            .select_related("user")
            .filter(id=order.orderer_id)
            .first()
        )

    if profile:
        try:
            send_order_thankyou_email(profile.user.email, order.pk, order.grand_total, profile.name)
        except Exception as e:
            logger.error("Error occured while sending email: " + str(e))

# 'NoneType' object has no attribute 'referrer_profile'
# update with new system
class RestaurantOrderActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["accept", "cancel", "made", "pickup", "complete"])
    order_id = serializers.IntegerField()
    order_code = serializers.CharField(required=False, allow_blank=True)


class DriverOrderActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["accept", "deliver", "reject"])
    order_id = serializers.IntegerField()
    order_code = serializers.CharField(required=False, allow_blank=True)


class OrderView(BaseCustomerAPIView):
    serializer_class = OrderCreateSerializer
    def get_list_queryset(self, request):
        customer = self.get_customer_profile(request)
        return Order.objects.filter(orderer=customer).select_related(
            "branch", "coupons"
        )

    def get_detail_queryset(self, request):
        return self.get_list_queryset(request).prefetch_related(
            Prefetch(
                "items",
                queryset=OrderItem.objects.select_related(
                    "menu_item", "menu_item__base_item"
                ).prefetch_related("variants", "addons"),
            )
        )

    def get(self, request, order_id=None, *args, **kwargs):
        """
        This function retrieves order details and items information based on the order ID or returns a
        list of orders with specific fields.

        :param request: The `get` method you provided is a part of a Django REST framework view. It
        handles GET requests for retrieving order details based on the `order_id` provided in the URL.
        Here's a breakdown of the parameters used in the method:
        :param order_id: The `order_id` parameter in the `get` method is used to retrieve a specific
        order based on its ID. If the `order_id` is provided, the method fetches the order details and
        related items to construct a response for that specific order. If `order_id` is not provided
        :return: The `get` method returns a response containing order details if an `order_id` is
        provided. If no `order_id` is provided, it returns a list of orders with limited details such as
        order id, status, creation date, branch name, and coupon code.
        """

        if order_id:
            qs = self.get_list_queryset(request)
            order = get_object_or_404(qs, id=order_id)
            items_payload = []
            for item in order.items.all():
                snap = item.snapshot or {}

                name = (getattr(item.menu_item, "custom_name", None) or "").strip()
                if not name:
                    # fallback: base_item name
                    if item.menu_item_id and item.menu_item.base_item_id:
                        name = item.menu_item.base_item.name
                if not name:
                    # fallback: snapshot
                    name = snap.get("menu_item", {}).get("name")

                items_payload.append(
                    {
                        "name": name,
                        "quantity": item.quantity,
                        "price": str(item.price),
                        "added_total": str(item.added_total),
                        "line_total": str(item.line_total),
                        # OPTIONAL: only include snapshot details if you want
                        # "snapshot": snap,
                    }
                )

            data = {
                "id": order.id,
                "status": order.status,
                "created_at": order.created_at,
                "branch": order.branch.name if order.branch else None,
                "coupon": order.coupons.code if order.coupons else None,
                # "items": list(order.items.values("menu_item__name", "quantity", "price")),
                "items": items_payload,
                "websocket_url": f"{settings.WEBSOCKET_URL}/ws/orders/{order.id}/",  # Update domain
            }
            return Response(data)

        qs = self.get_detail_queryset(request)
        orders = qs.order_by("-created_at").values(
            "id", "status", "created_at", "branch__name", "coupons__code"
        )
        return Response(list(orders))

    def post(self, request):
        user = request.user
        customer = self.get_customer_profile(request)

        serializer = LocationGetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        user_location = make_point(vd["long"], vd["lat"])

        serializer = OrderCreateSerializer(
            data=request.data,
            context={
                "request": request,
                "user": user,
                "customer": customer,
                "user_location": user_location,
            },
        )
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            order, phrase = serializer.save()
            order.status = OrderStatus.AWAITING_PAYMENT_METHOD
            order.save(update_fields=["status"])

        OrderEvent.objects.create(
            order=order,
            event_type="created",
            actor_type="customer",
            actor_id=user.customer_profile.id,
            new_status=order.status,
            metadata={"items_count": order.items.count()},
        )
        notify_order_created(order)

        return Response(
            {
                "order_id": order.id,
                "order_number": order.order_number,
                "status": order.status,
                "delivery_passphrase": phrase,
                "websocket_url": f"{settings.WEBSOCKET_URL}/ws/orders/{order.id}/",
                "message": "Order created. Choose a payment method to continue.",
            },
            status=status.HTTP_201_CREATED,
        )


class OrderPaymentView(BaseCustomerAPIView):
    """
    Single entrypoint for choosing how an order gets paid.
    Replaces the old implicit 'always Paystack at creation' behavior
    and the standalone OrderPointsPaymentView.
    """
    serializer_class = PaymentMethodSerializer

    def post(self, request, order_id):
        customer = self.get_customer_profile(request)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        method = serializer.validated_data["method"]
        pin = serializer.validated_data.get("pin")

        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update().filter(orderer=customer),
                id=order_id,
            )

            if order.status != OrderStatus.AWAITING_PAYMENT_METHOD:
                return Response(
                    {"message": f"Order is not awaiting a payment method (status: {order.status})."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if order.sale_id is not None:
                # Shouldn't happen given the status guard above, but belt & suspenders
                # against a double-submit racing inside the same transaction.
                return Response(
                    {"message": "A payment has already been initiated for this order."},
                    status=status.HTTP_409_CONFLICT,
                )

            if method == "points":
                account = getattr(customer.user, "payment_account", None)
                if not account or not account.has_transaction_pin:
                    return Response(
                        {"error": "Transaction PIN not configured. Please set a transaction PIN before proceeding."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                if not pin:
                    return Response(
                        {"error": "Transaction PIN is required to pay with points."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                from accounts.services.security_guards import (
                    is_pin_locked, record_failed_pin_attempt, clear_pin_attempts
                )
                locked, rem = is_pin_locked(customer.user.id)
                if locked:
                    return Response(
                        {"error": f"Account is temporarily locked due to multiple failed PIN attempts. Try again in {rem // 60} minutes."},
                        status=status.HTTP_423_LOCKED,
                    )

                if not account.check_transaction_pin(str(pin)):
                    attempts = record_failed_pin_attempt(customer.user.id, ip_address=request.META.get("REMOTE_ADDR"))
                    remaining = max(0, 5 - attempts)
                    return Response(
                        {"error": f"Invalid transaction PIN. {remaining} attempt(s) remaining."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                clear_pin_attempts(customer.user.id)

                try:
                    pay_order_with_points(customer, order)
                except InsufficientPoints:
                    return Response(
                        {"message": "Insufficient points balance for this order."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                old_status = order.status
                order.status = OrderStatus.PENDING
                order.save(update_fields=["status", "last_modified_at"])

                OrderEvent.objects.create(
                    order=order,
                    event_type="payment_completed",
                    actor_type="customer",
                    actor_id=customer.id,
                    old_status=old_status,
                    new_status=order.status,
                    metadata={"amount": order.grand_total, "payment_method": "paid_with_points"},
                )
                notify_payment_completed(order)

                return Response(
                    {
                        "order_id": order.id,
                        "order_number": order.order_number,
                        "status": order.status,
                        "message": "Order paid with points successfully.",
                    },
                    status=status.HTTP_200_OK,
                )

        # method in ("paystack", "korapay") — do the external call outside the DB transaction
        try:
            payment_url = create_payment(order, provider=method)
        except Exception as exc:
            order.status = OrderStatus.PAYMENT_INITIALIZATION_FAILED
            order.next_retry_at = timezone.now() + timedelta(minutes=1)
            order.save(update_fields=["status", "next_retry_at"])
            logger.error("Payment init failed for order %s: %s", order.id, exc)
            return Response(
                {
                    "order_id": order.id,
                    "status": order.status,
                    "message": "Payment initialization failed. You can retry shortly.",
                    "retry_after": order.next_retry_at,
                },
                status=status.HTTP_202_ACCEPTED,
            )

        log_created_order(order, request.user, payment_url)

        return Response(
            {
                "order_id": order.id,
                "order_number": order.order_number,
                "status": order.status,
                "provider": method,
                "payment_url": payment_url,
                "websocket_url": f"{settings.WEBSOCKET_URL}/ws/orders/{order.id}/",
                "message": "Payment initialized. Please complete payment.",
            },
            status=status.HTTP_201_CREATED,
        )


class PaymentRetryView(BaseCustomerAPIView):
    serializer_class = PaymentRetrySerializer

    def post(self, request):
        customer = self.get_customer_profile(request)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        order = get_object_or_404(
            Order.objects.filter(orderer=customer), id=vd["order_id"]
        )

        if order.status != OrderStatus.PAYMENT_INITIALIZATION_FAILED:
            return Response(
                {"message": f"Order is not awaiting payment retry (status: {order.status})."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if order.next_retry_at and timezone.now() < order.next_retry_at:
            return Response(
                {
                    "message": "Please wait before retrying.",
                    "retry_after": order.next_retry_at,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        if order.payment_retry_count >= 10:
            return Response(
                {"message": "Maximum retry attempts reached. Please contact support."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        retry_method = vd.get("method")
        try:
            payment_url = create_payment(order, provider=retry_method)
        except Exception as exc:
            order.status = OrderStatus.PAYMENT_INITIALIZATION_FAILED
            order.next_retry_at = timezone.now() + timedelta(minutes=1)
            order.save(update_fields=["status", "next_retry_at"])

            logger.error("Retry payment init failed for order %s: %s", order.id, exc)

            return Response(
                {
                    "order_id": order.id,
                    "status": order.status,
                    "message": "Payment initialization failed again. Please retry shortly.",
                    "retry_after": order.next_retry_at,
                },
                status=status.HTTP_202_ACCEPTED,
            )
        
        log_created_order(order, request.user, payment_url)

        return Response(
            {
                "order_id": order.id,
                "order_number": order.order_number,
                "provider": order.sale.payment_source if order.sale_id else retry_method,
                "payment_url": payment_url,
                "websocket_url": f"{settings.WEBSOCKET_URL}/ws/orders/{order.id}/",
                "message": "Payment initialized. Please complete payment.",
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
class OrderCancelView(BaseCustomerAPIView):
    serializer_class = EmptySerializer

    def patch(self, request, order_id=None, *args, **kwargs):
        """Customer cancels their own order"""
        customer = self.get_customer_profile(request)
        if not order_id:
            return Response(
                {"error": "order_id required"}, status=status.HTTP_400_BAD_REQUEST
            )

        order: Order = Order.objects.filter(id=order_id).first()
        if not order:
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if order.orderer_id != customer.id:
            return Response(
                {"error": "Invalid customer account"}, status=status.HTTP_403_FORBIDDEN
            )

        # Can only cancel before driver picks up, add serilizer
        if order.status not in [OrderStatus.PENDING, OrderStatus.CONFIRMED, OrderStatus.PAYMENT_PENDING]:
            return Response(
                {"error": "Cannot cancel order at this stage"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ## add a reason to the cancel.
        try:
            cancel_order(order, ACTORS.CUSTOMER, "bad service")
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(
            {"message": "Order cancelled successfully"}, status=status.HTTP_200_OK
        )


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class CurrentActiveOrderView(BaseCustomerAPIView):
    serializer_class = EmptySerializer

    def get(self, request):
        customer = self.get_customer_profile(request)
        orders = (
            Order.objects.filter(orderer_id=customer.id)
            .exclude(status__in=["cancelled", "delivered"])
            .select_related("branch", "driver__user")
        )

        order_data = []
        for order in orders:
            order_data.append(
                {
                    "id": order.id,
                    "order_number": order.order_number,
                    "status": order.status,
                    "total_price": float(order.grand_total),
                    "created_at": order.created_at.isoformat(),
                    "branch_name": order.branch.name,
                    "driver_name": order.driver.full_name
                    if order.driver
                    else None,
                    "websocket_url": f"{settings.WEBSOCKET_URL}/ws/orders/{order.id}/",
                }
            )

        return Response({"orders": order_data})


class ResturantOrderView(BaseBusinessStaffAPIView):
    pagination_class = StandardResultsSetPagination
    serializer_class = RestaurantOrderActionSerializer

    def get_queryset(self):
        user = self.request.user
        if isinstance(user, User):
            return Order.objects.filter(branch=user.primary_agent.branch)
        return Order.objects.none()

    def get(self, request, *args, **kwargs):
        qs = self.get_queryset().values(
            "id",
            "status",
            "created_at",
            "items__id",
            "items__menu_item_id",
            "items__quantity",
            "items__price",
        )
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(list(page))

    def post(self, request):
        action = request.data.get("action")
        order_id = request.data.get("order_id")
        order_code = request.data.get("order_code")

        if not action or action not in ["accept", "cancel", "made", "pickup", "complete"]:
            return Response(
                {"error": "Action required"}, status=status.HTTP_400_BAD_REQUEST
            )
        
        if not order_id:
            return Response(
                {"error": "Order id missing"}, status=status.HTTP_400_BAD_REQUEST
            )
        
        if not order_code and action in ["pickup", "complete"]:
            return Response(
                {"error": "Order code missing"}, status=status.HTTP_400_BAD_REQUEST
            )

        if action == "pickup":
            order = self.get_queryset().filter(id=order_id, driver_number=order_code).first()
        else:
            order = self.get_queryset().filter(id=order_id).first()
        
        if not order:
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if action == "accept":
            return self.accept_order(order)
        elif action == "made":
            return self.order_made(order)
        elif action == "pickup":
            return self.pickup_order(order)
        elif action == "complete":
            return self.complete_order(order, delivery_code=order_code)
        else:
            return self.cancel_order(order)

    def accept_order(self, order: Order):
        """Branch accepts order and initiates payment"""
        if order.status != OrderStatus.PENDING:
            return Response(
                {"error": "Order already processed"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        old_status=order.status
        order.status = OrderStatus.PREPARING
        order.confirmed_at = timezone.now()
        order.save(update_fields=["status", "confirmed_at", "last_modified_at"])


        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="confirmed",
            actor_type="branch",
            actor_id=order.branch_id,
            old_status=old_status,
            new_status=order.status,
        )

        # 🔥 Broadcast to customer with payment URL
        notify_order_confirmed(order)

        logger.info(f"Order {order.id} confirmed by branch, preparation started")

        return Response( #:bug check later
            {
                "message": "Order accepted successfully",
                "payment_reference": order.sale.gateway_reference if order.sale_id else "",
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def order_made(self, order: Order):
        """Mark order as ready and find driver"""
        if order.status != OrderStatus.PREPARING:
            return Response(
                {"error": "Order must be in preparing status"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_status=order.status
        order.status = OrderStatus.READY
        order.save(update_fields=["status", "last_modified_at"])

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="ready",
            actor_type="branch",
            actor_id=order.branch_id,
            old_status=old_status,
            new_status=order.status,
        )

        # 🔥 Notify customer and start driver search
        

        if not order.picked_up_by_user:
            notify_order_ready(order)
            # 🔥 Find and assign driver (async task)
            find_and_assign_driver.delay(order.id)
        else:
            notify_order_pickup_ready(order)

        logger.info(f"Order {order.id} marked as ready, finding driver")

        return Response(
            {"message": "Order marked as ready. Finding a driver..."},
            status=status.HTTP_200_OK,
        )

    def pickup_order(self, order: Order):
        """Driver accepts order and heads to restaurant"""
        if order.status != OrderStatus.PICKED_UP:
            return Response(
                {"error": "Order not ready for Pick up"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_status=order.status,
        order.status = OrderStatus.ON_THE_WAY
        order.picked_up_at = timezone.now()
        order.save(update_fields=["status", "picked_up_at", "last_modified_at"])

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="on_the_way",
            actor_type="branch",
            actor_id=order.branch_id,
            old_status=old_status,
            new_status=order.status,
        )

        # 🔥 Notify customer and branch
        notify_on_the_way(order)

        logger.info(f"Order {order.id} accepted by driver {order.driver_id}")

        return Response(
            {"message": "Order Picked Up.", "order_id": order.id},
            status=status.HTTP_202_ACCEPTED,
        )

    def complete_order(self, order: Order, delivery_code: str):
        """Driver delivers order with verification code"""
        if not delivery_code:
            return Response(
                {"error": "Delivery code missing"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        if not order.picked_up_by_user:
            # return Response(
            #     {"error": "The order is meant to be delivered"},
            #     status=status.HTTP_400_BAD_REQUEST,
            # )
            # we need to refund the user and penelize the driver.
            # add expected time, throw an error if the expected time is not reached.?? not sure
            ...

        old_status = order.status
        if order.status not in [OrderStatus.READY]:
            return Response(
                {"error": "Order not ready for delivery"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        if order.driver:
            driver = order.driver
            driver.is_available = True
            driver.current_order = None
            driver.save(update_fields=["is_available", "current_order"])
            # create a support ticket blocking the driver
            driver_user_id = driver.user_id
            transaction.on_commit(
                lambda uid=driver_user_id: create_system_ticket.delay(
                    user_id=uid,
                    role=Role.OWNER_DRIVER.value,
                    subject="Failed Order",
                    message="You failed to deliver the order on time",
                    category="order",
                    description="You failed to deliver the order on time",
                    is_blocking=True,
                )
            )

        # Verify delivery code
        verified = verify_delivery_phrase(order, delivery_code)
        if not verified:
            return Response(
                {"error": "Invalid delivery code"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if convert_referral_for_customer(user=order.orderer.user, order=order):
            idempotency_key = f"referred-order:{order.id}:{order.orderer.id}"
            award_referred_first_order_task.delay(
                referred_id= order.orderer.id, sale_id= order.sale.id, idempotency_key=idempotency_key
            )

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="pickup",
            actor_type="branch",
            actor_id=order.branch_id,
            old_status=old_status,
            new_status=order.status,
        )

        send_thank_you_email(order)
            
        # 🔥 Notify all parties of successful delivery
        notify_order_delivered(order)
        # trigger first split and crediting
        sale_result = complete_service(order.sale.id, order.picked_up_by_user) # attach the refund too
        logger.info(f"sale info: {sale_result}")

        logger.info(
            f"Order {order.id} was picked up successfully"
        )

        return Response(
            {"message": "Order picked up successfully!"},
            status=status.HTTP_200_OK,
        )

    def cancel_order(self, order: Order): # the resturant rejects the order...
        """Branch cancels order"""
        if order.status in [OrderStatus.DELIVERED, OrderStatus.ON_THE_WAY, OrderStatus.PICKED_UP]:
            return Response(
                {"error": "Cannot cancel at this stage"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            cancel_order(order, ACTORS.BRANCH, "Restaurant cancelled the order")
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(
            {"message": "Order cancelled successfully"},
            status=status.HTTP_200_OK,
        )


class DriverOrderView(BaseDriverAPIView):
    serializer_class = DriverOrderActionSerializer

    def get_queryset(self):
        driver = self.get_driver(self.request)
        return Order.objects.filter(driver=driver)

    def get(self, request, *args, **kwargs):
        qs = (
            self.get_queryset()
            .select_related("branch", "orderer__user")
            .values(
                "id",
                "order_number",
                "status",
                "created_at",
                "branch__name",
                "branch__location",
                "items__id",
                "items__menu_item_id",
                "items__quantity",
                "items__price",
            )
        )
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(list(page))

    def post(self, request):
        action = request.data.get("action")
        order_id = request.data.get("order_id")
        order_code = request.data.get("order_code")
        user = request.user

        if not action or action not in ["accept", "deliver", "reject"]:
            return Response(
                {"error": "Action required"}, status=status.HTTP_400_BAD_REQUEST
            )

        order = self.get_queryset().filter(id=order_id).first()
        if not order:
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if action == "accept":
            return self.accept_order(order, user)
        elif action == "deliver":
            return self.complete_order(order, order_code)
        elif action == "reject":
            return self.reject_order(order)

    def accept_order(self, order: Order, user: User):
        """Driver accepts order and heads to restaurant"""
        if order.status != OrderStatus.DRIVER_ASSIGNED:
            return Response(
                {"error": "Order not available for acceptance"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_status=order.status
        order.status = OrderStatus.PICKED_UP  # Or "on_the_way" to restaurant
        order.picked_up_at = timezone.now()
        order.save(update_fields=["status", "picked_up_at", "last_modified_at"])

        code = mint_driver_pin(order)

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="picked_up",
            actor_type="driver",
            actor_id=order.driver_id,
            old_status=old_status,
            new_status=order.status,
            metadata=f"Your code is {code}"
        )
        assign_driver(order, user.id)

        # 🔥 Notify customer and branch
        notify_order_picked_up(order)

        logger.info(f"Order {order.id} accepted by driver {order.driver_id}")

        return Response(
            {"message": f"Order accepted. Head to the restaurant! Your code is {code}", "code": code},
            status=status.HTTP_202_ACCEPTED,
        )

    def complete_order(self, order: Order, order_code: str):
        """Driver delivers order with verification code"""
        if not order_code:
            return Response(
                {"error": "Order code missing"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_status = order.status
        if order.status not in [OrderStatus.ON_THE_WAY]: #"picked_up", 
            return Response(
                {"error": "Order not ready for delivery"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify delivery code
        verified = verify_delivery_phrase(order, order_code)
        if not verified:
            return Response(
                {"error": "Invalid delivery code"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Update driver availability
        driver = order.driver
        driver.is_available = True
        driver.current_order = None
        driver.total_deliveries += 1
        driver.save(update_fields=["is_available", "current_order", "total_deliveries"])

        # Conversion criteria:
        # - referee customer converts on first qualifying delivered order
        # - referee driver converts on first completed delivery
        customer_converted = False
        if order.orderer:
            customer_user = getattr(order.orderer, "user", None)
            if customer_user:
                customer_converted = convert_referral_for_customer(user=customer_user, order=order)

        if customer_converted:
            idempotency_key = f"referred-order:{order.id}:{order.orderer.id}"
            sale_id = order.sale.id if getattr(order, "sale", None) else None
            if sale_id:
                award_referred_first_order_task.delay(
                    referred_id=order.orderer.id,
                    sale_id=sale_id,
                    idempotency_key=idempotency_key,
                )

        if driver:
            driver_user = getattr(driver, "user", None)
            if driver_user:
                convert_referral_for_driver(user=driver_user, driver_profile=driver)

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="delivered",
            actor_type="driver",
            actor_id=order.driver_id,
            old_status=old_status,
            new_status=order.status,
        )

        send_thank_you_email(order)

        # 🔥 Notify all parties of successful delivery
        notify_order_delivered(order)
        # trigger first split and crediting
        sale_result = complete_service(order.sale.id)
        ledger_credit_for_delivered_order(order)
        logger.info(f"sale info: {sale_result}")

        # TODO: Process payments to branch and driver

        logger.info(
            f"Order {order.id} delivered successfully by driver {order.driver_id}"
        )

        return Response(
            {"message": "Order delivered successfully!"},
            status=status.HTTP_200_OK,
        )

    def reject_order(self, order: Order):
        """Driver rejects order assignment"""
        if order.status != OrderStatus.DRIVER_ASSIGNED:
            return Response(
                {"error": "Cannot reject at this stage"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        driver_id = order.driver_id

        # Reset order status
        order.driver = None
        order.status = OrderStatus.READY
        order.save(update_fields=["driver", "status", "last_modified_at"])

        # Update driver
        driver = DriverProfile.objects.get(id=driver_id)
        driver.is_available = True
        driver.current_order = None
        driver.save(update_fields=["is_available", "current_order"])

        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type="driver_rejected",
            actor_type="driver",
            actor_id=driver_id,
            metadata={"reason": "manual_rejection"},
        )

        # 🔥 Find alternative driver
        find_and_assign_driver.delay(order.id, excluded_driver_ids=[driver_id])

        logger.info(f"Driver {driver_id} rejected order {order.id}")

        return Response(
            {"message": "Order rejected. Finding alternative driver..."},
            status=status.HTTP_200_OK,
        )

#:attenton #:priority
# add space for images in the drivcer pickup stage
#:attention
# add order events view?
