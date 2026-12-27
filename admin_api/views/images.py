from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from common.serializers import EmptySerializer
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.generics import ListAPIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from ulid import ULID  # type: ignore

from accounts.models import Business, BusinessSubscription
from admin_api.models import AppAdmin
from admin_api.serializers import (
    AdminBulkDeleteImagesSerializer,
    AdminBusinessImageDeleteSerializer,
    AdminBusinessImageModerationSerializer,
    AdminCleanupOrphansSerializer,
    AdminImageAssetSerializer,
    AdminImageUpdateSerializer,
    AdminImageUploadSerializer,
)
from image.mixin import BulkS3ImageManagedMixin, S3ImageManagedMixin
from image.models import ImageAsset
from image.services import S3StorageService
from image.sync import (
    delete_assets_and_storage,
    register_asset_for_field,
    update_references_for_asset_replacement,
)
from image.tasks import cleanup_stale_pending_uploads
from image.utils import (
    ALLOWED_DOC_TYPES,
    ALLOWED_IMAGE_TYPES,
    get_image,
    validate_uploaded_document,
    validate_uploaded_image,
)

from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin


ADMIN_IMAGE_WRITE_ROLES = {
    AppAdmin.Role.ADMIN,
    AppAdmin.Role.OWNER,
    AppAdmin.Role.OPERATIONS,
    AppAdmin.Role.SUPERVISOR,
}
ADMIN_IMAGE_CLEANUP_ROLES = {
    AppAdmin.Role.ADMIN,
    AppAdmin.Role.OWNER,
    AppAdmin.Role.OPERATIONS,
}


def _build_admin_relative_key(purpose: str, ext: str, business_id: int | None = None) -> str:
    if business_id is not None:
        return f"businesses/{business_id}/{purpose}/{ULID()}.{ext}"
    return f"admin/{purpose}/{ULID()}.{ext}"


def _validate_admin_file(uploaded_file, storage_alias: str, purpose: str):
    is_doc = (
        storage_alias == ImageAsset.STORAGE_PRIVATE
        or purpose == ImageAsset.PURPOSE_BUSINESS_DOC
    )
    if is_doc and getattr(uploaded_file, "content_type", "") == "application/pdf":
        width, height = validate_uploaded_document(uploaded_file)
        ext = ALLOWED_DOC_TYPES[uploaded_file.content_type]
        return width, height, ext
    width, height = validate_uploaded_image(uploaded_file)
    ext = ALLOWED_IMAGE_TYPES[uploaded_file.content_type]
    return width, height, ext


class AdminImageListCreateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin, ListAPIView):
    """
    GET  /api/admin/images/ — Paginated list of all platform ImageAssets with filters.
    POST /api/admin/images/ — Upload a managed image asset (system, category, or business).
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = AdminImageAssetSerializer

    def get_queryset(self):
        qs = ImageAsset.objects.select_related("business", "uploaded_by").all()

        params = self.request.query_params
        if purpose := (params.get("purpose") or "").strip():
            qs = qs.filter(purpose=purpose)
        if storage_alias := (params.get("storage_alias") or "").strip():
            qs = qs.filter(storage_alias=storage_alias)
        if asset_status := (params.get("status") or "").strip():
            qs = qs.filter(status=asset_status)
        if business_id := (params.get("business_id") or "").strip():
            qs = qs.filter(business_id=business_id)
        if uploaded_by := (params.get("uploaded_by") or "").strip():
            qs = qs.filter(uploaded_by_id=uploaded_by)
        if entity_type := (params.get("entity_type") or "").strip():
            qs = qs.filter(entity_type=entity_type)
        if q := (params.get("q") or "").strip():
            qs = qs.filter(
                Q(key__icontains=q)
                | Q(original_filename__icontains=q)
                | Q(url__icontains=q)
                | Q(business__business_name__icontains=q)
            )
        return qs

    @extend_schema(request=AdminImageUploadSerializer, responses={201: AdminImageAssetSerializer})
    def post(self, request):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)

        serializer = AdminImageUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        uploaded_file = vd["file"]
        purpose = vd.get("purpose") or ImageAsset.PURPOSE_GENERAL
        storage_alias = vd.get("storage_alias") or ImageAsset.STORAGE_PUBLIC

        business = None
        business_id = vd.get("business_id")
        if business_id is not None:
            business = Business.objects.filter(id=business_id).first()
            if not business:
                raise NotFound("Business not found")

        try:
            width, height, ext = _validate_admin_file(uploaded_file, storage_alias, purpose)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        relative_key = _build_admin_relative_key(
            purpose, ext, business_id=business.id if business else None
        )
        stored = S3StorageService.upload_file(
            uploaded_file, relative_key, storage_alias=storage_alias
        )

        asset = ImageAsset.objects.create(
            storage_alias=storage_alias,
            key=stored["key"],
            url=stored["url"] if storage_alias == ImageAsset.STORAGE_PUBLIC else "",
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
        return Response(AdminImageAssetSerializer(asset).data, status=status.HTTP_201_CREATED)


class AdminImageDetailView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET    /api/admin/images/<uuid:asset_id>/ — Inspect asset (auto-signs private assets).
    PATCH  /api/admin/images/<uuid:asset_id>/ — Replace file (syncs refs + purges old R2) or update metadata.
    DELETE /api/admin/images/<uuid:asset_id>/ — Hard-delete asset, detach refs, and purge R2 on commit.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = AdminImageAssetSerializer

    def _get_asset(self, asset_id):
        asset = (
            ImageAsset.objects.select_related("business", "uploaded_by")
            .filter(id=asset_id)
            .first()
        )
        if not asset:
            raise NotFound("Image asset not found")
        return asset

    def get(self, request, asset_id):
        asset = self._get_asset(asset_id)
        return Response(AdminImageAssetSerializer(asset).data)

    @extend_schema(request=AdminImageUpdateSerializer, responses={200: AdminImageAssetSerializer})
    def patch(self, request, asset_id):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)
        asset = self._get_asset(asset_id)

        serializer = AdminImageUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        business = asset.business
        if "business_id" in vd:
            if vd["business_id"] is None:
                business = None
            else:
                business = Business.objects.filter(id=vd["business_id"]).first()
                if not business:
                    raise NotFound("Business not found")

        new_file = vd.get("file")
        if new_file is not None:
            purpose = vd.get("purpose", asset.purpose)
            try:
                width, height, ext = _validate_admin_file(
                    new_file, asset.storage_alias, purpose
                )
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            relative_key = _build_admin_relative_key(
                purpose, ext, business_id=business.id if business else None
            )
            stored = S3StorageService.upload_file(
                new_file, relative_key, storage_alias=asset.storage_alias
            )

            old_key = asset.key
            old_url = asset.url
            with transaction.atomic():
                asset.key = stored["key"]
                asset.url = (
                    stored["url"]
                    if asset.storage_alias == ImageAsset.STORAGE_PUBLIC
                    else ""
                )
                asset.purpose = purpose
                asset.status = vd.get("status", ImageAsset.STATUS_ACTIVE)
                asset.business = business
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
            if "business_id" in vd:
                asset.business = business
                update_fields.append("business")
            for field in ("purpose", "status", "entity_type", "entity_id", "entity_field"):
                if field in vd:
                    setattr(asset, field, vd[field])
                    update_fields.append(field)
            asset.save(update_fields=update_fields)

        return Response(AdminImageAssetSerializer(asset).data)

    def delete(self, request, asset_id):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)
        asset = self._get_asset(asset_id)
        delete_assets_and_storage([asset], detach_refs=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminImageBulkDeleteView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/images/bulk-delete/ — Batch delete ImageAssets, detach refs, purge R2 on commit.
    """

    serializer_class = AdminBulkDeleteImagesSerializer

    def post(self, request):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        asset_ids = serializer.validated_data["asset_ids"]

        assets = list(ImageAsset.objects.filter(id__in=asset_ids))
        deleted_count = delete_assets_and_storage(assets, detach_refs=True)
        return Response(
            {
                "detail": "Bulk image delete completed.",
                "deleted_count": deleted_count,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class AdminImageStatsView(BaseAppAdminAPIView):
    """
    GET /api/admin/images/stats/ — Storage counts and byte totals grouped by purpose, bucket, status.
    """
    serializer_class = EmptySerializer

    def get(self, request):
        totals = ImageAsset.objects.aggregate(
            total_count=Count("id"),
            total_bytes=Sum("file_size"),
        )
        by_purpose = list(
            ImageAsset.objects.values("purpose")
            .annotate(count=Count("id"), total_bytes=Sum("file_size"))
            .order_by("purpose")
        )
        by_storage_alias = list(
            ImageAsset.objects.values("storage_alias")
            .annotate(count=Count("id"), total_bytes=Sum("file_size"))
            .order_by("storage_alias")
        )
        by_status = list(
            ImageAsset.objects.values("status")
            .annotate(count=Count("id"), total_bytes=Sum("file_size"))
            .order_by("status")
        )
        return Response(
            {
                "total_count": totals["total_count"] or 0,
                "total_bytes": totals["total_bytes"] or 0,
                "by_purpose": by_purpose,
                "by_storage_alias": by_storage_alias,
                "by_status": by_status,
            }
        )


class AdminImageCleanupOrphansView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/images/cleanup-orphans/ — Trigger stale pending/orphaned upload cleanup.
    """

    serializer_class = AdminCleanupOrphansSerializer

    def post(self, request):
        self._require_app_admin_roles(request, ADMIN_IMAGE_CLEANUP_ROLES)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        older_than_hours = vd.get("older_than_hours")
        async_mode = vd.get("async_mode", False)

        if async_mode:
            task = cleanup_stale_pending_uploads.delay(older_than_hours=older_than_hours)
            return Response(
                {
                    "detail": "Orphan image cleanup queued.",
                    "task_id": str(task.id),
                },
                status=status.HTTP_202_ACCEPTED,
            )

        result = cleanup_stale_pending_uploads(older_than_hours=older_than_hours)
        return Response(
            {
                "detail": "Orphan image cleanup completed.",
                **result,
            },
            status=status.HTTP_200_OK,
        )


class AdminBusinessImagesManageView(
    BaseAppAdminAPIView,
    _AppAdminRoleGuardMixin,
    BulkS3ImageManagedMixin,
    S3ImageManagedMixin,
):
    """
    PATCH  /api/admin/employees/businesses/<int:business_id>/images/ — Replace business_image/logo/carousel_image.
    DELETE /api/admin/employees/businesses/<int:business_id>/images/ — Remove specified business image fields.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = AdminBusinessImageModerationSerializer

    def patch(self, request, business_id: int):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)
        business = get_object_or_404(Business, id=business_id)

        business_image = request.FILES.get("business_image")
        business_logo = request.FILES.get("business_logo")
        carousel_image = request.FILES.get("carousel_image")

        if not any([business_image, business_logo, carousel_image]):
            return Response(
                {"detail": "At least one image (business_image, business_logo, carousel_image) is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        dims = {}
        try:
            for field_name, file_obj in (
                ("business_image", business_image),
                ("business_logo", business_logo),
                ("carousel_image", carousel_image),
            ):
                if file_obj is not None:
                    dims[field_name] = validate_uploaded_image(file_obj)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            biz_updates = {}
            if business_image is not None:
                biz_updates["business_image"] = business_image
            if business_logo is not None:
                biz_updates["business_logo"] = business_logo
            if biz_updates:
                BulkS3ImageManagedMixin.update_image_field(self, business, biz_updates)
                for field_name, file_obj in biz_updates.items():
                    purpose = (
                        ImageAsset.PURPOSE_BUSINESS_IMAGE
                        if field_name == "business_image"
                        else ImageAsset.PURPOSE_BUSINESS_LOGO
                    )
                    w, h = dims[field_name]
                    register_asset_for_field(
                        business,
                        field_name,
                        purpose=purpose,
                        storage_alias=ImageAsset.STORAGE_PUBLIC,
                        uploaded_by=request.user,
                        business=business,
                        content_type=getattr(file_obj, "content_type", "") or "",
                        file_size=getattr(file_obj, "size", 0) or 0,
                        width=w,
                        height=h,
                        original_filename=getattr(file_obj, "name", "") or "",
                    )

            sub = None
            if carousel_image is not None:
                sub, _ = BusinessSubscription.objects.get_or_create(business=business)
                S3ImageManagedMixin.update_image_field(
                    self, sub, "carousel_image", carousel_image
                )
                w, h = dims["carousel_image"]
                register_asset_for_field(
                    sub,
                    "carousel_image",
                    purpose=ImageAsset.PURPOSE_BUSINESS_CAROUSEL,
                    storage_alias=ImageAsset.STORAGE_PUBLIC,
                    uploaded_by=request.user,
                    business=business,
                    content_type=getattr(carousel_image, "content_type", "") or "",
                    file_size=getattr(carousel_image, "size", 0) or 0,
                    width=w,
                    height=h,
                    original_filename=getattr(carousel_image, "name", "") or "",
                )
            else:
                sub = BusinessSubscription.objects.filter(business=business).first()

        return Response(
            {
                "detail": "Business images updated successfully.",
                "business_id": business.id,
                "business_image": get_image(business.business_image),
                "business_logo": get_image(business.business_logo),
                "carousel_image": get_image(sub.carousel_image) if sub else None,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=AdminBusinessImageDeleteSerializer)
    def delete(self, request, business_id: int):
        self._require_app_admin_roles(request, ADMIN_IMAGE_WRITE_ROLES)
        business = get_object_or_404(Business, id=business_id)

        serializer = AdminBusinessImageDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fields = serializer.validated_data["fields"]

        biz_fields = [f for f in fields if f in ("business_image", "business_logo")]
        with transaction.atomic():
            if biz_fields:
                BulkS3ImageManagedMixin.delete_image_field(self, business, biz_fields)
            if "carousel_image" in fields:
                sub = BusinessSubscription.objects.filter(business=business).first()
                if sub:
                    S3ImageManagedMixin.delete_image_field(self, sub, "carousel_image")

        return Response(
            {
                "detail": "Business images removed successfully.",
                "removed_fields": fields,
            },
            status=status.HTTP_200_OK,
        )
