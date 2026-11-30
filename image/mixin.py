from django.db.models.fields.files import FieldFile
from .services import S3StorageService


def _extract_old_key(instance, field_name: str, storage_alias: str = "default") -> str:
    old_val = getattr(instance, field_name, None)
    if not old_val:
        return ""
    if isinstance(old_val, FieldFile):
        name = getattr(old_val, "name", "") or ""
        return S3StorageService.build_full_key(name, storage_alias) if name else ""
    if isinstance(old_val, str):
        return S3StorageService.extract_key_from_url(old_val, storage_alias=storage_alias)
    return ""


def _new_matches_old(old_key: str, new_val, storage_alias: str = "default") -> bool:
    if not old_key or not new_val:
        return False
    if isinstance(new_val, str):
        return S3StorageService.extract_key_from_url(new_val, storage_alias=storage_alias) == old_key
    new_name = getattr(new_val, "name", None)
    if new_name:
        return S3StorageService.build_full_key(new_name, storage_alias) == old_key
    return False


class S3ImageManagedMixin:
    """
    Mixin containing transaction-safe helper utilities to modify or clear
    field-backed S3 assets on a model instance.
    """

    def update_image_field(
        self,
        instance,
        field_name: str,
        new_image,
        save: bool = True,
        *,
        storage_alias: str = "default",
    ):
        old_key = _extract_old_key(instance, field_name, storage_alias)
        should_delete = bool(old_key) and not _new_matches_old(old_key, new_image, storage_alias)

        setattr(instance, field_name, new_image)
        if save and hasattr(instance, "save"):
            instance.save(update_fields=[field_name])

        if should_delete:
            from .sync import remove_assets_for_keys_or_urls

            remove_assets_for_keys_or_urls([old_key], storage_alias=storage_alias)
            S3StorageService.schedule_delete_keys([old_key], storage_alias=storage_alias)

    def delete_image_field(
        self,
        instance,
        field_name: str,
        save: bool = True,
        *,
        storage_alias: str = "default",
    ):
        old_key = _extract_old_key(instance, field_name, storage_alias)

        setattr(instance, field_name, None)
        if save and hasattr(instance, "save"):
            instance.save(update_fields=[field_name])

        if old_key:
            from .sync import remove_assets_for_keys_or_urls

            remove_assets_for_keys_or_urls([old_key], storage_alias=storage_alias)
            S3StorageService.schedule_delete_keys([old_key], storage_alias=storage_alias)


class BulkS3ImageManagedMixin:
    """
    Mixin containing transaction-safe bulk helper utilities to modify or clear
    multiple field-backed S3 assets on a model instance.
    """

    def update_image_field(
        self,
        instance,
        image_dict: dict[str, object],
        save: bool = True,
        *,
        storage_alias: str = "default",
    ):
        old_keys = []
        for field_name, new_image in image_dict.items():
            old_key = _extract_old_key(instance, field_name, storage_alias)
            if old_key and not _new_matches_old(old_key, new_image, storage_alias):
                old_keys.append(old_key)
            setattr(instance, field_name, new_image)

        if save and image_dict and hasattr(instance, "save"):
            instance.save(update_fields=list(image_dict.keys()))

        if old_keys:
            from .sync import remove_assets_for_keys_or_urls

            remove_assets_for_keys_or_urls(old_keys, storage_alias=storage_alias)
            S3StorageService.schedule_delete_keys(old_keys, storage_alias=storage_alias)

    def delete_image_field(
        self,
        instance,
        field_names: list[str],
        save: bool = True,
        *,
        storage_alias: str = "default",
    ):
        old_keys = []
        for field_name in field_names:
            old_key = _extract_old_key(instance, field_name, storage_alias)
            if old_key:
                old_keys.append(old_key)
            setattr(instance, field_name, None)

        if save and field_names and hasattr(instance, "save"):
            instance.save(update_fields=field_names)

        if old_keys:
            from .sync import remove_assets_for_keys_or_urls

            remove_assets_for_keys_or_urls(old_keys, storage_alias=storage_alias)
            S3StorageService.schedule_delete_keys(old_keys, storage_alias=storage_alias)

