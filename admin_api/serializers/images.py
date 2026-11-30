from rest_framework import serializers
from image.models import ImageAsset
from image.serializers import ImageAssetSerializer


class AdminImageAssetSerializer(ImageAssetSerializer):
    business_name = serializers.CharField(
        source="business.business_name", read_only=True, default=None
    )
    uploaded_by_email = serializers.EmailField(
        source="uploaded_by.email", read_only=True, default=None
    )

    class Meta(ImageAssetSerializer.Meta):
        fields = ImageAssetSerializer.Meta.fields + [
            "business_name",
            "uploaded_by_email",
        ]
        read_only_fields = fields


class AdminImageUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    purpose = serializers.ChoiceField(
        choices=ImageAsset.PURPOSE_CHOICES,
        default=ImageAsset.PURPOSE_GENERAL,
        required=False,
    )
    storage_alias = serializers.ChoiceField(
        choices=ImageAsset.STORAGE_CHOICES,
        default=ImageAsset.STORAGE_PUBLIC,
        required=False,
    )
    business_id = serializers.IntegerField(required=False, allow_null=True)
    entity_type = serializers.CharField(required=False, allow_blank=True, default="", max_length=100)
    entity_id = serializers.CharField(required=False, allow_blank=True, default="", max_length=64)
    entity_field = serializers.CharField(required=False, allow_blank=True, default="", max_length=64)


class AdminImageUpdateSerializer(serializers.Serializer):
    file = serializers.FileField(required=False)
    purpose = serializers.ChoiceField(choices=ImageAsset.PURPOSE_CHOICES, required=False)
    status = serializers.ChoiceField(choices=ImageAsset.STATUS_CHOICES, required=False)
    business_id = serializers.IntegerField(required=False, allow_null=True)
    entity_type = serializers.CharField(required=False, allow_blank=True, max_length=100)
    entity_id = serializers.CharField(required=False, allow_blank=True, max_length=64)
    entity_field = serializers.CharField(required=False, allow_blank=True, max_length=64)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide at least one field or file to update.")
        return attrs


class AdminBulkDeleteImagesSerializer(serializers.Serializer):
    asset_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=1000,
    )


class AdminCleanupOrphansSerializer(serializers.Serializer):
    older_than_hours = serializers.IntegerField(min_value=0, required=False)
    async_mode = serializers.BooleanField(default=False, required=False)


class AdminBusinessImageModerationSerializer(serializers.Serializer):
    business_image = serializers.ImageField(required=False)
    business_logo = serializers.ImageField(required=False)
    carousel_image = serializers.ImageField(required=False)


class AdminBusinessImageDeleteSerializer(serializers.Serializer):
    fields = serializers.ListField(
        child=serializers.ChoiceField(
            choices=["business_image", "business_logo", "carousel_image"]
        ),
        min_length=1,
    )
