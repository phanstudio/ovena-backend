from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Business, DriverDocument, DriverProfile
from image.models import ImageAsset
from image.sync import register_asset_for_field
from image.tasks import cleanup_stale_pending_uploads, purge_expired_support_attachments
from image.tests.conftest import make_uploaded_image
from menu.models import BaseItem, Menu, MenuCategory, MenuItem
from support_center.models import SupportTicket, SupportTicketAttachment, SupportTicketMessage


@pytest.mark.django_db(transaction=True)
def test_image_crud_direct_upload_replace_and_cascade_delete(
    business_admin_setup, in_memory_media_storages
):
    client, user, business, _ = business_admin_setup
    pub = in_memory_media_storages["default"]

    # 1. CREATE (direct multipart upload)
    resp = client.post(
        "/api/images/",
        {
            "file": make_uploaded_image("burger.png", size=(40, 30)),
            "purpose": ImageAsset.PURPOSE_MENU_ITEM,
        },
        format="multipart",
    )
    assert resp.status_code == 201
    asset_id = resp.data["id"]
    first_key = resp.data["key"]
    first_url = resp.data["url"]
    assert first_key.startswith(f"media/businesses/{business.id}/menu_item/")
    assert resp.data["width"] == 40 and resp.data["height"] == 30

    rel_first = first_key.removeprefix("media/")
    assert pub.exists(rel_first)

    # Link a BaseItem and MenuItem to this URL (simulate menu registration)
    base = BaseItem.objects.create(
        business=business, name="Burger", default_price=1500, image=first_url
    )
    menu = Menu.objects.create(business=business, name="Main")
    cat = MenuCategory.objects.create(menu=menu, name="Mains")
    item = MenuItem.objects.create(
        category=cat, base_item=base, custom_name="Cheese Burger", price=1800, image=first_url
    )

    # 2. LIST & RETRIEVE (scoped to caller/business)
    list_resp = client.get("/api/images/?purpose=menu_item")
    assert list_resp.status_code == 200
    assert list_resp.data["count"] == 1

    detail_resp = client.get(f"/api/images/{asset_id}/")
    assert detail_resp.status_code == 200
    assert detail_resp.data["id"] == asset_id

    # Another unrelated user cannot access this asset
    other_client = APIClient()
    from accounts.models import User

    other_user = User.objects.create_user(
        email="other@example.com", phone_number="+2348099900011", password="Password123!"
    )
    other_client.force_authenticate(user=other_user)
    assert other_client.get(f"/api/images/{asset_id}/").status_code == 404

    # 3. PATCH (replace file -> updates BaseItem & MenuItem URLs + deletes old file on commit)
    patch_resp = client.patch(
        f"/api/images/{asset_id}/",
        {"file": make_uploaded_image("burger_v2.png", size=(64, 64))},
        format="multipart",
    )
    assert patch_resp.status_code == 200
    second_key = patch_resp.data["key"]
    second_url = patch_resp.data["url"]
    assert second_key != first_key
    assert not pub.exists(rel_first)
    assert pub.exists(second_key.removeprefix("media/"))

    base.refresh_from_db()
    item.refresh_from_db()
    assert base.image == second_url
    assert item.image == second_url

    # 4. DELETE (cascade-clears BaseItem.image & MenuItem.image so no dead URL remains!)
    del_resp = client.delete(f"/api/images/{asset_id}/")
    assert del_resp.status_code == 204
    assert not ImageAsset.objects.filter(id=asset_id).exists()
    assert not pub.exists(second_key.removeprefix("media/"))

    base.refresh_from_db()
    item.refresh_from_db()
    assert base.image is None
    assert item.image is None


@pytest.mark.django_db(transaction=True)
def test_presign_under_media_and_confirm_flow(business_admin_setup, in_memory_media_storages):
    client, _, business, _ = business_admin_setup
    pub = in_memory_media_storages["default"]

    # Presign requires auth
    anon = APIClient()
    assert anon.post("/api/images/presign/", {"files": []}, format="json").status_code == 401

    presign_resp = client.post(
        "/api/images/presign/",
        {
            "files": [
                {"ref_id": "img1", "content_type": "image/png", "file_size": 1234},
            ]
        },
        format="json",
    )
    assert presign_resp.status_code == 200
    entry = presign_resp.data["urls"][0]
    assert entry["key"].startswith(f"media/businesses/{business.id}/uploads/")
    assert "/media/businesses/" in entry["public_url"]

    asset = ImageAsset.objects.get(id=entry["asset_id"])
    assert asset.status == ImageAsset.STATUS_PENDING

    # Confirm before object exists fails cleanly
    fail_confirm = client.post(
        "/api/images/confirm/", {"asset_ids": [str(asset.id)]}, format="json"
    )
    assert fail_confirm.status_code == 400

    # Simulate client PUT to storage, then confirm
    pub.save(entry["key"].removeprefix("media/"), make_uploaded_image("uploaded.png"))
    ok_confirm = client.post(
        "/api/images/confirm/", {"asset_ids": [str(asset.id)]}, format="json"
    )
    assert ok_confirm.status_code == 200
    asset.refresh_from_db()
    assert asset.status == ImageAsset.STATUS_ACTIVE


@pytest.mark.django_db(transaction=True)
def test_reverse_cascade_model_delete_removes_image_asset_and_file(
    make_user, in_memory_media_storages
):
    pub = in_memory_media_storages["default"]
    biz = Business.objects.create(
        business_name="Cascade Biz",
        business_image=make_uploaded_image("biz.png"),
    )
    asset = register_asset_for_field(
        biz, "business_image", purpose=ImageAsset.PURPOSE_BUSINESS_IMAGE, business=biz
    )
    assert asset is not None
    file_name = biz.business_image.name
    assert pub.exists(file_name)

    biz.delete()
    assert not ImageAsset.objects.filter(id=asset.id).exists()
    assert not pub.exists(file_name)


@pytest.mark.django_db(transaction=True)
def test_celery_cleanup_stale_pending_and_expired_support_attachments(
    make_user, in_memory_media_storages
):
    pub = in_memory_media_storages["default"]

    # 1. Stale pending ImageAsset
    stale_key = "media/uploads/stale.png"
    pub.save("uploads/stale.png", make_uploaded_image("stale.png"))
    stale = ImageAsset.objects.create(
        storage_alias=ImageAsset.STORAGE_PUBLIC,
        key=stale_key,
        url="https://example.com/media/uploads/stale.png",
        status=ImageAsset.STATUS_PENDING,
        file_size=500,
    )
    ImageAsset.objects.filter(id=stale.id).update(
        created_at=timezone.now() - timedelta(hours=48)
    )
    fresh = ImageAsset.objects.create(
        storage_alias=ImageAsset.STORAGE_PUBLIC,
        key="media/uploads/fresh.png",
        url="https://example.com/media/uploads/fresh.png",
        status=ImageAsset.STATUS_PENDING,
        file_size=500,
    )

    res = cleanup_stale_pending_uploads(older_than_hours=24)
    assert res["deleted_count"] == 1
    assert not ImageAsset.objects.filter(id=stale.id).exists()
    assert ImageAsset.objects.filter(id=fresh.id).exists()
    assert not pub.exists("uploads/stale.png")

    # 2. Expired SupportTicketAttachment (older than 180 days)
    user = make_user("cust@example.com", "+2348077777777")
    ticket = SupportTicket.objects.create(
        owner=user, owner_role="customer", subject="Help", category="general"
    )
    msg = SupportTicketMessage.objects.create(
        ticket=ticket, sender=user, sender_type="customer", message="See image"
    )
    old_att = SupportTicketAttachment.objects.create(
        message=msg,
        file=make_uploaded_image("old_ticket.png"),
        original_filename="old_ticket.png",
        content_type="image/png",
        file_size=321,
        uploaded_by=user,
    )
    old_asset = register_asset_for_field(
        old_att, "file", purpose=ImageAsset.PURPOSE_SUPPORT_ATTACHMENT, uploaded_by=user
    )
    SupportTicketAttachment.objects.filter(id=old_att.id).update(
        created_at=timezone.now() - timedelta(days=200)
    )
    old_name = old_att.file.name

    recent_att = SupportTicketAttachment.objects.create(
        message=msg,
        file=make_uploaded_image("recent_ticket.png"),
        original_filename="recent_ticket.png",
        content_type="image/png",
        file_size=123,
        uploaded_by=user,
    )

    purge_res = purge_expired_support_attachments(retention_days=180)
    assert purge_res["deleted_count"] == 1
    assert not SupportTicketAttachment.objects.filter(id=old_att.id).exists()
    assert not ImageAsset.objects.filter(id=old_asset.id).exists()
    assert not pub.exists(old_name)
    assert SupportTicketAttachment.objects.filter(id=recent_att.id).exists()
