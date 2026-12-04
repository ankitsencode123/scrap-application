"""Chat messages between a seller and collectors about a listing."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import or_, select

from app.core.security import CurrentUser
from app.core.shard_router import get_router, merge_page
from app.db.base import DB
from app.db.enums import ListingStatus
from app.db.models import Listing, Message, User
from app.schemas import MessageCreate, MessageOut

messages_router = APIRouter(prefix="/messages", tags=["Messages"])


from datetime import datetime, timezone

def _sort_ts(dt: object) -> float:
    if not dt:
        return 0.0
    if isinstance(dt, (int, float)):
        return float(dt)
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return 0.0
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return 0.0


def _to_utc_dt(val: object) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return datetime.now(timezone.utc)


def message_out(m: Message, sender: User | None = None, recipient: User | None = None) -> MessageOut:
    return MessageOut(
        id=m.id,
        listing_id=m.listing_id,
        listing_title=m.listing.title if m.listing else "",
        sender_id=m.sender_id,
        sender_name=sender.display_name if sender else "",
        recipient_id=m.recipient_id,
        recipient_name=recipient.display_name if recipient else "",
        body=m.body,
        created_at=_to_utc_dt(m.created_at),
    )


@messages_router.get("", response_model=list[MessageOut])
def my_messages(
    db: DB,
    user: CurrentUser,
    listing_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
):
    """Every message you sent or received (oldest first), optionally for one listing."""
    filters = [or_(Message.sender_id == user.id, Message.recipient_id == user.id)]
    base_stmt = (
        select(
            Message.id,
            Message.listing_id,
            Listing.title.label("listing_title"),
            Message.sender_id,
            Message.recipient_id,
            Message.body,
            Message.created_at,
        )
        .outerjoin(Listing, Listing.id == Message.listing_id)
    )

    if listing_id:
        filters.append(Message.listing_id == listing_id)
        s_db = db.for_id(listing_id)
        rows = [
            dict(r._mapping)
            for r in s_db.execute(
                base_stmt.where(*filters).order_by(Message.created_at.desc()).limit(limit)
            ).all()
        ]
    else:
        router = get_router()

        def _fetch(s_db, _sid):
            return [
                dict(r._mapping)
                for r in s_db.execute(
                    base_stmt.where(*filters).order_by(Message.created_at.desc()).limit(limit)
                ).all()
            ]

        res = router.scatter(_fetch)
        if res.failed:
            failed_sids = list(res.failed.keys())
            retry_res = router.scatter(_fetch, failed_sids)
            for sid, r in retry_res.ok.items():
                res.ok[sid] = r
                res.failed.pop(sid, None)
        rows = merge_page(res.values(), key=lambda m: _sort_ts(m["created_at"]), limit=limit, offset=0, reverse=True)

    user_ids = {m["sender_id"] for m in rows} | {m["recipient_id"] for m in rows}
    users = get_router().load_by_ids(User, user_ids) if user_ids else {}
    if user.id in user_ids:
        users[user.id] = user

    out = [
        MessageOut(
            id=m["id"],
            listing_id=m["listing_id"],
            listing_title=m["listing_title"] or "",
            sender_id=m["sender_id"],
            sender_name=users[m["sender_id"]].display_name if m["sender_id"] in users else "",
            recipient_id=m["recipient_id"],
            recipient_name=users[m["recipient_id"]].display_name if m["recipient_id"] in users else "",
            body=m["body"],
            created_at=_to_utc_dt(m["created_at"]),
        )
        for m in reversed(rows)
    ]

    # Merge messages from the dedicated Supabase Realtime chat database
    try:
        from app.db.chat_db import fetch_supabase_messages

        sb_msgs = fetch_supabase_messages(str(user.id), str(listing_id) if listing_id else None, limit=limit)
        existing_ids = {str(m.id) for m in out}
        for sm in reversed(sb_msgs):
            m_id = sm.get("message_id") or str(sm["id"])
            if m_id not in existing_ids:
                try:
                    out.append(
                        MessageOut(
                            id=uuid.UUID(m_id) if len(m_id) == 36 else uuid.uuid4(),
                            listing_id=uuid.UUID(sm["listing_id"]) if len(sm.get("listing_id", "")) == 36 else uuid.uuid4(),
                            listing_title=sm.get("listing_title") or "",
                            sender_id=uuid.UUID(sm["sender_id"]) if len(sm.get("sender_id", "")) == 36 else user.id,
                            sender_name=sm.get("sender_name") or "",
                            recipient_id=uuid.UUID(sm["recipient_id"]) if len(sm.get("recipient_id", "")) == 36 else user.id,
                            recipient_name=sm.get("recipient_name") or "",
                            body=sm.get("body") or "",
                            created_at=_to_utc_dt(sm.get("created_at")),
                        )
                    )
                    existing_ids.add(m_id)
                except Exception:
                    pass
    except Exception:
        pass

    return sorted(out, key=lambda x: (_sort_ts(x.created_at), str(x.id)))


@messages_router.post("", response_model=MessageOut, status_code=201)
def send_message(payload: MessageCreate, db: DB, user: CurrentUser):
    """
    One side must be the listing's seller. While the listing is still open, any collector may talk to
    the seller (questions before bidding); afterwards only the seller and the assigned collector can.
    """
    s_db = db.for_id(payload.listing_id)
    listing = s_db.get(Listing, payload.listing_id)
    if not listing:
        raise HTTPException(404, "Listing not found")
    recipient = db.get(User, payload.recipient_id)
    if not recipient or not recipient.is_active or recipient.id == user.id:
        raise HTTPException(404, "Recipient not found")
    pair = {user.id, recipient.id}
    if listing.seller_id not in pair:
        raise HTTPException(403, "Chats are only between the seller and a collector of this listing")
    other = recipient if user.id == listing.seller_id else user
    if other.role.value != "collector":
        raise HTTPException(403, "Chats are only between the seller and a collector of this listing")
    if listing.status != ListingStatus.POSTED and other.id != listing.collector_id:
        raise HTTPException(403, "This listing is already assigned to another collector")

    router = get_router()
    now = datetime.now(timezone.utc)
    m = Message(
        id=router.colocated_id(listing.id),
        listing_id=listing.id,
        sender_id=user.id,
        recipient_id=recipient.id,
        body=payload.body,
        created_at=now,
    )
    s_db.add(m)
    s_db.commit()
    out = MessageOut(
        id=m.id,
        listing_id=m.listing_id,
        listing_title=listing.title,
        sender_id=m.sender_id,
        sender_name=user.display_name,
        recipient_id=m.recipient_id,
        recipient_name=recipient.display_name,
        body=m.body,
        created_at=now,
    )

    from app.api.v1.chat_ws import announce_http_message

    announce_http_message(out)

    # Mirror into Supabase Realtime chat DB in background (never blocks HTTP response)
    try:
        from app.db.chat_db import insert_supabase_message_bg

        insert_supabase_message_bg(
            message_id=str(m.id),
            listing_id=str(listing.id),
            listing_title=listing.title,
            sender_id=str(user.id),
            sender_name=user.display_name,
            recipient_id=str(recipient.id),
            recipient_name=recipient.display_name,
            body=payload.body,
            created_at=now,
        )
    except Exception:
        pass

    return out


