"""Supabase client factory and table helpers."""

from __future__ import annotations

from typing import Any

import structlog

from app.config import settings

log = structlog.get_logger(__name__)


def get_client() -> Any:
    """Create a Supabase client with the service-role key."""
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise RuntimeError("Supabase credentials are not configured")
    try:
        from supabase import create_client
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise RuntimeError("supabase package is not installed") from exc
    return create_client(settings.supabase_url, settings.supabase_service_role_key)


def upsert(table: str, rows: list[dict[str, Any]], on_conflict: str) -> list[dict[str, Any]]:
    """Idempotently insert rows into a Supabase table."""
    if not rows:
        return []
    try:
        response = (
            get_client().table(table).upsert(rows, on_conflict=on_conflict).execute()
        )
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_upsert_failed", table=table, error=str(exc))
        raise


def insert(table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert rows and return exactly what the database stored.

    A failed write is never swallowed: the error, the row count and the
    offending payload are logged before the exception is re-raised, so a lost
    research run is visible in the logs instead of silently disappearing.
    """
    if not rows:
        return []
    try:
        response = get_client().table(table).insert(rows).execute()
    except Exception as exc:
        log.error(
            "supabase_insert_failed",
            table=table,
            rows=len(rows),
            error=str(exc),
            payload=rows,
        )
        raise

    inserted = list(response.data or [])
    if len(inserted) != len(rows):
        log.warning(
            "supabase_insert_partial",
            table=table,
            expected=len(rows),
            inserted=len(inserted),
        )
    log.info("supabase_insert_ok", table=table, inserted=len(inserted))
    return inserted


def select(table: str, columns: str = "*") -> list[dict[str, Any]]:
    """Select rows from a Supabase table."""
    try:
        response = get_client().table(table).select(columns).execute()
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_select_failed", table=table, error=str(exc))
        raise


def select_in(
    table: str, columns: str, column: str, values: list[Any]
) -> list[dict[str, Any]]:
    """Select the rows whose column matches any of the given values."""
    if not values:
        return []
    try:
        response = (
            get_client().table(table).select(columns).in_(column, values).execute()
        )
        return list(response.data or [])
    except Exception as exc:
        log.error(
            "supabase_select_in_failed",
            table=table,
            column=column,
            error=str(exc),
        )
        raise


def delete(table: str, filters: dict[str, Any]) -> list[dict[str, Any]]:
    """Delete rows matching equality filters and return the deleted rows."""
    try:
        query = get_client().table(table).delete()
        for key, value in filters.items():
            query = query.eq(key, value)
        response = query.execute()
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_delete_failed", table=table, error=str(exc))
        raise


def delete_in(
    table: str, column: str, values: list[Any]
) -> list[dict[str, Any]]:
    """Delete every row whose column matches any of the given values."""
    if not values:
        return []
    try:
        response = (
            get_client().table(table).delete().in_(column, values).execute()
        )
        return list(response.data or [])
    except Exception as exc:
        log.error(
            "supabase_delete_in_failed",
            table=table,
            column=column,
            error=str(exc),
        )
        raise


def select_recent(
    table: str,
    columns: str,
    since: str,
    filters: dict[str, Any] | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Select recent rows (newest first) created at or after ``since``."""
    try:
        query = get_client().table(table).select(columns).gte("created_at", since)
        for key, value in (filters or {}).items():
            query = query.eq(key, value)
        response = query.order("created_at", desc=True).limit(limit).execute()
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_select_recent_failed", table=table, error=str(exc))
        raise


def delete_older_than(
    table: str,
    column: str,
    cutoff: str,
) -> list[dict[str, Any]]:
    """Delete rows whose ``column`` is older than ``cutoff``."""
    try:
        response = get_client().table(table).delete().lt(column, cutoff).execute()
        return list(response.data or [])
    except Exception as exc:
        log.error(
            "supabase_delete_older_than_failed",
            table=table,
            column=column,
            error=str(exc),
        )
        raise


def select_where(
    table: str, columns: str = "*", **filters: Any
) -> list[dict[str, Any]]:
    """Select rows matching equality filters."""
    try:
        query = get_client().table(table).select(columns)
        for key, value in filters.items():
            query = query.eq(key, value)
        response = query.execute()
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_select_failed", table=table, error=str(exc))
        raise


def update(
    table: str, values: dict[str, Any], filters: dict[str, Any]
) -> list[dict[str, Any]]:
    """Update rows matching equality filters and return the changed rows."""
    try:
        query = get_client().table(table).update(values)
        for key, value in filters.items():
            query = query.eq(key, value)
        response = query.execute()
        return list(response.data or [])
    except Exception as exc:
        log.error("supabase_update_failed", table=table, error=str(exc))
        raise
