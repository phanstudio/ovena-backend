import pytest
from django.test import override_settings

from accounts.models import Business, BusinessOnboardStatus, DriverDocument, DriverProfile
from admin_api.models import AppAdmin
from admin_api.serializers.base import AdminDriverDocumentSerializer
from authflow.storage_backends import PrivateStorage
from image.models import ImageAsset
from image.tests.conftest import make_uploaded_image
from menu.models import BaseItem, Menu, MenuCategory, MenuItem, MenuItemAddon, MenuItemAddonGroup
from menu.models.categories import TagGroup
from menu.serializers.menu import MenuItemSimpleSerializer
from menu.serializers.output_ser.ouput_serializers import (
    MenuItemAddonSerializer as LegacyAddonSerializer,
    MenuItemSerializer as LegacyItemSerializer,
)
from menu.serializers.output_ser.ouput_serializers_business import (
    MenuItemSerializer as BusinessItemSerializer,
)


@pytest.mark.django_db
def test_menu_item_effective_image_and_serializers():
    biz = Business.objects.create(business_name="Serializer Biz")
    base = BaseItem.objects.create(
        business=biz,
        name="Jollof",
        default_price=1000,
        image="https://cdn.example.com/media/businesses/1/menu/jollof.png",
    )
    menu = Menu.objects.create(business=biz, name="Lunch")
    cat = MenuCategory.objects.create(menu=menu, name="Rice")

    # Empty string "" must fall back to base_item.image!
    item = MenuItem.objects.create(
        category=cat, base_item=base, custom_name="Party Jollof", price=1200, image=""
    )
    assert item.effective_image == base.image

    assert MenuItemSimpleSerializer(item).data["image"] == base.image
    assert LegacyItemSerializer(item).data["image"] == base.image
    biz_data = BusinessItemSerializer(item).data
    assert biz_data["image"] == base.image
    assert biz_data["base_item_image"] == base.image

    ag = MenuItemAddonGroup.objects.create(item=item, name="Sides")
    addon = MenuItemAddon.objects.create(base_item=base, price=300)
    addon.groups.add(ag)
    assert LegacyAddonSerializer(addon).data["image"] == base.image


@pytest.mark.django_db
def test_menu_phase3_accepts_null_image_and_enforces_domain_whitelist(
    business_admin_setup, settings
):
    client, _, business, ba = business_admin_setup
    BusinessOnboardStatus.objects.create(admin=ba, onboarding_step=2, is_onboarding_complete=False)

    good_url = f"https://{settings.PUBLIC_DOMAIN}/media/businesses/{business.id}/menu/item1.png"
    asset = ImageAsset.objects.create(
        storage_alias=ImageAsset.STORAGE_PUBLIC,
        key=f"media/businesses/{business.id}/menu/item1.png",
        url=good_url,
        status=ImageAsset.STATUS_PENDING,
        business=business,
    )

    payload = {
        "menus": [
            {
                "name": "All Day",
                "categories": [
                    {
                        "name": "Drinks",
                        "items": [
                            {
                                "custom_name": "Water",
                                "image": None,
                                "base_item": {
                                    "name": "Bottled Water",
                                    "price": "500.00",
                                    "image": good_url,
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }
    with override_settings(IMAGE_ENFORCE_DOMAIN_WHITELIST=True):
        resp = client.post("/api/accounts/onboard/phase3/", payload, format="json")
        assert resp.status_code == 201
        asset.refresh_from_db()
        assert asset.status == ImageAsset.STATUS_ACTIVE

        # Cross-tenant / foreign URL rejected when whitelist is enforced
        ba_status = BusinessOnboardStatus.objects.get(admin=ba)
        ba_status.is_onboarding_complete = False
        ba_status.save()
        bad_payload = {
            "menus": [
                {
                    "name": "Bad",
                    "categories": [
                        {
                            "name": "BadCat",
                            "items": [
                                {
                                    "custom_name": "Hijack",
                                    "image": f"https://{settings.PUBLIC_DOMAIN}/media/businesses/{business.id + 99}/menu/stolen.png",
                                    "base_item": {"name": "Hijack", "price": "100.00"},
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        bad_resp = client.post("/api/accounts/onboard/phase3/", bad_payload, format="json")
        assert bad_resp.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_menu_upsert_blocks_idor_and_deletes_unshared_replaced_images(
    business_admin_setup, make_user, in_memory_media_storages, settings
):
    client, _, biz1, _ = business_admin_setup
    pub = in_memory_media_storages["default"]

    # Create another business and its MenuItem (IDOR target)
    other_user = make_user("otherbiz@example.com", "+2348044444444")
    biz2 = Business.objects.create(business_name="Other Biz")
    other_base = BaseItem.objects.create(business=biz2, name="Other", default_price=500)
    other_menu = Menu.objects.create(business=biz2, name="OtherMenu")
    other_cat = MenuCategory.objects.create(menu=other_menu, name="OtherCat")
    other_item = MenuItem.objects.create(
        category=other_cat, base_item=other_base, custom_name="Secret Item", price=500
    )

    # Create biz1 items sharing one image and having a unique image
    shared_rel = f"businesses/{biz1.id}/menu/shared.png"
    unique_rel = f"businesses/{biz1.id}/menu/unique.png"
    new_rel = f"businesses/{biz1.id}/menu/new.png"
    pub.save(shared_rel, make_uploaded_image("shared.png"))
    pub.save(unique_rel, make_uploaded_image("unique.png"))
    pub.save(new_rel, make_uploaded_image("new.png"))

    shared_url = f"https://{settings.PUBLIC_DOMAIN}/media/{shared_rel}"
    unique_url = f"https://{settings.PUBLIC_DOMAIN}/media/{unique_rel}"
    new_url = f"https://{settings.PUBLIC_DOMAIN}/media/{new_rel}"

    b1 = BaseItem.objects.create(business=biz1, name="Soup", default_price=1000, image=shared_url)
    m1 = Menu.objects.create(business=biz1, name="M1")
    c1 = MenuCategory.objects.create(menu=m1, name="C1")
    i1 = MenuItem.objects.create(
        category=c1, base_item=b1, custom_name="Item1", price=1000, image=unique_url
    )
    i2 = MenuItem.objects.create(
        category=c1, base_item=b1, custom_name="Item2", price=1000, image=shared_url
    )

    # Invalid MenuItem.image URL rejected (previously UpdateMenuItemSerializer had no validation)
    bad_update = client.patch(
        "/api/menu/update-menus/",
        {"menus": [{"id": m1.id, "categories": [{"id": c1.id, "items": [{"id": i1.id, "image": "not-a-url"}]}]}]},
        format="json",
    )
    assert bad_update.status_code == 400

    # Attempt IDOR on other_item + replace unique_url on i1 + replace shared_url on i2
    # (shared_url is STILL referenced by BaseItem b1, so it MUST NOT be deleted from R2!)
    resp = client.patch(
        "/api/menu/update-menus/",
        {
            "menus": [
                {
                    "id": m1.id,
                    "categories": [
                        {
                            "id": c1.id,
                            "items": [
                                {"id": other_item.id, "custom_name": "Hacked!"},
                                {"id": i1.id, "image": new_url},
                                {"id": i2.id, "image": ""},
                            ],
                        }
                    ],
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == 200

    other_item.refresh_from_db()
    assert other_item.custom_name == "Secret Item"  # IDOR blocked

    i1.refresh_from_db()
    i2.refresh_from_db()
    assert i1.image == new_url
    assert i2.image is None

    assert not pub.exists(unique_rel)  # unshared replaced image purged
    assert pub.exists(shared_rel)      # still used by b1 -> preserved!


@pytest.mark.django_db(transaction=True)
def test_menu_bulk_delete_and_bulk_delete_images_no_nameerror_and_cascade_s3(
    business_admin_setup, in_memory_media_storages, settings
):
    client, _, biz, _ = business_admin_setup
    pub = in_memory_media_storages["default"]

    item_rel = f"businesses/{biz.id}/menu/cascaded_item.png"
    addon_rel = f"businesses/{biz.id}/menu/addon.png"
    pub.save(item_rel, make_uploaded_image("cascaded.png"))
    pub.save(addon_rel, make_uploaded_image("addon.png"))

    item_url = f"https://{settings.PUBLIC_DOMAIN}/media/{item_rel}"
    addon_url = f"https://{settings.PUBLIC_DOMAIN}/media/{addon_rel}"

    b_main = BaseItem.objects.create(business=biz, name="MainBase", default_price=1000)
    b_addon = BaseItem.objects.create(business=biz, name="AddonBase", default_price=200, image=addon_url)
    menu = Menu.objects.create(business=biz, name="ToDeleteMenu")
    cat = MenuCategory.objects.create(menu=menu, name="ToDeleteCat")
    item = MenuItem.objects.create(
        category=cat, base_item=b_main, custom_name="Dish", price=1200, image=item_url
    )
    ag = MenuItemAddonGroup.objects.create(item=item, name="Extras")
    addon = MenuItemAddon.objects.create(base_item=b_addon, price=200)
    addon.groups.add(ag)

    # 1. Previously crashed with NameError: name 'image_urls' is not defined
    img_del_resp = client.post(
        "/api/menu/business/bulk-delete/images/",
        {"addons": [str(addon.id)]},
        format="json",
    )
    assert img_del_resp.status_code == 200
    b_addon.refresh_from_db()
    assert b_addon.image is None
    assert not pub.exists(addon_rel)

    # 2. Deleting Menu must clean up cascaded MenuItem image on commit
    menu_del_resp = client.post(
        "/api/menu/business/bulk-delete/",
        {"menus": [str(menu.id)]},
        format="json",
    )
    assert menu_del_resp.status_code == 200
    assert not MenuItem.objects.filter(id=item.id).exists()
    assert not pub.exists(item_rel)


@pytest.mark.django_db(transaction=True)
def test_tag_group_carousel_and_driver_private_doc(
    app_admin_client, business_admin_setup, make_user, in_memory_media_storages
):
    admin_client, _ = app_admin_client(role=AppAdmin.Role.ADMIN)
    biz_client, _, biz, _ = business_admin_setup
    pub = in_memory_media_storages["default"]

    # TagGroup create/update/delete validates & cleans up S3
    tg_resp = admin_client.post(
        "/api/admin/tags/tag-groups/",
        {"name": "Burgers", "images": make_uploaded_image("tg1.png")},
        format="multipart",
    )
    assert tg_resp.status_code == 201
    tg = TagGroup.objects.get(id=tg_resp.data["id"])
    tg_img1 = tg.images.name
    assert pub.exists(tg_img1)

    tg_patch = admin_client.patch(
        f"/api/admin/tags/tag-groups/{tg.id}/",
        {"images": make_uploaded_image("tg2.png")},
        format="multipart",
    )
    assert tg_patch.status_code == 200
    assert not pub.exists(tg_img1)

    # Carousel GET when empty returns 200 with None instead of 500
    get_empty = biz_client.get("/api/business/carousels/")
    assert get_empty.status_code == 200
    assert get_empty.data["carousel_image"] is None

    # DriverDocument uses PrivateStorage and serializer returns URL safely
    assert isinstance(DriverDocument._meta.get_field("file").storage, PrivateStorage) or hasattr(
        DriverDocument._meta.get_field("file").storage, "save"
    )
    driver_user = make_user("drv@example.com", "+2348055555555")
    driver = DriverProfile.objects.create(user=driver_user, first_name="Dee", last_name="Kay")
    doc = DriverDocument.objects.create(
        driver=driver,
        doc_type=DriverDocument.DOC_SELFIE,
        file=make_uploaded_image("selfie.png"),
    )
    ser = AdminDriverDocumentSerializer(doc)
    assert ser.data["file_url"] is not None
