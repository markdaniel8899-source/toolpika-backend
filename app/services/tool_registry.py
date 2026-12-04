"""Access to the canonical tool registry that ships with the backend.

``data/tools_registry.json`` mirrors ``frontend/src/lib/tools/registry.ts`` and
is the authoritative list of what Toolpika already offers. The research scout
and the strategist both read it so they never propose a tool that already
exists under a different name.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = BACKEND_ROOT / "data" / "tools_registry.json"


@lru_cache(maxsize=1)
def load_registry_tools() -> tuple[dict[str, str], ...]:
    """Return every shipped live tool as ``slug``/``name``/``category``/``description``.

    Returns an empty tuple when the registry file is missing or unreadable so
    callers can fall back to Supabase without crashing.
    """
    try:
        raw = REGISTRY_PATH.read_text(encoding="utf-8")
        payload: Any = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("tool_registry_unreadable", path=str(REGISTRY_PATH), error=str(exc))
        return ()

    rows = payload if isinstance(payload, list) else payload.get("tools", [])
    if not isinstance(rows, list):
        log.warning("tool_registry_unexpected_shape", path=str(REGISTRY_PATH))
        return ()

    tools: list[dict[str, str]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        name = str(item.get("title") or "").strip()
        if not slug or not name:
            continue
        if str(item.get("status") or "live").strip().lower() != "live":
            continue
        tools.append(
            {
                "slug": slug,
                "name": name,
                "category": str(item.get("category") or "").strip(),
                "description": str(item.get("description") or "").strip(),
            }
        )
    return tuple(tools)


@lru_cache(maxsize=1)
def registry_titles() -> tuple[str, ...]:
    """Return the titles of every shipped tool."""
    return tuple(tool["name"] for tool in load_registry_tools())


@lru_cache(maxsize=1)
def registry_slugs() -> tuple[str, ...]:
    """Return the slugs of every shipped tool."""
    return tuple(tool["slug"] for tool in load_registry_tools())


def registry_category_counts() -> dict[str, int]:
    """Count shipped tools per category."""
    counts: dict[str, int] = {}
    for tool in load_registry_tools():
        category = tool["category"] or "other"
        counts[category] = counts.get(category, 0) + 1
    return counts
