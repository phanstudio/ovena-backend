from typing import Any
from drf_spectacular.utils import extend_schema_serializer
from rest_framework import serializers
from menu.models import Order, OrderItem, Branch
from accounts.models import BranchOperatingHours
from .models import FavoriteMenuItem, MenuItem
from addresses.serializers import LocationGetSerializer
from phonenumber_field.serializerfields import PhoneNumberField  # type: ignore
from payments.models import UserAccount


class OrderHistorySerializer(serializers.ModelSerializer):
    driver = serializers.CharField(
        source="driver.full_name",
        read_only=True
    )

    driver_phone_number = serializers.CharField(
        source="driver.user.phone_number",
        read_only=True
    )

    branch = serializers.CharField(
        source="branch.display_name",
        read_only=True
    )

    customer_name = serializers.CharField(
        source="orderer.name",
        read_only=True
    )

    product_name = serializers.SerializerMethodField()
    product_image = serializers.SerializerMethodField()
    extra_items = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "id",
            "product_name",
            "product_image",
            "extra_items",
            "branch",
            "driver",
            "grand_total",
            "driver_phone_number",
            "status",
            "created_at",
            "customer_name",
            "picked_up_by_user",
        ]
    
    def _first_item(self, obj):
        if not hasattr(obj, "_first_item"):
            obj._first_item = next(iter(obj.items.all()), None)
        return obj._first_item

    def _item_count(self, obj):
        if not hasattr(obj, "_item_count"):
            obj._item_count = len(obj.items.all())
        return obj._item_count

    def get_extra_items(self, obj) -> int:
        return max(self._item_count(obj) - 1, 0)

    def get_product_name(self, obj) -> str | None:
        item = self._first_item(obj)

        if not item:
            return None

        snap = item.snapshot or {}
        menu_item = snap.get("menu_item") or {}
        return menu_item.get("name")

    def get_product_image(self, obj) -> str | None:
        item = self._first_item(obj)

        if not item:
            return None

        menu = item.menu_item
        # snap = item.menu_item or {}
        return menu.effective_image if menu else None


class OrderItemSerializer(serializers.ModelSerializer):
    snapshot = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ["quantity", "line_total", "snapshot", "addtional_note"]

    def get_snapshot(self, obj) -> dict[str, Any]:
        snap = obj.snapshot or {}

        return {
            "item": snap.get("menu_item"),
            "options": [
                f"{v.get('group_name')} - {v.get('option_name')}"
                for v in snap.get("variants", [])
            ],
            "addons": [a.get("name") for a in snap.get("addons", [])],
        }


class OrderRetrieveSerializer(serializers.ModelSerializer):
    driver_name = serializers.CharField(
        source="driver.full_name",
        read_only=True
    )
    driver_vehicle = serializers.CharField(
        source="driver.vehicle_type",
        read_only=True
    )
    driver_phone_number = serializers.CharField(
        source="driver.user.phone_number",
        read_only=True
    )
    branch_name = serializers.CharField(
        source="branch.display_name",
        read_only=True
    )
    branch_address = serializers.CharField(
        source="branch.address",
        read_only=True
    )
    items = OrderItemSerializer(many=True, read_only=True)

    class Meta:
        model = Order
        fields = [
            "id",
            "branch_name",
            "branch_address",
            "driver_name",
            "driver_vehicle",
            "grand_total",
            "order_number",
            "status",
            "created_at",
            "items",
            "driver_phone_number",
            "picked_up_by_user",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)

        # Collect menu IDs from snapshot (primary) or FK (fallback)
        items_objs = list(instance.items.all())

        menu_id_map = {}  # data_item_index -> menu_id
        menu_ids = set()

        for i, (item_data, item_obj) in enumerate(zip(data["items"], items_objs)):
            snap_item = (item_data["snapshot"].get("item") or {})
            menu_id = snap_item.get("id") or item_obj.menu_item_id
            if menu_id:
                menu_id_map[i] = menu_id
                menu_ids.add(menu_id)

        menu_map = MenuItem.objects.filter(id__in=menu_ids).in_bulk()

        for i, item_data in enumerate(data["items"]):
            menu_id = menu_id_map.get(i)
            if not menu_id:
                continue

            snap_item = item_data["snapshot"].get("item") or {}

            # Prefer snapshot image (already stored), fall back to DB
            # image = snap_item.get("image")
            # if not image:
            menu = menu_map.get(menu_id)
            image = menu.effective_image if menu else None

            snap_item["image"] = image
            snap_item["id"] = menu_id
            item_data["snapshot"]["item"] = snap_item

        return data


class FavoriteCreateSerializer(serializers.Serializer):
    menu_item_id = serializers.IntegerField()
    branch_id = serializers.IntegerField()


@extend_schema_serializer(component_name="CustomerFavoriteMenuItem")
class MenuItemSerializer(serializers.ModelSerializer):
    # is_available = serializers.SerializerMethodField()

    class Meta:
        model = MenuItem
        fields = [
            "id",
            "custom_name", "description",
            "price", "image",
            # "is_available", 
        ]

    def get_is_available(self, obj):
        branch = self.context.get("branch")

        if not branch:
            return True

        availability = obj.base_item.item_availabilities.filter(
            branch=branch
        ).first()

        if availability:
            return availability.is_available

        return True


class FavoriteListSerializer(serializers.ModelSerializer):
    menu_item = MenuItemSerializer(read_only=True)
    buisness_id = serializers.SerializerMethodField()

    class Meta:
        model = FavoriteMenuItem
        fields = ["menu_item", "created_at", "buisness_id"]
    
    def get_buisness_id(self, obj) -> int | None:
        try:
            return obj.branch.business.id if obj.branch else None
        except Exception:
            return None
        

class OrderCalculationGetSerializer(LocationGetSerializer):
    branch_id = serializers.IntegerField()
    coupon_code = serializers.CharField(required=False, allow_blank=True)
    is_delivery = serializers.BooleanField(default=True, required=False)


# how we calculate ratings?? app admin give us.

class OperatingHoursSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()

    class Meta:
        model = BranchOperatingHours
        fields = ["day", "open_time", "close_time", "name"]
    
    def get_name(self, obj) -> str:
        return obj.get_day_display()


class StoreDetailsSerializer(serializers.ModelSerializer):
    business_phone_number = serializers.CharField(
        source="business.phone_number",
        read_only=True
    )
    business_address = serializers.CharField(
        source="business.business_address",
        read_only=True
    )
    business_name = serializers.CharField(
        source="business.name",
        read_only=True
    )
    branch_name = serializers.CharField(
        source="branch.display_name",
        read_only=True
    )
    branch_contact = PhoneNumberField( # change to phonenumber field
        source="primary_agent.user.phone_number",
        read_only=True
    )
    operating_hours = OperatingHoursSerializer(many=True, read_only=True)
    how_we_calculate_ratings = serializers.SerializerMethodField()

    class Meta:
        model = Branch
        fields = [
            "id",
            "branch_name",
            "address",
            "location",
            "delivery_method",
            "branch_contact",
            "business_phone_number",
            "business_name",
            "business_address",
            "operating_hours",
            "how_we_calculate_ratings",
        ]
    
    def get_how_we_calculate_ratings(self, obj) -> str:
        return "We calculate our ratngs through, user feedback plus how popular the business is."


class AccountChangeRequestSerializer(serializers.Serializer):
    transaction_pin = serializers.CharField()


class AccountCreateSerializer(serializers.Serializer):
    transaction_pin = serializers.CharField()
    bank_name = serializers.CharField()
    bank_code = serializers.CharField()
    bank_account_number = serializers.CharField()
    bank_account_name = serializers.CharField()


class AccountChangeConfirmSerializer(serializers.Serializer):
    otp_code = serializers.CharField()
    bank_name = serializers.CharField()
    bank_code = serializers.CharField()
    bank_account_number = serializers.CharField()
    bank_account_name = serializers.CharField()


class AccountDetailSerializer(serializers.ModelSerializer):
    bank_account_number = serializers.SerializerMethodField()
    
    class Meta:
        model = UserAccount
        fields = ["bank_code", "bank_name", "bank_account_number", "bank_account_name"]

    def get_bank_account_number(self, obj) -> str:
        if not obj.bank_account_number:
            return ""

        last4 = obj.bank_account_number[-4:]
        return f"******{last4}"

class ReOrderSerializer(LocationGetSerializer):
    order_id = serializers.CharField()
    
