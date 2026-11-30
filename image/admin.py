from django.contrib import admin
from .models import ImageAsset


@admin.register(ImageAsset)
class ImageAssetAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "purpose",
        "storage_alias",
        "status",
        "key",
        "business",
        "uploaded_by",
        "file_size",
        "created_at",
    )
    list_filter = ("purpose", "storage_alias", "status", "created_at")
    search_fields = ("id", "key", "url", "original_filename", "entity_type", "entity_id")
    readonly_fields = ("id", "created_at", "updated_at")
