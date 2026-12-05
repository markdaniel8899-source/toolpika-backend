"""Competitor research for Ultron.

When the admin asks how one of our posts or tools compares to the competition,
Ultron searches the live web with Tavily, fetches the pages that rank for the
topic and extracts their structure - headings, depth, FAQ and JSON-LD
coverage - so the comparison is grounded in what those pages actually ship
instead of in what the model remembers.

The HTML parsing is done with the standard library (``html.parser``), so the
backend keeps its small dependency footprint.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import httpx
import structlog

from app.services.context_builder import find_post
from app.services.tavily import TavilyError, search_tavily
from app.services.tool_registry import load_registry_tools

log = structlog.get_logger(__name__)

OUR_DOMAIN = "toolpika.site"

FETCH_TIMEOUT = 20.0
USER_AGENT = (
    "Mozilla/5.0 (compatible; ToolpikaUltron/1.0; +https://toolpika.site)"
)

MAX_COMPETITORS = 4
MAX_EXCERPT = 1200
MAX_HEADINGS = 24


class CompetitorResearchError(RuntimeError):
    """Raised when the competitor pages could not be researched."""


@dataclass
class PageProfile:
    """The structure of one competitor page."""

    url: str
    title: str = ""
    h1: str = ""
    headings: list[str] = field(default_factory=list)
    h2_count: int = 0
    h3_count: int = 0
    word_count: int = 0
    faq_items: int = 0
    schema_types: list[str] = field(default_factory=list)
    has_table: bool = False
    excerpt: str = ""


# --------------------------------------------------------------------------- #
# HTML extraction
# --------------------------------------------------------------------------- #


class _StructureParser(HTMLParser):
    """Collect headings, text and JSON-LD types from one HTML document."""

    # Tags whose text is markup or code, not prose.
    SKIP_TAGS = frozenset({"style", "noscript", "head", "svg", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.headings: list[tuple[int, str]] = []
        self.text_parts: list[str] = []
        self.schema_types: list[str] = []
        self.has_table = False
        self._capture_tag: str | None = None
        self._capture_buffer: list[str] = []
        self._script_buffer: list[str] = []
        self._in_script = False
        self._skip_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            script_type = ""
            for key, value in attrs:
                if key == "type":
                    script_type = (value or "").lower()
            if "ld+json" in script_type:
                self._in_script = True
                self._script_buffer = []
            else:
                self._skip_tag = tag
            return

        if tag in self.SKIP_TAGS:
            self._skip_tag = tag
            return

        if tag in {"h1", "h2", "h3"}:
            self._capture_tag = tag
            self._capture_buffer = []
        elif tag == "title":
            self._capture_tag = tag
            self._capture_buffer = []
        elif tag == "table":
            self.has_table = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_script:
            self._in_script = False
            self._collect_schema_types("".join(self._script_buffer))
            self._script_buffer = []
            return

        if self._skip_tag == tag:
            self._skip_tag = None
            return

        if self._capture_tag != tag:
            return

        text = " ".join("".join(self._capture_buffer).split())
        if tag == "title":
            self.title = text
        elif tag == "h1":
            self.headings.append((1, text))
        elif tag in {"h2", "h3"}:
            self.headings.append((2 if tag == "h2" else 3, text))
        self._capture_tag = None
        self._capture_buffer = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buffer.append(data)
            return
        if self._skip_tag:
            return
        if self._capture_tag:
            self._capture_buffer.append(data)
            return
        stripped = data.strip()
        if stripped:
            self.text_parts.append(stripped)

    def _collect_schema_types(self, raw: str) -> None:
        if not raw.strip():
            return
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return
        for node in _iter_schema_nodes(payload):
            node_type = node.get("@type")
            if isinstance(node_type, list):
                for item in node_type:
                    if isinstance(item, str) and item not in self.schema_types:
                        self.schema_types.append(item)
            elif isinstance(node_type, str) and node_type not in self.schema_types:
                self.schema_types.append(node_type)


def _iter_schema_nodes(payload: Any) -> list[dict[str, Any]]:
    """Walk a JSON-LD payload and return every object that carries an @type."""
    nodes: list[dict[str, Any]] = []
    stack: list[Any] = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if "@type" in current:
                nodes.append(current)
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return nodes


def _profile_html(url: str, html: str) -> PageProfile:
    """Turn one HTML document into a :class:`PageProfile`."""
    parser = _StructureParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # noqa: BLE001 - malformed HTML is expected
        log.warning("competitor_parse_failed", url=url, error=str(exc))

    headings = [text for _, text in parser.headings if text]
    h1 = next((text for level, text in parser.headings if level == 1 and text), "")
    h2_count = sum(1 for level, _ in parser.headings if level == 2)
    h3_count = sum(1 for level, _ in parser.headings if level == 3)

    text = " ".join(parser.text_parts)
    words = len(text.split())

    faq_items = 0
    if "FAQPage" in parser.schema_types:
        faq_items = len(re.findall(r'"@type"\s*:\s*"Question"', html))
        if not faq_items:
            faq_items = sum(1 for heading in headings if heading.lower().startswith("faq"))

    return PageProfile(
        url=url,
        title=parser.title,
        h1=h1,
        headings=headings[:MAX_HEADINGS],
        h2_count=h2_count,
        h3_count=h3_count,
        word_count=words,
        faq_items=faq_items,
        schema_types=parser.schema_types[:8],
        has_table=parser.has_table,
        excerpt=text[:MAX_EXCERPT],
    )


def fetch_page_profile(url: str) -> PageProfile | None:
    """Download one page and profile its structure."""
    try:
        response = httpx.get(
            url,
            timeout=FETCH_TIMEOUT,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                # Ask for plain encodings: some brotli decoders in the runtime
                # fail on real pages and would lose the whole fetch.
                "Accept-Encoding": "gzip, deflate",
            },
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - one dead page must not break the run
        log.warning("competitor_fetch_failed", url=url, error=str(exc))
        return None
    return _profile_html(url, response.text)


# --------------------------------------------------------------------------- #
# Research
# --------------------------------------------------------------------------- #


def _build_queries(topic: str) -> list[str]:
    """Search strings that surface the pages ranking for a topic."""
    base = " ".join(topic.split())[:120]
    if not base:
        return []
    return [
        f"best {base} online tool",
        f"{base} free online tool",
        f"{base} guide",
        f"how to {base}",
    ]


def search_competitor_pages(topic: str, limit: int = MAX_COMPETITORS) -> list[dict[str, Any]]:
    """Find the competitor pages that rank for a topic."""
    queries = _build_queries(topic)
    if not queries:
        return []

    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for query in queries:
        try:
            for item in search_tavily(query, max_results=6):
                url = item.get("url") or ""
                if not url or url in seen:
                    continue
                if OUR_DOMAIN in url:
                    continue
                seen.add(url)
                results.append(item)
        except TavilyError as exc:
            log.warning("competitor_search_failed", query=query, error=str(exc))
            continue

    return results[: limit * 2]


def profile_competitors(results: list[dict[str, Any]]) -> list[PageProfile]:
    """Fetch and profile the top competitor pages in parallel."""
    urls = [str(item.get("url") or "") for item in results if item.get("url")]
    if not urls:
        return []

    with ThreadPoolExecutor(max_workers=min(4, len(urls))) as pool:
        profiles = list(pool.map(fetch_page_profile, urls))

    usable = [profile for profile in profiles if profile is not None]
    return usable[:MAX_COMPETITORS]


def find_our_tool(reference: str) -> dict[str, str] | None:
    """Find one of our shipped tools by name or slug."""
    ref = " ".join((reference or "").split()).strip().lower()
    if not ref:
        return None
    for tool in load_registry_tools():
        if tool["slug"] == ref or tool["name"].lower() == ref:
            return tool
        if ref in tool["slug"] or ref in tool["name"].lower():
            return tool
    return None


def _format_our_post(post: dict[str, Any]) -> list[str]:
    """Describe one of our posts for the comparison prompt."""
    faq_items = 0
    raw_faq = post.get("faq_json")
    if isinstance(raw_faq, str):
        try:
            raw_faq = json.loads(raw_faq)
        except (TypeError, ValueError):
            raw_faq = None
    if isinstance(raw_faq, list):
        faq_items = len(raw_faq)
    elif isinstance(raw_faq, dict):
        entities = raw_faq.get("mainEntity") or raw_faq.get("questions") or []
        faq_items = len(entities) if isinstance(entities, list) else 0

    quick_answer = " ".join(str(post.get("quick_answer") or "").split())[:400]
    seo_title = " ".join(str(post.get("seo_title") or "").split())[:160]
    seo_description = " ".join(str(post.get("seo_description") or "").split())[:200]

    return [
        f"Title: {post.get('title') or '(untitled)'}",
        f"Slug: {post.get('slug') or '-'} | Tool: {post.get('tool_slug') or '-'} | Category: {post.get('category') or '-'}",
        f"Status: {post.get('status') or 'draft'} | seo_score: {post.get('seo_score') if post.get('seo_score') is not None else 'n/a'} | views: {post.get('views') or 0}",
        f"seo_title: {seo_title or 'MISSING'}",
        f"seo_description: {seo_description or 'MISSING'}",
        f"quick_answer: {quick_answer or 'MISSING'}",
        f"faq_json (FAQPage schema): {faq_items} question(s)" if faq_items else "faq_json (FAQPage schema): MISSING",
    ]


def _format_profile(index: int, profile: PageProfile) -> list[str]:
    """Describe one competitor page for the comparison prompt."""
    schema = ", ".join(profile.schema_types) if profile.schema_types else "none detected"
    headings = "; ".join(profile.headings[:12]) if profile.headings else "(no headings found)"
    return [
        f"{index}. {profile.url}",
        f"   title: {profile.title or '-'}",
        f"   H1: {profile.h1 or '-'} | H2s: {profile.h2_count} | H3s: {profile.h3_count} | ~{profile.word_count} words",
        f"   FAQ questions: {profile.faq_items or 0} | JSON-LD: {schema} | comparison table: {'yes' if profile.has_table else 'no'}",
        f"   headings: {headings}",
        f"   excerpt: {profile.excerpt}",
    ]


def build_competitor_context(topic: str, target: str | None = None) -> str:
    """Build the comparison context: our page plus the pages that rank for it.

    Never raises. If Tavily or the page fetches fail, the context explains
    that and Ultron answers with what it does know.
    """
    focus = " ".join((target or topic or "").split()).strip()
    lines: list[str] = [f"Topic under comparison: {focus or '(unspecified)'}"]

    post = find_post(target or topic)
    if post:
        lines.append("")
        lines.append("=== OUR PAGE ===")
        lines.extend(_format_our_post(post))
    else:
        tool = find_our_tool(target or topic)
        if tool:
            lines.append("")
            lines.append("=== OUR PAGE ===")
            lines.append(f"Tool: {tool['name']} (slug: {tool['slug']}, category: {tool['category']})")
            lines.append("No matching blog post was found for this tool.")
        else:
            lines.append("")
            lines.append("=== OUR PAGE ===")
            lines.append("No matching page of ours was found for this request.")

    lines.append("")
    lines.append("=== COMPETITOR PAGES (live, fetched now) ===")

    try:
        results = search_competitor_pages(focus or topic)
    except Exception as exc:  # noqa: BLE001 - never break the chat
        log.warning("competitor_research_failed", topic=focus, error=str(exc))
        results = []

    if not results:
        lines.append(
            "No competitor pages could be retrieved (Tavily search returned nothing "
            "or RESEARCHER_TAVILY_API_KEY is not configured)."
        )
        return "\n".join(lines)

    profiles = profile_competitors(results)
    if not profiles:
        lines.append("The competitor pages could not be downloaded, so no live comparison is available.")
        return "\n".join(lines)

    for index, profile in enumerate(profiles, start=1):
        lines.extend(_format_profile(index, profile))

    return "\n".join(lines)


__all__ = [
    "CompetitorResearchError",
    "PageProfile",
    "build_competitor_context",
    "fetch_page_profile",
    "find_our_tool",
    "profile_competitors",
    "search_competitor_pages",
]
