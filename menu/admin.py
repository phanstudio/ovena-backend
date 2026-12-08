from django.contrib import admin
from menu.models import MenuCategory
from menu.models.categories import GlobalTag, TagGroup


@admin.register(TagGroup)
class TagGroupAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "slug")
    search_fields = ("name", "slug")
    readonly_fields = ("slug",)


@admin.register(GlobalTag)
class GlobalTagAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "slug", "group")
    list_filter = ("group",)
    search_fields = ("name", "slug", "group__name")
    readonly_fields = ("slug",)


@admin.register(MenuCategory)
class MenuCategoryAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "menu", "sort_order")
    search_fields = ("name", "menu__name")
    filter_horizontal = ("global_tags",)
