from collections import defaultdict

from django.db import IntegrityError
from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.generics import (
    ListAPIView,
    ListCreateAPIView,
    RetrieveUpdateDestroyAPIView,
)
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from accounts.models import Business
from admin_api.models import AppAdmin
from admin_api.views import BaseAppAdminAPIView
from admin_api.views.base import _AppAdminRoleGuardMixin
from customer_api.views import BaseCustomerAPIView
from image.models import ImageAsset
from image.services import S3StorageService
from image.sync import register_asset_for_field, remove_assets_for_keys_or_urls
from image.views import ImageMixin
from menu.models import MenuCategory
from menu.models.categories import GlobalTag, TagGroup
from menu.pagifications import StandardResultsSetPagination
from menu.serializers.input_ser.categories import (
    CategorySearchInputSerializer,
    CategoryTagsUpdateSerializer,
    GlobalTagCreateSerializer,
    GlobalTagSerializer,
    NewTagSuggestionQuerySerializer,
    TagGroupSerializer,
    TagSuggestionQuerySerializer,
)
from menu.services.tagging import (
    find_new_tag_candidates,
    suggest_tags_for_business,
)
from menu.utils.helper import (
    annotate_with_nearest_branch,
    bulk_load_branches,
    get_hours,
    is_branch_hours_open,
)
from menu.views.main import LocationDependantMixin

MAX_DISTANCE = 10

ADMIN_TAG_WRITE_ROLES = {
    AppAdmin.Role.ADMIN,
    AppAdmin.Role.OWNER,
    AppAdmin.Role.OPERATIONS,
    AppAdmin.Role.SUPERVISOR,
    AppAdmin.Role.MANAGER,
}


@extend_schema(
    parameters=[TagSuggestionQuerySerializer],
    responses={200: OpenApiTypes.OBJECT},
)
class BusinessTagSuggestionsView(BaseAppAdminAPIView):
    """
    GET /businesses/<business_id>/tag-suggestions/

    Returns every category for the business with current + suggested
    tags, in one payload, so the admin can review/edit the whole
    business's categories together.
    """
    serializer_class = TagSuggestionQuerySerializer

    def get(self, request, business_id):
        business = get_object_or_404(Business, pk=business_id)

        query_ser = TagSuggestionQuerySerializer(data=request.query_params)
        query_ser.is_valid(raise_exception=True)
        qvd = query_ser.validated_data

        data = suggest_tags_for_business(
            business, threshold=qvd["threshold"], limit=qvd["limit"]
        )
        return Response(
            {"business_id": business.id, "categories": data},
            status=status.HTTP_200_OK,
        )


class CategoryTagsUpdateView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /categories/<category_id>/tags/
    Body: {"tag_ids": [1, 4, 7]}

    Admin's final decision after reviewing suggestions. Fully replaces
    the category's tag set in one call — ids left out are removed,
    new ids are added.
    """

    serializer_class = CategoryTagsUpdateSerializer

    def post(self, request, category_id):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        category = get_object_or_404(MenuCategory, pk=category_id)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tags = serializer.validated_data["tag_ids"]

        category.global_tags.set(tags)

        return Response(
            {
                "category_id": category.id,
                "tags": list(category.global_tags.values("id", "name")),
            },
            status=status.HTTP_200_OK,
        )


class GlobalTagListCreateView(
    BaseAppAdminAPIView, _AppAdminRoleGuardMixin, ListAPIView
):
    """
    GET  /global-tags/ — List all GlobalTags (paginated, ordered by name)
    POST /global-tags/ — Create a GlobalTag (idempotent case-insensitively)
    Body: {"name": "Vegan", "group": 1 (optional)}
    """

    queryset = GlobalTag.objects.select_related("group").order_by("name")
    serializer_class = GlobalTagSerializer

    def post(self, request):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        serializer = GlobalTagCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        name = vd["name"]
        group = vd.get("group")

        tag = GlobalTag.objects.select_related("group").filter(name__iexact=name).first()
        created = False
        if tag is None:
            try:
                tag = GlobalTag.objects.create(name=name, group=group)
                created = True
            except IntegrityError:
                tag = GlobalTag.objects.select_related("group").filter(
                    name__iexact=name
                ).first()
                if tag is None:
                    raise

        return Response(
            {
                "id": tag.id,
                "name": tag.name,
                "slug": tag.slug,
                "group": tag.group_id,
                "group_name": tag.group.name if tag.group else None,
                "created": created,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


# Backwards-compatible alias
GlobalTagCreateView = GlobalTagListCreateView


@extend_schema(
    parameters=[NewTagSuggestionQuerySerializer],
    responses={200: OpenApiTypes.OBJECT},
)
class NewTagSuggestionsView(BaseAppAdminAPIView):
    """
    GET /new-tag-suggestions/?threshold=0.5&min_usage=2&cluster_threshold=0.75

    Platform-wide gap finder: category names in real use that don't
    match any GlobalTag yet, clustered and ranked by usage.
    """
    serializer_class = NewTagSuggestionQuerySerializer

    def get(self, request):
        query_ser = NewTagSuggestionQuerySerializer(data=request.query_params)
        query_ser.is_valid(raise_exception=True)
        qvd = query_ser.validated_data

        candidates = find_new_tag_candidates(
            threshold=qvd["threshold"],
            min_usage=qvd["min_usage"],
            cluster_threshold=qvd["cluster_threshold"],
        )
        return Response(
            {"candidates": candidates},
            status=status.HTTP_200_OK,
        )


class TagGroupListCreateView(
    ImageMixin, BaseAppAdminAPIView, _AppAdminRoleGuardMixin, ListCreateAPIView
):
    queryset = TagGroup.objects.prefetch_related("tags").order_by("name")
    serializer_class = TagGroupSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def create(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        uploaded = self.request.FILES.get("images")
        width, height = (None, None)
        if uploaded is not None:
            try:
                width, height = self.validate_image(uploaded)
            except ValueError as exc:
                raise DRFValidationError({"images": [str(exc)]}) from exc

        instance = serializer.save()
        if uploaded is not None and instance.images:
            register_asset_for_field(
                instance,
                "images",
                purpose=ImageAsset.PURPOSE_CATEGORY,
                storage_alias=ImageAsset.STORAGE_PUBLIC,
                uploaded_by=self.request.user,
                content_type=getattr(uploaded, "content_type", "") or "",
                file_size=getattr(uploaded, "size", 0) or 0,
                width=width,
                height=height,
                original_filename=getattr(uploaded, "name", "") or "",
            )


class TagGroupDetailView(
    ImageMixin,
    BaseAppAdminAPIView,
    _AppAdminRoleGuardMixin,
    RetrieveUpdateDestroyAPIView,
):
    queryset = TagGroup.objects.prefetch_related("tags").order_by("name")
    serializer_class = TagGroupSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def update(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        return super().destroy(request, *args, **kwargs)

    def perform_update(self, serializer):
        instance = serializer.instance
        uploaded = self.request.FILES.get("images")
        clearing_image = (
            uploaded is None
            and "images" in serializer.validated_data
            and not serializer.validated_data["images"]
        )
        width, height = (None, None)
        old_key = ""

        if uploaded is not None:
            try:
                width, height = self.validate_image(uploaded)
            except ValueError as exc:
                raise DRFValidationError({"images": [str(exc)]}) from exc

        if (uploaded is not None or clearing_image) and instance.images and getattr(
            instance.images, "name", None
        ):
            old_key = S3StorageService.build_full_key(
                instance.images.name, ImageAsset.STORAGE_PUBLIC
            )

        updated = serializer.save()

        if uploaded is not None:
            new_key = (
                S3StorageService.build_full_key(
                    updated.images.name, ImageAsset.STORAGE_PUBLIC
                )
                if (updated.images and getattr(updated.images, "name", None))
                else ""
            )
            if old_key and old_key != new_key:
                remove_assets_for_keys_or_urls(
                    [old_key], storage_alias=ImageAsset.STORAGE_PUBLIC
                )
                S3StorageService.schedule_delete_keys(
                    [old_key], storage_alias=ImageAsset.STORAGE_PUBLIC
                )
            register_asset_for_field(
                updated,
                "images",
                purpose=ImageAsset.PURPOSE_CATEGORY,
                storage_alias=ImageAsset.STORAGE_PUBLIC,
                uploaded_by=self.request.user,
                content_type=getattr(uploaded, "content_type", "") or "",
                file_size=getattr(uploaded, "size", 0) or 0,
                width=width,
                height=height,
                original_filename=getattr(uploaded, "name", "") or "",
            )
        elif clearing_image and old_key:
            remove_assets_for_keys_or_urls(
                [old_key], storage_alias=ImageAsset.STORAGE_PUBLIC
            )
            S3StorageService.schedule_delete_keys(
                [old_key], storage_alias=ImageAsset.STORAGE_PUBLIC
            )


class GlobalTagListView(BaseAppAdminAPIView, ListAPIView):
    queryset = GlobalTag.objects.select_related("group").order_by("name")
    serializer_class = GlobalTagSerializer


class GlobalTagDetailView(
    BaseAppAdminAPIView, _AppAdminRoleGuardMixin, RetrieveUpdateDestroyAPIView
):
    queryset = GlobalTag.objects.select_related("group").order_by("name")
    serializer_class = GlobalTagSerializer

    def update(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._require_app_admin_roles(request, ADMIN_TAG_WRITE_ROLES)
        return super().destroy(request, *args, **kwargs)


# Backwards-compatible alias
GlobalTagDeleteView = GlobalTagDetailView


class TagGroupListView(BaseCustomerAPIView, ListAPIView):
    queryset = TagGroup.objects.prefetch_related("tags").order_by("name")
    serializer_class = TagGroupSerializer


class CategorySearchView(LocationDependantMixin, BaseCustomerAPIView):
    serializer_class = CategorySearchInputSerializer
    pagination_class = StandardResultsSetPagination

    def get(self, request):
        return self._search(request, request.query_params)

    def post(self, request):
        return self._search(request, request.data)

    def _search(self, request, input_data):
        user_point = self.get_user_point(request)
        if not user_point:
            return self.point_error()

        serializer = self.get_serializer(data=input_data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        category_id = vd["category_id"]
        max_distance = vd.get("max_distance", MAX_DISTANCE)

        # Validate that the requested TagGroup exists before running geo query
        get_object_or_404(TagGroup, pk=category_id)

        # 1. Businesses in range with at least one category on an ACTIVE menu
        #    matching the requested tag group.
        matching_category_exists = Exists(
            MenuCategory.objects.filter(
                menu__business_id=OuterRef("pk"),
                menu__is_active=True,
                global_tags__group_id=category_id,
            )
        )

        base_qs = (
            annotate_with_nearest_branch(
                Business.objects.all(),
                user_point,
                max_km=max_distance,
            )
            .filter(nearest_branch_id__isnull=False)
            .filter(matching_category_exists)
            .order_by("nearest_branch_distance")
        )

        # 2. Paginate at the BUSINESS level.
        page = self.paginate_queryset(base_qs)
        businesses = page if page is not None else list(base_qs)
        business_ids = [b.id for b in businesses]

        if not business_ids:
            empty = []
            return (
                self.get_paginated_response(empty)
                if page is not None
                else Response(empty)
            )

        # 3. Pull matching categories on ACTIVE menus for this page's businesses.
        categories = (
            MenuCategory.objects.filter(
                menu__business_id__in=business_ids,
                menu__is_active=True,
                global_tags__group_id=category_id,
            )
            .select_related("menu__business")
            .distinct()
            .order_by("menu__business_id", "sort_order")
        )

        categories_by_business = defaultdict(list)
        for cat in categories:
            categories_by_business[cat.menu.business_id].append(cat)

        # 4. Bulk load today's branch hours for this page's businesses.
        branches_by_id = bulk_load_branches(businesses)

        # 5. Assemble response.
        results = []
        for business in businesses:
            branch = branches_by_id.get(business.nearest_branch_id)
            hours = get_hours(branch) if branch else None

            results.append({
                "id": business.id,
                "business_name": business.business_name,
                "nearest_branch": (
                    {
                        "id": branch.id,
                        "distance_km": (
                            round(business.nearest_branch_distance.km, 2)
                            if business.nearest_branch_distance
                            else None
                        ),
                        "is_open": is_branch_hours_open(hours),
                    }
                    if branch
                    else None
                ),
                "categories": [
                    {"id": c.id, "name": c.name}
                    for c in categories_by_business.get(business.id, [])
                ],
            })

        return (
            self.get_paginated_response(results)
            if page is not None
            else Response(results)
        )
