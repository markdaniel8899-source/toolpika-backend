"""Context builder for the AI strategist (RAG over the live tool catalogue).

The registry JSON is the source of truth for what Toolpika ships. Supabase
only holds admin overrides and usage counters, so a deployment with no
database rows still describes all 100 live tools.
"""

from __future__ import annotations

import structlog

from app.services import supabase_client
from app.services.tool_registry import load_registry_tools, registry_category_counts

log = structlog.get_logger(__name__)

LIVE_STATUSES = {"live", "published", "active"}

# Last-resort inventory used only when the registry file is missing, so the
# strategist never claims the site is empty.
FALLBACK_TOOLS: tuple[tuple[str, str], ...] = (
    ("word-counter", "Word Counter"),
    ("case-converter", "Case Converter"),
    ("image-compressor", "Image Compressor"),
    ("json-formatter", "JSON Formatter"),
    ("unit-converter", "Unit Converter"),
    ("password-generator", "Password Generator"),
    ("url-encoder", "URL Encoder / Decoder"),
    ("base64-encoder", "Base64 Encoder / Decoder"),
)


def _supabase_tools() -> list[dict[str, str]]:
    """Return published tools from Supabase, or an empty list when offline."""
    try:
        rows = supabase_client.select("tools", "slug,title,status,category")
    except Exception as exc:  # noqa: BLE001 - chat must survive DB outages
        log.warning("context_builder_db_failed", error=str(exc))
        return []

    tools: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        slug = str(row.get("slug") or "").strip()
        status = str(row.get("status") or "live").strip().lower()
        if not slug or slug in seen or status not in LIVE_STATUSES:
            continue
        seen.add(slug)
        tools.append(
            {
                "slug": slug,
                "name": str(row.get("title") or slug.replace("-", " ").title()),
                "category": str(row.get("category") or ""),
            }
        )
    return tools


def get_existing_tools() -> list[dict[str, str]]:
    """Return every live tool: the registry first, then Supabase-only extras."""
    tools: list[dict[str, str]] = []
    seen: set[str] = set()

    for tool in load_registry_tools():
        seen.add(tool["slug"])
        tools.append(
            {
                "slug": tool["slug"],
                "name": tool["name"],
                "category": tool["category"],
            }
        )

    for tool in _supabase_tools():
        if tool["slug"] in seen:
            continue
        seen.add(tool["slug"])
        tools.append(tool)

    if not tools:
        tools = [
            {"slug": slug, "name": name, "category": ""}
            for slug, name in FALLBACK_TOOLS
        ]
    return tools


def get_category_summary() -> str:
    """Return a compact ``category: count`` summary of the live catalogue."""
    counts = registry_category_counts()
    if not counts:
        counts = {}
        for tool in get_existing_tools():
            category = tool["category"] or "other"
            counts[category] = counts.get(category, 0) + 1
    return ", ".join(f"{category}: {count}" for category, count in sorted(counts.items()))


def get_existing_tools_context() -> str:
    """Format the live catalogue for injection into the system prompt."""
    tools = get_existing_tools()
    lines = [f"- {tool['name']} (slug: {tool['slug']})" for tool in tools]
    return (
        f"Published tools currently on Toolpika ({len(lines)} total).\n"
        f"Per category: {get_category_summary()}\n"
        "Tools:\n" + "\n".join(lines)
    )
