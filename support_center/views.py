from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema  # type: ignore
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.generics import GenericAPIView
from rest_framework.mixins import CreateModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from accounts.models import BusinessAdmin, DriverProfile, PrimaryAgent
from admin_api.models import AppAdmin
from authflow.authentication import (
    CustomAppAdminAuth,
    CustomBAdminAuth,
    CustomBStaffAuth,
    CustomDriverAuth,
)
from authflow.permissions import (
    IsBusinessAdmin,
    IsBusinessStaff,
    IsDriverWithoutApproval,
)
from common.customer.view import BaseCustomerAPIView
from support_center.models import SupportTicket, SupportTicketMessage
from support_center.permissions import IsSupportAppAdmin
from support_center.serializers import (
    AppAdminTicketCreateSerializer,
    AppAdminTicketDetailSerializer,
    AppAdminTicketListSerializer,
    BusinessTicketCreateSerializer,
    BusinessTicketDetailSerializer,
    BusinessTicketListSerializer,
    BusinessTicketMessageCreateSerializer,
    BusinessTicketMessageSerializer,
    FAQItemSerializer,
    SupportTicketAssignSerializer,
    TicketCreateSerializer,
    TicketDetailSerializer,
    TicketListSerializer,
    TicketMessageCreateSerializer,
    TicketMessageSerializer,
)
from support_center.services import (
    Role,
    RoleError,
    SenderRole,
    create_support_ticket,
    create_support_ticket_message,
    create_system_support_ticket,
    get_active_faq_queryset,
    notify_ticket_assigned,
    notify_ticket_status_change,
)
from support_center.tasks import auto_assign_ticket


class SupportPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


def _parse_bool_param(value: str | None) -> bool | None:
    if value is None:
        return None
    val = value.strip().lower()
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    return None


def _apply_common_ticket_filters(qs, params):
    ticket_status = params.get("status")
    if ticket_status:
        qs = qs.filter(status=ticket_status)

    priority = params.get("priority")
    if priority:
        qs = qs.filter(priority=priority)

    category = params.get("category")
    if category:
        qs = qs.filter(category=category)

    is_blocking = _parse_bool_param(params.get("is_blocking"))
    if is_blocking is not None:
        qs = qs.filter(is_blocking=is_blocking)

    return qs


# Base views
class BaseDriverSupportAPIView(GenericAPIView):
    authentication_classes = [CustomDriverAuth]
    permission_classes = [IsDriverWithoutApproval]

    def get_driver(self, request) -> DriverProfile:
        try:
            return request.user.driver_profile
        except DriverProfile.DoesNotExist:
            raise NotFound("Driver profile not found")


class BaseBusinessSupportAPIView(GenericAPIView):
    authentication_classes = [CustomBAdminAuth]
    permission_classes = [IsBusinessAdmin]

    def get_business_admin(self, request) -> BusinessAdmin:
        try:
            return request.user.business_admin
        except BusinessAdmin.DoesNotExist:
            raise NotFound("Business Admin not found")


class BaseBusinessStaffSupportAPIView(GenericAPIView):
    authentication_classes = [CustomBStaffAuth]
    permission_classes = [IsBusinessStaff]

    def get_business_staff(self, request) -> PrimaryAgent:
        try:
            return request.user.primary_agent
        except PrimaryAgent.DoesNotExist:
            raise NotFound("Business Staff not found")


class BaseAppAdminSupportAPIView(GenericAPIView):
    authentication_classes = [CustomAppAdminAuth]
    permission_classes = [IsSupportAppAdmin]
    # Override on subclasses to restrict to specific AppAdmin.Role values when needed.
    allowed_admin_roles: tuple[str, ...] | None = None

    def get_app_admin(self, request) -> AppAdmin:
        try:
            return request.user.app_admin
        except AppAdmin.DoesNotExist:
            return get_object_or_404(AppAdmin, user=request.user)


# Views
class DriverFAQListView(BaseDriverSupportAPIView):
    @extend_schema(responses=FAQItemSerializer(many=True))
    def get(self, request):
        qs = get_active_faq_queryset()
        return Response({"detail": "FAQ list", "data": FAQItemSerializer(qs, many=True).data})


class BaseSupportTicketViewSet(
    ListModelMixin,
    CreateModelMixin,
    RetrieveModelMixin,
    GenericViewSet,
):
    pagination_class = SupportPagination
    # JSONParser kept so plain JSON bodies (e.g. reopen/close/assign/resolve) work seamlessly.
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    owner_role = None
    sender_role = None

    list_serializer = None
    detail_serializer = None
    create_serializer = None
    message_serializer = None
    message_create_serializer = None

    def get_queryset(self):
        qs = (
            SupportTicket.objects.filter(
                owner=self.request.user,
                owner_role=self.owner_role.value,
            )
            .select_related("owner")
            .order_by("-created_at")
        )
        return _apply_common_ticket_filters(qs, self.request.query_params)

    def get_serializer_class(self):
        if self.action == "list":
            return self.list_serializer
        if self.action == "retrieve":
            return self.detail_serializer
        if self.action == "create":
            return self.create_serializer
        return self.detail_serializer

    @extend_schema(
        request=TicketCreateSerializer,
        responses=TicketDetailSerializer,
    )
    def create(self, request, *args, **kwargs):
        serializer = self.create_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        with transaction.atomic():
            ticket = create_support_ticket(
                user=request.user,
                role=self.owner_role,
                subject=vd["subject"],
                message=vd["description"],
                category=vd.get("category") or "general",
                priority=vd.get("priority") or SupportTicket.PRIORITY_MEDIUM,
                description=vd["description"],
                attachment_files=vd.get("attachments", []),
            )
            ticket_id = str(ticket.id)
            transaction.on_commit(lambda tid=ticket_id: auto_assign_ticket.delay(tid))

        return Response(
            {
                "detail": "Support ticket created",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        ticket = self.get_object()

        if request.method == "GET":
            qs = (
                SupportTicketMessage.objects.filter(ticket=ticket)
                .prefetch_related("attachments")
                .order_by("created_at")
            )

            paginator = self.pagination_class()
            page = paginator.paginate_queryset(qs, request)

            return paginator.get_paginated_response(
                {
                    "detail": "Ticket messages",
                    "data": self.message_serializer(
                        page, many=True, context={"request": request}
                    ).data,
                }
            )

        if ticket.status in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
            return Response(
                {"detail": f"Cannot post messages to a {ticket.status} ticket."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.message_create_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        message = create_support_ticket_message(
            role=self.sender_role,
            ticket=ticket,
            user=request.user,
            message=serializer.validated_data["message"],
            attachment_files=serializer.validated_data.get("attachments", []),
            notify=True,
        )

        return Response(
            {
                "detail": "Message sent",
                "data": self.message_serializer(message, context={"request": request}).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=None, responses=TicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        ticket = self.get_object()

        if ticket.status not in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
            return Response(
                {"detail": "Only closed or resolved tickets can be reopened."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        is_owner = ticket.owner_id == request.user.id
        is_assigned_admin = ticket.assigned_to_id == request.user.id

        if not (is_owner or is_assigned_admin):
            return Response(
                {"detail": "You do not have permission to reopen this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            ticket.status = (
                SupportTicket.STATUS_IN_PROGRESS
                if ticket.assigned_to_id
                else SupportTicket.STATUS_OPEN
            )
            ticket.closed_at = None
            ticket.save(update_fields=["status", "closed_at", "updated_at"])

            SupportTicketMessage.objects.create(
                ticket=ticket,
                sender_type=SupportTicketMessage.SENDER_SYSTEM,
                sender=None,
                message=f"Ticket reopened by {request.user.id}",
            )

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_status_change(
                    t, status_label="reopened", actor=actor
                )
            )

        return Response(
            {
                "detail": "Ticket reopened successfully.",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=None, responses=TicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        ticket = self.get_object()

        if (
            ticket.owner_id != request.user.id
            or ticket.created_by_type == SupportTicket.CREATED_BY_SYSTEM
            or ticket.is_blocking
        ):
            return Response(
                {"detail": "You do not have permission to close this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if ticket.status in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
            return Response(
                {"detail": f"Ticket is already {ticket.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            ticket.status = SupportTicket.STATUS_CLOSED
            ticket.closed_at = timezone.now()
            ticket.save(update_fields=["status", "closed_at", "updated_at"])

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_status_change(
                    t, status_label="closed", actor=actor
                )
            )

        return Response(
            {
                "detail": "Ticket successfully closed",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


class DriverSupportTicketViewSet(
    BaseDriverSupportAPIView,
    BaseSupportTicketViewSet,
):
    owner_role = Role.OWNER_DRIVER
    sender_role = Role.OWNER_DRIVER

    list_serializer = TicketListSerializer
    detail_serializer = TicketDetailSerializer
    create_serializer = TicketCreateSerializer
    message_serializer = TicketMessageSerializer
    message_create_serializer = TicketMessageCreateSerializer

    @extend_schema(methods=["GET"], responses=TicketMessageSerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=TicketMessageCreateSerializer,
        responses=TicketMessageSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        return super().messages(request, pk=pk)


class BusinessSupportTicketViewSet(
    BaseBusinessSupportAPIView,
    BaseSupportTicketViewSet,
):
    owner_role = Role.OWNER_BUSINESS_ADMIN
    sender_role = Role.OWNER_BUSINESS_ADMIN

    list_serializer = BusinessTicketListSerializer
    detail_serializer = BusinessTicketDetailSerializer
    create_serializer = BusinessTicketCreateSerializer
    message_serializer = BusinessTicketMessageSerializer
    message_create_serializer = BusinessTicketMessageCreateSerializer

    @extend_schema(methods=["GET"], responses=BusinessTicketMessageSerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=BusinessTicketMessageCreateSerializer,
        responses=BusinessTicketMessageSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        return super().messages(request, pk=pk)


class BusinessStaffSupportTicketViewSet(
    BaseBusinessStaffSupportAPIView,
    BaseSupportTicketViewSet,
):
    owner_role = Role.OWNER_BUSINESS_STAFF
    sender_role = Role.OWNER_BUSINESS_STAFF

    list_serializer = BusinessTicketListSerializer
    detail_serializer = BusinessTicketDetailSerializer
    create_serializer = BusinessTicketCreateSerializer
    message_serializer = BusinessTicketMessageSerializer
    message_create_serializer = BusinessTicketMessageCreateSerializer

    @extend_schema(methods=["GET"], responses=BusinessTicketMessageSerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=BusinessTicketMessageCreateSerializer,
        responses=BusinessTicketMessageSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        return super().messages(request, pk=pk)


class AppAdminSupportTicketViewSet(
    BaseAppAdminSupportAPIView,
    BaseSupportTicketViewSet,
):
    owner_role = None
    sender_role = SenderRole.SENDER_SUPPORT

    list_serializer = AppAdminTicketListSerializer
    detail_serializer = AppAdminTicketDetailSerializer
    create_serializer = AppAdminTicketCreateSerializer
    message_serializer = BusinessTicketMessageSerializer
    message_create_serializer = TicketMessageCreateSerializer

    def get_queryset(self):
        qs = (
            SupportTicket.objects.all()
            .select_related("owner", "assigned_to", "created_by")
            .order_by("-created_at")
        )
        qs = _apply_common_ticket_filters(qs, self.request.query_params)

        owner_role = self.request.query_params.get("owner_role")
        if owner_role:
            qs = qs.filter(owner_role=owner_role)

        assigned_to = self.request.query_params.get("assigned_to")
        if assigned_to:
            qs = qs.filter(assigned_to_id=assigned_to)

        unassigned = _parse_bool_param(self.request.query_params.get("unassigned"))
        if unassigned is True:
            qs = qs.filter(assigned_to__isnull=True)
        elif unassigned is False:
            qs = qs.filter(assigned_to__isnull=False)

        return qs

    @extend_schema(methods=["GET"], responses=BusinessTicketMessageSerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=TicketMessageCreateSerializer,
        responses=BusinessTicketMessageSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        return super().messages(request, pk=pk)

    @extend_schema(
        request=AppAdminTicketCreateSerializer,
        responses=AppAdminTicketDetailSerializer,
    )
    def create(self, request, *args, **kwargs):
        serializer = self.create_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        try:
            ticket = create_system_support_ticket(
                owner=vd["owner"],
                role=Role(vd["role"]),
                subject=vd["subject"],
                message=vd["description"],
                category=vd.get("category") or "general",
                priority=vd.get("priority") or SupportTicket.PRIORITY_MEDIUM,
                is_blocking=vd.get("is_blocking", False),
                description=vd["description"],
                created_by_type=self.sender_role,
                created_by=request.user,
                attachment_files=vd.get("attachments", []),
            )
        except RoleError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "detail": "Support ticket created",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=None, responses=AppAdminTicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        ticket = self.get_object()

        if ticket.status not in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
            return Response(
                {"detail": "Only closed or resolved tickets can be reopened."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            ticket.status = (
                SupportTicket.STATUS_IN_PROGRESS
                if ticket.assigned_to_id
                else SupportTicket.STATUS_OPEN
            )
            ticket.closed_at = None
            ticket.save(update_fields=["status", "closed_at", "updated_at"])

            SupportTicketMessage.objects.create(
                ticket=ticket,
                sender_type=SupportTicketMessage.SENDER_SYSTEM,
                sender=None,
                message=f"Ticket reopened by {request.user.id}",
            )

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_status_change(
                    t, status_label="reopened", actor=actor
                )
            )

        return Response(
            {
                "detail": "Ticket reopened successfully.",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=None, responses=AppAdminTicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        ticket = self.get_object()

        if ticket.status in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
            return Response(
                {"detail": f"Ticket is already {ticket.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            ticket.status = SupportTicket.STATUS_RESOLVED
            ticket.save(update_fields=["status", "updated_at"])

            SupportTicketMessage.objects.create(
                ticket=ticket,
                sender_type=SupportTicketMessage.SENDER_SYSTEM,
                sender=None,
                message=f"Ticket marked resolved by {request.user.id}",
            )

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_status_change(
                    t, status_label="resolved", actor=actor
                )
            )

        return Response(
            {
                "detail": "Ticket marked as resolved",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=None, responses=AppAdminTicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        ticket = self.get_object()

        if ticket.status == SupportTicket.STATUS_CLOSED:
            return Response(
                {"detail": f"Ticket is already {ticket.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            ticket.status = SupportTicket.STATUS_CLOSED
            ticket.closed_at = timezone.now()
            ticket.save(update_fields=["status", "closed_at", "updated_at"])

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_status_change(
                    t, status_label="closed", actor=actor
                )
            )

        return Response(
            {
                "detail": "Ticket successfully closed",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=None, responses=AppAdminTicketDetailSerializer)
    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        with transaction.atomic():
            ticket = get_object_or_404(
                SupportTicket.objects.select_for_update(),
                pk=pk,
            )

            if ticket.assigned_to_id:
                return Response(
                    {"detail": "Ticket is already assigned."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            update_fields = ["assigned_to", "updated_at"]
            ticket.assigned_to = request.user
            if ticket.status == SupportTicket.STATUS_OPEN:
                ticket.status = SupportTicket.STATUS_IN_PROGRESS
                update_fields.append("status")
            ticket.save(update_fields=update_fields)

            transaction.on_commit(
                lambda t=ticket, actor=request.user: notify_ticket_assigned(t, actor=actor)
            )

        return Response(
            {
                "detail": "Ticket successfully assigned to User",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


class AppAdminSupportAssignView(BaseAppAdminSupportAPIView):
    serializer_class = SupportTicketAssignSerializer
    detail_serializer = AppAdminTicketDetailSerializer

    def get_queryset(self):
        return SupportTicket.objects.all().order_by("-created_at")

    @extend_schema(
        request=SupportTicketAssignSerializer,
        responses=AppAdminTicketDetailSerializer,
    )
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        ticket = get_object_or_404(
            SupportTicket.objects.select_for_update(),
            pk=kwargs["pk"],
        )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        user = vd["user"]

        update_fields = ["assigned_to", "updated_at"]
        if ticket.status == SupportTicket.STATUS_OPEN:
            ticket.status = SupportTicket.STATUS_IN_PROGRESS
            update_fields.append("status")

        ticket.assigned_to = user
        ticket.save(update_fields=update_fields)

        transaction.on_commit(
            lambda t=ticket, actor=request.user: notify_ticket_assigned(t, actor=actor)
        )

        return Response(
            {
                "detail": "Ticket successfully assigned",
                "data": self.detail_serializer(ticket, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


class CustomerSupportTicketViewSet(
    BaseCustomerAPIView,
    BaseSupportTicketViewSet,
):
    owner_role = Role.OWNER_CUSTOMER
    sender_role = Role.OWNER_CUSTOMER

    list_serializer = TicketListSerializer
    detail_serializer = TicketDetailSerializer
    create_serializer = TicketCreateSerializer
    message_serializer = TicketMessageSerializer
    message_create_serializer = TicketMessageCreateSerializer

    @extend_schema(methods=["GET"], responses=TicketMessageSerializer(many=True))
    @extend_schema(
        methods=["POST"],
        request=TicketMessageCreateSerializer,
        responses=TicketMessageSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        return super().messages(request, pk=pk)
