from urllib.parse import urlparse
from django.conf import settings
from django.db.models.fields.files import FieldFile, ImageFieldFile
from PIL import Image, UnidentifiedImageError


ALLOWED_IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

ALLOWED_DOC_TYPES = {
    **ALLOWED_IMAGE_TYPES,
    "application/pdf": "pdf",
}


def get_image(image):
    """Safely extract a URL string from an ImageFieldFile, FieldFile, str, or None."""
    if isinstance(image, (ImageFieldFile, FieldFile)):
        if not image or not getattr(image, "name", None):
            return None
        try:
            return image.url
        except ValueError:
            return None

    if isinstance(image, str):
        return image or None

    return image


def validate_uploaded_image(
    file,
    *,
    max_size_bytes: int | None = None,
    allowed_types: dict[str, str] | set[str] | None = None,
) -> tuple[int, int]:
    """
    Validate content type, size, and real image structure via Pillow.
    Returns (width, height) and rewinds the file pointer.
    """
    if file is None:
        raise ValueError("No image file provided.")

    allowed = set(allowed_types or ALLOWED_IMAGE_TYPES)
    content_type = getattr(file, "content_type", "") or ""
    if content_type not in allowed:
        raise ValueError("Only JPEG, PNG, and WEBP images are allowed.")

    limit = max_size_bytes or getattr(settings, "IMAGE_MAX_SIZE_BYTES", 5 * 1024 * 1024)
    size = getattr(file, "size", None)
    if size is None or size <= 0:
        raise ValueError("Uploaded image file is empty.")
    if size > limit:
        raise ValueError(f"Image size cannot exceed {limit // (1024 * 1024)}MB.")

    try:
        file.seek(0)
        img = Image.open(file)
        img.verify()
        file.seek(0)
        img_for_size = Image.open(file)
        width, height = img_for_size.size
        file.seek(0)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        try:
            file.seek(0)
        except Exception:
            pass
        raise ValueError("Invalid or corrupted image.") from exc

    return width, height


def validate_uploaded_document(
    file,
    *,
    max_size_bytes: int | None = None,
) -> tuple[int | None, int | None]:
    """
    Validate uploaded KYC/business documents (JPEG, PNG, WEBP, or PDF).
    Returns (width, height) for images or (None, None) for PDFs.
    """
    if file is None:
        raise ValueError("No document file provided.")

    content_type = getattr(file, "content_type", "") or ""
    if content_type not in ALLOWED_DOC_TYPES:
        raise ValueError("Only JPEG, PNG, WEBP, or PDF files are allowed.")

    limit = max_size_bytes or getattr(settings, "IMAGE_MAX_SIZE_BYTES", 5 * 1024 * 1024)
    size = getattr(file, "size", None)
    if size is None or size <= 0:
        raise ValueError("Uploaded document file is empty.")
    if size > limit:
        raise ValueError(f"Document size cannot exceed {limit // (1024 * 1024)}MB.")

    if content_type == "application/pdf":
        file.seek(0)
        header = file.read(5)
        file.seek(0)
        if header != b"%PDF-":
            raise ValueError("Invalid or corrupted PDF document.")
        return None, None

    return validate_uploaded_image(file, max_size_bytes=limit)


def _allowed_public_hosts() -> set[str]:
    hosts = set()
    for attr in ("PUBLIC_DOMAIN", "CLOUD_PUBLIC_CUSTOM_DOMAIN"):
        val = getattr(settings, attr, None)
        if val:
            hosts.add(val.lower().split("/")[0])
    try:
        from django.core.files.storage import storages
        default_storage = storages["default"]
        custom_domain = getattr(default_storage, "custom_domain", None)
        if custom_domain:
            hosts.add(str(custom_domain).lower().split("/")[0])
    except Exception:
        pass
    return hosts


def validate_managed_image_url(
    value,
    *,
    business_id: int | None = None,
    enforce_domain: bool | None = None,
) -> str | None:
    """
    Validate a URL submitted for a menu item / base item image.
    Normalizes empty/whitespace strings to None.
    When domain whitelist enforcement is active, ensures the URL belongs to
    the configured public media host (and the business prefix when provided).
    """
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None

    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Image must be a valid http/https URL.")

    should_enforce = (
        getattr(settings, "IMAGE_ENFORCE_DOMAIN_WHITELIST", False)
        if enforce_domain is None
        else enforce_domain
    )
    if should_enforce:
        allowed_hosts = _allowed_public_hosts()
        if allowed_hosts and parsed.netloc.lower() not in allowed_hosts:
            raise ValueError("Image URL must point to an approved media host.")
        if business_id is not None:
            from .services import S3StorageService

            key = S3StorageService.extract_key_from_url(cleaned, storage_alias="default")
            valid_prefixes = (
                f"media/businesses/{business_id}/",
                f"businesses/{business_id}/",
            )
            if not any(key.startswith(p) for p in valid_prefixes):
                raise ValueError("Image URL does not belong to this business.")

    return cleaned
