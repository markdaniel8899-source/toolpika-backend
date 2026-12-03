"""Node 1 — True Site RAG Indexer.

Parses frontend/src/lib/tools/registry.ts to build a grounded Tool Knowledge
Profile, then queries Supabase posts to find live tools that don't yet have
an article. Selects one uncovered live tool per run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from app.config import settings
from app.services import supabase_client

log = structlog.get_logger(__name__)

# Path to the frontend tool registry (relative to backend/).
REGISTRY_PATH = (
    Path(__file__).resolve().parents[5]
    / "frontend"
    / "src"
    / "lib"
    / "tools"
    / "registry.ts",
)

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


def load_tool_profiles() -> list[ToolProfile]:
    """Load all live tool profiles from the registry TypeScript file."""
    if not REGISTRY_PATH.exists():
        raise RagIndexerError(f"Registry file not found: {REGISTRY_PATH}")

    text = REGISTRY_PATH.read_text(encoding="utf-8")
    raw_tools = _parse_tools_from_registry(text)

    if not raw_tools:
        raise RagIndexerError("No tools found in registry.ts")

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

    log.info("registry_loaded", tools=len(profiles))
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
