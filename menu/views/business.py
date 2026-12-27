from rest_framework.response import Response
from rest_framework.generics import RetrieveAPIView, ListAPIView
from django.db import transaction
from django.db.models import Q
import logging

from menu.serializers import OpS, InS
from menu.models import (
    Menu, MenuItem,
    Branch, BaseItemAvailability,
    Order
)
from menu.pagifications import StandardResultsSetPagination
from business_api.views import AbstractBuStAdBranchView, BaseBusiStaffAPIView
from customer_api.serializers import OrderRetrieveSerializer, OrderHistorySerializer
from common.views import (
    BaseBusinessAdminAPIView,
    BaseBusinessStaffAPIView,
    BaseCustomerAPIView,
)

logger = logging.getLogger(__name__)


class _MenuListMixin:
    serializer_class = OpS.BusinessMenuSerializer

    def get_user(self, request):
        raise NotImplementedError

    def get_branch(self, request, user):
        raise NotImplementedError

    def get_business_id(self, user):
        raise NotImplementedError

    def get(self, request):
        user = self.get_user(request)
        branch = self.get_branch(request, user)

        menus = Menu.objects.filter(
            business_id=self.get_business_id(user)
        ).prefetch_related(
            "categories__items__variant_groups__options",
            "categories__items__addon_groups__addons__base_item",
        )

        serializer = OpS.BusinessMenuSerializer(
            menus, many=True, context={"branch": branch}
        )

        return Response(serializer.data)


class BusinessMenuView(_MenuListMixin, BaseBusinessAdminAPIView):
    def get_user(self, request):
        return self.get_business_admin(request)

    def get_branch(self, request, user):
        branch_id = request.query_params.get("branch")

        if branch_id:
            return Branch.objects.filter(id=branch_id, business=user.business).first()

        return None

    def get_business_id(self, user):
        return user.business_id


class BusinessStaffMenuView(_MenuListMixin, BaseBusinessStaffAPIView):
    def get_user(self, request):
        return self.get_business_staff(request)

    def get_branch(self, request, user):
        return user.branch

    def get_business_id(self, user):
        return user.branch.business_id


# branch thing;
# how to test searching
class SearchMenuItems(
    BaseCustomerAPIView
):  # the search should show the restorunt the menu item came from
    serializer_class = OpS.MenuItemSerializer
    def get(self, request):
        query = request.query_params.get("q", "")  # add is active? and is available
        items = MenuItem.objects.filter(
            Q(custom_name__icontains=query)
            | Q(description__icontains=query)
            | Q(category__name__icontains=query)
            | Q(category__menu__business__business_name__icontains=query)
        ).select_related("category__menu__business")

        serializer = OpS.MenuItemSerializer(items, many=True)
        return Response(serializer.data)


# not sure if it wil be this direct sha must likely not be
class AvailabilityListView(AbstractBuStAdBranchView):
    serializer_class = InS.ItemAvailabilityListSerializer
    pagination_class = StandardResultsSetPagination

    def get(self, request, *args, **kwargs):
        queryset = BaseItemAvailability.objects.filter(
            branch=self.branch
        ).select_related("base_item")

        # -------------------
        # FILTER: availability
        # -------------------
        is_available = request.query_params.get("available")
        if is_available is not None:
            queryset = queryset.filter(is_available=is_available.lower() == "true")

        # -------------------
        # FILTER: search (name)
        # -------------------
        search = request.query_params.get("search")
        if search:
            queryset = queryset.filter(base_item__name__icontains=search)

        # -------------------
        # FILTER: category
        # -------------------
        category = request.query_params.get("category")
        if category:
            category_ids = [int(c) for c in category.split(",")]

            queryset = queryset.filter(
                base_item__menu_items__category_id__in=category_ids
            ).distinct()

        # -------------------
        # ORDERING
        # -------------------
        queryset = queryset.order_by("base_item__name")

        # -------------------
        # PAGINATION
        # -------------------
        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page or queryset, many=True)

        if page is not None:
            return self.get_paginated_response(serializer.data)

        return Response(serializer.data)


class AvaliabilityView(AbstractBuStAdBranchView):
    queryset = BaseItemAvailability.objects.all()
    serializer_class = InS.BulkItemAvailabilityUpdateSerializer

    def patch(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        items = serializer.validated_data["items"]

        base_item_ids = [item["id"] for item in items]

        availabilities = BaseItemAvailability.objects.filter(
            branch=self.branch, base_item_id__in=base_item_ids
        )

        availability_map = {a.base_item_id: a for a in availabilities}

        updated_objects = []

        for item in items:
            obj = availability_map.get(item["id"])
            if obj:
                obj.is_available = item["is_available"]
                updated_objects.append(obj)

        with transaction.atomic():
            BaseItemAvailability.objects.bulk_update(updated_objects, ["is_available"])

        return Response(
            {
                "detail": "Bulk availability updated",
                "updated_count": len(updated_objects),
            }
        )


class OrderRetrieveView(BaseBusiStaffAPIView, RetrieveAPIView):
    queryset = Order.objects.all()
    lookup_field = "id"
    serializer_class = OrderRetrieveSerializer
    def get_queryset(self):
        business_staff = self.get_business_staff(self.request)
        return (Order.objects.filter(branch=business_staff.branch).select_related("branch__business", "branch", "driver")
                .prefetch_related("items"))


class OrderHistoryView(BaseBusiStaffAPIView, ListAPIView):
    queryset = Order.objects.all()
    pagination_class = StandardResultsSetPagination
    serializer_class = OrderHistorySerializer
    def get_queryset(self):
        business_staff = self.get_business_staff(self.request)
        return (Order.objects.filter(branch=business_staff.branch)
                .select_related("branch__business", "branch", "driver", "orderer")
                .prefetch_related("items")
                .order_by("-created_at"))
