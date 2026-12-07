import io
import pytest
from PIL import Image
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from accounts.models import (
    Business,
    BusinessAdmin,
    BusinessCerd,
    BusinessSubscription,
    DriverDocument,
    User,
)
from admin_api.models import AppAdmin
from menu.models.categories import TagGroup
from support_center.models import SupportTicketAttachment


def make_image_bytes(fmt="PNG", size=(24, 24), color=(255, 0, 0)):
    buf = io.BytesIO()
    img = Image.new("RGB", size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def make_uploaded_image(
    name="test.png",
    fmt="PNG",
    content_type="image/png",
    size=(24, 24),
    color=(255, 0, 0),
):
    return SimpleUploadedFile(name, make_image_bytes(fmt=fmt, size=size, color=color), content_type=content_type)


@pytest.fixture(autouse=True)
def in_memory_media_storages(settings):
    """
    Swap both settings.STORAGES and already-bound Model Field storages to
    InMemoryStorage so no test ever makes real network calls to Cloudflare R2.
    """
    settings.STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
            "OPTIONS": {"base_url": f"https://{settings.PUBLIC_DOMAIN}/media/"},
        },
        "private": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
            "OPTIONS": {"base_url": "/private/"},
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }

    pub_storage = storages["default"]
    priv_storage = storages["private"]

    field_bindings = [
        (Business._meta.get_field("business_image"), pub_storage),
        (Business._meta.get_field("business_logo"), pub_storage),
        (BusinessSubscription._meta.get_field("carousel_image"), pub_storage),
        (TagGroup._meta.get_field("images"), pub_storage),
        (SupportTicketAttachment._meta.get_field("file"), priv_storage),
        (BusinessCerd._meta.get_field("business_doc"), priv_storage),
        (DriverDocument._meta.get_field("file"), priv_storage),
    ]
    originals = [(f, f.storage) for f, _ in field_bindings]
    for f, st in field_bindings:
        f.storage = st

    yield {"default": pub_storage, "private": priv_storage}

    for f, orig in originals:
        f.storage = orig


@pytest.fixture
def make_user(db):
    def _make(email, phone, password="Password123!", is_staff=False):
        return User.objects.create_user(
            email=email,
            phone_number=phone,
            password=password,
            is_staff=is_staff,
        )
    return _make


@pytest.fixture
def business_admin_setup(make_user):
    user = make_user("badmin@example.com", "+2348011111111")
    business = Business.objects.create(
        business_name="Test Kitchen",
        email="kitchen@example.com",
        phone_number="+2348011111112",
    )
    ba = BusinessAdmin.objects.create(user=user, business=business, name="Biz Admin")
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user, business, ba


@pytest.fixture
def app_admin_client(make_user):
    def _make(role=AppAdmin.Role.ADMIN, email="admin@example.com", phone="+2348022222222"):
        user = make_user(email, phone, is_staff=True)
        AppAdmin.objects.create(user=user, name=f"Admin-{role}", role=role)
        client = APIClient()
        login_resp = client.post(
            "/api/admin/login/",
            {"phone_number": phone, "password": "Password123!"},
            format="json",
        )
        token = login_resp.data["access"]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client, user
    return _make
