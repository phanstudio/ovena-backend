import logging
from urllib.parse import urlparse
from django.conf import settings
from django.core.files.storage import storages
from django.db import transaction

logger = logging.getLogger(__name__)


class S3StorageService:
    """
    Unified storage service supporting both public ('default') and private ('private')
    R2/S3 backends as well as local/in-memory Django storages used in tests.
    """

    @staticmethod
    def get_storage(storage_alias: str = "default"):
        if storage_alias == "private" and "private" not in getattr(settings, "STORAGES", {}):
            return storages["default"]
        return storages[storage_alias]

    @staticmethod
    def is_s3_storage(storage) -> bool:
        return hasattr(storage, "connection") and hasattr(storage, "bucket_name")

    @classmethod
    def get_location_prefix(cls, storage, storage_alias: str = "default") -> str:
        if cls.is_s3_storage(storage):
            return (getattr(storage, "location", "") or "").strip("/")
        if storage_alias == "default":
            return "media"
        if storage_alias == "private":
            return "private"
        return ""

    @classmethod
    def build_full_key(cls, relative_key: str, storage_alias: str = "default") -> str:
        clean = (relative_key or "").lstrip("/")
        if not clean:
            return ""
        storage = cls.get_storage(storage_alias)
        location = cls.get_location_prefix(storage, storage_alias)
        if location and not clean.startswith(f"{location}/") and clean != location:
            return f"{location}/{clean}"
        return clean

    @classmethod
    def to_relative_key(cls, full_key: str, storage_alias: str = "default") -> str:
        clean = (full_key or "").lstrip("/")
        if not clean:
            return ""
        storage = cls.get_storage(storage_alias)
        location = cls.get_location_prefix(storage, storage_alias)
        if location and clean.startswith(f"{location}/"):
            return clean[len(location) + 1 :]
        return clean

    @classmethod
    def build_public_url(cls, full_key: str, storage_alias: str = "default") -> str:
        if not full_key or storage_alias == "private":
            return ""
        storage = cls.get_storage(storage_alias)
        domain = (
            getattr(storage, "custom_domain", None)
            or getattr(settings, "PUBLIC_DOMAIN", None)
            or getattr(settings, "CLOUD_PUBLIC_CUSTOM_DOMAIN", None)
        )
        if domain:
            return f"https://{str(domain).rstrip('/')}/{full_key.lstrip('/')}"
        return storage.url(cls.to_relative_key(full_key, storage_alias))

    @classmethod
    def extract_key_from_url(cls, public_url: str, storage_alias: str = "default") -> str:
        """Safely parse the object key from a public/signed URL or key string."""
        if not public_url or not isinstance(public_url, str):
            return ""

        raw = public_url.strip()
        if not raw:
            return ""

        storage = cls.get_storage(storage_alias)
        bucket_name = getattr(storage, "bucket_name", None)

        if "://" in raw or raw.startswith("/"):
            parsed = urlparse(raw)
            path = parsed.path.lstrip("/")
        else:
            path = raw.lstrip("/")

        if bucket_name and path.startswith(f"{bucket_name}/"):
            path = path[len(bucket_name) + 1 :]

        return path

    @classmethod
    def is_key_allowed(cls, key: str, allowed_prefix: str | list[str] | tuple[str, ...] | None) -> bool:
        if not key:
            return False
        if not allowed_prefix:
            return True
        prefixes = [allowed_prefix] if isinstance(allowed_prefix, str) else list(allowed_prefix)
        return any(key.startswith(p.lstrip("/")) for p in prefixes if p)

    @classmethod
    def generate_presigned_put_url(
        cls,
        relative_key: str,
        content_type: str,
        file_size: int,
        *,
        storage_alias: str = "default",
        expires_in: int = 900,
    ) -> dict:
        storage = cls.get_storage(storage_alias)
        full_key = cls.build_full_key(relative_key, storage_alias)

        if cls.is_s3_storage(storage):
            s3_client = storage.connection.meta.client
            upload_url = s3_client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": storage.bucket_name,
                    "Key": full_key,
                    "ContentType": content_type,
                    "ContentLength": int(file_size),
                },
                ExpiresIn=expires_in,
            )
        else:
            upload_url = storage.url(cls.to_relative_key(full_key, storage_alias))

        return {
            "key": full_key,
            "upload_url": upload_url,
            "public_url": cls.build_public_url(full_key, storage_alias),
        }

    @classmethod
    def generate_presigned_get_url(
        cls,
        key: str,
        *,
        storage_alias: str = "private",
        expires_in: int = 900,
    ) -> str | None:
        if not key:
            return None
        storage = cls.get_storage(storage_alias)
        full_key = cls.build_full_key(key, storage_alias) if not key.startswith(
            f"{cls.get_location_prefix(storage, storage_alias)}/"
        ) else key

        if cls.is_s3_storage(storage):
            try:
                s3_client = storage.connection.meta.client
                return s3_client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": storage.bucket_name, "Key": full_key},
                    ExpiresIn=expires_in,
                )
            except Exception as exc:
                logger.error("Failed generating presigned GET URL for %s: %s", full_key, exc)
                return None

        return storage.url(cls.to_relative_key(full_key, storage_alias))

    @classmethod
    def object_exists(cls, key: str, *, storage_alias: str = "default") -> bool:
        if not key:
            return False
        storage = cls.get_storage(storage_alias)
        if cls.is_s3_storage(storage):
            s3_client = storage.connection.meta.client
            try:
                s3_client.head_object(Bucket=storage.bucket_name, Key=key)
                return True
            except Exception:
                return False
        return storage.exists(cls.to_relative_key(key, storage_alias))

    @classmethod
    def upload_file(cls, file_obj, relative_key: str, *, storage_alias: str = "default") -> dict:
        storage = cls.get_storage(storage_alias)
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        saved_rel = storage.save(relative_key.lstrip("/"), file_obj)
        full_key = cls.build_full_key(saved_rel, storage_alias)
        return {
            "relative_key": saved_rel,
            "key": full_key,
            "url": cls.build_public_url(full_key, storage_alias),
        }

    @classmethod
    def delete_file_by_key(
        cls,
        key: str,
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        if not key:
            return False
        if not cls.is_key_allowed(key, allowed_prefix):
            logger.warning("Blocked S3 deletion outside allowed prefix: key=%s", key)
            return False
        storage = cls.get_storage(storage_alias)
        try:
            if cls.is_s3_storage(storage):
                s3_client = storage.connection.meta.client
                s3_client.delete_object(Bucket=storage.bucket_name, Key=key)
            else:
                rel_key = cls.to_relative_key(key, storage_alias)
                storage.delete(rel_key)
                if rel_key != key:
                    storage.delete(key)
            return True
        except Exception as exc:
            logger.error("[S3 image delete] key=%s error=%s", key, exc)
            return False

    @classmethod
    def delete_file_by_url(
        cls,
        public_url: str,
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        if not public_url:
            return False
        key = cls.extract_key_from_url(public_url, storage_alias=storage_alias)
        return cls.delete_file_by_key(
            key,
            storage_alias=storage_alias,
            allowed_prefix=allowed_prefix,
        )

    @classmethod
    def schedule_delete_keys(
        cls,
        keys: list[str] | set[str],
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        unique_keys = [k for k in dict.fromkeys(keys) if k]
        if not unique_keys:
            return
        transaction.on_commit(
            lambda: BulkS3StorageService.batch_delete_keys(
                unique_keys,
                storage_alias=storage_alias,
                allowed_prefix=allowed_prefix,
            )
        )

    @classmethod
    def schedule_delete_urls(
        cls,
        urls: list[str] | set[str],
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        unique_urls = [u for u in dict.fromkeys(urls) if u]
        if not unique_urls:
            return
        transaction.on_commit(
            lambda: BulkS3StorageService.batch_delete_urls(
                unique_urls,
                storage_alias=storage_alias,
                allowed_prefix=allowed_prefix,
            )
        )


class BulkS3StorageService:
    @staticmethod
    def get_storage(storage_alias: str = "default"):
        return S3StorageService.get_storage(storage_alias)

    @classmethod
    def extract_key_from_url(cls, public_url: str, storage_alias: str = "default") -> str:
        return S3StorageService.extract_key_from_url(public_url, storage_alias=storage_alias)

    @classmethod
    def batch_delete_keys(
        cls,
        keys: list[str],
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        filtered = []
        for k in dict.fromkeys(keys):
            if not k:
                continue
            if not S3StorageService.is_key_allowed(k, allowed_prefix):
                logger.warning("Blocked bulk S3 deletion outside allowed prefix: key=%s", k)
                continue
            filtered.append(k)

        if not filtered:
            return False

        storage = cls.get_storage(storage_alias)
        try:
            if S3StorageService.is_s3_storage(storage):
                s3_client = storage.connection.meta.client
                for i in range(0, len(filtered), 1000):
                    chunk = [{"Key": k} for k in filtered[i : i + 1000]]
                    s3_client.delete_objects(
                        Bucket=storage.bucket_name,
                        Delete={"Objects": chunk, "Quiet": True},
                    )
            else:
                for k in filtered:
                    rel_key = S3StorageService.to_relative_key(k, storage_alias)
                    storage.delete(rel_key)
                    if rel_key != k:
                        storage.delete(k)
            return True
        except Exception as exc:
            logger.error("Failed to execute batch S3 deletion: %s", exc)
            return False

    @classmethod
    def batch_delete_urls(
        cls,
        url_list: list[str],
        *,
        storage_alias: str = "default",
        allowed_prefix: str | list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        keys = [
            cls.extract_key_from_url(url, storage_alias=storage_alias)
            for url in url_list
            if url
        ]
        return cls.batch_delete_keys(
            keys,
            storage_alias=storage_alias,
            allowed_prefix=allowed_prefix,
        )
