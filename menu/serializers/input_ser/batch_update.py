# ─────────────────────────────────────────────────────────────────────────────
# serializers.py  —  Update-aware serializers
# Rule: no `id` field = CREATE, `id` only = SKIP, `id` + other fields = UPDATE
# ─────────────────────────────────────────────────────────────────────────────
from rest_framework import serializers
from image.utils import validate_managed_image_url


def _validate_update_image(serializer_instance, value):
    try:
        return validate_managed_image_url(
            value,
            business_id=serializer_instance.context.get("business_id"),
        )
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from exc


class BaseUpdateSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)

class UpdateBaseItemSerializer(BaseUpdateSerializer):
    name        = serializers.CharField(required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    price       = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    image       = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_image(self, value):
        return _validate_update_image(self, value)

    def validate(self, data):
        # CREATE path requires name + price
        if "id" not in data:
            if not data.get("name"):
                raise serializers.ValidationError("name is required when creating a base item.")
            if data.get("price") is None:
                raise serializers.ValidationError("price is required when creating a base item.")
        return data


class UpdateVariantOptionSerializer(BaseUpdateSerializer):
    name       = serializers.CharField(required=False)
    price_diff = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)


class UpdateVariantGroupSerializer(BaseUpdateSerializer):
    name        = serializers.CharField(required=False)
    is_required = serializers.BooleanField(required=False)
    options     = UpdateVariantOptionSerializer(many=True, required=False)


class UpdateMenuItemAddonSerializer(BaseUpdateSerializer):
    price     = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    base_item = UpdateBaseItemSerializer(required=False)


class UpdateMenuItemAddonGroupSerializer(BaseUpdateSerializer):
    name          = serializers.CharField(required=False)
    is_required   = serializers.BooleanField(required=False)
    max_selection = serializers.IntegerField(required=False)
    addons        = UpdateMenuItemAddonSerializer(many=True, required=False)


class UpdateMenuItemSerializer(BaseUpdateSerializer):
    custom_name  = serializers.CharField(required=False)
    description  = serializers.CharField(required=False, allow_blank=True)
    price        = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    image        = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    base_item    = UpdateBaseItemSerializer(required=False)
    variant_groups = UpdateVariantGroupSerializer(many=True, required=False)
    addon_groups   = UpdateMenuItemAddonGroupSerializer(many=True, required=False)

    def validate_image(self, value):
        return _validate_update_image(self, value)


class UpdateMenuCategorySerializer(BaseUpdateSerializer):
    name       = serializers.CharField(required=False)
    sort_order = serializers.IntegerField(required=False)
    items      = UpdateMenuItemSerializer(many=True, required=False)


class UpdateMenuSerializer(BaseUpdateSerializer):
    name        = serializers.CharField(required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    is_active   = serializers.BooleanField(required=False)
    categories  = UpdateMenuCategorySerializer(many=True, required=False)