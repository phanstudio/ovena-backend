import uuid
from django.conf import settings
from django.db import models
# from authflow.storage_backends import PrivateStorage


class ImageAsset(models.Model):
    """
    Central registry for uploaded image/document assets across public and private
    R2/S3 buckets, tracking ownership, entity linkage, and lifecycle status.
    """

    STORAGE_PUBLIC = "default"
    STORAGE_PRIVATE = "private"
    STORAGE_CHOICES = [
        (STORAGE_PUBLIC, "Public"),
        (STORAGE_PRIVATE, "Private"),
    ]

    PURPOSE_BUSINESS_IMAGE = "business_image"
    PURPOSE_BUSINESS_LOGO = "business_logo"
    PURPOSE_BUSINESS_CAROUSEL = "business_carousel"
    PURPOSE_BUSINESS_DOC = "business_doc"
    PURPOSE_MENU_ITEM = "menu_item"
    PURPOSE_CATEGORY = "category"
    PURPOSE_DRIVER_DOC = "driver_doc"
    PURPOSE_SUPPORT_ATTACHMENT = "support_attachment"
    PURPOSE_GENERAL = "general"

    PURPOSE_CHOICES = [
        (PURPOSE_BUSINESS_IMAGE, "Business Image"),
        (PURPOSE_BUSINESS_LOGO, "Business Logo"),
        (PURPOSE_BUSINESS_CAROUSEL, "Business Carousel"),
        (PURPOSE_BUSINESS_DOC, "Business Document"),
        (PURPOSE_MENU_ITEM, "Menu Item"),
        (PURPOSE_CATEGORY, "Category"),
        (PURPOSE_DRIVER_DOC, "Driver Document"),
        (PURPOSE_SUPPORT_ATTACHMENT, "Support Attachment"),
        (PURPOSE_GENERAL, "General"),
    ]

    STATUS_PENDING = "pending"
    STATUS_ACTIVE = "active"
    STATUS_ORPHANED = "orphaned"
    STATUS_DELETED = "deleted"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_ACTIVE, "Active"),
        (STATUS_ORPHANED, "Orphaned"),
        (STATUS_DELETED, "Deleted"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage_alias = models.CharField(
        max_length=20,
        choices=STORAGE_CHOICES,
        default=STORAGE_PUBLIC,
    )
    key = models.CharField(max_length=512, db_index=True)
    url = models.URLField(max_length=1000, blank=True, default="")
    purpose = models.CharField(
        max_length=40,
        choices=PURPOSE_CHOICES,
        default=PURPOSE_GENERAL,
        db_index=True,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True,
    )
    content_type = models.CharField(max_length=100, blank=True, default="")
    file_size = models.PositiveBigIntegerField(default=0)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    original_filename = models.CharField(max_length=255, blank=True, default="")

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="uploaded_images",
    )
    business = models.ForeignKey(
        "accounts.Business",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="image_assets",
    )

    entity_type = models.CharField(max_length=100, blank=True, default="", db_index=True)
    entity_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    entity_field = models.CharField(max_length=64, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["storage_alias", "key"],
                name="uniq_image_asset_storage_key",
            )
        ]
        indexes = [
            models.Index(fields=["entity_type", "entity_id"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self):
        return f"ImageAsset({self.id}) [{self.storage_alias}:{self.key}]"



    

# class PrivateImageField(models.ImageField):

#     def __init__(self, *args, **kwargs):
#         kwargs.setdefault("storage", PrivateStorage())
#         kwargs.setdefault("null", True)
#         kwargs.setdefault("blank", True)
#         super().__init__(*args, **kwargs)