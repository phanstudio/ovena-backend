from django.db.models.fields.files import FieldFile
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import ImageAsset
from .services import S3StorageService
from .sync import (
    find_still_referenced_urls,
    remove_assets_for_keys_or_urls,
    signals_suppressed,
)


def _cleanup_deleted_field_files(instance, field_specs: list[tuple[str, str]]) -> None:
    if signals_suppressed():
        return
    keys_by_alias: dict[str, list[str]] = {}
    for field_name, alias in field_specs:
        val = getattr(instance, field_name, None)
        if isinstance(val, FieldFile) and getattr(val, "name", None):
            full_key = S3StorageService.build_full_key(val.name, alias)
            if full_key:
                keys_by_alias.setdefault(alias, []).append(full_key)
    for alias, keys in keys_by_alias.items():
        remove_assets_for_keys_or_urls(keys, storage_alias=alias)
        S3StorageService.schedule_delete_keys(keys, storage_alias=alias)


@receiver(post_delete, sender="accounts.Business")
def on_business_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [
            ("business_image", ImageAsset.STORAGE_PUBLIC),
            ("business_logo", ImageAsset.STORAGE_PUBLIC),
        ],
    )


@receiver(post_delete, sender="accounts.BusinessSubscription")
def on_business_subscription_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [("carousel_image", ImageAsset.STORAGE_PUBLIC)],
    )


@receiver(post_delete, sender="accounts.BusinessCerd")
def on_business_cerd_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [("business_doc", ImageAsset.STORAGE_PRIVATE)],
    )


@receiver(post_delete, sender="accounts.DriverDocument")
def on_driver_document_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [("file", ImageAsset.STORAGE_PRIVATE)],
    )


@receiver(post_delete, sender="menu.TagGroup")
def on_tag_group_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [("images", ImageAsset.STORAGE_PUBLIC)],
    )


@receiver(post_delete, sender="support_center.SupportTicketAttachment")
def on_support_attachment_deleted(sender, instance, **kwargs):
    _cleanup_deleted_field_files(
        instance,
        [("file", ImageAsset.STORAGE_PRIVATE)],
    )


def _cleanup_deleted_url_field(instance) -> None:
    if signals_suppressed():
        return
    url = getattr(instance, "image", None)
    if not url:
        return
    if url in find_still_referenced_urls([url]):
        return
    remove_assets_for_keys_or_urls([url], storage_alias=ImageAsset.STORAGE_PUBLIC)
    S3StorageService.schedule_delete_urls([url], storage_alias=ImageAsset.STORAGE_PUBLIC)


@receiver(post_delete, sender="menu.MenuItem")
def on_menu_item_deleted(sender, instance, **kwargs):
    _cleanup_deleted_url_field(instance)


@receiver(post_delete, sender="menu.BaseItem")
def on_base_item_deleted(sender, instance, **kwargs):
    _cleanup_deleted_url_field(instance)
