from rest_framework import serializers
from decimal import Decimal
from image.utils import validate_managed_image_url


def _validate_menu_image(serializer_instance, value):
    try:
        return validate_managed_image_url(
            value,
            business_id=serializer_instance.context.get("business_id"),
        )
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from exc


# Check description and name becuase they are set at initail creation of all this, 
class BaseItemSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)  # default_price
    image = serializers.URLField(required=False, allow_blank=True, allow_null=True)

    def validate_image(self, value):
        return _validate_menu_image(self, value)

class VariantOptionSerializer(serializers.Serializer):
    name = serializers.CharField()
    price_diff = serializers.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))


class VariantGroupSerializer(serializers.Serializer):
    name = serializers.CharField()
    is_required = serializers.BooleanField(default=True)
    options = VariantOptionSerializer(many=True)

    def validate_options(self, value):
        names = [v["name"].lower() for v in value]

        if len(names) != len(set(names)):
            raise serializers.ValidationError(
                "Duplicate option names are not allowed."
            )

        return value


class MenuItemAddonSerializer(serializers.Serializer):
    price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)
    base_item = BaseItemSerializer()   # wraps a base item (e.g., "Cheese Slice")


class MenuItemAddonGroupSerializer(serializers.Serializer):
    name = serializers.CharField()
    is_required = serializers.BooleanField(default=False)
    max_selection = serializers.IntegerField(default=0, min_value=0)
    addons = MenuItemAddonSerializer(many=True)

class MenuItemSerializer(serializers.Serializer):
    custom_name = serializers.CharField(required=False, allow_blank=True)  # wrapper label, e.g. "Cheeseburger"
    description = serializers.CharField(required=False, allow_blank=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, min_value=0)
    image = serializers.URLField(required=False, allow_blank=True, allow_null=True)

    base_item = BaseItemSerializer()  # every menu item must wrap a base item
    variant_groups = VariantGroupSerializer(many=True, required=False)
    addon_groups = MenuItemAddonGroupSerializer(many=True, required=False)

    def validate_image(self, value):
        return _validate_menu_image(self, value)
    

class MenuCategorySerializer(serializers.Serializer):
    name = serializers.CharField()
    sort_order = serializers.IntegerField(default=0)
    items = MenuItemSerializer(many=True)


class MenuSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    is_active = serializers.BooleanField(default=True)
    categories = MenuCategorySerializer(many=True)
