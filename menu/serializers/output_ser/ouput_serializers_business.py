from drf_spectacular.utils import extend_schema_serializer
from rest_framework import serializers
from menu.models import (
    Menu, MenuCategory, MenuItem, VariantGroup,
    VariantOption, MenuItemAddonGroup, MenuItemAddon
)

@extend_schema_serializer(component_name="BusinessVariantOption")
class VariantOptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = VariantOption
        fields = ["id", "name", "price_diff"]

@extend_schema_serializer(component_name="BusinessVariantGroup")
class VariantGroupSerializer(serializers.ModelSerializer):
    options = VariantOptionSerializer(many=True, read_only=True)

    class Meta:
        model = VariantGroup
        fields = ["id", "name", "is_required", "options"]

@extend_schema_serializer(component_name="BusinessMenuItemAddon")
class MenuItemAddonSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    base_item_id = serializers.IntegerField(source="base_item.id", read_only=True)
    image = serializers.URLField(source="base_item.image", read_only=True)
    is_available = serializers.SerializerMethodField()

    class Meta:
        model = MenuItemAddon
        fields = [
            "id",
            "base_item_id",
            "name", "price",
            "is_available",
            "image"
        ]
    
    def get_name(self, obj) -> str:
        return obj.base_item.name
    
    def get_is_available(self, obj) -> bool:
        branch = self.context.get("branch")

        if not branch:
            return True

        availability = obj.base_item.item_availabilities.filter(
            branch=branch
        ).first()

        if availability:
            return availability.is_available

        return True

@extend_schema_serializer(component_name="BusinessMenuItemAddonGroup")
class MenuItemAddonGroupSerializer(serializers.ModelSerializer):
    addons = MenuItemAddonSerializer(many=True, read_only=True)

    class Meta:
        model = MenuItemAddonGroup
        fields = ["id", "name", "is_required", "max_selection", "addons"]

@extend_schema_serializer(component_name="BusinessMenuItem")
class MenuItemSerializer(serializers.ModelSerializer):
    variant_groups = VariantGroupSerializer(many=True, read_only=True)
    addon_groups = MenuItemAddonGroupSerializer(many=True, read_only=True)

    base_item_id = serializers.IntegerField(source="base_item.id", read_only=True)
    image = serializers.URLField(source="effective_image", read_only=True)
    base_item_image = serializers.URLField(source="base_item.image", read_only=True)
    is_available = serializers.SerializerMethodField()

    class Meta:
        model = MenuItem
        fields = [
            "id",
            "base_item_id",
            "custom_name", "description",
            "price", "image", "base_item_image",
            "is_available", "variant_groups",
            "addon_groups",
        ]

    def get_is_available(self, obj) -> bool:
        branch = self.context.get("branch")

        if not branch:
            return True

        availability = obj.base_item.item_availabilities.filter(
            branch=branch
        ).first()

        if availability:
            return availability.is_available

        return True

@extend_schema_serializer(component_name="BusinessMenuCategory")
class MenuCategorySerializer(serializers.ModelSerializer):
    items = MenuItemSerializer(many=True, read_only=True)

    class Meta:
        model = MenuCategory
        fields = ["id", "name", "sort_order", "items"]

class BusinessMenuSerializer(serializers.ModelSerializer):
    categories = MenuCategorySerializer(many=True, read_only=True)

    class Meta:
        model = Menu
        fields = ["id", "name", "description", "is_active", "categories"]
