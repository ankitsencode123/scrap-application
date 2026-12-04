"""Direct Supabase Realtime Chat Database Integration.

Stores and queries chat messages from the dedicated real-time Supabase PostgreSQL instance
using a persistent connection pool and non-blocking background mirror writes so live chat
delivery is never delayed by TCP/TLS handshakes.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

import psycopg2
from psycopg2 import pool as pg_pool
from psycopg2.extras import RealDictCursor

from app.core.config import settings

log = logging.getLogger("scrapmart.chat_db")

_pool_lock = threading.Lock()
_pool: Optional[pg_pool.ThreadedConnectionPool] = None
_pool_url: str = ""
_bg_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-sb-mirror")


def _get_raw_url() -> str:
    url = getattr(settings, "CHAT_DATABASE_URL", "")
    if not url:
        return ""
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql://", 1)
    return url


def _get_pool() -> Optional[pg_pool.ThreadedConnectionPool]:
    global _pool, _pool_url
    url = _get_raw_url()
    if not url:
        return None
    if _pool is not None and _pool_url == url:
        return _pool
    with _pool_lock:
        if _pool is not None and _pool_url == url:
            return _pool
        if _pool is not None:
            try:
                _pool.closeall()
            except Exception:
                pass
        _pool = pg_pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=6,
            dsn=url,
            connect_timeout=4,
            options="-c statement_timeout=4000",
        )
        _pool_url = url
        return _pool


@contextmanager
def _pooled_conn() -> Iterator[Any]:
    p = _get_pool()
    if p is None:
        yield None
        return
    conn = p.getconn()
    broken = False
    try:
        if conn.closed:
            p.putconn(conn, close=True)
            conn = p.getconn()
        yield conn
        conn.commit()
    except Exception:
        broken = True
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            p.putconn(conn, close=broken or bool(conn.closed))
        except Exception:
            pass


def insert_supabase_message(
    message_id: str,
    listing_id: str,
    listing_title: str,
    sender_id: str,
    sender_name: str,
    recipient_id: str,
    recipient_name: str,
    body: str,
    client_id: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Inserts a message row into public.messages in the Supabase Realtime project."""
    try:
        with _pooled_conn() as conn:
            if conn is None:
                return None
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO public.messages (
                        message_id, listing_id, listing_title, sender_id, sender_name,
                        recipient_id, recipient_name, body, client_id, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                    RETURNING id, message_id, listing_id, listing_title, sender_id, sender_name,
                              recipient_id, recipient_name, body, client_id, created_at;
                    """,
                    (
                        str(message_id),
                        str(listing_id),
                        listing_title or "Scrap Listing",
                        str(sender_id),
                        sender_name or "User",
                        str(recipient_id),
                        recipient_name or "User",
                        body,
                        client_id,
                        created_at or datetime.now(timezone.utc),
                    ),
                )
                row = cur.fetchone()
                cur.execute("NOTIFY chat_messages, %s;", (str(message_id),))
                return dict(row) if row else None
    except Exception as exc:
        log.warning("Supabase chat DB insert failed: %s", exc)
        return None


def insert_supabase_message_bg(
    *,
    message_id: str,
    listing_id: str,
    listing_title: str,
    sender_id: str,
    sender_name: str,
    recipient_id: str,
    recipient_name: str,
    body: str,
    client_id: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> None:
    """Fire-and-forget background mirror write so WebSocket delivery is never blocked."""
    if not _get_raw_url():
        return
    try:
        _bg_executor.submit(
            insert_supabase_message,
            message_id,
            listing_id,
            listing_title,
            sender_id,
            sender_name,
            recipient_id,
            recipient_name,
            body,
            client_id,
            created_at,
        )
    except Exception as exc:
        log.warning("Could not schedule Supabase chat DB mirror write: %s", exc)


def fetch_supabase_messages(
    user_id: str, listing_id: Optional[str] = None, limit: int = 1000
) -> list[dict[str, Any]]:
    """Queries messages involving user_id from the Supabase Realtime database."""
    try:
        with _pooled_conn() as conn:
            if conn is None:
                return []
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                if listing_id:
                    cur.execute(
                        """
                        SELECT id, message_id, listing_id, listing_title, sender_id, sender_name,
                               recipient_id, recipient_name, body, client_id, created_at
                        FROM public.messages
                        WHERE (sender_id = %s OR recipient_id = %s) AND listing_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s;
                        """,
                        (str(user_id), str(user_id), str(listing_id), limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id, message_id, listing_id, listing_title, sender_id, sender_name,
                               recipient_id, recipient_name, body, client_id, created_at
                        FROM public.messages
                        WHERE sender_id = %s OR recipient_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s;
                        """,
                        (str(user_id), str(user_id), limit),
                    )
                return [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        log.warning("Supabase chat DB fetch failed: %s", exc)
        return []
