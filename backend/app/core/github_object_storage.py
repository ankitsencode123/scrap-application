#!/usr/bin/env python3
"""
github_object_storage.py  --  Encrypted, group-committing object storage on top of a
private GitHub repository.  Built for ScrapMart (Render backend + Supabase shards).

WHAT THIS GIVES YOU
-------------------
* Zero plaintext at rest.  Every object is AES-256-GCM encrypted *before* it leaves
  your Render process.  GitHub only ever sees opaque ``.bin`` files at opaque paths.
* Envelope encryption.  Each object gets a random 256-bit data key (DEK).  The DEK is
  wrapped by a master key (KEK) that lives only in your env vars.  Rotating the master
  key re-wraps 60 bytes per object; the image bytes are never re-encrypted.
* Opaque paths.  ``listings/42/abc.jpg`` is stored at ``objects/9f/3c/<hmac>.bin``
  (HMAC-SHA256 of the logical key), so seller ids / object counts per user do not leak
  through the repo tree.
* Content type, size, etag and timestamps live *inside* the encrypted envelope.
* Tamper / swap detection.  The storage path is bound into the AEAD tag, so a blob
  copied to another path, or any flipped bit, fails authentication.
* Group commit.  Concurrent writes are coalesced into ONE git commit through the Git
  Data API (blobs -> tree -> commit -> fast-forward ref).  A 6-photo listing upload is
  one commit, atomically.  This keeps you far away from GitHub's secondary rate limits.
* Optimistic concurrency.  Several Render instances can write at once; a non
  fast-forward ref update just refetches HEAD and retries.
* Read-your-writes.  Objects queued for commit are readable immediately.
* Hot read path: byte-bounded LRU of decrypted objects + single-flight de-duplication.
* Resilience: retries with exponential backoff + jitter, rate-limit aware sleeps,
  per-request timeouts, bounded concurrency, circuit breaker.
* Optional FastAPI router (``build_media_router``) to serve images with ETag /
  immutable caching, since encrypted blobs cannot be hot-linked from GitHub.

INSTALL
-------
    pip install httpx cryptography            # fastapi only if you use the router

ENVIRONMENT
-----------
    GITHUB_STORAGE_TOKEN      fine-grained PAT, ONE repo, permission: Contents RW only
    GITHUB_STORAGE_REPO       "owner/repo"  (MUST be private, ideally dedicated)
    GITHUB_STORAGE_BRANCH     default "main"
    STORAGE_ENCRYPTION_KEYS   "v1:<base64 32B>[,v0:<base64 32B>...]"  first = active
    STORAGE_PATH_SECRET       base64 32B   (NEVER rotate: it determines every path)
    MEDIA_PUBLIC_BASE         default "/api/v1/media"  (prefix used by url_for)

    Generate secrets:   python github_object_storage.py genkey
    Offline self test:  python github_object_storage.py selftest
    Live smoke test:    python github_object_storage.py smoke

QUICK START (FastAPI on Render)
-------------------------------
    storage = EncryptedGitHubStorage.from_env()

    @app.on_event("startup")
    async def _s(): await storage.start()
    @app.on_event("shutdown")
    async def _e(): await storage.close()          # flushes pending commits

    url  = await storage.save(f"listings/{seller_id}/{uuid4()}.jpg", jpeg, "image/jpeg")
    urls = await storage.save_batch([(k1, b1, "image/jpeg"), (k2, b2, "image/jpeg")])
    await storage.delete_many(keys)
    app.include_router(build_media_router(storage), prefix="/api/v1")

HONEST LIMITS (read these)
--------------------------
1. Git history is forever.  ``delete()`` removes the file from the branch, but the old
   encrypted blob stays in history.  It is useless without your keys, but it still
   counts toward repo size.  Plan to squash / re-create the repo occasionally.
2. GitHub's terms discourage using repos as a CDN / bulk file host, and repos get
   unwieldy past a few GB.  Fine for a student / early-stage marketplace; plan an
   S3 / R2 migration path (see ``copy_to`` helper) before real scale.
3. API budget: 5,000 REST requests/hour per token.  Group commit costs ~N+4 requests
   per commit; reads are served from cache first.  Put Cloudflare in front of the media
   route (``Cache-Control: immutable`` is already set) to keep reads off your dyno.
4. Object size leaks (ciphertext length ~ plaintext length).  Acceptable for photos.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import struct
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

__all__ = [
    "EncryptedGitHubStorage", "Settings", "StoredBlob", "ObjectInfo",
    "StorageError", "ConfigError", "InvalidKey", "ObjectNotFound", "ObjectTooLarge",
    "IntegrityError", "UpstreamError", "RateLimited", "CircuitOpen",
    "build_media_router", "validate_key",
]

log = logging.getLogger("scrapmart.storage.github")

# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------


class StorageError(Exception):
    """Base class for every error raised by this module."""


class ConfigError(StorageError):
    """Missing / malformed configuration or credentials."""


class InvalidKey(StorageError, ValueError):
    """Logical object key is not acceptable."""


class ObjectTooLarge(StorageError, ValueError):
    """Object exceeds ``Settings.max_object_bytes``."""


class ObjectNotFound(StorageError):
    """No object exists under that key."""


class IntegrityError(StorageError):
    """Ciphertext failed authentication (tampered, wrong key, or swapped path)."""


class UpstreamError(StorageError):
    """GitHub misbehaved or kept failing after retries."""


class RateLimited(UpstreamError):
    """GitHub asked us to wait longer than we are willing to."""


class CircuitOpen(UpstreamError):
    """Too many recent upstream failures; failing fast for a short cooldown."""


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-./]{0,511}$")
_KID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_TOMB = b""  # tombstone marker for pending deletes (real blobs are never empty)


def validate_key(key: str) -> str:
    """Logical keys look like ``listings/12/3f2a....jpg``; no traversal, no oddities."""
    if (
        not isinstance(key, str)
        or not _KEY_RE.match(key)
        or ".." in key
        or "//" in key
        or key.endswith("/")
    ):
        raise InvalidKey(f"invalid object key: {key!r}")
    return key


def _b64d(value: str) -> bytes:
    s = value.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ConfigError("value is not valid base64") from exc


def _hkdf(secret: bytes, label: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"scrapmart-os/v1/" + label
    ).derive(secret)


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    token: str
    repo: str                                   # "owner/name"
    encryption_keys: Mapping[str, bytes]        # key_id -> 32 raw bytes
    active_key_id: str
    path_secret: bytes
    branch: str = "main"
    prefix: str = "objects"
    api_base: str = "https://api.github.com"
    public_base: str = "/api/v1/media"
    max_object_bytes: int = 8 * 1024 * 1024
    cache_bytes: int = 64 * 1024 * 1024
    flush_interval: float = 0.25                # seconds to wait to coalesce writers
    max_ops_per_commit: int = 64
    max_bytes_per_commit: int = 32 * 1024 * 1024
    max_concurrency: int = 12                   # simultaneous HTTP requests
    http_timeout: float = 30.0
    max_retries: int = 5
    max_commit_attempts: int = 6
    max_rate_limit_wait: float = 90.0

    def __post_init__(self) -> None:
        if not self.token:
            raise ConfigError("GITHUB_STORAGE_TOKEN is empty")
        if not re.match(r"^[\w.-]+/[\w.-]+$", self.repo):
            raise ConfigError("GITHUB_STORAGE_REPO must look like 'owner/name'")
        if not self.encryption_keys or self.active_key_id not in self.encryption_keys:
            raise ConfigError("active encryption key id is not in the key ring")
        for kid, k in self.encryption_keys.items():
            if not _KID_RE.match(kid) or len(k) != 32:
                raise ConfigError(f"encryption key {kid!r} must be 32 bytes with a short id")
        if len(self.path_secret) < 32:
            raise ConfigError("STORAGE_PATH_SECRET must be at least 32 bytes")
        if not self.prefix or self.prefix.startswith("/") or self.prefix.endswith("/"):
            raise ConfigError("prefix must be a relative path without trailing slash")

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        e = os.environ if env is None else env

        def need(name: str) -> str:
            v = e.get(name, "").strip()
            if not v:
                raise ConfigError(f"missing environment variable {name}")
            return v

        keys: dict[str, bytes] = {}
        first: Optional[str] = None
        for item in need("STORAGE_ENCRYPTION_KEYS").split(","):
            kid, sep, b64 = item.strip().partition(":")
            if not sep:
                raise ConfigError("STORAGE_ENCRYPTION_KEYS entries must be 'id:base64'")
            keys[kid] = _b64d(b64)
            first = first or kid
        return cls(
            token=need("GITHUB_STORAGE_TOKEN"),
            repo=need("GITHUB_STORAGE_REPO"),
            encryption_keys=keys,
            active_key_id=e.get("STORAGE_ACTIVE_KEY_ID", "").strip() or str(first),
            path_secret=_b64d(need("STORAGE_PATH_SECRET")),
            branch=e.get("GITHUB_STORAGE_BRANCH", "main").strip() or "main",
            prefix=e.get("GITHUB_STORAGE_PREFIX", "objects").strip() or "objects",
            api_base=e.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/"),
            public_base=e.get("MEDIA_PUBLIC_BASE", "/api/v1/media").rstrip("/"),
            max_object_bytes=int(e.get("STORAGE_MAX_OBJECT_BYTES", 8 * 1024 * 1024)),
            cache_bytes=int(e.get("STORAGE_CACHE_BYTES", 64 * 1024 * 1024)),
        )


# --------------------------------------------------------------------------------------
# Public value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
    content_type: str
    etag: str


@dataclass(frozen=True)
class StoredBlob:
    key: str
    data: bytes
    content_type: str
    size: int
    etag: str
    created_at: float


# --------------------------------------------------------------------------------------
# Crypto: envelope encryption
# --------------------------------------------------------------------------------------
#
# Blob layout (all binary):
#   "SMOS" | ver(1) | kid_len(1) | kid | wrap_nonce(12) | wrapped_dek(32+16) |
#   data_nonce(12) | AES-GCM(payload)
#   payload = meta_len(4, big endian) | meta JSON | body
#
#   wrapped_dek = AES-GCM_KEK(dek, aad = header_prefix || storage_path)
#   ciphertext  = AES-GCM_DEK(payload, aad = "SMOS-DATA" || storage_path)
#
# The data AAD deliberately excludes the wrapped key so the KEK can be rotated by
# rewriting only the 60-byte wrap section.

_MAGIC = b"SMOS"
_VERSION = 1
_DATA_AAD = b"SMOS-DATA\x01"
_WRAP_LEN = 32 + 16
_FIXED_AFTER_KID = 12 + _WRAP_LEN + 12 + 16  # wrap nonce, wrapped dek, data nonce, min tag


class _Crypto:
    def __init__(self, s: Settings) -> None:
        self._keks = {kid: AESGCM(_hkdf(k, b"kek")) for kid, k in s.encryption_keys.items()}
        self._active = s.active_key_id
        self._path_key = _hkdf(s.path_secret, b"path")
        self._prefix = s.prefix

    # -- paths -----------------------------------------------------------------------
    def path_for(self, key: str) -> str:
        h = hmac.new(self._path_key, key.encode(), hashlib.sha256).hexdigest()
        return f"{self._prefix}/{h[:2]}/{h[2:4]}/{h[4:]}.bin"

    # -- seal / open -----------------------------------------------------------------
    def seal(self, path: str, body: bytes, content_type: str) -> tuple[bytes, str]:
        etag = hashlib.sha256(body).hexdigest()[:32]
        meta = json.dumps(
            {"ct": content_type, "sz": len(body), "et": etag, "ts": int(time.time())},
            separators=(",", ":"),
        ).encode()
        payload = struct.pack(">I", len(meta)) + meta + body
        kid = self._active.encode("ascii")
        head = _MAGIC + bytes([_VERSION, len(kid)]) + kid
        pb = path.encode()
        dek = AESGCM.generate_key(bit_length=256)
        wrap_nonce, data_nonce = os.urandom(12), os.urandom(12)
        wrapped = self._keks[self._active].encrypt(wrap_nonce, dek, head + pb)
        ct = AESGCM(dek).encrypt(data_nonce, payload, _DATA_AAD + pb)
        return head + wrap_nonce + wrapped + data_nonce + ct, etag

    def _parse(self, blob: bytes) -> tuple[str, int]:
        if len(blob) < 6 or blob[:4] != _MAGIC:
            raise IntegrityError("not an encrypted storage object")
        if blob[4] != _VERSION:
            raise IntegrityError(f"unsupported envelope version {blob[4]}")
        kl = blob[5]
        off = 6 + kl
        if len(blob) < off + _FIXED_AFTER_KID:
            raise IntegrityError("truncated encrypted object")
        try:
            kid = blob[6:off].decode("ascii")
        except UnicodeDecodeError as exc:
            raise IntegrityError("corrupt key id") from exc
        return kid, off

    def _unwrap(self, path: str, blob: bytes) -> tuple[bytes, str, int]:
        kid, off = self._parse(blob)
        kek = self._keks.get(kid)
        if kek is None:
            raise IntegrityError(f"object is encrypted with unknown key id {kid!r}")
        try:
            dek = kek.decrypt(blob[off : off + 12], blob[off + 12 : off + 12 + _WRAP_LEN],
                              blob[:off] + path.encode())
        except InvalidTag as exc:
            raise IntegrityError("key unwrap failed (wrong key, tampered, or moved blob)") from exc
        return dek, kid, off

    def open(self, path: str, blob: bytes) -> tuple[bytes, dict, str]:
        dek, kid, off = self._unwrap(path, blob)
        d = off + 12 + _WRAP_LEN
        try:
            payload = AESGCM(dek).decrypt(blob[d : d + 12], blob[d + 12 :], _DATA_AAD + path.encode())
        except InvalidTag as exc:
            raise IntegrityError("object failed authentication (tampered or corrupt)") from exc
        try:
            (mlen,) = struct.unpack_from(">I", payload)
            meta = json.loads(payload[4 : 4 + mlen])
            body = payload[4 + mlen :]
        except Exception as exc:  # noqa: BLE001
            raise IntegrityError("corrupt object metadata") from exc
        return body, meta, kid

    def rewrap(self, path: str, blob: bytes) -> Optional[bytes]:
        """Re-wrap the DEK under the active KEK.  Returns None if already current."""
        dek, kid, off = self._unwrap(path, blob)
        if kid == self._active:
            return None
        akid = self._active.encode("ascii")
        head = _MAGIC + bytes([_VERSION, len(akid)]) + akid
        nonce = os.urandom(12)
        wrapped = self._keks[self._active].encrypt(nonce, dek, head + path.encode())
        return head + nonce + wrapped + blob[off + 12 + _WRAP_LEN :]


# --------------------------------------------------------------------------------------
# Byte-bounded LRU
# --------------------------------------------------------------------------------------


class _ByteLRU:
    def __init__(self, max_bytes: int) -> None:
        self._max = max_bytes
        self._used = 0
        self._d: "OrderedDict[str, StoredBlob]" = OrderedDict()

    @staticmethod
    def _cost(b: StoredBlob) -> int:
        return len(b.data) + 512

    def get(self, key: str) -> Optional[StoredBlob]:
        b = self._d.get(key)
        if b is not None:
            self._d.move_to_end(key)
        return b

    def put(self, blob: StoredBlob) -> None:
        cost = self._cost(blob)
        if cost > self._max // 4:  # never let one object evict the world
            return
        self.pop(blob.key)
        self._d[blob.key] = blob
        self._used += cost
        while self._used > self._max and self._d:
            _, old = self._d.popitem(last=False)
            self._used -= self._cost(old)

    def pop(self, key: str) -> None:
        old = self._d.pop(key, None)
        if old is not None:
            self._used -= self._cost(old)


# --------------------------------------------------------------------------------------
# Circuit breaker + GitHub HTTP client
# --------------------------------------------------------------------------------------


class _Breaker:
    def __init__(self, threshold: int = 8, cooldown: float = 20.0) -> None:
        self._threshold, self._cooldown = threshold, cooldown
        self._fails = 0
        self._open_until = 0.0

    def before(self) -> None:
        if self._open_until > time.monotonic():
            raise CircuitOpen("GitHub storage is failing; retry shortly")

    def success(self) -> None:
        self._fails = 0

    def failure(self) -> None:
        self._fails += 1
        if self._fails >= self._threshold:
            self._open_until = time.monotonic() + self._cooldown
            self._fails = 0
            log.error("circuit opened for %.0fs", self._cooldown)


_RAW = "application/vnd.github.raw+json"


class _GitHub:
    def __init__(self, s: Settings, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._s = s
        self._client = httpx.AsyncClient(
            base_url=s.api_base,
            headers={
                "Authorization": f"Bearer {s.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "scrapmart-object-storage/1.0",
            },
            timeout=httpx.Timeout(s.http_timeout, connect=10.0),
            limits=httpx.Limits(max_connections=s.max_concurrency + 4, max_keepalive_connections=s.max_concurrency),
            transport=transport,
        )
        self._sem = asyncio.Semaphore(s.max_concurrency)
        self._breaker = _Breaker()
        self.repo_url = f"/repos/{s.repo}"

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _msg(resp: httpx.Response) -> str:
        try:
            return str(resp.json().get("message", ""))[:200]
        except Exception:  # noqa: BLE001
            return resp.text[:200]

    @staticmethod
    def _is_rate_limited(resp: httpx.Response) -> bool:
        if resp.status_code == 429:
            return True
        if resp.status_code != 403:
            return False
        h = resp.headers
        return (
            h.get("x-ratelimit-remaining") == "0"
            or "retry-after" in h
            or "rate limit" in resp.text.lower()
        )

    @staticmethod
    def _rate_wait(resp: httpx.Response) -> float:
        h = resp.headers
        try:
            if "retry-after" in h:
                return max(1.0, float(h["retry-after"]))
            if "x-ratelimit-reset" in h:
                return max(1.0, float(h["x-ratelimit-reset"]) - time.time())
        except ValueError:
            pass
        return 60.0

    async def _backoff(self, attempt: int) -> None:
        await asyncio.sleep(min(20.0, 0.4 * 2 ** (attempt - 1)) * (0.5 + random.random() / 2))

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: Optional[dict] = None,
        accept: Optional[str] = None,
        ok: tuple[int, ...] = (200, 201),
        allow: tuple[int, ...] = (),
    ) -> httpx.Response:
        """One logical request with retries.  Statuses in ``allow`` are returned to the
        caller (404/409/422 typically); everything else non-OK raises."""
        self._breaker.before()
        headers = {"Accept": accept} if accept else None
        url = path if path.startswith("/") else f"{self.repo_url}/{path}"
        for attempt in range(1, self._s.max_retries + 1):
            try:
                async with self._sem:
                    resp = await self._client.request(method, url, json=body, headers=headers)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                self._breaker.failure()
                log.warning("github %s %s transport error (%s), attempt %d", method, url, exc, attempt)
                await self._backoff(attempt)
                continue
            st = resp.status_code
            if st in ok or st in allow:
                self._breaker.success()
                return resp
            if st in (403, 429) and self._is_rate_limited(resp):
                wait = self._rate_wait(resp)
                if wait > self._s.max_rate_limit_wait:
                    raise RateLimited(f"GitHub rate limit; reset in {wait:.0f}s")
                log.warning("github rate limited; sleeping %.1fs", wait)
                await asyncio.sleep(wait + random.random())
                continue
            if st >= 500:
                self._breaker.failure()
                log.warning("github %s %s -> %d, attempt %d", method, url, st, attempt)
                await self._backoff(attempt)
                continue
            if st in (401, 403):
                raise ConfigError(f"GitHub rejected credentials/permissions ({st}): {self._msg(resp)}")
            raise UpstreamError(f"GitHub {method} {url} -> {st}: {self._msg(resp)}")
        raise UpstreamError(f"GitHub {method} {url} failed after {self._s.max_retries} attempts")


# --------------------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------------------


@dataclass
class _Head:
    commit: str
    tree: str


@dataclass
class _Group:
    ops: list  # list[tuple[path:str, blob:bytes]]  (blob == _TOMB means delete)
    fut: "asyncio.Future[None]"


class EncryptedGitHubStorage:
    """Async, encrypted object store backed by a private GitHub repo."""

    def __init__(self, settings: Settings, *, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.s = settings
        self._crypto = _Crypto(settings)
        self._gh = _GitHub(settings, transport)
        self._cache = _ByteLRU(settings.cache_bytes)
        self._queue: "asyncio.Queue[Optional[_Group]]" = asyncio.Queue()
        self._writer: Optional["asyncio.Task[None]"] = None
        self._head: Optional[_Head] = None
        self._inflight: dict[str, bytes] = {}          # path -> sealed blob / _TOMB
        self._loads: dict[str, "asyncio.Future[StoredBlob]"] = {}
        self._start_lock = asyncio.Lock()
        self._closed = False

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "EncryptedGitHubStorage":
        return cls(Settings.from_env(env))

    # ---- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        """Verify credentials, create the branch if the repo is empty, start the writer."""
        async with self._start_lock:
            if self._head is None:
                self._head = await self._fetch_head()
            self._ensure_writer()

    async def close(self) -> None:
        """Flush every queued write, then release resources."""
        if self._closed:
            return
        self._closed = True
        if self._writer is not None and not self._writer.done():
            await self._queue.put(None)
            await self._writer
        await self._gh.aclose()

    async def __aenter__(self) -> "EncryptedGitHubStorage":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _ensure_writer(self) -> None:
        if self._closed:
            raise StorageError("storage is closed")
        if self._writer is None or self._writer.done():
            self._writer = asyncio.get_running_loop().create_task(self._writer_loop(), name="gh-storage-writer")

    async def health(self) -> dict:
        t0 = time.perf_counter()
        head = await self._fetch_head()
        return {"ok": True, "branch": self.s.branch, "head": head.commit[:10],
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

    # ---- public API ----------------------------------------------------------------
    def url_for(self, key: str) -> str:
        return f"{self.s.public_base}/{validate_key(key)}"

    async def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> ObjectInfo:
        return (await self.put_batch([(key, data, content_type)]))[0]

    async def put_batch(self, items: Sequence[tuple[str, bytes, str]]) -> list[ObjectInfo]:
        """Store several objects in ONE commit: all of them become visible, or none."""
        if not items:
            return []
        seen: set[str] = set()
        for key, data, _ in items:
            validate_key(key)
            if key in seen:
                raise InvalidKey(f"duplicate key in batch: {key!r}")
            seen.add(key)
            if len(data) > self.s.max_object_bytes:
                raise ObjectTooLarge(f"{key}: {len(data)} bytes > limit {self.s.max_object_bytes}")
        sealed = await asyncio.gather(*(self._seal(k, d, ct) for k, d, ct in items))
        ops = [(self._crypto.path_for(k), blob) for (k, _, _), (blob, _) in zip(items, sealed)]
        await self._submit(ops)
        out: list[ObjectInfo] = []
        now = time.time()
        for (k, d, ct), (_, etag) in zip(items, sealed):
            self._cache.put(StoredBlob(k, d, ct, len(d), etag, now))
            out.append(ObjectInfo(k, len(d), ct, etag))
        return out

    async def get(self, key: str) -> StoredBlob:
        validate_key(key)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        fut = self._loads.get(key)
        if fut is None:  # single-flight: one upstream fetch per key at a time
            fut = asyncio.ensure_future(self._load(key))
            self._loads[key] = fut
            fut.add_done_callback(lambda _f, k=key: self._loads.pop(k, None))
        return await asyncio.shield(fut)

    async def exists(self, key: str) -> bool:
        validate_key(key)
        if self._cache.get(key) is not None:
            return True
        path = self._crypto.path_for(key)
        pending = self._inflight.get(path)
        if pending is not None:
            return pending is not _TOMB
        r = await self._gh.call("HEAD", self._contents(path), accept=_RAW, allow=(404,))
        return r.status_code == 200

    async def delete(self, key: str) -> None:
        await self.delete_many([key])

    async def delete_many(self, keys: Iterable[str]) -> None:
        """Idempotent.  Missing keys are ignored."""
        ks = [validate_key(k) for k in dict.fromkeys(keys)]
        if not ks:
            return
        for k in ks:
            self._cache.pop(k)
        await self._submit([(self._crypto.path_for(k), _TOMB) for k in ks])

    # Convenience wrappers shaped like the existing ScrapMart storage interface.
    async def save(self, key: str, data: bytes, content_type: str = "image/jpeg") -> str:
        await self.put(key, data, content_type)
        return self.url_for(key)

    async def save_batch(self, items: Sequence[tuple[str, bytes, str]]) -> list[str]:
        infos = await self.put_batch(items)
        return [self.url_for(i.key) for i in infos]

    # ---- key rotation --------------------------------------------------------------
    async def rewrap(self, key: str) -> bool:
        """Re-wrap one object's data key under the active master key."""
        return await self._rewrap_path(self._crypto.path_for(validate_key(key)))

    async def rewrap_all(self, batch: int = 40) -> int:
        """Re-wrap every object under the prefix (admin task after adding a new key)."""
        head = await self._fetch_head()
        r = await self._gh.call("GET", f"git/trees/{head.tree}?recursive=1")
        data = r.json()
        if data.get("truncated"):
            log.warning("tree listing truncated; run rewrap_all again after the first pass")
        paths = [t["path"] for t in data.get("tree", [])
                 if t.get("type") == "blob" and t["path"].startswith(self.s.prefix + "/")]
        done = 0
        for i in range(0, len(paths), batch):
            res = await asyncio.gather(*(self._rewrap_path(p) for p in paths[i : i + batch]))
            done += sum(res)
        return done

    async def _rewrap_path(self, path: str) -> bool:
        blob = await self._read_blob(path)
        new = await asyncio.to_thread(self._crypto.rewrap, path, blob)
        if new is None:
            return False
        await self._submit([(path, new)])
        return True

    # ---- internals: sealing / reading ----------------------------------------------
    async def _seal(self, key: str, data: bytes, ct: str) -> tuple[bytes, str]:
        path = self._crypto.path_for(key)
        if len(data) > 64 * 1024:
            return await asyncio.to_thread(self._crypto.seal, path, data, ct)
        return self._crypto.seal(path, data, ct)

    def _contents(self, path: str) -> str:
        return f"contents/{quote(path, safe='/')}?ref={quote(self.s.branch, safe='')}"

    async def _read_blob(self, path: str) -> bytes:
        pending = self._inflight.get(path)
        if pending is not None:
            if pending is _TOMB:
                raise ObjectNotFound(path)
            return pending
        r = await self._gh.call("GET", self._contents(path), accept=_RAW, allow=(404,))
        if r.status_code == 404:
            raise ObjectNotFound(path)
        return r.content

    async def _load(self, key: str) -> StoredBlob:
        path = self._crypto.path_for(key)
        try:
            blob = await self._read_blob(path)
        except ObjectNotFound:
            raise ObjectNotFound(key) from None
        if len(blob) > 64 * 1024:
            body, meta, _ = await asyncio.to_thread(self._crypto.open, path, blob)
        else:
            body, meta, _ = self._crypto.open(path, blob)
        out = StoredBlob(key, body, meta.get("ct", "application/octet-stream"),
                         len(body), meta.get("et", ""), float(meta.get("ts", 0)))
        if self._inflight.get(path) is not _TOMB:
            self._cache.put(out)
        return out

    # ---- internals: group-commit writer --------------------------------------------
    async def _submit(self, ops: list) -> None:
        self._ensure_writer()
        for path, blob in ops:
            self._inflight[path] = blob
        fut: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Group(ops, fut))
        await fut

    async def _writer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        stop = False
        while not stop:
            first = await self._queue.get()
            if first is None:
                return
            groups = [first]
            n_ops, n_bytes = len(first.ops), sum(len(b) for _, b in first.ops)
            deadline = loop.time() + self.s.flush_interval
            while n_ops < self.s.max_ops_per_commit and n_bytes < self.s.max_bytes_per_commit:
                timeout = deadline - loop.time()
                if timeout <= 0:
                    break
                try:
                    nxt = await asyncio.wait_for(self._queue.get(), timeout)
                except asyncio.TimeoutError:
                    break
                if nxt is None:
                    stop = True
                    break
                groups.append(nxt)
                n_ops += len(nxt.ops)
                n_bytes += sum(len(b) for _, b in nxt.ops)
            err: Optional[BaseException] = None
            try:
                await self._commit(groups)
            except Exception as exc:  # noqa: BLE001
                err = exc
                log.error("commit failed: %s", exc)
            for g in groups:
                for path, blob in g.ops:
                    if self._inflight.get(path) is blob:
                        del self._inflight[path]
                if not g.fut.done():
                    if err is None:
                        g.fut.set_result(None)
                    else:
                        g.fut.set_exception(err)

    async def _commit(self, groups: list) -> None:
        final: dict[str, bytes] = {}
        for g in groups:
            for path, blob in g.ops:
                final[path] = blob
        puts = {p: b for p, b in final.items() if b is not _TOMB}
        dels = [p for p, b in final.items() if b is _TOMB]
        blob_shas: dict[str, str] = {}
        for attempt in range(1, self.s.max_commit_attempts + 1):
            head = self._head if (self._head is not None and attempt == 1) else await self._fetch_head()
            todo = [p for p in puts if p not in blob_shas]
            if todo:
                shas = await asyncio.gather(*(self._create_blob(puts[p]) for p in todo))
                blob_shas.update(zip(todo, shas))
            entries = [{"path": p, "mode": "100644", "type": "blob", "sha": sha} for p, sha in blob_shas.items()]
            tree = await self._create_tree(head, entries, dels)
            if tree is None:  # nothing to do (deleting objects that are already gone)
                self._head = head
                return
            r = await self._gh.call("POST", "git/commits", body={
                "message": f"storage: +{len(puts)} -{len(dels)}", "tree": tree, "parents": [head.commit]})
            commit = r.json()["sha"]
            r = await self._gh.call("PATCH", f"git/refs/heads/{quote(self.s.branch, safe='/')}",
                                    body={"sha": commit, "force": False}, allow=(409, 422))
            if r.status_code == 200:
                self._head = _Head(commit, tree)
                return
            msg = _GitHub._msg(r).lower()
            if r.status_code == 409 or "fast forward" in msg or "fast-forward" in msg:
                log.info("lost ref race (attempt %d); refetching HEAD", attempt)
                self._head = None
                await asyncio.sleep(random.random() * 0.2 * attempt)
                continue
            raise UpstreamError(f"ref update rejected: {r.status_code} {msg}")
        raise UpstreamError("could not fast-forward branch after repeated conflicts")

    async def _create_blob(self, data: bytes) -> str:
        r = await self._gh.call("POST", "git/blobs", body={
            "content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
        return r.json()["sha"]

    async def _create_tree(self, head: _Head, entries: list, dels: list) -> Optional[str]:
        all_entries = entries + [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in dels]
        if not all_entries:
            return None
        r = await self._gh.call("POST", "git/trees", body={"base_tree": head.tree, "tree": all_entries},
                                allow=(422,))
        if r.status_code == 201:
            return r.json()["sha"]
        if not dels:
            raise UpstreamError(f"tree creation rejected: {_GitHub._msg(r)}")
        # Deleting a path that does not exist is rejected by GitHub: keep only real ones.
        alive: list[str] = []
        for p in dels:
            q = await self._gh.call("HEAD", f"contents/{quote(p, safe='/')}?ref={head.commit}",
                                    accept=_RAW, allow=(404,))
            if q.status_code == 200:
                alive.append(p)
        all_entries = entries + [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in alive]
        if not all_entries:
            return None
        r = await self._gh.call("POST", "git/trees", body={"base_tree": head.tree, "tree": all_entries})
        return r.json()["sha"]

    async def _fetch_head(self) -> _Head:
        ref = f"git/ref/heads/{quote(self.s.branch, safe='/')}"
        r = await self._gh.call("GET", ref, allow=(404, 409))
        if r.status_code != 200:  # empty repo or missing branch -> bootstrap once
            await self._bootstrap()
            r = await self._gh.call("GET", ref)
        commit = r.json()["object"]["sha"]
        c = await self._gh.call("GET", f"git/commits/{commit}")
        return _Head(commit, c.json()["tree"]["sha"])

    async def _bootstrap(self) -> None:
        body = {"message": "storage: init", "branch": self.s.branch,
                "content": base64.b64encode(b"Encrypted object store. Contents are opaque.\n").decode()}
        r = await self._gh.call("PUT", "contents/README.md", body=body, allow=(404, 409, 422))
        if r.status_code not in (200, 201):
            raise ConfigError(
                f"branch {self.s.branch!r} not found and could not be created "
                f"({r.status_code}). Create the repo with an initial commit on that branch.")

    # ---- migration helper ------------------------------------------------------------
    async def copy_to(self, other: Any, keys: Iterable[str]) -> int:
        """Copy objects to any store exposing ``async put(key, data, content_type)``
        (e.g. an S3/R2 adapter) -- your exit ramp when GitHub stops being enough."""
        n = 0
        for k in keys:
            b = await self.get(k)
            await other.put(k, b.data, b.content_type)
            n += 1
        return n


# --------------------------------------------------------------------------------------
# Optional FastAPI router to serve decrypted media
# --------------------------------------------------------------------------------------


def build_media_router(
    storage: EncryptedGitHubStorage,
    *,
    allowed_prefixes: Sequence[str] = ("listings/", "avatars/"),
    cache_control: str = "public, max-age=31536000, immutable",
):
    """GET /media/{key:path}.  Keys embed a UUID, so content is immutable: long cache +
    ETag.  Put Cloudflare in front and almost no request reaches GitHub or Render."""
    from fastapi import APIRouter, HTTPException, Request, Response  # local import: optional dep

    router = APIRouter()

    async def serve(key, request):
        if not key.startswith(tuple(allowed_prefixes)):
            raise HTTPException(404)
        try:
            blob = await storage.get(key)
        except (InvalidKey, ObjectNotFound):
            raise HTTPException(404) from None
        except IntegrityError:
            log.error("integrity failure serving %s", key)
            raise HTTPException(500, "object unavailable") from None
        headers = {"ETag": f'"{blob.etag}"', "Cache-Control": cache_control,
                   "X-Content-Type-Options": "nosniff"}
        if request.headers.get("if-none-match", "").strip('"') == blob.etag:
            return Response(status_code=304, headers=headers)
        return Response(content=blob.data, media_type=blob.content_type, headers=headers)

    # Bind concrete FastAPI types despite `from __future__ import annotations` + local import.
    serve.__annotations__ = {"key": str, "request": Request, "return": Response}
    router.add_api_route("/media/{key:path}", serve, methods=["GET", "HEAD"])

    return router


# --------------------------------------------------------------------------------------
# CLI: genkey / selftest (offline fake GitHub) / smoke (live)
# --------------------------------------------------------------------------------------


def _genkey() -> None:
    b = lambda: base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()  # noqa: E731
    print("# Put these in Render environment variables. Back them up: losing them = losing every file.")
    print(f"STORAGE_ENCRYPTION_KEYS=v1:{b()}")
    print(f"STORAGE_PATH_SECRET={b()}")


class _FakeGitHub:
    """Just enough of the GitHub Git Data + Contents API to test commit logic offline."""

    def __init__(self, empty: bool = True) -> None:
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.head: Optional[str] = None
        self.commit_count = 0
        if not empty:
            self._new_commit({}, None)

    @staticmethod
    def _sha(data: bytes) -> str:
        return hashlib.sha1(data).hexdigest()

    def _new_commit(self, tree: dict[str, str], parent: Optional[str]) -> str:
        tsha = self._sha(json.dumps(tree, sort_keys=True).encode() + secrets.token_bytes(4))
        self.trees[tsha] = tree
        csha = self._sha(tsha.encode() + (parent or "").encode() + secrets.token_bytes(4))
        self.commits[csha] = {"tree": tsha, "parent": parent}
        self.head = csha
        self.commit_count += 1
        return csha

    def external_commit(self, path: str, content: bytes) -> None:
        """Simulate another Render instance pushing a commit."""
        bsha = self._sha(content)
        self.blobs[bsha] = content
        tree = dict(self.trees[self.commits[self.head]["tree"]])
        tree[path] = bsha
        self._new_commit(tree, self.head)

    def handler(self, req: "httpx.Request") -> "httpx.Response":
        J = lambda code, obj: httpx.Response(code, json=obj)  # noqa: E731
        if not req.headers.get("authorization", "").startswith("Bearer "):
            return J(401, {"message": "Bad credentials"})
        m = re.match(r"^/repos/[^/]+/[^/]+/(.*)$", req.url.path)
        route = m.group(1) if m else ""
        body = json.loads(req.content) if req.content else {}
        if route.startswith("git/ref/heads/"):
            if self.head is None:
                return J(409, {"message": "Git Repository is empty."})
            return J(200, {"object": {"sha": self.head}})
        if route.startswith("git/commits/"):
            c = self.commits[route.split("/")[-1]]
            return J(200, {"tree": {"sha": c["tree"]}})
        if route == "git/blobs":
            raw = base64.b64decode(body["content"])
            sha = self._sha(raw)
            self.blobs[sha] = raw
            return J(201, {"sha": sha})
        if route == "git/trees" and req.method == "POST":
            tree = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    if e["path"] not in tree:
                        return J(422, {"message": "GitRPC::BadObjectState"})
                    del tree[e["path"]]
                else:
                    tree[e["path"]] = e["sha"]
            tsha = self._sha(json.dumps(tree, sort_keys=True).encode())
            self.trees[tsha] = tree
            return J(201, {"sha": tsha})
        if route.startswith("git/trees/") and req.method == "GET":
            tree = self.trees[route.split("/")[-1]]
            return J(200, {"truncated": False, "tree": [{"path": p, "type": "blob", "sha": s} for p, s in tree.items()]})
        if route == "git/commits" and req.method == "POST":
            csha = self._sha(json.dumps(body, sort_keys=True).encode() + secrets.token_bytes(4))
            self.commits[csha] = {"tree": body["tree"], "parent": body["parents"][0]}
            return J(201, {"sha": csha})
        if route.startswith("git/refs/heads/") and req.method == "PATCH":
            if self.commits[body["sha"]]["parent"] != self.head:
                return J(422, {"message": "Update is not a fast forward"})
            self.head = body["sha"]
            self.commit_count += 1
            return J(200, {"object": {"sha": self.head}})
        if route.startswith("contents/"):
            path = route[len("contents/"):].split("?")[0]
            if req.method == "PUT":
                bsha = self._sha(base64.b64decode(body["content"]))
                self.blobs[bsha] = base64.b64decode(body["content"])
                self._new_commit({path: bsha}, self.head)
                return J(201, {"content": {"path": path}})
            ref = req.url.params.get("ref")
            commit = self.commits[ref] if ref in self.commits else self.commits[self.head]
            bsha = self.trees[commit["tree"]].get(path)
            if bsha is None:
                return J(404, {"message": "Not Found"})
            return httpx.Response(200, content=b"" if req.method == "HEAD" else self.blobs[bsha])
        return J(404, {"message": f"unhandled {req.method} {route}"})


async def _selftest() -> None:
    fake = _FakeGitHub(empty=True)
    keys_v1 = {"v1": secrets.token_bytes(32)}
    path_secret = secrets.token_bytes(32)

    def mk(keys: dict, active: str) -> EncryptedGitHubStorage:
        s = Settings(token="t", repo="o/r", encryption_keys=keys, active_key_id=active,
                     path_secret=path_secret, flush_interval=0.05)
        return EncryptedGitHubStorage(s, transport=httpx.MockTransport(fake.handler))

    st = mk(keys_v1, "v1")
    await st.start()
    base = fake.commit_count

    jpeg = b"\xff\xd8\xff\xe0JFIF-SECRET-PIXELS" * 5000
    await st.put("listings/42/a.jpg", jpeg, "image/jpeg")
    st._cache = _ByteLRU(0)  # force a real read-through next time
    got = await st.get("listings/42/a.jpg")
    assert got.data == jpeg and got.content_type == "image/jpeg", "round trip"
    assert not any(b"SECRET-PIXELS" in b for b in fake.blobs.values()), "plaintext leaked"
    assert all("listings" not in p and "jpg" not in p for t in fake.trees.values() for p in t), "path leaked"
    print("ok  round trip, nothing readable in the repo")

    c0 = fake.commit_count
    infos = await st.put_batch([(f"listings/42/p{i}.jpg", b"x" * 1000 + bytes([i]), "image/jpeg") for i in range(6)])
    assert len(infos) == 6 and fake.commit_count - c0 == 1, f"batch should be 1 commit, got {fake.commit_count - c0}"
    print("ok  6-photo batch = single commit")

    c0 = fake.commit_count
    await asyncio.gather(*(st.put(f"avatars/{i}/z.jpg", b"a" * 100, "image/jpeg") for i in range(20)))
    assert fake.commit_count - c0 <= 2, f"writes not coalesced: {fake.commit_count - c0}"
    print(f"ok  20 concurrent writers coalesced into {fake.commit_count - c0} commit(s)")

    await st.delete("listings/42/p0.jpg")
    await st.delete("listings/42/p0.jpg")           # idempotent
    await st.delete("listings/42/never-existed.jpg")  # missing ok
    st._cache = _ByteLRU(0)
    try:
        await st.get("listings/42/p0.jpg")
        raise AssertionError("deleted object still readable")
    except ObjectNotFound:
        pass
    assert not await st.exists("listings/42/p0.jpg") and await st.exists("listings/42/p1.jpg")
    print("ok  delete is idempotent")

    fake.external_commit("other/instance.bin", b"theirs")  # another dyno wins the race
    await st.put("listings/42/after-race.jpg", b"y" * 10, "image/jpeg")
    assert "other/instance.bin" in fake.trees[fake.commits[fake.head]["tree"]], "external commit lost!"
    print("ok  survived non-fast-forward race without losing the other writer's commit")

    p1, p2 = st._crypto.path_for("listings/42/p1.jpg"), st._crypto.path_for("listings/42/p2.jpg")
    t = fake.trees[fake.commits[fake.head]["tree"]]
    t[p1], t[p2] = t[p2], t[p1]                      # attacker swaps two ciphertexts
    st._cache = _ByteLRU(0)
    try:
        await st.get("listings/42/p1.jpg")
        raise AssertionError("swap not detected")
    except IntegrityError:
        pass
    t[p1], t[p2] = t[p2], t[p1]
    print("ok  swapped / tampered blobs rejected")

    keys_v2 = {"v2": secrets.token_bytes(32), **keys_v1}
    st2 = mk(keys_v2, "v2")
    await st2.start()
    assert (await st2.get("listings/42/p1.jpg")).data.startswith(b"x")
    assert await st2.rewrap("listings/42/p1.jpg") is True and await st2.rewrap("listings/42/p1.jpg") is False
    n = await st2.rewrap_all()
    st3 = mk({"v2": keys_v2["v2"]}, "v2")            # v1 retired
    await st3.start()
    assert (await st3.get("listings/42/p1.jpg")).data.startswith(b"x")
    print(f"ok  key rotation: {n + 1} object(s) re-wrapped, old key retired")

    try:
        await st.put("../etc/passwd", b"x")
        raise AssertionError("bad key accepted")
    except InvalidKey:
        pass
    for s_ in (st, st2, st3):
        await s_.close()
    print("\nALL SELF TESTS PASSED")


async def _smoke() -> None:
    async with EncryptedGitHubStorage.from_env() as st:
        print("health:", await st.health())
        key = f"smoke/{secrets.token_hex(8)}.txt"
        await st.put(key, b"hello encrypted world", "text/plain")
        assert (await st.get(key)).data == b"hello encrypted world"
        await st.delete(key)
        print("smoke test OK")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("cmd", choices=["genkey", "selftest", "smoke"])
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.cmd == "genkey":
        _genkey()
    elif args.cmd == "selftest":
        asyncio.run(_selftest())
    else:
        asyncio.run(_smoke())
    return 0


if __name__ == "__main__":
    sys.exit(main())
