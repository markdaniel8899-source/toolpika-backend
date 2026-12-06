"""RAG context for Ultron, Toolpika's internal Admin AI Co-Pilot.

The context is assembled from two live sources:

* ``data/tools_registry.json`` - the authoritative list of the shipped tools
  and their default category.
* Supabase - the admin overrides and the operational tables: ``tools`` (SEO
  overrides), ``posts`` (the blog and its RAG columns), ``inbox_messages``
  (user tool requests, bug reports and feedback) and ``tool_ideas`` (the
  research inbox).

Every Supabase read degrades to an empty section instead of raising, so a
database outage never breaks the chat. Three levels of detail are available:

``summary``
    Counts only - used for greetings.
``catalogue``
    The snapshot plus the full tool list - used for strategy chat.
``full``
    Everything, including the SEO, blog, feedback and research audits - used
    for site audits and competitor comparisons.
"""

from __future__ import annotations

import json
from typing import Any

import structlog

from app.services import supabase_client
from app.services.tool_registry import load_registry_tools

log = structlog.get_logger(__name__)

LIVE_STATUSES = {"live", "published", "active"}

# How much detail goes into the prompt. The lists are exact, but capped so a
# single prompt stays inside a sane token budget.
MAX_LISTED_TOOLS = 30
MAX_LISTED_POSTS = 60
MAX_LISTED_REQUESTS = 25
MAX_LISTED_IDEAS = 30

# The RAG columns live in a later migration, so the posts table is read with
# the full column list first and falls back to the base columns.
POSTS_RAG_COLUMNS = (
    "id,slug,title,status,seo_title,seo_description,seo_score,views,"
    "tool_slug,category,quick_answer,faq_json,created_at"
)
POSTS_BASE_COLUMNS = "id,slug,title,status,seo_title,seo_description,seo_score,views"

# The feedback table has had a few names across deployments.
REQUEST_TABLES: tuple[tuple[str, str], ...] = (
    ("inbox_messages", "id,type,name,email,tool_name,description,status,created_at"),
    ("tool_requests", "*"),
    ("inbox", "*"),
)

# Last-resort inventory used only when the registry file is missing, so the
# co-pilot never claims the site is empty.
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


# --------------------------------------------------------------------------- #
# Low level helpers
# --------------------------------------------------------------------------- #


def _safe_select(table: str, columns: str = "*") -> list[dict[str, Any]]:
    """Select rows and return [] when the table or column does not exist."""
    try:
        return supabase_client.select(table, columns)
    except Exception as exc:  # noqa: BLE001 - chat must survive DB outages
        log.warning("context_builder_query_failed", table=table, error=str(exc))
        return []


def _first_available(
    candidates: tuple[tuple[str, str], ...],
) -> tuple[str, list[dict[str, Any]]]:
    """Try each ``(table, columns)`` pair and return the first that works."""
    for table, columns in candidates:
        try:
            return table, supabase_client.select(table, columns)
        except Exception as exc:  # noqa: BLE001 - try the next candidate
            log.warning("context_builder_query_failed", table=table, error=str(exc))
    return "", []


def _text(value: Any) -> str:
    """Return a trimmed string for any value."""
    if value is None:
        return ""
    return " ".join(str(value).split())


def _has_value(value: Any) -> bool:
    """Whether a column carries real content."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True


def _faq_count(value: Any) -> int:
    """Count the questions inside a stored FAQ payload."""
    if value is None:
        return 0
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return 0
    if isinstance(value, dict):
        value = value.get("mainEntity") or value.get("questions") or []
    if not isinstance(value, list):
        return 0
    return len(value)


def _list_with_overflow(values: list[str], limit: int) -> str:
    """Render an exact list, capped with an explicit overflow count."""
    if not values:
        return "none"
    if len(values) <= limit:
        return ", ".join(values)
    remaining = len(values) - limit
    return f"{', '.join(values[:limit])} (+{remaining} more)"


# --------------------------------------------------------------------------- #
# Catalogue
# --------------------------------------------------------------------------- #


def _hidden_tool_slugs() -> set[str]:
    """The slugs the admin removed from the live catalogue.

    A removed tool is hidden in two places: the ``site_settings.hidden_tools``
    list and the ``tools.status = "hidden"`` rows. Both are read here so the
    co-pilot never offers, counts or audits a tool that is no longer live.
    """
    slugs: set[str] = set()
    for row in _safe_select("site_settings", "key,value"):
        if _text(row.get("key")) != "hidden_tools":
            continue
        for slug in _text(row.get("value")).split(","):
            clean = slug.strip()
            if clean:
                slugs.add(clean)
    for row in _safe_select("tools", "slug,status"):
        if _text(row.get("status")).lower() == "hidden":
            slug = _text(row.get("slug"))
            if slug:
                slugs.add(slug)
    return slugs


def _supabase_tools() -> list[dict[str, str]]:
    """Return published tools from Supabase, or an empty list when offline."""
    rows = _safe_select("tools", "slug,title,status,category")
    tools: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        slug = _text(row.get("slug"))
        status = _text(row.get("status") or "live").lower()
        if not slug or slug in seen or status not in LIVE_STATUSES:
            continue
        seen.add(slug)
        tools.append(
            {
                "slug": slug,
                "name": _text(row.get("title")) or slug.replace("-", " ").title(),
                "category": _text(row.get("category")),
            }
        )
    return tools


def get_existing_tools() -> list[dict[str, str]]:
    """Return every live tool: the registry first, then Supabase-only extras."""
    hidden = _hidden_tool_slugs()
    tools: list[dict[str, str]] = []
    seen: set[str] = set()

    for tool in load_registry_tools():
        if tool["slug"] in hidden:
            continue
        seen.add(tool["slug"])
        tools.append(
            {
                "slug": tool["slug"],
                "name": tool["name"],
                "category": tool["category"],
            }
        )

    for tool in _supabase_tools():
        if tool["slug"] in seen or tool["slug"] in hidden:
            continue
        seen.add(tool["slug"])
        tools.append(tool)

    if not tools:
        tools = [
            {"slug": slug, "name": name, "category": ""}
            for slug, name in FALLBACK_TOOLS
            if slug not in hidden
        ]
    return tools


def get_category_summary() -> str:
    """Return a compact ``category: count`` summary of the live catalogue.

    The counts come from the live tool list, so a removed tool is not counted
    and the summary matches what the site actually shows.
    """
    counts: dict[str, int] = {}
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


# --------------------------------------------------------------------------- #
# Audits
# --------------------------------------------------------------------------- #


def get_tools_audit() -> dict[str, Any]:
    """Audit the live tools against their Supabase SEO and category overrides.

    A tool is missing a ``seo_title`` or ``seo_description`` override when its
    Supabase row has no custom value for it. It is missing a custom
    ``category`` when it has no row at all, no category, or a category that
    still matches the registry default.
    """
    registry = load_registry_tools()
    hidden = _hidden_tool_slugs()
    rows = _safe_select("tools", "slug,title,category,seo_title,seo_description,status")
    by_slug = {_text(row.get("slug")): row for row in rows if _text(row.get("slug"))}

    missing_seo_title: list[str] = []
    missing_seo_description: list[str] = []
    missing_category: list[str] = []

    for tool in registry:
        slug = tool["slug"]
        if slug in hidden:
            # A removed tool is no longer live, so it is not audited.
            continue
        row = by_slug.get(slug)
        if not row:
            missing_seo_title.append(slug)
            missing_seo_description.append(slug)
            missing_category.append(slug)
            continue
        if not _has_value(row.get("seo_title")):
            missing_seo_title.append(slug)
        if not _has_value(row.get("seo_description")):
            missing_seo_description.append(slug)
        db_category = _text(row.get("category"))
        if not db_category or db_category.lower() == tool["category"].lower():
            missing_category.append(slug)

    live = get_existing_tools()
    return {
        "total": len(live),
        "registry_total": len(registry),
        "categories": get_category_summary(),
        "missing_seo_title": missing_seo_title,
        "missing_seo_description": missing_seo_description,
        "missing_category": missing_category,
    }


def get_posts_rows() -> list[dict[str, Any]]:
    """Return every blog post, with the RAG columns when they exist."""
    table, rows = _first_available((("posts", POSTS_RAG_COLUMNS), ("posts", POSTS_BASE_COLUMNS)))
    if not table:
        return []
    return rows


def find_post(reference: str) -> dict[str, Any] | None:
    """Find one of our posts by slug, title or tool slug."""
    ref = _text(reference).lower()
    if not ref:
        return None
    for row in get_posts_rows():
        for key in ("slug", "title", "tool_slug"):
            value = _text(row.get(key)).lower()
            if not value:
                continue
            if value == ref or value.replace("-", " ") == ref or ref in value:
                return row
    return None


def get_posts_audit() -> dict[str, Any]:
    """Audit the blog: totals, publishing state and per-post RAG coverage."""
    rows = get_posts_rows()
    published = 0
    drafts = 0
    lines: list[str] = []

    for row in rows:
        status = _text(row.get("status") or "draft").lower()
        if status == "published":
            published += 1
        else:
            drafts += 1

        seo_title = "yes" if _has_value(row.get("seo_title")) else "NO"
        seo_description = "yes" if _has_value(row.get("seo_description")) else "NO"
        quick_answer = "yes" if _has_value(row.get("quick_answer")) else "NO"
        faq_items = _faq_count(row.get("faq_json"))
        faq = f"yes ({faq_items} Q)" if faq_items else "NO"

        lines.append(
            "- "
            f"{_text(row.get('title')) or '(untitled)'} | slug: {_text(row.get('slug')) or '-'} "
            f"| tool: {_text(row.get('tool_slug')) or '-'} "
            f"| category: {_text(row.get('category')) or '-'} "
            f"| status: {status} "
            f"| seo_score: {row.get('seo_score') if row.get('seo_score') is not None else 'n/a'} "
            f"| views: {row.get('views') if row.get('views') is not None else 0} "
            f"| seo_title: {seo_title} | seo_description: {seo_description} "
            f"| quick_answer: {quick_answer} | faq_json: {faq}"
        )

    return {
        "total": len(rows),
        "published": published,
        "drafts": drafts,
        "lines": lines,
    }


def get_requests_audit() -> dict[str, Any]:
    """Audit the user inbox: recent requests, feedback and status counts."""
    table, rows = _first_available(REQUEST_TABLES)
    if not table:
        return {"total": 0, "status_counts": {}, "lines": [], "table": ""}

    status_counts: dict[str, int] = {}
    lines: list[str] = []

    for row in rows:
        status = _text(row.get("status") or "new").lower() or "new"
        status_counts[status] = status_counts.get(status, 0) + 1

        kind = _text(row.get("type"))
        if not kind:
            kind = "tool_request" if row.get("tool_name") else "feedback"
        subject = _text(row.get("tool_name")) or _text(row.get("name")) or "(anonymous)"
        detail = _text(row.get("description"))[:220]
        lines.append(
            f"- [{status}] {kind}: {subject} - {detail}"
        )

    return {
        "total": len(rows),
        "status_counts": status_counts,
        "lines": lines,
        "table": table,
    }


def get_ideas_audit() -> dict[str, Any]:
    """Audit the research inbox: how many ideas exist and what they are."""
    rows = _safe_select("tool_ideas", "id,tool_name,category,status,competition,created_at")
    titles: list[str] = []
    for row in rows:
        name = _text(row.get("tool_name")) or "(untitled idea)"
        status = _text(row.get("status") or "new")
        competition = _text(row.get("competition")) or "N/A"
        titles.append(f"- {name} [{status}, competition: {competition}]")
    return {"total": len(rows), "lines": titles}


# --------------------------------------------------------------------------- #
# Assembled context
# --------------------------------------------------------------------------- #


def get_site_context(level: str = "catalogue") -> str:
    """Build the live-site context for Ultron.

    ``level`` is ``summary``, ``catalogue`` or ``full``.
    """
    tools = get_existing_tools()
    tool_count = len(tools)
    categories = get_category_summary()

    parts: list[str] = [
        "=== LIVE SITE SNAPSHOT ===",
        f"Tools: {tool_count} live | Categories: {categories}",
    ]

    if level == "summary":
        ideas = get_ideas_audit()
        parts.append(f"Saved research ideas: {ideas['total']}")
        return "\n".join(parts)

    if level == "catalogue":
        parts.append("Tools:")
        parts.extend(f"- {tool['name']} (slug: {tool['slug']})" for tool in tools)
        ideas = get_ideas_audit()
        parts.append(f"Saved research ideas: {ideas['total']}")
        return "\n".join(parts)

    # ---- level == "full" --------------------------------------------------
    tool_audit = get_tools_audit()
    posts_audit = get_posts_audit()
    requests_audit = get_requests_audit()
    ideas_audit = get_ideas_audit()

    parts.extend(
        [
            "",
            "=== TOOL SEO AUDIT ===",
            f"Live tools: {tool_audit['total']} | Categories: {tool_audit['categories']}",
            (
                f"Missing custom seo_title ({len(tool_audit['missing_seo_title'])}): "
                f"{_list_with_overflow(tool_audit['missing_seo_title'], MAX_LISTED_TOOLS)}"
            ),
            (
                f"Missing custom seo_description ({len(tool_audit['missing_seo_description'])}): "
                f"{_list_with_overflow(tool_audit['missing_seo_description'], MAX_LISTED_TOOLS)}"
            ),
            (
                f"Missing custom category override ({len(tool_audit['missing_category'])}): "
                f"{_list_with_overflow(tool_audit['missing_category'], MAX_LISTED_TOOLS)}"
            ),
            "",
            "=== BLOG POST AUDIT ===",
            (
                f"Posts: {posts_audit['total']} total "
                f"({posts_audit['published']} published, {posts_audit['drafts']} draft)"
            ),
        ]
    )
    if posts_audit["lines"]:
        shown = posts_audit["lines"][:MAX_LISTED_POSTS]
        parts.extend(shown)
        overflow = len(posts_audit["lines"]) - len(shown)
        if overflow > 0:
            parts.append(f"- (+{overflow} more posts not listed)")
    else:
        parts.append("- No blog posts found.")

    parts.extend(
        [
            "",
            "=== USER REQUESTS & FEEDBACK ===",
            (
                f"Messages: {requests_audit['total']} total | Status counts: "
                f"{', '.join(f'{key}: {value}' for key, value in sorted(requests_audit['status_counts'].items())) or 'none'}"
            ),
        ]
    )
    if requests_audit["lines"]:
        shown = requests_audit["lines"][:MAX_LISTED_REQUESTS]
        parts.extend(shown)
        overflow = len(requests_audit["lines"]) - len(shown)
        if overflow > 0:
            parts.append(f"- (+{overflow} older messages not listed)")
    else:
        parts.append("- No user requests or feedback found.")

    parts.extend(
        [
            "",
            "=== SAVED RESEARCH (tool_ideas) ===",
            f"Scouted ideas: {ideas_audit['total']}",
        ]
    )
    if ideas_audit["lines"]:
        shown = ideas_audit["lines"][:MAX_LISTED_IDEAS]
        parts.extend(shown)
        overflow = len(ideas_audit["lines"]) - len(shown)
        if overflow > 0:
            parts.append(f"- (+{overflow} older ideas not listed)")
    else:
        parts.append("- No scouted ideas yet.")

    return "\n".join(parts)
