from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import override_settings

from accounts.models import Business
from image.mixin import BulkS3ImageManagedMixin, S3ImageManagedMixin
from image.services import BulkS3StorageService, S3StorageService
from image.utils import get_image, validate_uploaded_document, validate_uploaded_image
from image.tests.conftest import make_uploaded_image


class _DummyS3MixinConsumer(S3ImageManagedMixin):
    pass


class _DummyBulkMixinConsumer(BulkS3ImageManagedMixin):
    pass


@pytest.mark.django_db
def test_extract_key_from_url_handles_domains_media_prefix_and_signed_queries(settings):
    domain = settings.PUBLIC_DOMAIN
    assert (
        S3StorageService.extract_key_from_url(
            f"https://{domain}/media/businesses/5/menu/abc.jpg"
        )
        == "media/businesses/5/menu/abc.jpg"
    )
    assert (
        S3StorageService.extract_key_from_url(
            f"https://{domain}/businesses/5/menu/legacy.jpg?X-Amz-Signature=deadbeef"
        )
        == "businesses/5/menu/legacy.jpg"
    )
    assert S3StorageService.extract_key_from_url("") == ""
    assert S3StorageService.extract_key_from_url(None) == ""


@pytest.mark.django_db
def test_extract_key_works_when_custom_domain_is_none(settings):
    # Regression test: previously crashed with AttributeError on settings.AWS_S3_CUSTOM_DOMAIN
    assert not hasattr(settings, "AWS_S3_CUSTOM_DOMAIN")
    assert (
        S3StorageService.extract_key_from_url(
            "https://account.r2.cloudflarestorage.com/my-bucket/private/drivers/docs/a.png?sig=1",
            storage_alias="private",
        )
        == "my-bucket/private/drivers/docs/a.png"
    )


@pytest.mark.django_db
def test_s3_client_delete_and_allowed_prefix_guard(monkeypatch):
    mock_client = MagicMock()
    fake_storage = SimpleNamespace(
        bucket_name="test-bucket",
        location="media",
        custom_domain="cdn.test.local",
        connection=SimpleNamespace(meta=SimpleNamespace(client=mock_client)),
    )
    monkeypatch.setattr(S3StorageService, "get_storage", staticmethod(lambda alias="default": fake_storage))

    # Blocked outside allowed prefix
    blocked = S3StorageService.delete_file_by_url(
        "https://cdn.test.local/media/businesses/99/menu/evil.png",
        allowed_prefix=["media/businesses/1/", "businesses/1/"],
    )
    assert blocked is False
    mock_client.delete_object.assert_not_called()

    # Allowed inside business prefix
    ok = S3StorageService.delete_file_by_url(
        "https://cdn.test.local/media/businesses/1/menu/good.png",
        allowed_prefix=["media/businesses/1/", "businesses/1/"],
    )
    assert ok is True
    mock_client.delete_object.assert_called_once_with(
        Bucket="test-bucket",
        Key="media/businesses/1/menu/good.png",
    )

    # Batch delete
    BulkS3StorageService.batch_delete_urls(
        [
            "https://cdn.test.local/media/businesses/1/menu/a.png",
            "https://cdn.test.local/media/businesses/2/menu/b.png",
        ],
        allowed_prefix=["media/businesses/1/"],
    )
    mock_client.delete_objects.assert_called_once_with(
        Bucket="test-bucket",
        Delete={"Objects": [{"Key": "media/businesses/1/menu/a.png"}], "Quiet": True},
    )


@pytest.mark.django_db
def test_empty_image_field_does_not_crash_mixins_or_get_image():
    biz = Business.objects.create(business_name="Empty Img Biz")
    assert get_image(biz.business_image) is None

    # Previously raised ValueError: The 'business_image' attribute has no file associated with it.
    consumer = _DummyS3MixinConsumer()
    consumer.delete_image_field(biz, "business_image")
    biz.refresh_from_db()
    assert not biz.business_image

    bulk_consumer = _DummyBulkMixinConsumer()
    bulk_consumer.delete_image_field(biz, ["business_image", "business_logo"])


@pytest.mark.django_db(transaction=True)
def test_mixin_deletes_old_file_only_on_commit(in_memory_media_storages):
    pub = in_memory_media_storages["default"]
    biz = Business.objects.create(
        business_name="Commit Test Biz",
        business_image=make_uploaded_image("first.png"),
    )
    first_name = biz.business_image.name
    assert pub.exists(first_name)

    consumer = _DummyS3MixinConsumer()

    # Rollback must NOT delete the existing image
    try:
        with transaction.atomic():
            consumer.update_image_field(biz, "business_image", make_uploaded_image("second.png"))
            raise RuntimeError("force rollback")
    except RuntimeError:
        pass
    assert pub.exists(first_name)

    # Commit MUST delete the old image
    biz.refresh_from_db()
    with transaction.atomic():
        consumer.update_image_field(biz, "business_image", make_uploaded_image("third.png"))

    assert not pub.exists(first_name)
    biz.refresh_from_db()
    assert pub.exists(biz.business_image.name)


def test_validate_uploaded_image_and_document():
    valid = make_uploaded_image("ok.png", size=(32, 16))
    w, h = validate_uploaded_image(valid)
    assert (w, h) == (32, 16)

    spoofed = SimpleUploadedFile("fake.png", b"not-a-real-image", content_type="image/png")
    with pytest.raises(ValueError, match="Invalid or corrupted image"):
        validate_uploaded_image(spoofed)

    wrong_mime = SimpleUploadedFile("doc.txt", b"hello", content_type="text/plain")
    with pytest.raises(ValueError, match="Only JPEG, PNG, and WEBP"):
        validate_uploaded_image(wrong_mime)

    with override_settings(IMAGE_MAX_SIZE_BYTES=10):
        with pytest.raises(ValueError, match="cannot exceed"):
            validate_uploaded_image(make_uploaded_image("big.png"))

    valid_pdf = SimpleUploadedFile("cac.pdf", b"%PDF-1.4\n...", content_type="application/pdf")
    assert validate_uploaded_document(valid_pdf) == (None, None)

    fake_pdf = SimpleUploadedFile("cac.pdf", b"notpdf", content_type="application/pdf")
    with pytest.raises(ValueError, match="Invalid or corrupted PDF"):
        validate_uploaded_document(fake_pdf)
