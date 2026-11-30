from rest_framework import serializers
from .models import ImageAsset
from .services import S3StorageService


class ImageAssetSerializer(serializers.ModelSerializer):
    signed_url = serializers.SerializerMethodField()

    class Meta:
        model = ImageAsset
        fields = [
            "id",
            "storage_alias",
            "key",
            "url",
            "signed_url",
            "purpose",
            "status",
            "content_type",
            "file_size",
            "width",
            "height",
            "original_filename",
            "uploaded_by",
            "business",
            "entity_type",
            "entity_id",
            "entity_field",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_signed_url(self, obj) -> str | None:
        if obj.storage_alias != ImageAsset.STORAGE_PRIVATE or not obj.key:
            return None
        return S3StorageService.generate_presigned_get_url(
            obj.key, storage_alias=ImageAsset.STORAGE_PRIVATE
        )


class ImageUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    purpose = serializers.ChoiceField(
        choices=ImageAsset.PURPOSE_CHOICES,
        default=ImageAsset.PURPOSE_GENERAL,
        required=False,
    )
    entity_type = serializers.CharField(required=False, allow_blank=True, default="", max_length=100)
    entity_id = serializers.CharField(required=False, allow_blank=True, default="", max_length=64)
    entity_field = serializers.CharField(required=False, allow_blank=True, default="", max_length=64)


class ImageUpdateSerializer(serializers.Serializer):
    file = serializers.FileField(required=False)
    purpose = serializers.ChoiceField(choices=ImageAsset.PURPOSE_CHOICES, required=False)
    status = serializers.ChoiceField(
        choices=[
            ImageAsset.STATUS_PENDING,
            ImageAsset.STATUS_ACTIVE,
            ImageAsset.STATUS_ORPHANED,
        ],
        required=False,
    )
    entity_type = serializers.CharField(required=False, allow_blank=True, max_length=100)
    entity_id = serializers.CharField(required=False, allow_blank=True, max_length=64)
    entity_field = serializers.CharField(required=False, allow_blank=True, max_length=64)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide at least one field or file to update.")
        return attrs


class PresignedConfirmSerializer(serializers.Serializer):
    asset_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=150,
    )


class BulkDeleteImageAssetsSerializer(serializers.Serializer):
    asset_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=1000,
    )
