from rest_framework import serializers
from typing import Any
from menu.models import Order, OrderEvent, OrderItem
from accounts.models import DriverProfile


class AdminOrderEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderEvent
        fields = [
            'id', 'event_type', 'actor_type', 'actor_id',
            'old_status', 'new_status', 'metadata', 'timestamp',
        ]


class AdminOrderListSerializer(serializers.ModelSerializer):
    """Compact row for tables/lists — dashboards, cancellations, filters."""
    orderer_name = serializers.CharField(source='orderer.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    driver_name = serializers.CharField(source='driver.full_name', read_only=True, default=None)

    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'status', 'orderer_name', 'branch_name',
            'driver_name', 'subtotal', 'grand_total', 'payment_retry_count',
            'created_at', 'last_modified_at',
        ]


class AdminOrderItemSerializer(serializers.ModelSerializer):
    """Order line item with flat fields derived from snapshot (fallback to live relations)."""
    menu_item_id = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    options = serializers.SerializerMethodField()
    addons = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = [
            "id",
            "menu_item_id",
            "name",
            "image",
            "price",
            "quantity",
            "line_total",
            "options",
            "addons",
            "addtional_note",
        ]

    def _snap_item(self, obj) -> dict[str, Any]:
        snap = obj.snapshot or {}
        item = snap.get("menu_item")
        return item if isinstance(item, dict) else {}

    def get_menu_item_id(self, obj) -> int | None:
        return self._snap_item(obj).get("id") or obj.menu_item_id

    def get_name(self, obj) -> str:
        snap_name = self._snap_item(obj).get("name")
        if snap_name:
            return str(snap_name)
        return obj.menu_item.custom_name if obj.menu_item_id and obj.menu_item else ""

    def get_image(self, obj) -> str | None:
        snap_img = self._snap_item(obj).get("image")
        if snap_img:
            return str(snap_img)
        return obj.menu_item.effective_image if obj.menu_item_id and obj.menu_item else None

    def get_options(self, obj) -> list[str]:
        snap_variants = (obj.snapshot or {}).get("variants") or []
        if snap_variants:
            return [
                f"{v.get('group_name')} - {v.get('option_name')}"
                for v in snap_variants
                if isinstance(v, dict)
            ]
        return [
            f"{v.group.name} - {v.name}"
            for v in obj.variants.all()
        ]

    def get_addons(self, obj) -> list[str]:
        snap_addons = (obj.snapshot or {}).get("addons") or []
        if snap_addons:
            return [
                str(a.get("name"))
                for a in snap_addons
                if isinstance(a, dict) and a.get("name")
            ]
        return [a.base_item.name for a in obj.addons.all()]


class AdminOrderDetailSerializer(serializers.ModelSerializer):
    """Full order view including its event timeline and line items, for the order detail page."""
    events = AdminOrderEventSerializer(many=True, read_only=True)
    items = AdminOrderItemSerializer(many=True, read_only=True)
    orderer_name = serializers.CharField(source='orderer.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    driver_name = serializers.CharField(source='driver.full_name', read_only=True, default=None)
    # driver_phone_number = serializers.CharField(
    #     source="driver.user.phone_number",
    #     read_only=True
    # )

    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'status', 'orderer_name', 'branch_name', 'driver_name',
            'subtotal', 'discount_total', 'items_total', 'delivery_price', 'grand_total',
            'payment_retry_count', 'last_payment_attempt', 'next_retry_at',
            'delivery_verified', 'picked_up_by_user',
            'created_at', 'confirmed_at', 'assigned_at', 'picked_up_at', 'delivered_at',
            'last_modified_at', 'estimated_delivery_time', 'items', 'events',
            # 'driver_phone_number',
        ]


class AssignDriverSerializer(serializers.Serializer):
    driver_id = serializers.IntegerField()

    def validate_driver_id(self, value):
        if not DriverProfile.objects.filter(id=value).exists():
            raise serializers.ValidationError("Driver not found")
        return value


class ForceStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=Order._meta.get_field('status').choices)
    reason = serializers.CharField(required=False, allow_blank=True, default='')


class CancelOrderSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True, allow_blank=False)
