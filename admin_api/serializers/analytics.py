from datetime import datetime
from rest_framework import serializers

from menu.models import Order


class PeriodQuerySerializer(serializers.Serializer):
    period = serializers.CharField(required=False, default="1m")
    from_date = serializers.DateField(required=False)
    to_date = serializers.DateField(required=False)
    branch_id = serializers.IntegerField(required=False, min_value=1)
    business_id = serializers.IntegerField(required=False, min_value=1)


class AdminSalesStatementEntrySerializer(serializers.ModelSerializer):
    business_id = serializers.IntegerField(source="branch.business_id", read_only=True, allow_null=True)
    business_name = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source="branch.name", read_only=True, default="")
    customer_id = serializers.IntegerField(source="orderer_id", read_only=True)
    customer_name = serializers.CharField(source="orderer.name", read_only=True, default="")
    driver_id = serializers.IntegerField(read_only=True, allow_null=True)
    driver_name = serializers.SerializerMethodField()
    delivered_at = serializers.SerializerMethodField()
    sale_reference = serializers.CharField(source="sale.reference", read_only=True, default=None)
    sale_status = serializers.CharField(source="sale.status", read_only=True, default=None)

    class Meta:
        model = Order
        fields = [
            "id",
            "order_number",
            "status",
            "created_at",
            "delivered_at",
            "business_id",
            "business_name",
            "branch_id",
            "branch_name",
            "customer_id",
            "customer_name",
            "driver_id",
            "driver_name",
            "subtotal",
            "discount_total",
            "items_total",
            "delivery_price",
            "grand_total",
            "sale_reference",
            "sale_status",
        ]

    def get_business_name(self, obj) -> str:
        if obj.branch and obj.branch.business:
            return obj.branch.business.business_name
        return ""

    def get_driver_name(self, obj) -> str | None:
        return obj.driver.full_name if obj.driver else None

    def get_delivered_at(self, obj) -> datetime | None:
        return obj.delivered_at or obj.delivery_verified_at
