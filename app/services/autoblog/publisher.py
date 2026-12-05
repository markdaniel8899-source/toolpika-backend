"""Node 6 — Supabase Publisher & Revalidation Ping.

Inserts/upserts the verified post into Supabase posts (status = "published",
seo_score, published_at = now()). Then POSTs a webhook to the frontend
revalidation endpoint so Next.js revalidates blog routes immediately.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import structlog

from app.config import settings
from app.services import supabase_client

log = structlog.get_logger(__name__)

REGISTRY_PATH = Path(__file__).resolve().parents[3] / "data" / "tools_registry.json"


def _category_for_tool(tool_slug: str) -> str:
    """Look up the tool's category in tools_registry.json - never leave it blank."""
    try:
        tools = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - fall back to an empty category
        log.warning("registry_category_lookup_failed", error=str(exc))
        return ""
    for tool in tools:
        if tool.get("slug") == tool_slug or tool.get("id") == tool_slug:
            return str(tool.get("category") or "")
    return ""


@dataclass
class PublishResult:
    """Outcome of publishing."""

    post_id: str
    slug: str
    published: bool
    webhook_triggered: bool
    webhook_status: int | None = None
    webhook_error: str | None = None


def _build_payload(article: Any, tool_slug: str, score: int) -> dict[str, Any]:
    """Build the Supabase posts row from the article draft."""
    category = str(getattr(article, "category", "") or "").strip() or _category_for_tool(
        tool_slug
    )
    return {
        "slug": article.slug,
        "title": article.title,
        "content": article.content_html,
        "status": "published",
        "seo_title": article.seo_title or article.title,
        "seo_description": article.seo_description or "",
        "seo_score": score,
        "views": 0,
        "published_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).isoformat(),
        "tool_slug": tool_slug,
        "category": category,
        "cover_image_url": getattr(article, "cover_image_url", "") or "",
        "quick_answer": article.quick_answer or "",
        "reading_time_mins": max(1, round(_word_count(article.content_html) / 200)),
        "faq_json": article.faq_json or [],
        "sources_json": article.sources_json or [],
    }


def _word_count(html: str) -> int:
    import re

    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text).strip()
    return len(text.split()) if text else 0


async def _ping_revalidation_webhook(slug: str) -> tuple[bool, int | None, str | None]:
    """POST to frontend /api/blog/revalidate. Returns (triggered, status, error)."""
    webhook_url = f"{settings.frontend_url.rstrip('/')}/api/blog/revalidate"
    secret = settings.blog_webhook_secret

    if not secret:
        return False, None, "BLOG_WEBHOOK_SECRET not configured"

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                webhook_url,
                json={"slug": slug, "source": "autoblog-pipeline"},
                headers={
                    "Authorization": f"Bearer {secret}",
                    "Content-Type": "application/json",
                },
            )
        status = response.status_code
        triggered = 200 <= status < 300
        error = None if triggered else f"HTTP {status}"
        return triggered, status, error
    except Exception as exc:  # noqa: BLE001
        return False, None, str(exc)


async def publish_article(
    article: Any,
    tool_slug: str,
    score: int,
    cover_image_url: str | None = None,
) -> PublishResult:
    """Entry point for Node 6. Publishes to Supabase and pings the webhook."""
    payload = _build_payload(article, tool_slug, score)

    if cover_image_url:
        payload["cover_image_url"] = cover_image_url

    # Upsert by slug (idempotent: re-running won't duplicate).
    try:
        saved = supabase_client.upsert("posts", [payload], on_conflict="slug")
    except Exception as exc:
        log.error("supabase_upsert_failed", slug=article.slug, error=str(exc))
        raise

    post_id = ""
    if saved and len(saved) > 0:
        post_id = str(saved[0].get("id", ""))

    # Ping revalidation webhook.
    triggered, status, error = await _ping_revalidation_webhook(article.slug)

    result = PublishResult(
        post_id=post_id,
        slug=article.slug,
        published=True,
        webhook_triggered=triggered,
        webhook_status=status,
        webhook_error=error,
    )

    log.info(
        "article_published",
        post_id=post_id,
        slug=article.slug,
        score=score,
        webhook_triggered=triggered,
        webhook_status=status,
    )
    return result
