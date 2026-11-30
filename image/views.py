from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView, ListAPIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from ulid import ULID  # type: ignore

from authflow.authentication import CustomBAdminAuth
from authflow.permissions import IsBusinessAdmin
from menu.serializers import InS, OpS

from .models import ImageAsset
from .serializers import (
    ImageAssetSerializer,
    ImageUpdateSerializer,
    ImageUploadSerializer,
    PresignedConfirmSerializer,
)
from .services import S3StorageService
from .sync import delete_assets_and_storage, update_references_for_asset_replacement
from .utils import ALLOWED_IMAGE_TYPES, validate_uploaded_image


class ImagePagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


@extend_schema(responses=OpS.BatchGenerateUploadURLResponseSerializer)
class BatchGenerateUploadURLBaseView(GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = InS.BatchGenerateUploadURLRequestSerializer

    ALLOWED_TYPES = ALLOWED_IMAGE_TYPES
    MAX_SIZE_BYTES = 5 * 1024 * 1024
    MAX_BATCH = 150
    PURPOSE = ImageAsset.PURPOSE_GENERAL

    def get_files(self, data):
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data["files"]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context.update({
            "max_batch": self.MAX_BATCH,
            "max_size_bytes": self.MAX_SIZE_BYTES,
        })
        return context

    def build_key(self, file_data, ext):
        return f"upload/{ULID()}.{ext}"

    def set_defaults(self, request):
        self.business = None

    def get_purpose(self, file_data):
        return self.PURPOSE

    def post(self, request):
        files = self.get_files(request.data)
        self.set_defaults(request)

        results = []
        assets_to_create = []
        for f in files:
            ext = self.ALLOWED_TYPES[f["content_type"]]
            relative_key = self.build_key(f, ext)
            presigned = S3StorageService.generate_presigned_put_url(
                relative_key,
                content_type=f["content_type"],
                file_size=int(f["file_size"]),
                storage_alias=ImageAsset.STORAGE_PUBLIC,
                expires_in=900,
            )
            asset = ImageAsset(
                storage_alias=ImageAsset.STORAGE_PUBLIC,
                key=presigned["key"],
                url=presigned["public_url"],
                purpose=self.get_purpose(f),
                status=ImageAsset.STATUS_PENDING,
                content_type=f["content_type"],
                file_size=int(f["file_size"]),
                uploaded_by=request.user if request.user.is_authenticated else None,
                business=getattr(self, "business", None),
            )
            assets_to_create.append(asset)
            results.append({
                "ref_id": f.get("ref_id"),
                "asset_id": str(asset.id),
                "key": presigned["key"],
                "upload_url": presigned["upload_url"],
                "public_url": presigned["public_url"],
            })

        if assets_to_create:
            ImageAsset.objects.bulk_create(assets_to_create)

        return Response({"urls": results})


class BatchGenerateBusinessURLView(BatchGenerateUploadURLBaseView):
    authentication_classes = [CustomBAdminAuth]
    permission_classes = [IsBusinessAdmin]
    PURPOSE = ImageAsset.PURPOSE_MENU_ITEM

    def set_defaults(self, request):
        self.business = request.user.business_admin.business
        self.business_id = self.business.id if self.business else None

    def build_key(self, file_data, ext):
        return f"businesses/{self.business_id}/menu/{ULID()}.{ext}"


class ImageMixin:
    parser_classes = [MultiPartParser, FormParser]
    MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB
    ALLOWED_TYPES = set(ALLOWED_IMAGE_TYPES.keys())

    def validate_image(self, file):
        return validate_uploaded_image(
            file,
            max_size_bytes=self.MAX_IMAGE_SIZE,
            allowed_types=self.ALLOWED_TYPES,
        )


def _user_business(user):
    ba = getattr(user, "business_admin", None)
    if ba and ba.business_id:
        return ba.business
    return None


def _scoped_assets_queryset(user):
    if getattr(user, "is_staff", False) or hasattr(user, "app_admin"):
        return ImageAsset.objects.all()
    business = _user_business(user)
    q = Q(uploaded_by=user)
    if business is not None:
        q |= Q(business=business)
    return ImageAsset.objects.filter(q)


def _build_asset_relative_key(user, business, purpose: str, ext: str) -> str:
    if business is not None:
        return f"businesses/{business.id}/{purpose}/{ULID()}.{ext}"
    return f"uploads/{user.pk}/{purpose}/{ULID()}.{ext}"


# some of these should only be for admins not regular users
class ImageAssetListCreateView(ListAPIView):
    """
    GET  /api/images/ — List caller's own (or business's) ImageAssets.
    POST /api/images/ — Direct multipart upload with Pillow validation.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    pagination_class = ImagePagination
    serializer_class = ImageAssetSerializer

    def get_queryset(self):
        qs = _scoped_assets_queryset(self.request.user)
        purpose = (self.request.query_params.get("purpose") or "").strip()
        if purpose:
            qs = qs.filter(purpose=purpose)
        asset_status = (self.request.query_params.get("status") or "").strip()
        if asset_status:
            qs = qs.filter(status=asset_status)
        return qs

    @extend_schema(request=ImageUploadSerializer, responses={201: ImageAssetSerializer})
    def post(self, request):
        serializer = ImageUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        uploaded_file = vd["file"]
        try:
            width, height = validate_uploaded_image(uploaded_file)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        purpose = vd.get("purpose") or ImageAsset.PURPOSE_GENERAL
        ext = ALLOWED_IMAGE_TYPES[uploaded_file.content_type]
        business = _user_business(request.user)
        relative_key = _build_asset_relative_key(request.user, business, purpose, ext)
        stored = S3StorageService.upload_file(
            uploaded_file,
            relative_key,
            storage_alias=ImageAsset.STORAGE_PUBLIC,
        )

        asset = ImageAsset.objects.create(
            storage_alias=ImageAsset.STORAGE_PUBLIC,
            key=stored["key"],
            url=stored["url"],
            purpose=purpose,
            status=ImageAsset.STATUS_ACTIVE,
            content_type=getattr(uploaded_file, "content_type", "") or "",
            file_size=getattr(uploaded_file, "size", 0) or 0,
            width=width,
            height=height,
            original_filename=(getattr(uploaded_file, "name", "") or "")[:255],
            uploaded_by=request.user,
            business=business,
            entity_type=vd.get("entity_type", ""),
            entity_id=vd.get("entity_id", ""),
            entity_field=vd.get("entity_field", ""),
        )
        return Response(ImageAssetSerializer(asset).data, status=status.HTTP_201_CREATED)


class ImageAssetDetailView(GenericAPIView):
    """
    GET    /api/images/<uuid:asset_id>/ — Retrieve ImageAsset details.
    PATCH  /api/images/<uuid:asset_id>/ — Replace file (purges old R2 + updates refs) or update metadata.
    DELETE /api/images/<uuid:asset_id>/ — Delete ImageAsset, cascade-clear refs, and purge R2 on commit.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = ImageAssetSerializer

    def _get_asset(self, request, asset_id):
        return get_object_or_404(_scoped_assets_queryset(request.user), id=asset_id)

    def get(self, request, asset_id):
        asset = self._get_asset(request, asset_id)
        return Response(ImageAssetSerializer(asset).data)

    @extend_schema(request=ImageUpdateSerializer, responses={200: ImageAssetSerializer})
    def patch(self, request, asset_id):
        asset = self._get_asset(request, asset_id)
        serializer = ImageUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        new_file = vd.get("file")
        if new_file is not None:
            try:
                width, height = validate_uploaded_image(new_file)
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            purpose = vd.get("purpose", asset.purpose)
            ext = ALLOWED_IMAGE_TYPES[new_file.content_type]
            relative_key = _build_asset_relative_key(
                request.user, asset.business, purpose, ext
            )
            stored = S3StorageService.upload_file(
                new_file,
                relative_key,
                storage_alias=asset.storage_alias,
            )

            old_key = asset.key
            old_url = asset.url
            with transaction.atomic():
                asset.key = stored["key"]
                asset.url = stored["url"]
                asset.purpose = purpose
                asset.status = vd.get("status", ImageAsset.STATUS_ACTIVE)
                asset.content_type = getattr(new_file, "content_type", "") or ""
                asset.file_size = getattr(new_file, "size", 0) or 0
                asset.width = width
                asset.height = height
                asset.original_filename = (getattr(new_file, "name", "") or "")[:255]
                for field in ("entity_type", "entity_id", "entity_field"):
                    if field in vd:
                        setattr(asset, field, vd[field])
                asset.save()

                update_references_for_asset_replacement(
                    asset,
                    old_key=old_key,
                    old_url=old_url,
                    new_key=asset.key,
                    new_url=asset.url,
                )
                if old_key and old_key != asset.key:
                    S3StorageService.schedule_delete_keys(
                        [old_key], storage_alias=asset.storage_alias
                    )
        else:
            update_fields = ["updated_at"]
            for field in ("purpose", "status", "entity_type", "entity_id", "entity_field"):
                if field in vd:
                    setattr(asset, field, vd[field])
                    update_fields.append(field)
            asset.save(update_fields=update_fields)

        return Response(ImageAssetSerializer(asset).data)

    def delete(self, request, asset_id):
        asset = self._get_asset(request, asset_id)
        delete_assets_and_storage([asset], detach_refs=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ImagePresignView(BatchGenerateUploadURLBaseView):
    """POST /api/images/presign/ — Generate batch presigned PUT URLs under media/."""

    def set_defaults(self, request):
        self.business = _user_business(request.user)

    def build_key(self, file_data, ext):
        if getattr(self, "business", None) is not None:
            return f"businesses/{self.business.id}/uploads/{ULID()}.{ext}"
        return f"uploads/{self.request.user.pk}/{ULID()}.{ext}"


class ImageConfirmUploadView(GenericAPIView):
    """POST /api/images/confirm/ — Verify uploaded presigned objects exist and activate them."""

    permission_classes = [IsAuthenticated]
    serializer_class = PresignedConfirmSerializer

    @extend_schema(responses={200: ImageAssetSerializer(many=True)})
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        asset_ids = serializer.validated_data["asset_ids"]

        assets = list(
            _scoped_assets_queryset(request.user).filter(id__in=asset_ids)
        )
        if len(assets) != len(set(asset_ids)):
            return Response(
                {"detail": "One or more image assets were not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        confirmed = []
        missing = []
        for asset in assets:
            if S3StorageService.object_exists(asset.key, storage_alias=asset.storage_alias):
                if asset.status == ImageAsset.STATUS_PENDING:
                    asset.status = ImageAsset.STATUS_ACTIVE
                    asset.save(update_fields=["status", "updated_at"])
                confirmed.append(asset)
            else:
                missing.append(str(asset.id))

        if missing:
            return Response(
                {
                    "detail": "Some objects have not been uploaded to storage yet.",
                    "missing_asset_ids": missing,
                    "confirmed": ImageAssetSerializer(confirmed, many=True).data,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response({"assets": ImageAssetSerializer(confirmed, many=True).data})
