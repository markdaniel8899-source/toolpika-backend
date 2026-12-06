"""Short-lived conversational memory for Ultron (24-hour window).

The admin UI sends the current turn plus the session it belongs to. The
backend keeps the turns in Supabase so the intent router can resolve phrases
like "teno", "sari" or "all of them" against the records that were just
listed - even after a refresh or on another device.

The turns live in the ``admin_chat_messages`` table. That table needs a
migration, so until it is applied the same data is kept in a private
Storage bucket instead (see :mod:`app.services.chat_storage`). Both stores
hold the same shape, so the rest of the engine does not care which one is in
use.

Everything here is best effort: if the store is unreachable, the chat keeps
working with the history the browser sends and the memory layer stays empty.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

from app.services import chat_storage, supabase_client

log = structlog.get_logger(__name__)

TABLE = "admin_chat_messages"
WINDOW_HOURS = 24
MAX_TURNS = 20
MAX_METADATA_ROWS = 10

# The table is checked once: after the first successful read it is used for
# every later turn, and until then the storage fallback takes over.
_table_lock = threading.Lock()
_table_available: bool | None = None


def _since() -> str:
    """The ISO timestamp of the start of the 24-hour window."""
    return (datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS)).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scope(session_id: str, user_id: str | None) -> dict[str, Any]:
    """Filter rows to one session, and to one admin when we know who they are."""
    filters: dict[str, Any] = {"session_id": session_id}
    if user_id:
        filters["user_id"] = user_id
    return filters


def _table_is_ready() -> bool:
    """Whether the ``admin_chat_messages`` table can be used.

    The table only exists once its migration has been applied. The first read
    decides which store is used, and the answer is remembered for the life of
    the process.
    """
    global _table_available
    if _table_available is not None:
        return _table_available
    with _table_lock:
        if _table_available is not None:
            return _table_available
        try:
            supabase_client.select_recent(
                TABLE,
                "role",
                _since(),
                {"session_id": "__probe__"},
                1,
            )
            _table_available = True
            log.info("chat_memory_table_ready")
        except Exception as exc:  # noqa: BLE001 - fall back to storage
            _table_available = False
            log.info("chat_memory_table_missing", error=str(exc))
        return _table_available


def load_turns(
    session_id: str,
    user_id: str | None = None,
    limit: int = MAX_TURNS,
) -> list[dict[str, str]]:
    """Load the newest turns inside the 24-hour window, oldest first."""
    if not _table_is_ready():
        return chat_storage.load_turns(session_id, limit)

    try:
        rows = supabase_client.select_recent(
            TABLE,
            "role,content,metadata,created_at",
            _since(),
            _scope(session_id, user_id),
            limit,
        )
    except Exception as exc:  # noqa: BLE001 - chat still works without memory
        log.warning("chat_memory_load_failed", error=str(exc))
        return []

    turns: list[dict[str, str]] = []
    for row in reversed(rows):
        role = str(row.get("role") or "")
        content = str(row.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            turns.append({"role": role, "content": content})
    return turns[-limit:]


def load_pending_action(
    session_id: str,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Return the pending action the assistant proposed in this session.

    This is what lets "teno ko remove ker do" resolve to the exact records
    that were listed a turn earlier instead of asking the question again.

    The newest turn that mentions a pending action wins - including an empty
    one, which is how a denied or executed proposal clears the card.
    """
    if not _table_is_ready():
        return chat_storage.load_pending_action(session_id)

    try:
        rows = supabase_client.select_recent(
            TABLE,
            "metadata,created_at",
            _since(),
            _scope(session_id, user_id),
            MAX_METADATA_ROWS,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("chat_memory_pending_failed", error=str(exc))
        return {}

    for row in rows:
        metadata = row.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        if "pending_action" not in metadata:
            continue
        pending = metadata.get("pending_action")
        if isinstance(pending, dict):
            return pending
    return {}


def append_turn(
    session_id: str,
    role: str,
    content: str,
    user_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Persist one turn. Failures are logged, never raised."""
    if not _table_is_ready():
        chat_storage.append_turn(session_id, role, content, metadata)
        return

    row = {
        "session_id": session_id,
        "user_id": user_id,
        "role": role,
        "content": str(content)[:4000],
        "metadata": metadata or {},
        "created_at": _now(),
    }
    try:
        supabase_client.insert(TABLE, [row])
    except Exception as exc:  # noqa: BLE001 - never break the chat over memory
        log.warning("chat_memory_append_failed", error=str(exc))
        chat_storage.append_turn(session_id, role, content, metadata)


def purge_expired() -> None:
    """Delete rows older than the 24-hour window."""
    if not _table_is_ready():
        chat_storage.purge_expired()
        return

    try:
        supabase_client.delete_older_than(TABLE, "created_at", _since())
    except Exception as exc:  # noqa: BLE001
        log.warning("chat_memory_purge_failed", error=str(exc))
        chat_storage.purge_expired()
