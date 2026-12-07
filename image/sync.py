from contextlib import contextmanager
from contextvars import ContextVar
from django.apps import apps
from django.db import transaction
from django.db.models import Q
from django.db.models.fields.files import FieldFile

from .models import ImageAsset
from .services import S3StorageService

_suppress_signals: ContextVar[bool] = ContextVar("image_suppress_signals", default=False)


@contextmanager
def suppress_image_signals():
    """Temporarily disable automatic post_delete signal cleanup during bulk ops."""
    token = _suppress_signals.set(True)
    try:
        yield
    finally:
        _suppress_signals.reset(token)


def signals_suppressed() -> bool:
    return _suppress_signals.get()


def _field_model_specs():
    """
    (app_label, model_name, field_name, storage_alias, purpose)
    for all FileField / ImageField backed models.
    """
    return [
        ("accounts", "Business", "business_image", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_BUSINESS_IMAGE),
        ("accounts", "Business", "business_logo", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_BUSINESS_LOGO),
        ("accounts", "BusinessSubscription", "carousel_image", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_BUSINESS_CAROUSEL),
        ("accounts", "BusinessCerd", "business_doc", ImageAsset.STORAGE_PRIVATE, ImageAsset.PURPOSE_BUSINESS_DOC),
        ("accounts", "DriverDocument", "file", ImageAsset.STORAGE_PRIVATE, ImageAsset.PURPOSE_DRIVER_DOC),
        ("menu", "TagGroup", "images", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_CATEGORY),
        ("support_center", "SupportTicketAttachment", "file", ImageAsset.STORAGE_PRIVATE, ImageAsset.PURPOSE_SUPPORT_ATTACHMENT),
    ]


def _url_model_specs():
    """
    (app_label, model_name, field_name, storage_alias, purpose)
    for all URLField-backed image models.
    """
    return [
        ("menu", "BaseItem", "image", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_MENU_ITEM),
        ("menu", "MenuItem", "image", ImageAsset.STORAGE_PUBLIC, ImageAsset.PURPOSE_MENU_ITEM),
    ]


def register_asset_for_field(
    instance,
    field_name: str,
    *,
    purpose: str,
    storage_alias: str = ImageAsset.STORAGE_PUBLIC,
    uploaded_by=None,
    business=None,
    content_type: str = "",
    file_size: int = 0,
    width: int | None = None,
    height: int | None = None,
    original_filename: str = "",
) -> ImageAsset | None:
    """Create or update an ImageAsset record for a saved FieldFile or URLField value."""
    val = getattr(instance, field_name, None)
    if not val:
        return None

    if isinstance(val, FieldFile):
        name = getattr(val, "name", "") or ""
        if not name:
            return None
        key = S3StorageService.build_full_key(name, storage_alias)
        url = S3StorageService.build_public_url(key, storage_alias)
        if not file_size:
            try:
                file_size = int(val.size or 0)
            except Exception:
                file_size = 0
        if not original_filename:
            original_filename = name.rsplit("/", 1)[-1][:255]
    elif isinstance(val, str):
        url = val.strip()
        if not url:
            return None
        key = S3StorageService.extract_key_from_url(url, storage_alias=storage_alias)
        if not key:
            return None
    else:
        return None

    entity_type = f"{instance._meta.app_label}.{instance._meta.model_name}"
    entity_id = str(instance.pk) if instance.pk is not None else ""

    defaults = {
        "url": url if storage_alias == ImageAsset.STORAGE_PUBLIC else "",
        "purpose": purpose,
        "status": ImageAsset.STATUS_ACTIVE,
        "content_type": content_type[:100],
        "file_size": int(file_size or 0),
        "width": width,
        "height": height,
        "original_filename": (original_filename or "")[:255],
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_field": field_name,
    }
    if uploaded_by is not None:
        defaults["uploaded_by"] = uploaded_by
    if business is not None:
        defaults["business"] = business

    asset, _ = ImageAsset.objects.update_or_create(
        storage_alias=storage_alias,
        key=key,
        defaults=defaults,
    )
    return asset


def activate_assets_for_urls(
    urls: list[str] | set[str],
    *,
    business=None,
    entity_type: str = "",
    entity_id: str = "",
    entity_field: str = "",
) -> int:
    """Mark matching ImageAssets active when attached to menu/business entities."""
    clean_urls = [u for u in dict.fromkeys(urls) if u]
    if not clean_urls:
        return 0
    keys = [
        S3StorageService.extract_key_from_url(u, storage_alias=ImageAsset.STORAGE_PUBLIC)
        for u in clean_urls
    ]
    keys = [k for k in keys if k]
    qs = ImageAsset.objects.filter(storage_alias=ImageAsset.STORAGE_PUBLIC).filter(
        Q(url__in=clean_urls) | Q(key__in=keys)
    )
    update_kwargs = {"status": ImageAsset.STATUS_ACTIVE}
    if business is not None:
        update_kwargs["business"] = business
    if entity_type:
        update_kwargs["entity_type"] = entity_type
    if entity_id:
        update_kwargs["entity_id"] = entity_id
    if entity_field:
        update_kwargs["entity_field"] = entity_field
    return qs.update(**update_kwargs)


def find_still_referenced_urls(
    urls: list[str] | set[str],
    *,
    exclude_menu_item_ids: list[int] | set[int] | None = None,
    exclude_base_item_ids: list[int] | set[int] | None = None,
) -> set[str]:
    """Return subset of URLs still referenced by any BaseItem or MenuItem."""
    clean_urls = [u for u in dict.fromkeys(urls) if u]
    if not clean_urls:
        return set()

    BaseItem = apps.get_model("menu", "BaseItem")
    MenuItem = apps.get_model("menu", "MenuItem")

    base_qs = BaseItem.objects.filter(image__in=clean_urls)
    if exclude_base_item_ids:
        base_qs = base_qs.exclude(id__in=exclude_base_item_ids)

    item_qs = MenuItem.objects.filter(image__in=clean_urls)
    if exclude_menu_item_ids:
        item_qs = item_qs.exclude(id__in=exclude_menu_item_ids)

    referenced = set(base_qs.values_list("image", flat=True))
    referenced.update(item_qs.values_list("image", flat=True))
    return referenced


def remove_assets_for_keys_or_urls(
    keys_or_urls: list[str] | set[str],
    *,
    storage_alias: str = ImageAsset.STORAGE_PUBLIC,
) -> int:
    """Remove ImageAsset rows matching keys or URLs without cascading back to models."""
    items = [x for x in dict.fromkeys(keys_or_urls) if x]
    if not items:
        return 0
    extracted_keys = [
        S3StorageService.extract_key_from_url(x, storage_alias=storage_alias)
        for x in items
    ]
    all_keys = list({k for k in [*items, *extracted_keys] if k})
    qs = ImageAsset.objects.filter(storage_alias=storage_alias).filter(
        Q(key__in=all_keys) | Q(url__in=items)
    )
    deleted_count, _ = qs.delete()
    return deleted_count


def detach_references_for_assets(assets: list[ImageAsset]) -> None:
    """
    Cascade-clear any model fields referencing the given ImageAssets so no
    broken URLs or dangling FileField paths remain after an ImageAsset is deleted.
    """
    if not assets:
        return

    urls = [a.url for a in assets if a.url]
    rel_keys_by_alias: dict[str, set[str]] = {}
    for asset in assets:
        alias = asset.storage_alias
        bucket = rel_keys_by_alias.setdefault(alias, set())
        if asset.key:
            bucket.add(asset.key)
            bucket.add(S3StorageService.to_relative_key(asset.key, alias))

    public_keys = list(rel_keys_by_alias.get(ImageAsset.STORAGE_PUBLIC, set()))
    private_keys = list(rel_keys_by_alias.get(ImageAsset.STORAGE_PRIVATE, set()))

    if urls:
        for app_label, model_name, field_name, _, _ in _url_model_specs():
            model_cls = apps.get_model(app_label, model_name)
            model_cls.objects.filter(**{f"{field_name}__in": urls}).update(**{field_name: None})

    with suppress_image_signals():
        for app_label, model_name, field_name, alias, _ in _field_model_specs():
            keys = public_keys if alias == ImageAsset.STORAGE_PUBLIC else private_keys
            if not keys:
                continue
            model_cls = apps.get_model(app_label, model_name)
            qs = model_cls.objects.filter(**{f"{field_name}__in": keys})
            if app_label == "support_center" and model_name == "SupportTicketAttachment":
                qs.delete()
            else:
                qs.update(**{field_name: ""})

        # Fallback: check explicit entity_type/entity_id/entity_field pointers
        for asset in assets:
            if not (asset.entity_type and asset.entity_id and asset.entity_field and "." in asset.entity_type):
                continue
            app_label, model_name = asset.entity_type.split(".", 1)
            try:
                model_cls = apps.get_model(app_label, model_name)
            except LookupError:
                continue
            if not hasattr(model_cls, asset.entity_field):
                continue
            qs = model_cls.objects.filter(pk=asset.entity_id)
            if app_label == "support_center" and model_name == "SupportTicketAttachment":
                qs.delete()
            elif app_label == "menu" and model_name in ("BaseItem", "MenuItem") and asset.entity_field == "image":
                qs.filter(image=asset.url).update(image=None) if asset.url else None
            else:
                rel = S3StorageService.to_relative_key(asset.key, asset.storage_alias)
                qs.filter(**{f"{asset.entity_field}__in": [asset.key, rel]}).update(**{asset.entity_field: ""})


def update_references_for_asset_replacement(
    asset: ImageAsset,
    *,
    old_key: str,
    old_url: str,
    new_key: str,
    new_url: str,
) -> None:
    """Propagate a replaced ImageAsset file's new key/URL to all referencing models."""
    if old_url and new_url and old_url != new_url:
        for app_label, model_name, field_name, _, _ in _url_model_specs():
            model_cls = apps.get_model(app_label, model_name)
            model_cls.objects.filter(**{field_name: old_url}).update(**{field_name: new_url})

    old_rel = S3StorageService.to_relative_key(old_key, asset.storage_alias)
    new_rel = S3StorageService.to_relative_key(new_key, asset.storage_alias)
    old_candidates = [k for k in {old_key, old_rel} if k]
    if old_candidates and new_rel:
        for app_label, model_name, field_name, alias, _ in _field_model_specs():
            if alias != asset.storage_alias:
                continue
            model_cls = apps.get_model(app_label, model_name)
            model_cls.objects.filter(**{f"{field_name}__in": old_candidates}).update(**{field_name: new_rel})


def delete_assets_and_storage(assets: list[ImageAsset], *, detach_refs: bool = True) -> int:
    """
    Atomically detach referencing model fields, delete ImageAsset records,
    and schedule R2/S3 object deletion on commit.
    """
    if not assets:
        return 0

    keys_by_alias: dict[str, list[str]] = {}
    asset_ids = []
    for asset in assets:
        asset_ids.append(asset.id)
        if asset.key:
            keys_by_alias.setdefault(asset.storage_alias, []).append(asset.key)

    with transaction.atomic():
        if detach_refs:
            detach_references_for_assets(assets)
        with suppress_image_signals():
            deleted_count, _ = ImageAsset.objects.filter(id__in=asset_ids).delete()
        for alias, keys in keys_by_alias.items():
            S3StorageService.schedule_delete_keys(keys, storage_alias=alias)

    return deleted_count
