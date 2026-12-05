from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from django.db import transaction
from django.db.models import Q, Count
from accounts.models import BusinessAdmin
from django.shortcuts import get_object_or_404
from menu.models import (
    Menu, MenuCategory, MenuItem, VariantGroup, VariantOption,
    MenuItemAddon, BaseItem
)
from authflow.permissions import IsBusinessAdmin
from authflow.authentication import CustomBAdminAuth
from drf_spectacular.utils import extend_schema
import menu.serializers.input_ser.delete as delete_selerizers
from image.services import S3StorageService
from image.sync import (
    find_still_referenced_urls,
    remove_assets_for_keys_or_urls,
    suppress_image_signals,
)


def get_user_business(buisness_admin: BusinessAdmin):
    if not buisness_admin.business:
        raise ValueError("no_business")
    return buisness_admin.business


def _business_image_prefixes(business) -> list[str]:
    return [
        f"media/businesses/{business.id}/",
        f"businesses/{business.id}/",
    ]


def _cleanup_orphaned_base_items(business, base_item_ids: list, *, collected_urls: set | None = None):
    """
    For each base_item_id in the list, check if it is still referenced by
    any MenuItem or MenuItemAddon within this business. If not, delete its
    BaseItemAvailability rows, then delete the BaseItem itself.

    Returns a list of base_item IDs that were fully deleted.
    """
    if not base_item_ids:
        return []

    referenced_in_menu = set(
        MenuItem.objects.filter(
            base_item_id__in=base_item_ids,
            category__menu__business=business,
        ).values_list("base_item_id", flat=True)
    )

    referenced_in_addons = set(
        MenuItemAddon.objects.filter(
            base_item_id__in=base_item_ids,
            groups__item__category__menu__business=business,
        ).values_list("base_item_id", flat=True)
    )

    still_referenced_ids = referenced_in_menu.union(referenced_in_addons)
    deleted_base_ids = [bid for bid in base_item_ids if bid not in still_referenced_ids]

    if deleted_base_ids:
        qs = BaseItem.objects.filter(id__in=deleted_base_ids, business=business)
        image_urls = list(
            qs.exclude(image__isnull=True)
            .exclude(image="")
            .values_list("image", flat=True)
        )
        with suppress_image_signals():
            qs.delete()

        if image_urls:
            if collected_urls is not None:
                collected_urls.update(image_urls)
            else:
                still_used = find_still_referenced_urls(image_urls)
                urls_to_delete = [u for u in image_urls if u not in still_used]
                if urls_to_delete:
                    remove_assets_for_keys_or_urls(urls_to_delete)
                    S3StorageService.schedule_delete_urls(
                        urls_to_delete,
                        allowed_prefix=_business_image_prefixes(business),
                    )

    return deleted_base_ids


class BaseBuisAdminAPIView(GenericAPIView):
    authentication_classes = [CustomBAdminAuth]
    permission_classes = [IsBusinessAdmin]

    def get_buisnessadmn(self, request) -> BusinessAdmin:
        try:
            return request.user.business_admin
        except BusinessAdmin.DoesNotExist:
            return get_object_or_404(BusinessAdmin, user=request.user)


class BulkDeleteMenuView(BaseBuisAdminAPIView):
    """
    Bulk-delete any combination of Menus, MenuCategories, MenuItems, and MenuItemAddons
    in a single atomic transaction. After all deletions, orphaned BaseItems are
    cleaned up once (efficient: avoids redundant checks per entity).

    Request body:
        {
            "menus":      ["<menu_id>", ...],
            "categories": ["<category_id>", ...],
            "items":      ["<item_id>", ...],
            "addons":     ["<addon_id>", ...]
        }
    All fields are optional; omit or pass [] to skip that type.
    ...
    Bulk-delete any combination of Menus, MenuCategories, MenuItems, MenuItemAddons,
    and VariantOptions in a single atomic transaction. After all deletions, orphaned
    BaseItems and unreferenced S3 images are cleaned up safely on commit.
    """
    serializer_class = delete_selerizers.BulkDeleteRequestSerializer

    @extend_schema(responses={200: delete_selerizers.BulkDeleteResponseSerializer})
    def post(self, request):
        try:
            buisness_admin = self.get_buisnessadmn(request)
            business = get_user_business(buisness_admin)
        except ValueError as e:
            return Response({"detail": str(e)}, status=403)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        menu_ids     = data["menus"]
        category_ids = data["categories"]
        item_ids     = data["items"]
        addon_ids    = data["addons"]
        varity_ids   = data["varity"]

        item_filters = Q()
        if menu_ids:
            item_filters |= Q(category__menu__id__in=menu_ids)
        if category_ids:
            item_filters |= Q(category__id__in=category_ids)
        if item_ids:
            item_filters |= Q(id__in=item_ids)

        addon_filters = Q()
        if menu_ids:
            addon_filters |= Q(groups__item__category__menu__id__in=menu_ids)
        if category_ids:
            addon_filters |= Q(groups__item__category__id__in=category_ids)
        if item_ids:
            addon_filters |= Q(groups__item__id__in=item_ids)
        if addon_ids:
            addon_filters |= Q(id__in=addon_ids)

        affected_base_ids = set()
        candidate_image_urls = set()

        if item_filters:
            affected_items_qs = MenuItem.objects.filter(
                item_filters,
                category__menu__business=business,
            )
            affected_base_ids.update(
                affected_items_qs.filter(base_item_id__isnull=False).values_list("base_item_id", flat=True)
            )
            candidate_image_urls.update(
                affected_items_qs.exclude(image__isnull=True)
                .exclude(image="")
                .values_list("image", flat=True)
            )

        if addon_filters:
            affected_base_ids.update(
                MenuItemAddon.objects.filter(
                    addon_filters,
                    groups__item__category__menu__business=business,
                    base_item_id__isnull=False,
                ).values_list("base_item_id", flat=True)
            )

        counts = {"menus": 0, "categories": 0, "items": 0, "addons": 0, "varity": 0}

        with transaction.atomic():
            with suppress_image_signals():
                if menu_ids:
                    qs = Menu.objects.filter(id__in=menu_ids, business=business)
                    counts["menus"] = qs.count()
                    qs.delete()

                if category_ids:
                    qs = MenuCategory.objects.filter(id__in=category_ids, menu__business=business)
                    counts["categories"] = qs.count()
                    qs.delete()

                if item_ids:
                    qs = MenuItem.objects.filter(id__in=item_ids, category__menu__business=business)
                    counts["items"] = qs.count()
                    qs.delete()

                if addon_ids:
                    qs = MenuItemAddon.objects.filter(
                        id__in=addon_ids,
                        groups__item__category__menu__business=business,
                    ).distinct()
                    counts["addons"] = qs.count()
                    qs.delete()

                if varity_ids:
                    qs = VariantOption.objects.filter(
                        id__in=varity_ids,
                        group__item__category__menu__business=business,
                    )
                    counts["varity"] = qs.count()

                    affected_group_ids = list(
                        VariantGroup.objects.filter(
                            options__in=qs
                        ).values_list("id", flat=True).distinct()
                    )
                    qs.delete()
                    VariantGroup.objects.filter(
                        id__in=affected_group_ids
                    ).annotate(
                        variant_count=Count("options")
                    ).filter(
                        variant_count=0
                    ).delete()

                deleted_base_ids = _cleanup_orphaned_base_items(
                    business,
                    list(affected_base_ids),
                    collected_urls=candidate_image_urls,
                )

            if candidate_image_urls:
                still_used = find_still_referenced_urls(candidate_image_urls)
                urls_to_delete = list(candidate_image_urls - still_used)
                if urls_to_delete:
                    remove_assets_for_keys_or_urls(urls_to_delete)
                    S3StorageService.schedule_delete_urls(
                        urls_to_delete,
                        allowed_prefix=_business_image_prefixes(business),
                    )

        return Response({
            "message": "Bulk delete completed.",
            "deleted": counts,
            "base_items_deleted": [str(bid) for bid in deleted_base_ids],
        }, status=200)


class BulkDeleteMenuImagesView(BaseBuisAdminAPIView):
    """
    Bulk-delete any combination of Menus, MenuCategories, MenuItems, and MenuItemAddons
    in a single atomic transaction. After all deletions, orphaned BaseItems are
    cleaned up once (efficient: avoids redundant checks per entity).

    Request body:
        {
            "items":      ["<item_id>", ...],
            "addons":     ["<addon_id>", ...]
        }
    All fields are optional; omit or pass [] to skip that type.
    Delete shared image
    ...
    Bulk-clear images on MenuItems and addon BaseItems in a single atomic transaction,
    purging unreferenced S3 assets safely on commit.
    """
    serializer_class = delete_selerizers.BulkDeleteImageRequestSerializer

    @extend_schema(responses={200: delete_selerizers.BulkDeleteResponseSerializer})
    def post(self, request):
        try:
            buisness_admin = self.get_buisnessadmn(request)
            business = get_user_business(buisness_admin)
        except ValueError as e:
            return Response({"detail": str(e)}, status=403)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        item_ids  = data["items"]
        addon_ids = data["addons"]

        affected_base_ids = set()
        if addon_ids:
            affected_base_ids.update(
                MenuItemAddon.objects.filter(
                    id__in=addon_ids,
                    groups__item__category__menu__business=business,
                    base_item_id__isnull=False,
                ).values_list("base_item_id", flat=True)
            )

        counts = {"items": 0, "addons": 0}
        images_url = set()

        with transaction.atomic():
            if item_ids:
                qs = MenuItem.objects.filter(id__in=item_ids, category__menu__business=business)
                counts["items"] = qs.count()
                images_url.update(
                    qs.exclude(image__isnull=True)
                    .exclude(image="")
                    .values_list("image", flat=True)
                )
                qs.update(image=None)

            if addon_ids and affected_base_ids:
                qs = BaseItem.objects.filter(
                    id__in=affected_base_ids,
                    business=business,
                ).distinct()
                counts["addons"] = qs.count()
                images_url.update(
                    qs.exclude(image__isnull=True)
                    .exclude(image="")
                    .values_list("image", flat=True)
                )
                qs.update(image=None)

            if images_url:
                still_used = find_still_referenced_urls(images_url)
                urls_to_delete = list(images_url - still_used)
                if urls_to_delete:
                    remove_assets_for_keys_or_urls(urls_to_delete)
                    S3StorageService.schedule_delete_urls(
                        urls_to_delete,
                        allowed_prefix=_business_image_prefixes(business),
                    )

        return Response({
            "message": "Bulk Image delete completed.",
            "Images deleted": counts,
        }, status=200)
