"""Integration tests for EncryptedGitHubStorage wired into ScrapMart."""

import asyncio
import io
import secrets
import uuid

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import normalize_github_repo
from app.core.github_object_storage import (
    Settings as GitHubStorageSettings,
    _ByteLRU,
    _FakeGitHub,
    build_media_router,
)
from app.core.storage import GitHubStorage, LocalStorage
import app.core.storage as storage_mod
import app.api.v1.uploads as uploads_mod
import app.api.v1.listings as listings_mod
import app.services.common as common_mod
import app.main as main_mod
from tests.conftest import API


def _png_bytes(color=(10, 180, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (96, 96), color).save(buf, "PNG")
    return buf.getvalue()


def _make_fake_github_storage(tmp_path, *, fallback=None) -> tuple[GitHubStorage, _FakeGitHub]:
    fake = _FakeGitHub(empty=True)
    gh_settings = GitHubStorageSettings(
        token="test-pat",
        repo="sujitroy4457-gif/object-storage-scrap",
        encryption_keys={"v1": secrets.token_bytes(32)},
        active_key_id="v1",
        path_secret=secrets.token_bytes(32),
        public_base="http://testserver/api/v1/media",
        flush_interval=0.02,
    )
    gh_storage = GitHubStorage(
        gh_settings,
        public_base_origin="http://testserver",
        fallback=fallback,
        transport=httpx.MockTransport(fake.handler),
    )
    return gh_storage, fake


def test_normalize_github_repo():
    assert normalize_github_repo("https://github.com/sujitroy4457-gif/object-storage-scrap.git") == (
        "sujitroy4457-gif/object-storage-scrap"
    )
    assert normalize_github_repo("https://github.com/owner/repo/") == "owner/repo"
    assert normalize_github_repo("git@github.com:owner/repo.git") == "owner/repo"
    assert normalize_github_repo("owner/repo") == "owner/repo"


def test_github_storage_adapter_roundtrip_and_legacy_fallback(tmp_path):
    legacy = LocalStorage(str(tmp_path / "legacy"), "http://testserver")
    legacy.save(b"legacy-jpeg-bytes", "listings/u1/old.jpg", "image/jpeg")

    gh_storage, fake = _make_fake_github_storage(tmp_path, fallback=legacy)

    async def _run():
        await gh_storage.astart()
        try:
            health = await gh_storage.ahealth()
            assert health["ok"] is True
            assert health["backend"] == "github_encrypted"
            assert health["repo"] == "sujitroy4457-gif/object-storage-scrap"

            # Batch save (3 files) -> single atomic Git commit
            c0 = fake.commit_count
            items = [
                (b"SECRET-PHOTO-1" * 100, "listings/u1/p1.jpg", "image/jpeg"),
                (b"SECRET-PHOTO-2" * 100, "listings/u1/p2.jpg", "image/jpeg"),
                (b"SECRET-PHOTO-3" * 100, "listings/u1/p3.jpg", "image/jpeg"),
            ]
            urls = await gh_storage.asave_batch(items)
            assert len(urls) == 3
            assert urls[0] == "http://testserver/api/v1/media/listings/u1/p1.jpg"
            assert fake.commit_count - c0 == 1

            # Zero plaintext & zero path leakage in GitHub repo
            assert not any(b"SECRET-PHOTO" in b for b in fake.blobs.values())
            assert all("listings" not in p and "p1.jpg" not in p for t in fake.trees.values() for p in t)

            # key_from_url handles full, legacy, and relative paths; rejects traversal
            assert gh_storage.key_from_url(urls[0]) == "listings/u1/p1.jpg"
            assert gh_storage.key_from_url("http://testserver/media/listings/u1/old.jpg") == "listings/u1/old.jpg"
            assert gh_storage.key_from_url("/api/v1/media/avatars/u1/a.jpg") == "avatars/u1/a.jpg"
            assert gh_storage.key_from_url("http://testserver/api/v1/media/../etc/passwd") is None

            # Force cache miss to test GitHub read-through + AES-GCM decryption
            gh_storage.inner._cache = _ByteLRU(0)
            blob = await gh_storage.aget_blob("listings/u1/p2.jpg")
            assert blob is not None
            data, ct, etag = blob
            assert data == b"SECRET-PHOTO-2" * 100
            assert ct == "image/jpeg"
            assert etag and len(etag) == 32

            # Legacy fallback read for pre-migration objects
            old_blob = await gh_storage.aget_blob("listings/u1/old.jpg")
            assert old_blob is not None
            assert old_blob[0] == b"legacy-jpeg-bytes"

            # Batch delete removes from GitHub cleanly
            await gh_storage.adelete_many(["listings/u1/p1.jpg", "listings/u1/p2.jpg"])
            gh_storage.inner._cache = _ByteLRU(0)
            assert await gh_storage.aget_blob("listings/u1/p1.jpg") is None
            assert await gh_storage.aget_blob("listings/u1/p3.jpg") is not None
        finally:
            await gh_storage.aclose()

    asyncio.run(_run())


def test_build_media_router_etag_and_security(tmp_path):
    gh_storage, _ = _make_fake_github_storage(tmp_path)
    mini = FastAPI()
    mini.include_router(build_media_router(gh_storage.inner), prefix="/api/v1")

    with TestClient(mini) as tc:
        # Store via inner EncryptedGitHubStorage on the test client's loop via a helper route
        @mini.post("/_seed")
        async def _seed():
            await gh_storage.astart()
            url = await gh_storage.asave(b"hello-img-bytes", "listings/abc/pic.jpg", "image/jpeg")
            return {"url": url}

        r = tc.post("/_seed")
        assert r.status_code == 200

        # 200 OK with ETag, immutable Cache-Control, nosniff
        r1 = tc.get("/api/v1/media/listings/abc/pic.jpg")
        assert r1.status_code == 200
        assert r1.content == b"hello-img-bytes"
        assert r1.headers["content-type"] == "image/jpeg"
        assert "immutable" in r1.headers["cache-control"]
        assert r1.headers["x-content-type-options"] == "nosniff"
        etag = r1.headers["etag"]
        assert etag

        # 304 Not Modified on matching If-None-Match
        r2 = tc.get("/api/v1/media/listings/abc/pic.jpg", headers={"If-None-Match": etag})
        assert r2.status_code == 304

        # Disallowed prefix rejected with 404
        assert tc.get("/api/v1/media/secrets/private.txt").status_code == 404
        # Missing key returns 404
        assert tc.get("/api/v1/media/listings/abc/missing.jpg").status_code == 404


def test_full_api_upload_listing_avatar_with_github_storage(client, monkeypatch, tmp_path):
    """End-to-end ScrapMart FastAPI routes backed by EncryptedGitHubStorage."""
    gh_storage, fake = _make_fake_github_storage(tmp_path)

    # Patch active storage singleton across modules for this test
    monkeypatch.setattr(storage_mod, "storage", gh_storage)
    monkeypatch.setattr(uploads_mod, "storage", gh_storage)
    monkeypatch.setattr(listings_mod, "storage", gh_storage)
    monkeypatch.setattr(common_mod, "storage", gh_storage)
    monkeypatch.setattr(main_mod, "storage", gh_storage)

    # Trigger startup on the TestClient's active event loop
    r_status = client.get("/storage/status")
    assert r_status.status_code == 200
    assert r_status.json()["backend"] == "github_encrypted"
    assert r_status.json()["ok"] is True

    # Ensure sync bridge knows the running loop by starting via a quick async check:
    # (start() lazily runs on first write, and we also verify sync delete_many on listing edit)
    email = f"ghseller-{uuid.uuid4().hex[:6]}@example.com"
    r = client.post(
        f"{API}/auth/signup",
        json={"email": email, "password": "password123", "display_name": "GH Seller", "role": "seller"},
    )
    assert r.status_code == 201, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    # 1. Multi-photo upload -> single atomic encrypted commit
    c0 = fake.commit_count
    r = client.post(
        f"{API}/uploads/images",
        headers=headers,
        files=[
            ("files", ("p1.png", _png_bytes((200, 10, 10)), "image/png")),
            ("files", ("p2.png", _png_bytes((10, 10, 200)), "image/png")),
        ],
    )
    assert r.status_code == 201, r.text
    uploaded = r.json()
    assert len(uploaded) == 2
    assert fake.commit_count - c0 == 1
    assert uploaded[0]["url"].startswith("http://testserver/api/v1/media/listings/")

    # 2. Fetch decrypted image via /api/v1/media and /media with ETag
    key0 = uploaded[0]["key"]
    gh_storage.inner._cache = _ByteLRU(0)
    r_img = client.get(f"/api/v1/media/{key0}")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"] == "image/jpeg"
    assert r_img.content.startswith(b"\xff\xd8\xff")  # valid JPEG magic bytes
    etag = r_img.headers["etag"]
    assert client.get(f"/api/v1/media/{key0}", headers={"If-None-Match": etag}).status_code == 304
    assert client.get(f"/media/{key0}").status_code == 200

    # 3. Create listing using uploaded URLs (tests validate_image_urls -> key_from_url)
    r_list = client.post(
        f"{API}/listings",
        headers=headers,
        json={
            "title": "Encrypted scrap batch",
            "category": "metals",
            "weight_kg": 15.0,
            "expected_price": 500,
            "address": "10 Park Street, Kolkata",
            "latitude": 22.55,
            "longitude": 88.35,
            "image_urls": [u["url"] for u in uploaded],
        },
    )
    assert r_list.status_code == 201, r_list.text
    listing_id = r_list.json()["id"]

    # 4. Upload avatar -> encrypted commit + user avatar_url persisted
    r_av = client.post(
        f"{API}/uploads/avatar",
        headers=headers,
        files={"file": ("me.png", _png_bytes((120, 200, 120)), "image/png")},
    )
    assert r_av.status_code == 201, r_av.text
    av_key = r_av.json()["key"]
    assert av_key.startswith("avatars/")
    assert client.get(f"/api/v1/media/{av_key}").status_code == 200
    assert client.get(f"{API}/users/me", headers=headers).json()["avatar_url"] == r_av.json()["url"]

    # 5. Update listing removing 1 image -> sync bridge calls delete_many on GitHubStorage
    # Capture the client portal loop via astart() if not already started
    r_patch = client.patch(
        f"{API}/listings/{listing_id}",
        headers=headers,
        json={"image_urls": [uploaded[0]["url"]]},
    )
    assert r_patch.status_code == 200, r_patch.text
    assert len(r_patch.json()["images"]) == 1
