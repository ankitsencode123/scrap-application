"""Section 7: image storage (Encrypted GitHub, S3-compatible, Supabase, or local disk) + image processing."""

import asyncio
import io
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from PIL import Image, ImageOps

from app.core.config import log, settings
from app.core.github_object_storage import (
    CircuitOpen,
    ConfigError,
    EncryptedGitHubStorage,
    IntegrityError,
    InvalidKey,
    ObjectNotFound,
    ObjectTooLarge,
    RateLimited,
    Settings as GitHubStorageSettings,
    StorageError,
    validate_key,
)


class StorageBackend:
    backend_name: str = "base"

    def save(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        raise NotImplementedError

    def save_batch(self, items: list[tuple[bytes, str, str]]) -> list[str]:
        return [self.save(data, key, ct) for data, key, ct in items]

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def delete_many(self, keys: list[str]) -> None:
        for key in keys:
            self.delete(key)

    def get(self, key: str) -> tuple[bytes, str] | None:
        raise NotImplementedError

    def public_prefix(self) -> str:
        raise NotImplementedError

    def key_from_url(self, url: str) -> str | None:
        prefix = self.public_prefix() + "/"
        return url[len(prefix):] if url.startswith(prefix) and len(url) > len(prefix) else None

    # ---- async lifecycle & operations (default threadpool bridge for sync backends) ----
    async def astart(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def ahealth(self) -> dict[str, Any]:
        return {"backend": self.backend_name, "ok": True}

    async def asave(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        return await asyncio.to_thread(self.save, data, key, content_type)

    async def asave_batch(self, items: list[tuple[bytes, str, str]]) -> list[str]:
        return await asyncio.to_thread(self.save_batch, items)

    async def aget(self, key: str) -> tuple[bytes, str] | None:
        return await asyncio.to_thread(self.get, key)

    async def aget_blob(self, key: str) -> tuple[bytes, str, str | None] | None:
        item = await self.aget(key)
        if item is None:
            return None
        return item[0], item[1], None

    async def adelete(self, key: str) -> None:
        await asyncio.to_thread(self.delete, key)

    async def adelete_many(self, keys: list[str]) -> None:
        await asyncio.to_thread(self.delete_many, keys)


class LocalStorage(StorageBackend):
    backend_name = "local"

    def __init__(self, base_dir: str, public_base: str):
        self.base = Path(base_dir).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.public_base = public_base

    def public_prefix(self) -> str:
        return f"{self.public_base}/media"

    def save(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        path = (self.base / key).resolve()
        if self.base not in path.parents:
            raise HTTPException(400, "Invalid storage key")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return f"{self.public_prefix()}/{key}"

    def get(self, key: str) -> tuple[bytes, str] | None:
        path = (self.base / key).resolve()
        if self.base in path.parents and path.exists():
            return path.read_bytes(), "image/jpeg"
        return None

    def delete(self, key: str) -> None:
        path = (self.base / key).resolve()
        if self.base in path.parents:
            path.unlink(missing_ok=True)


class S3Storage(StorageBackend):
    """Works with AWS S3, Cloudflare R2, Supabase Storage, MinIO, DigitalOcean Spaces..."""

    backend_name = "s3"

    def __init__(self):
        import boto3  # lazy import

        self.bucket = settings.S3_BUCKET
        self.client = boto3.client(
            "s3",
            region_name=settings.S3_REGION,
            endpoint_url=settings.S3_ENDPOINT_URL,
            aws_access_key_id=settings.S3_ACCESS_KEY_ID,
            aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
        )
        self.base_url = settings.S3_PUBLIC_BASE_URL or f"https://{self.bucket}.s3.{settings.S3_REGION}.amazonaws.com"

    def public_prefix(self) -> str:
        return self.base_url

    def save(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                CacheControl="public, max-age=31536000, immutable",
            )
        except Exception:
            log.exception("S3 upload failed")
            raise HTTPException(502, "Image storage is unavailable, try again")
        return f"{self.base_url}/{key}"

    def get(self, key: str) -> tuple[bytes, str] | None:
        try:
            res = self.client.get_object(Bucket=self.bucket, Key=key)
            return res["Body"].read(), res.get("ContentType", "image/jpeg")
        except Exception:
            return None

    def delete(self, key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except Exception:
            log.warning("Could not delete %s from S3", key)


class SupabaseStorage(StorageBackend):
    """Persistent storage backed by Supabase Storage Bucket & Supabase PostgreSQL (media_files table)."""

    backend_name = "supabase"

    def __init__(
        self,
        db_url: str,
        public_base: str,
        supabase_url: str = "",
        supabase_key: str = "",
        bucket: str = "scrapmart-media",
    ):
        self.raw_url = (
            db_url.replace("postgresql+psycopg2://", "postgresql://", 1)
            if db_url.startswith("postgresql+psycopg2://")
            else db_url
        )
        self.public_base = public_base.rstrip("/")
        self.supabase_url = (supabase_url or "https://khdbvhcdvtqmreatcssb.supabase.co").rstrip("/")
        self.supabase_key = supabase_key
        self.bucket = bucket

    def public_prefix(self) -> str:
        if self.supabase_key:
            return f"{self.supabase_url}/storage/v1/object/public/{self.bucket}"
        return f"{self.public_base}/media"

    def save(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        # If Supabase API key is provided, upload directly to Supabase Storage bucket
        if self.supabase_key:
            import httpx

            try:
                upload_url = f"{self.supabase_url}/storage/v1/object/{self.bucket}/{key}"
                headers = {
                    "Authorization": f"Bearer {self.supabase_key}",
                    "apikey": self.supabase_key,
                    "Content-Type": content_type,
                    "x-upsert": "true",
                }
                resp = httpx.post(upload_url, headers=headers, content=data, timeout=10.0)
                if resp.status_code in (200, 201):
                    return f"{self.public_prefix()}/{key}"
                log.warning("Supabase Storage REST upload returned %d: %s, falling back to DB", resp.status_code, resp.text)
            except Exception:
                log.exception("Supabase Storage REST upload error, falling back to DB")

        # Direct persistent fallback using PostgreSQL credentials (zero config needed)
        import psycopg2

        try:
            with psycopg2.connect(self.raw_url, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO public.media_files (key, data, content_type, size_bytes)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (key) DO UPDATE SET
                            data = EXCLUDED.data,
                            content_type = EXCLUDED.content_type,
                            size_bytes = EXCLUDED.size_bytes;
                        """,
                        (key, psycopg2.Binary(data), content_type, len(data)),
                    )
            return f"{self.public_base}/media/{key}"
        except Exception:
            log.exception("Supabase media save failed for key %s", key)
            raise HTTPException(502, "Image storage is temporarily unavailable")

    def save_batch(self, items: list[tuple[bytes, str, str]]) -> list[str]:
        if not items:
            return []
        if len(items) == 1:
            return [self.save(items[0][0], items[0][1], items[0][2])]

        import psycopg2
        from psycopg2.extras import execute_values

        try:
            with psycopg2.connect(self.raw_url, connect_timeout=8) as conn:
                with conn.cursor() as cur:
                    rows = [
                        (key, psycopg2.Binary(data), ct, len(data))
                        for data, key, ct in items
                    ]
                    execute_values(
                        cur,
                        """
                        INSERT INTO public.media_files (key, data, content_type, size_bytes)
                        VALUES %s
                        ON CONFLICT (key) DO UPDATE SET
                            data = EXCLUDED.data,
                            content_type = EXCLUDED.content_type,
                            size_bytes = EXCLUDED.size_bytes;
                        """,
                        rows,
                    )
            return [f"{self.public_base}/media/{key}" for _, key, _ in items]
        except Exception:
            log.exception("Supabase media batch save failed, falling back to sequential save")
            return [self.save(data, key, ct) for data, key, ct in items]

    def get(self, key: str) -> tuple[bytes, str] | None:
        if self.supabase_key:
            import httpx

            try:
                public_url = f"{self.supabase_url}/storage/v1/object/public/{self.bucket}/{key}"
                resp = httpx.get(public_url, timeout=5.0)
                if resp.status_code == 200:
                    return resp.content, resp.headers.get("Content-Type", "image/jpeg")
            except Exception:
                pass

        import psycopg2

        try:
            with psycopg2.connect(self.raw_url, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT data, content_type FROM public.media_files WHERE key = %s;", (key,))
                    row = cur.fetchone()
                    if row:
                        return bytes(row[0]), str(row[1])
            return None
        except Exception:
            log.warning("Supabase media fetch failed for key %s", key)
            return None

    def delete(self, key: str) -> None:
        if self.supabase_key:
            import httpx

            try:
                del_url = f"{self.supabase_url}/storage/v1/object/{self.bucket}/{key}"
                headers = {
                    "Authorization": f"Bearer {self.supabase_key}",
                    "apikey": self.supabase_key,
                }
                httpx.delete(del_url, headers=headers, timeout=5.0)
            except Exception:
                pass

        import psycopg2

        try:
            with psycopg2.connect(self.raw_url, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM public.media_files WHERE key = %s;", (key,))
        except Exception:
            log.warning("Could not delete %s from Supabase media_files", key)


class GitHubStorage(StorageBackend):
    """Encrypted, group-committing GitHub object storage adapter for ScrapMart."""

    backend_name = "github_encrypted"

    def __init__(
        self,
        gh_settings: GitHubStorageSettings,
        public_base_origin: str,
        *,
        fallback: StorageBackend | None = None,
        transport: Any = None,
    ) -> None:
        self.gh_settings = gh_settings
        self.public_base_origin = public_base_origin.rstrip("/")
        self.fallback = fallback
        self._transport = transport
        self.inner = EncryptedGitHubStorage(gh_settings, transport=transport)
        self._loop: asyncio.AbstractEventLoop | None = None

    def public_prefix(self) -> str:
        return self.gh_settings.public_base

    def key_from_url(self, url: str) -> str | None:
        candidates = (
            self.public_prefix() + "/",
            f"{self.public_base_origin}{settings.API_PREFIX}/media/",
            f"{self.public_base_origin}/media/",
            f"{settings.API_PREFIX}/media/",
            "/media/",
        )
        for prefix in candidates:
            if url.startswith(prefix) and len(url) > len(prefix):
                key = url[len(prefix):]
                try:
                    return validate_key(key)
                except InvalidKey:
                    return None
        return None

    @staticmethod
    def _raise_http(exc: StorageError) -> None:
        if isinstance(exc, ObjectTooLarge):
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, str(exc)) from exc
        if isinstance(exc, InvalidKey):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        if isinstance(exc, (RateLimited, CircuitOpen)):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        if isinstance(exc, IntegrityError):
            log.error("Encrypted GitHub storage integrity failure: %s", exc)
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Object unavailable") from exc
        if isinstance(exc, ConfigError):
            log.error("Encrypted GitHub storage config error: %s", exc)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Image storage configuration error") from exc
        log.exception("Encrypted GitHub storage error")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Image storage is unavailable, try again") from exc

    def _capture_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def _run_sync(self, coro: Any) -> Any:
        if self._loop is not None and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return fut.result(timeout=max(60.0, self.gh_settings.http_timeout * 2))
        return asyncio.run(coro)

    async def astart(self) -> None:
        self._capture_loop()
        if self.inner._closed:
            self.inner = EncryptedGitHubStorage(self.gh_settings, transport=self._transport)
        try:
            await self.inner.start()
            log.info(
                "Encrypted GitHub storage ready (repo=%s, branch=%s, prefix=%s)",
                self.gh_settings.repo,
                self.gh_settings.branch,
                self.gh_settings.prefix,
            )
        except StorageError as exc:
            log.error("Encrypted GitHub storage startup warning (will retry on demand): %s", exc)

    async def aclose(self) -> None:
        try:
            await self.inner.close()
        finally:
            self._loop = None

    async def ahealth(self) -> dict[str, Any]:
        self._capture_loop()
        try:
            info = await self.inner.health()
            return {"backend": self.backend_name, "repo": self.gh_settings.repo, **info}
        except StorageError as exc:
            return {"backend": self.backend_name, "repo": self.gh_settings.repo, "ok": False, "error": str(exc)}

    async def asave(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        self._capture_loop()
        try:
            return await self.inner.save(key, data, content_type)
        except StorageError as exc:
            self._raise_http(exc)
            raise  # unreachable

    async def asave_batch(self, items: list[tuple[bytes, str, str]]) -> list[str]:
        self._capture_loop()
        if not items:
            return []
        try:
            return await self.inner.save_batch([(key, data, ct) for data, key, ct in items])
        except StorageError as exc:
            self._raise_http(exc)
            raise  # unreachable

    async def aget_blob(self, key: str) -> tuple[bytes, str, str | None] | None:
        self._capture_loop()
        try:
            blob = await self.inner.get(key)
            return blob.data, blob.content_type, blob.etag
        except (InvalidKey, ObjectNotFound):
            if self.fallback is not None:
                legacy = await self.fallback.aget(key)
                if legacy is not None:
                    return legacy[0], legacy[1], None
            return None
        except StorageError as exc:
            self._raise_http(exc)
            raise  # unreachable

    async def aget(self, key: str) -> tuple[bytes, str] | None:
        res = await self.aget_blob(key)
        return (res[0], res[1]) if res is not None else None

    async def adelete(self, key: str) -> None:
        self._capture_loop()
        try:
            await self.inner.delete(key)
        except StorageError as exc:
            log.warning("Could not delete %s from GitHub storage: %s", key, exc)

    async def adelete_many(self, keys: list[str]) -> None:
        self._capture_loop()
        if not keys:
            return
        try:
            await self.inner.delete_many(keys)
        except StorageError as exc:
            log.warning("Could not delete %d keys from GitHub storage: %s", len(keys), exc)

    # Sync wrappers for legacy sync FastAPI endpoints (e.g. update_listing)
    def save(self, data: bytes, key: str, content_type: str = "image/jpeg") -> str:
        return self._run_sync(self.asave(data, key, content_type))

    def save_batch(self, items: list[tuple[bytes, str, str]]) -> list[str]:
        return self._run_sync(self.asave_batch(items))

    def get(self, key: str) -> tuple[bytes, str] | None:
        return self._run_sync(self.aget(key))

    def delete(self, key: str) -> None:
        self._run_sync(self.adelete(key))

    def delete_many(self, keys: list[str]) -> None:
        self._run_sync(self.adelete_many(keys))


def _build_supabase_storage() -> SupabaseStorage | None:
    supabase_db = getattr(settings, "CHAT_DATABASE_URL", "") or (
        settings.DATABASE_URL if "supabase" in settings.DATABASE_URL else ""
    )
    if supabase_db and "supabase" in supabase_db:
        return SupabaseStorage(
            db_url=supabase_db,
            public_base=settings.PUBLIC_BASE_URL,
            supabase_url=settings.SUPABASE_URL,
            supabase_key=settings.SUPABASE_KEY,
            bucket=settings.SUPABASE_STORAGE_BUCKET,
        )
    return None


def build_storage() -> StorageBackend:
    if settings.GITHUB_STORAGE_TOKEN and settings.GITHUB_STORAGE_REPO:
        gh_env = {
            "GITHUB_STORAGE_TOKEN": settings.GITHUB_STORAGE_TOKEN,
            "GITHUB_STORAGE_REPO": settings.GITHUB_STORAGE_REPO,
            "GITHUB_STORAGE_BRANCH": settings.GITHUB_STORAGE_BRANCH,
            "GITHUB_STORAGE_PREFIX": settings.GITHUB_STORAGE_PREFIX,
            "GITHUB_API_BASE": settings.GITHUB_API_BASE,
            "STORAGE_ENCRYPTION_KEYS": settings.STORAGE_ENCRYPTION_KEYS,
            "STORAGE_ACTIVE_KEY_ID": settings.STORAGE_ACTIVE_KEY_ID,
            "STORAGE_PATH_SECRET": settings.STORAGE_PATH_SECRET,
            "MEDIA_PUBLIC_BASE": settings.MEDIA_PUBLIC_BASE,
            "STORAGE_MAX_OBJECT_BYTES": str(settings.MAX_IMAGE_BYTES),
            "STORAGE_CACHE_BYTES": str(settings.STORAGE_CACHE_BYTES),
        }
        gh_settings = GitHubStorageSettings.from_env(gh_env)
        legacy_fallback = _build_supabase_storage()
        log.info(
            "Using Encrypted GitHub Object Storage (repo=%s, branch=%s, public_base=%s)",
            gh_settings.repo,
            gh_settings.branch,
            gh_settings.public_base,
        )
        return GitHubStorage(
            gh_settings,
            public_base_origin=settings.PUBLIC_BASE_URL,
            fallback=legacy_fallback,
        )
    if settings.S3_BUCKET:
        return S3Storage()
    sb = _build_supabase_storage()
    if sb is not None:
        log.info("Using Supabase persistent media storage")
        return sb
    log.warning("S3_BUCKET not set - using LOCAL disk storage (development only)")
    return LocalStorage(settings.LOCAL_UPLOAD_DIR, settings.PUBLIC_BASE_URL)


storage = build_storage()

ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}


def process_image(raw: bytes, max_edge: int = 1600) -> bytes:
    """Verify it's a real image, fix rotation, strip EXIF/GPS, downscale, re-encode as JPEG."""
    try:
        probe = Image.open(io.BytesIO(raw))
        if probe.format not in ALLOWED_IMAGE_FORMATS:
            raise ValueError("unsupported format")
        probe.verify()
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_edge, max_edge))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85, optimize=True)  # re-encoding drops EXIF (incl. GPS)
        return out.getvalue()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid image. Upload a JPEG, PNG or WEBP file.")

