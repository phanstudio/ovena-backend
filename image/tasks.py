from datetime import timedelta
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from support_center.models import SupportTicketAttachment

from .models import ImageAsset
from .services import S3StorageService
from .sync import (
    delete_assets_and_storage,
    remove_assets_for_keys_or_urls,
    suppress_image_signals,
)


@shared_task
def cleanup_stale_pending_uploads(older_than_hours: int | None = None) -> dict:
    """
    Purge ImageAssets stuck in 'pending' status past retention window,
    deleting any uploaded storage objects and detaching any stray refs.
    """
    hours = (
        older_than_hours
        if older_than_hours is not None
        else getattr(settings, "IMAGE_ORPHAN_RETENTION_HOURS", 24)
    )
    cutoff = timezone.now() - timedelta(hours=hours)
    stale_assets = list(
        ImageAsset.objects.filter(
            status__in=[ImageAsset.STATUS_PENDING, ImageAsset.STATUS_ORPHANED],
            created_at__lt=cutoff,
        )
    )
    total_bytes = sum(int(a.file_size or 0) for a in stale_assets)
    deleted_count = delete_assets_and_storage(stale_assets, detach_refs=True)
    return {
        "deleted_count": deleted_count,
        "reclaimed_bytes": total_bytes,
    }


@shared_task
def purge_expired_support_attachments(retention_days: int | None = None) -> dict:
    """
    Delete SupportTicketAttachment files older than retention_days (default 180 / 6 months)
    along with their ImageAsset records and S3/R2 objects.
    """
    days = (
        retention_days
        if retention_days is not None
        else getattr(settings, "SUPPORT_ATTACHMENT_RETENTION_DAYS", 180)
    )
    cutoff = timezone.now() - timedelta(days=days)
    expired = list(SupportTicketAttachment.objects.filter(created_at__lt=cutoff))
    if not expired:
        return {"deleted_count": 0, "reclaimed_bytes": 0}

    keys = []
    total_bytes = 0
    ids = []
    for att in expired:
        ids.append(att.id)
        total_bytes += int(att.file_size or 0)
        name = getattr(att.file, "name", "") or ""
        if name:
            keys.append(S3StorageService.build_full_key(name, ImageAsset.STORAGE_PRIVATE))

    with transaction.atomic():
        if keys:
            remove_assets_for_keys_or_urls(keys, storage_alias=ImageAsset.STORAGE_PRIVATE)
        with suppress_image_signals():
            deleted_count, _ = SupportTicketAttachment.objects.filter(id__in=ids).delete()
        if keys:
            S3StorageService.schedule_delete_keys(keys, storage_alias=ImageAsset.STORAGE_PRIVATE)

    return {
        "deleted_count": deleted_count,
        "reclaimed_bytes": total_bytes,
    }
