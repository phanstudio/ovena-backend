from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from ulid import ULID  # type: ignore

from authflow.authentication import CustomBAdminAuth
from authflow.permissions import IsBusinessAdmin
from menu.serializers import InS, OpS

from .models import ImageAsset
from .services import S3StorageService
from .utils import ALLOWED_IMAGE_TYPES, validate_uploaded_image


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


# Backwards-compatible alias for existing typo in accounts/urls.py
BatchGenerateBuisnessURLView = BatchGenerateBusinessURLView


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
