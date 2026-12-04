"""Image upload endpoints."""

import asyncio
import uuid
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile

from app.core.config import settings
from app.core.security import CurrentUser, SellerUser
from app.core.shard_router import get_router
from app.core.storage import process_image, storage
from app.db.models import User
from app.schemas import UploadedImage

uploads_router = APIRouter(prefix="/uploads", tags=["Uploads"])


# ---------------------------------------------------------------- UPLOADS ---
@uploads_router.post("/images", response_model=list[UploadedImage], status_code=201)
async def upload_images(
    seller: SellerUser,
    files: Annotated[list[UploadFile], File(description="1-6 scrap photos")],
):
    """Upload scrap photos to cloud storage in parallel. Use the returned URLs in POST /listings."""
    if not files:
        raise HTTPException(400, "No files provided")
    if len(files) > settings.MAX_LISTING_IMAGES:
        raise HTTPException(400, f"Upload at most {settings.MAX_LISTING_IMAGES} images at a time")

    # Read raw bytes asynchronously from request buffer
    items_to_process: list[tuple[str, bytes]] = []
    for f in files:
        raw = await f.read(settings.MAX_IMAGE_BYTES + 1)
        if len(raw) > settings.MAX_IMAGE_BYTES:
            raise HTTPException(413, f"{f.filename}: image exceeds {settings.MAX_IMAGE_BYTES // (1024 * 1024)} MB")
        items_to_process.append((f.filename or "photo.jpg", raw))

    def _process(item: tuple[str, bytes]) -> tuple[bytes, str, str]:
        _, raw = item
        data = process_image(raw)
        key = f"listings/{seller.id}/{uuid.uuid4().hex}.jpg"
        return (data, key, "image/jpeg")

    # In-memory image processing off the event loop in parallel
    if len(items_to_process) == 1:
        processed_items = [await asyncio.to_thread(_process, items_to_process[0])]
    else:
        processed_items = list(
            await asyncio.gather(*(asyncio.to_thread(_process, item) for item in items_to_process))
        )

    # Atomic batch save (single group commit for GitHub Object Storage, single round-trip for Supabase)
    urls = await storage.asave_batch(processed_items)
    return [
        UploadedImage(url=url, key=key)
        for url, (_, key, _) in zip(urls, processed_items)
    ]


@uploads_router.post("/avatar", response_model=UploadedImage, status_code=201)
async def upload_avatar(
    user: CurrentUser,
    file: Annotated[UploadFile, File(description="Profile photo")],
):
    """Upload profile photo for both Seller and Collector and update avatar_url."""
    raw = await file.read(settings.MAX_IMAGE_BYTES + 1)
    if len(raw) > settings.MAX_IMAGE_BYTES:
        raise HTTPException(413, f"Image exceeds {settings.MAX_IMAGE_BYTES // (1024 * 1024)} MB")

    data = await asyncio.to_thread(process_image, raw, 512)
    key = f"avatars/{user.id}/{uuid.uuid4().hex}.jpg"
    url = await storage.asave(data, key, "image/jpeg")

    # Update user's avatar_url in the corresponding shard safely on a worker thread
    def _update_avatar_sync() -> None:
        with get_router().session_for(user.id) as s_db:
            u = s_db.get(User, user.id)
            if u:
                u.avatar_url = url
                s_db.commit()

    await asyncio.to_thread(_update_avatar_sync)
    return UploadedImage(url=url, key=key)
