"""Tavily web search client.

Shared by the research scout (which hunts for new tool ideas) and by Ultron
(which reads the pages that currently rank for a topic when the admin asks
for a competitor comparison). Both need the same provider key and the same
normalised result shape, so the HTTP call lives here once.

The key is read from ``RESEARCHER_TAVILY_API_KEY`` and falls back to the
legacy ``TAVILY_API_KEY``.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from app.config import settings

log = structlog.get_logger(__name__)

DEFAULT_TIMEOUT = 30.0


class TavilyError(RuntimeError):
    """Raised when Tavily is not configured or the request fails."""


def tavily_api_key() -> str:
    """Return the configured Tavily key, or an empty string."""
    return (settings.researcher_tavily_api_key or settings.tavily_api_key or "").strip()


def search_tavily(
    query: str,
    *,
    max_results: int = 8,
    search_depth: str = "basic",
    include_raw_content: bool = False,
) -> list[dict[str, Any]]:
    """Run one Tavily search and return normalised results.

    Every result is a dict with ``title``, ``url``, ``content`` and ``query``.
    Raises :class:`TavilyError` when the key is missing or the request fails;
    callers decide whether that should be fatal.
    """
    api_key = tavily_api_key()
    if not api_key:
        raise TavilyError("RESEARCHER_TAVILY_API_KEY is not configured.")

    try:
        response = httpx.post(
            settings.researcher_tavily_base_url,
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": search_depth,
                "max_results": max_results,
                "include_answer": False,
                "include_raw_content": include_raw_content,
            },
            timeout=DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - callers handle the failure
        raise TavilyError(str(exc)) from exc

    results: list[dict[str, Any]] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": str(item.get("title") or "")[:200],
                "url": str(item.get("url") or "")[:500],
                "content": str(item.get("content") or "")[:600],
                "query": query,
            }
        )
    return results
