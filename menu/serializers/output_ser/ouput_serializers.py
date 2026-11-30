from rest_framework import serializers
from ...models import (
    Business, Menu, MenuCategory, MenuItem, VariantGroup,
    VariantOption, MenuItemAddonGroup, MenuItemAddon, Branch
)

class VariantOptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = VariantOption
        fields = ["id", "name", "price_diff"]

class VariantGroupSerializer(serializers.ModelSerializer):
    options = VariantOptionSerializer(many=True, read_only=True)

    class Meta:
        model = VariantGroup
        fields = ["id", "name", "is_required", "options"]

class MenuItemAddonSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    image = serializers.URLField(source="base_item.image", read_only=True)
    class Meta:
        model = MenuItemAddon
        fields = ["id", "name", "price", "image"]
    
    def get_name(self, obj):
        return obj.base_item.name

class MenuItemAddonGroupSerializer(serializers.ModelSerializer):
    addons = MenuItemAddonSerializer(many=True, read_only=True)

    class Meta:
        model = MenuItemAddonGroup
        fields = ["id", "name", "is_required", "max_selection", "addons"]

class MenuItemSerializer(serializers.ModelSerializer):
    variant_groups = VariantGroupSerializer(many=True, read_only=True)
    addon_groups = MenuItemAddonGroupSerializer(many=True, read_only=True)
    image = serializers.URLField(source="effective_image", read_only=True)

    class Meta:
        model = MenuItem
        fields = ["id", "custom_name", "description", "price", "image", "variant_groups", "addon_groups"]

class MenuCategorySerializer(serializers.ModelSerializer):
    items = MenuItemSerializer(many=True, read_only=True)

    class Meta:
        model = MenuCategory
        fields = ["id", "name", "sort_order", "items"]

class MenuSerializer(serializers.ModelSerializer):
    categories = MenuCategorySerializer(many=True, read_only=True)

    class Meta:
        model = Menu
        fields = ["id", "name", "description", "is_active", "categories"]

class BusinessSerializer(serializers.ModelSerializer):
    menus = MenuSerializer(many=True, read_only=True)

    class Meta:
        model = Business
        fields = ["id", "business_name", "business_type", "menus"]

# extras
class TopBranchSerilazer(serializers.ModelSerializer):
    avg_rating = serializers.FloatField()
    rating_count = serializers.IntegerField()
    business_name = serializers.CharField(source='business.business_name', read_only=True)
    # menus = MenuSerializer(many=True, read_only=True)

    class Meta:
        model = Branch
        fields = ['id', 'business_name', 'name', 'location', 'avg_rating', 'rating_count',]# 'menus']



