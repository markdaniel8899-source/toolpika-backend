"""Supabase Storage helpers for the Ultron chat memory.

The chat memory is meant to live in the ``admin_chat_messages`` table, but
creating that table needs a database migration that cannot be run from the
application. Until the migration is applied, the memory is kept in a private
Storage bucket instead: one JSON file per session, written with the
service-role key, so only the backend can read it.

The bucket is created on demand and every failure is swallowed: the chat
keeps working with the history the browser sends.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

from app.services import supabase_client

log = structlog.get_logger(__name__)

BUCKET = "admin-chat-memory"
PREFIX = "sessions"

# A session file is a rolling window of turns, so it stays small.
MAX_TURNS = 20
MAX_CONTENT = 4000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _since() -> datetime:
    return _now() - timedelta(hours=24)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _safe_name(session_id: str) -> str:
    """Turn a session id into a safe object name.

    Session ids come from the browser, so they may hold anything. Only
    letters, digits, dash and underscore survive, which keeps the path
    inside the bucket.
    """
    clean = "".join(
        char if (char.isalnum() or char in "-_") else "-" for char in (session_id or "")
    )
    return clean[:120] or "default"


def _bucket() -> Any:
    """Return the storage bucket, creating it the first time."""
    client = supabase_client.get_client()
    storage = client.storage
    try:
        if not storage.get_bucket(BUCKET):
            storage.create_bucket(
                BUCKET,
                name=BUCKET,
                options={"public": False, "file_size_limit": 1048576},
            )
    except Exception as exc:  # noqa: BLE001 - the bucket may already exist
        log.debug("chat_storage_bucket_check_failed", error=str(exc))
    return storage.from_(BUCKET)


def _path(session_id: str) -> str:
    return f"{PREFIX}/{_safe_name(session_id)}.json"


def _read(session_id: str) -> dict[str, Any]:
    """Read one session file, or an empty structure when it is missing."""
    try:
        raw = _bucket().download(_path(session_id))
    except Exception as exc:  # noqa: BLE001 - a missing file is normal
        log.debug("chat_storage_read_failed", error=str(exc))
        return {"turns": []}

    if not raw:
        return {"turns": []}
    try:
        payload = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a corrupt file is ignored
        log.warning("chat_storage_parse_failed", error=str(exc))
        return {"turns": []}
    if not isinstance(payload, dict):
        return {"turns": []}
    turns = payload.get("turns")
    return {"turns": turns if isinstance(turns, list) else []}


def _write(session_id: str, turns: list[dict[str, Any]]) -> None:
    """Write the rolling window back to the session file."""
    body = json.dumps({"turns": turns[-MAX_TURNS:]}, ensure_ascii=False)
    try:
        _bucket().upload(
            _path(session_id),
            body.encode("utf-8"),
            {"upsert": "true", "content_type": "application/json"},
        )
    except Exception as exc:  # noqa: BLE001 - memory must never break the chat
        log.warning("chat_storage_write_failed", error=str(exc))


def load_turns(session_id: str, limit: int = MAX_TURNS) -> list[dict[str, str]]:
    """Load the turns of one session that are inside the 24-hour window."""
    cutoff = _since()
    turns: list[dict[str, str]] = []
    for turn in _read(session_id)["turns"]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "").strip()
        if role not in {"user", "assistant"} or not content:
            continue
        created_at = str(turn.get("created_at") or "")
        try:
            stamp = datetime.fromisoformat(created_at)
        except ValueError:
            stamp = _now()
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if stamp < cutoff:
            continue
        turns.append({"role": role, "content": content})
    return turns[-limit:]


def load_pending_action(session_id: str) -> dict[str, Any]:
    """The pending action the assistant proposed last in this session.

    An empty action means the proposal was denied or already executed, so
    the card is closed.
    """
    for turn in reversed(_read(session_id)["turns"]):
        if not isinstance(turn, dict):
            continue
        metadata = turn.get("metadata")
        if not isinstance(metadata, dict) or "pending_action" not in metadata:
            continue
        pending = metadata.get("pending_action")
        return pending if isinstance(pending, dict) else {}
    return {}


def append_turn(
    session_id: str,
    role: str,
    content: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Persist one turn in the session file."""
    turns = list(_read(session_id)["turns"])
    turns.append(
        {
            "role": role,
            "content": str(content)[:MAX_CONTENT],
            "metadata": metadata or {},
            "created_at": _iso(_now()),
        }
    )
    _write(session_id, turns)


def purge_expired() -> None:
    """Delete the session files that fell out of the 24-hour window."""
    cutoff = _since()
    try:
        bucket = _bucket()
        files = bucket.list(PREFIX)
    except Exception as exc:  # noqa: BLE001
        log.warning("chat_storage_purge_failed", error=str(exc))
        return

    expired: list[str] = []
    for item in files or []:
        name = str(item.get("name") or "")
        if not name.endswith(".json"):
            continue
        updated_at = str(item.get("updated_at") or "")
        try:
            stamp = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp < cutoff:
            expired.append(name)

    if not expired:
        return
    try:
        bucket.remove(expired)
        log.info("chat_storage_purged", files=len(expired))
    except Exception as exc:  # noqa: BLE001
        log.warning("chat_storage_purge_remove_failed", error=str(exc))
