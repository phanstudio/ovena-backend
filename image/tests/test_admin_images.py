import pytest

from accounts.models import Business, BusinessSubscription
from admin_api.models import AppAdmin
from image.models import ImageAsset
from image.tests.conftest import make_uploaded_image


@pytest.mark.django_db(transaction=True)
def test_admin_image_management_crud_stats_bulk_and_cleanup(
    app_admin_client, in_memory_media_storages
):
    admin_client, admin_user = app_admin_client(role=AppAdmin.Role.ADMIN)
    pub = in_memory_media_storages["default"]
    priv = in_memory_media_storages["private"]
    biz = Business.objects.create(business_name="Admin Target Biz")

    # 1. Admin upload (public)
    up_pub = admin_client.post(
        "/api/admin/images/",
        {
            "file": make_uploaded_image("cat.png", size=(50, 50)),
            "purpose": ImageAsset.PURPOSE_CATEGORY,
            "business_id": biz.id,
        },
        format="multipart",
    )
    assert up_pub.status_code == 201
    pub_id = up_pub.data["id"]
    assert up_pub.data["business_name"] == "Admin Target Biz"
    assert up_pub.data["signed_url"] is None

    # 2. Admin upload (private -> signed_url returned)
    up_priv = admin_client.post(
        "/api/admin/images/",
        {
            "file": make_uploaded_image("kyc.png"),
            "purpose": ImageAsset.PURPOSE_DRIVER_DOC,
            "storage_alias": ImageAsset.STORAGE_PRIVATE,
        },
        format="multipart",
    )
    assert up_priv.status_code == 201
    priv_id = up_priv.data["id"]
    assert up_priv.data["url"] == ""
    assert up_priv.data["signed_url"] is not None
    assert priv.exists(up_priv.data["key"].removeprefix("private/"))

    # 3. List + filter
    list_resp = admin_client.get(f"/api/admin/images/?business_id={biz.id}")
    assert list_resp.status_code == 200
    assert list_resp.data["count"] == 1

    # 4. Stats
    stats_resp = admin_client.get("/api/admin/images/stats/")
    assert stats_resp.status_code == 200
    assert stats_resp.data["total_count"] == 2
    assert stats_resp.data["total_bytes"] > 0

    # 5. Patch replace file
    old_pub_rel = up_pub.data["key"].removeprefix("media/")
    patch_resp = admin_client.patch(
        f"/api/admin/images/{pub_id}/",
        {"file": make_uploaded_image("cat_v2.png", size=(80, 80))},
        format="multipart",
    )
    assert patch_resp.status_code == 200
    assert not pub.exists(old_pub_rel)
    assert patch_resp.data["width"] == 80

    # 6. Bulk delete
    bulk_resp = admin_client.post(
        "/api/admin/images/bulk-delete/",
        {"asset_ids": [pub_id, priv_id]},
        format="json",
    )
    assert bulk_resp.status_code == 200
    assert bulk_resp.data["deleted_count"] == 2
    assert ImageAsset.objects.count() == 0

    # 7. Cleanup orphans endpoint
    ImageAsset.objects.create(
        storage_alias=ImageAsset.STORAGE_PUBLIC,
        key="media/uploads/orphan.png",
        url="https://example.com/media/uploads/orphan.png",
        status=ImageAsset.STATUS_PENDING,
    )
    cleanup_resp = admin_client.post(
        "/api/admin/images/cleanup-orphans/",
        {"older_than_hours": 0},
        format="json",
    )
    assert cleanup_resp.status_code == 200
    assert cleanup_resp.data["deleted_count"] == 1


@pytest.mark.django_db
def test_admin_image_role_guards(app_admin_client):
    support_client, _ = app_admin_client(
        role=AppAdmin.Role.SUPPORT,
        email="support@example.com",
        phone="+2348033333333",
    )
    asset = ImageAsset.objects.create(
        storage_alias=ImageAsset.STORAGE_PUBLIC,
        key="media/admin/sample.png",
        url="https://example.com/media/admin/sample.png",
    )

    # Support can read/list/stats
    assert support_client.get("/api/admin/images/").status_code == 200
    assert support_client.get(f"/api/admin/images/{asset.id}/").status_code == 200
    assert support_client.get("/api/admin/images/stats/").status_code == 200

    # Support gets 403 on write/delete/cleanup
    assert (
        support_client.post(
            "/api/admin/images/",
            {"file": make_uploaded_image("denied.png")},
            format="multipart",
        ).status_code
        == 403
    )
    assert support_client.delete(f"/api/admin/images/{asset.id}/").status_code == 403
    assert (
        support_client.post(
            "/api/admin/images/bulk-delete/",
            {"asset_ids": [str(asset.id)]},
            format="json",
        ).status_code
        == 403
    )
    assert (
        support_client.post(
            "/api/admin/images/cleanup-orphans/",
            {"older_than_hours": 0},
            format="json",
        ).status_code
        == 403
    )


@pytest.mark.django_db(transaction=True)
def test_admin_business_images_moderation(app_admin_client, in_memory_media_storages):
    admin_client, _ = app_admin_client(role=AppAdmin.Role.OPERATIONS)
    pub = in_memory_media_storages["default"]
    biz = Business.objects.create(business_name="Moderation Biz")

    resp = admin_client.patch(
        f"/api/admin/employees/businesses/{biz.id}/images/",
        {
            "business_image": make_uploaded_image("store.png"),
            "business_logo": make_uploaded_image("logo.png"),
            "carousel_image": make_uploaded_image("carousel.png"),
        },
        format="multipart",
    )
    assert resp.status_code == 200
    biz.refresh_from_db()
    sub = BusinessSubscription.objects.get(business=biz)
    old_logo = biz.business_logo.name
    old_carousel = sub.carousel_image.name
    assert pub.exists(old_logo)
    assert pub.exists(old_carousel)

    del_resp = admin_client.delete(
        f"/api/admin/employees/businesses/{biz.id}/images/",
        {"fields": ["business_logo", "carousel_image"]},
        format="json",
    )
    assert del_resp.status_code == 200
    biz.refresh_from_db()
    sub.refresh_from_db()
    assert not biz.business_logo
    assert not sub.carousel_image
    assert not pub.exists(old_logo)
    assert not pub.exists(old_carousel)
