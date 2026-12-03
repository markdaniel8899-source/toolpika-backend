"""Node 1 — True Site RAG Indexer.

Parses frontend/src/lib/tools/registry.ts to build a grounded Tool Knowledge
Profile, then queries Supabase posts to find live tools that don't yet have
an article. Selects one uncovered live tool per run.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from app.config import settings
from app.services import supabase_client

log = structlog.get_logger(__name__)

# Resolved from backend/app/services/autoblog/rag_indexer.py:
# parents[3] = backend/, parents[4] = repo root (frontend/ sibling locally).
BACKEND_ROOT = Path(__file__).resolve().parents[3]
PROJECT_ROOT = BACKEND_ROOT.parent
REGISTRY_PATH = (
    PROJECT_ROOT / "frontend" / "src" / "lib" / "tools" / "registry.ts"
)
# Bundled snapshot for production, where frontend/ is not deployed alongside backend/.
SNAPSHOT_PATH = BACKEND_ROOT / "data" / "tools_registry.json"

LIVE_CATEGORIES = {
    "text",
    "image",
    "file",
    "code",
    "converter",
    "calculator",
    "security",
}


class RagIndexerError(RuntimeError):
    """Raised when tool indexing or selection fails."""


@dataclass
class ToolProfile:
    """Grounded knowledge profile for one live tool."""

    slug: str
    title: str
    category: str
    description: str
    icon: str
    inputs: list[str] = field(default_factory=list)
    client_side: bool = True
    status: str = "live"
    is_new: bool = False
    related_tools: list[str] = field(default_factory=list)
    key_formulas: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)


def _parse_tools_from_registry(text: str) -> list[dict[str, Any]]:
    """Extract tool objects from the TypeScript registry file.

    The registry is a plain TS array of object literals. We parse it with
    regex rather than a TS compiler so the Python worker has zero Node
    dependency.
    """
    tools: list[dict[str, Any]] = []

    # Find each tool object block between { ... } inside the tools array.
    # We match from "id:" to the closing "}," of each entry.
    pattern = re.compile(
        r"\{\s*id:\s*\"([^\"]+)\",\s*slug:\s*\"([^\"]+)\",\s*title:\s*\"([^\"]*)\","
        r"\s*category:\s*\"([^\"]*)\",\s*description:\s*\"((?:[^\"\\]|\\.)*)\","
        r".*?\s*status:\s*\"([^\"]*)\"",
        re.DOTALL,
    )

    for match in pattern.finditer(text):
        tool_id, slug, title, category, description, status = match.groups()
        # Clean escaped characters in description.
        description = description.replace("\\n", " ").replace('\\"', '"').strip()

        # Extract icon.
        icon_match = re.search(r'icon:\s*\"([^\"]*)\"', match.group(0))
        icon = icon_match.group(1) if icon_match else "FileText"

        # Extract inputs array.
        inputs_match = re.search(r"inputs:\s*\[([^\]]*)\]", match.group(0))
        inputs: list[str] = []
        if inputs_match:
            inputs = [
                s.strip().strip('"').strip("'")
                for s in inputs_match.group(1).split(",")
                if s.strip()
            ]

        # Extract clientSide boolean.
        client_side = "clientSide: false" not in match.group(0)

        # Extract isNew boolean.
        is_new = "isNew: true" in match.group(0)

        tools.append(
            {
                "id": tool_id,
                "slug": slug,
                "title": title,
                "category": category,
                "description": description,
                "icon": icon,
                "inputs": inputs,
                "client_side": client_side,
                "status": status,
                "is_new": is_new,
            }
        )

    return tools


def _normalize_tool(raw: dict[str, Any]) -> dict[str, Any]:
    """Map both registry.ts camelCase and Supabase snake_case rows to one shape."""
    return {
        "id": raw.get("id") or raw.get("slug", ""),
        "slug": raw.get("slug", ""),
        "title": raw.get("title", ""),
        "category": raw.get("category", ""),
        "description": raw.get("description", "") or "",
        "icon": raw.get("icon") or "FileText",
        "inputs": list(raw.get("inputs") or []),
        "client_side": bool(
            raw.get("client_side", raw.get("clientSide", True))
        ),
        "status": raw.get("status", "live"),
        "is_new": bool(raw.get("is_new", raw.get("isNew", False))),
    }


def _build_related_tools(
    tools: list[dict[str, Any]], current_slug: str, category: str
) -> list[str]:
    """Pick 2-3 related live tools from the same category (excluding self)."""
    same_category = [
        t["slug"]
        for t in tools
        if t["slug"] != current_slug and t["category"] == category and t["status"] == "live"
    ]
    return same_category[:3]


def _extract_key_formulas_and_limits(tool: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Derive likely formulas and limits from the tool description/title."""
    title = tool["title"].lower()
    desc = tool["description"].lower()
    category = tool["category"]

    formulas: list[str] = []
    limits: list[str] = []

    if category == "converter":
        formulas.append("Unit conversion: value × conversion factor")
        limits.append("Browser-side precision limits for very large numbers")
    elif category == "calculator":
        formulas.append("Standard arithmetic formula per calculator type")
        limits.append("JavaScript Number.MAX_SAFE_INTEGER for integer math")
    elif category == "code":
        formulas.append("Client-side parsing and transformation")
        limits.append("No server-side execution; sandboxed in browser")
    elif category == "security":
        formulas.append("Web Crypto API for hashing and encryption")
        limits.append("Keys never leave the client browser")
    elif category == "image":
        formulas.append("Canvas pixel manipulation for image transforms")
        limits.append("Browser memory limits on large image files")
    elif category == "text":
        formulas.append("String manipulation and regex replacement")
        limits.append("Client-side memory for very large text inputs")
    elif category == "file":
        formulas.append("FileReader API for local file processing")
        limits.append("Files stay in browser; never uploaded to server")

    # Add a generic limit based on inputs.
    if tool.get("inputs"):
        limits.append(f"Accepts input types: {', '.join(tool['inputs'])}")

    return formulas, limits


def _load_raw_tools() -> tuple[list[dict[str, Any]], str]:
    """Resolve live tools with a resilient 3-tier fallback.

    1. Local frontend registry.ts (development monorepo).
    2. Bundled backend/data/tools_registry.json snapshot (production server).
    3. Supabase `tools` table (last resort).
    """
    errors: list[str] = []

    # 1) Local sibling frontend checkout.
    if REGISTRY_PATH.is_file():
        try:
            raw = _parse_tools_from_registry(
                REGISTRY_PATH.read_text(encoding="utf-8")
            )
            if raw:
                return raw, "local_registry"
            errors.append("registry.ts parsed but contained no tools")
        except Exception as exc:
            errors.append(f"registry.ts: {exc}")

    # 2) Bundled snapshot shipped with the backend.
    if SNAPSHOT_PATH.is_file():
        try:
            data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
            raw = [_normalize_tool(item) for item in data if isinstance(item, dict)]
            if raw:
                return raw, "bundled_snapshot"
            errors.append("snapshot contained no tools")
        except Exception as exc:
            errors.append(f"snapshot: {exc}")

    # 3) Supabase tools table.
    try:
        rows = supabase_client.select_where("tools", status="live")
        raw = [_normalize_tool(row) for row in rows or []]
        if raw:
            return raw, "supabase"
        errors.append("Supabase tools table returned no live tools")
    except Exception as exc:
        errors.append(f"supabase: {exc}")

    raise RagIndexerError("Tool registry unavailable: " + "; ".join(errors))


def load_tool_profiles() -> list[ToolProfile]:
    """Load all live tool profiles from the best available registry source."""
    raw_tools, source = _load_raw_tools()
    raw_tools = [_normalize_tool(tool) for tool in raw_tools]

    if not raw_tools:
        raise RagIndexerError("No live tools found in any registry source")

    profiles: list[ToolProfile] = []
    for tool in raw_tools:
        if tool["status"] != "live":
            continue
        if tool["category"] not in LIVE_CATEGORIES:
            continue

        formulas, limits = _extract_key_formulas_and_limits(tool)
        related = _build_related_tools(raw_tools, tool["slug"], tool["category"])

        profiles.append(
            ToolProfile(
                slug=tool["slug"],
                title=tool["title"],
                category=tool["category"],
                description=tool["description"],
                icon=tool["icon"],
                inputs=tool.get("inputs", []),
                client_side=tool.get("client_side", True),
                status=tool["status"],
                is_new=tool.get("is_new", False),
                related_tools=related,
                key_formulas=formulas,
                limits=limits,
            )
        )

    log.info("registry_loaded", source=source, tools=len(profiles))
    return profiles


async def get_tools_without_articles() -> list[str]:
    """Return slugs of tools that already have a published post."""
    try:
        rows = supabase_client.select_where("posts", "tool_slug", status="published")
    except Exception as exc:  # table may not exist yet before migration
        log.warning("posts_select_failed", error=str(exc))
        return []

    used: set[str] = set()
    for row in rows or []:
        tool_slug = row.get("tool_slug")
        if tool_slug:
            used.add(tool_slug)
    return sorted(used)


async def select_uncovered_tool() -> ToolProfile | None:
    """Select one live tool that has no article yet.

    Priority: is_new tools first, then by registry order.
    Returns None if every live tool already has an article.
    """
    profiles = load_tool_profiles()
    used_slugs = await get_tools_without_articles()

    uncovered = [p for p in profiles if p.slug not in used_slugs]
    if not uncovered:
        log.info("all_tools_have_articles")
        return None

    # Prioritize new tools, then preserve registry order.
    uncovered.sort(key=lambda p: (not p.is_new, profiles.index(p)))

    chosen = uncovered[0]
    log.info("tool_selected", slug=chosen.slug, title=chosen.title, category=chosen.category)
    return chosen


async def run_rag_indexer() -> ToolProfile | None:
    """Entry point for Node 1. Returns the selected tool profile or None."""
    return await select_uncovered_tool()
