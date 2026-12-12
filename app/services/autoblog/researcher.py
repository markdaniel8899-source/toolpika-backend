"""Node 2 — Low-KD Keyword & Fact Researcher.

Queries Tavily API and Google Autocomplete for long-tail, problem-solving,
low-competition queries around the selected tool. Extracts verified technical
facts, standards (RFC/ISO), and real user pain points.

Providers are fully isolated from the Writer stage:
  * Researcher uses RESEARCHER_TAVILY_API_KEY + RESEARCHER_GROQ/GEMINI/NVIDIA
  * Writer uses its own GROQ / GEMINI / NVIDIA / OPENROUTER keys
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from app.config import settings
from .source_filter import filter_sources, is_allowed_source

log = structlog.get_logger(__name__)

GOOGLE_SUGGEST_URL = "https://suggestqueries.google.com/complete/search"

# Node 2 stays on a tiny Groq model so it cannot collide with the Writer's
# 27B model on the shared Groq TPM quota. Gemini uses the current 3.8 flash.
RESEARCHER_GROQ_MODEL = "llama-3.1-8b-instant"
RESEARCHER_GEMINI_MODEL = "gemini-3.8-flash"

# Researcher-only provider failover chain (isolated from Writer).
RESEARCHER_PROVIDER_CHAIN: list[dict[str, str]] = [
    {
        "name": "groq",
        "base_url": settings.researcher_groq_base_url,
        "api_key": settings.researcher_groq_api_key,
        "model": RESEARCHER_GROQ_MODEL,
    },
    {
        "name": "gemini",
        "base_url": settings.researcher_gemini_base_url,
        "api_key": settings.researcher_gemini_api_key,
        "model": RESEARCHER_GEMINI_MODEL,
    },
    {
        "name": "nvidia",
        "base_url": settings.researcher_nvidia_base_url,
        "api_key": settings.researcher_nvidia_api_key,
        "model": settings.researcher_nvidia_model,
    },
]


class ResearcherError(RuntimeError):
    """Raised when keyword research fails."""


@dataclass
class ResearchFact:
    """One verified fact extracted from research sources."""

    value: str
    source_url: str
    source_title: str
    category: str  # "technical", "standard", "pain_point", "comparison"


@dataclass
class KeywordPlan:
    """SEO keyword plan for the article."""

    primary: str
    secondary: list[str] = field(default_factory=list)
    long_tail: list[str] = field(default_factory=list)
    lsi: list[str] = field(default_factory=list)
    search_intent: str = "informational"


@dataclass
class ResearchBundle:
    """Complete research output for one tool."""

    tool_slug: str
    tool_title: str
    category: str
    keywords: KeywordPlan
    facts: list[ResearchFact] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    # Attached by the orchestrator from the tool profile.
    inputs: list[str] = field(default_factory=list)
    client_side: bool = True
    related_tools: list[str] = field(default_factory=list)
    key_formulas: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)
    description: str = ""


def _build_tavily_queries(tool_title: str, category: str, slug: str) -> list[str]:
    """Build low-KD, problem-solving Tavily queries for the tool."""
    base = f"{tool_title} {category}"
    return [
        f"how to use {tool_title} online free",
        f"{tool_title} vs alternative comparison",
        f"{slug} step by step guide",
        f"{tool_title} common mistakes troubleshooting",
        f"best {category} tool browser no signup",
        f"{tool_title} limitations free version",
    ]


async def _google_autocomplete(query: str) -> list[str]:
    """Fetch Google Autocomplete suggestions for a query."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                GOOGLE_SUGGEST_URL,
                params={"client": "chrome", "q": query},
                headers={"User-Agent": "Mozilla/5.0 (compatible; ToolpikaBot/1.0)"},
            )
            response.raise_for_status()
            data = response.json()
            if len(data) >= 2 and isinstance(data[1], list):
                return [str(s) for s in data[1] if isinstance(s, str)]
    except Exception as exc:  # noqa: BLE001 - autocomplete is best-effort
        log.warning("google_autocomplete_failed", query=query, error=str(exc))
    return []


async def _tavily_search(query: str) -> list[dict[str, Any]]:
    """Run one Tavily search using the researcher's own API key."""
    api_key = settings.researcher_tavily_api_key
    if not api_key:
        log.warning("researcher_tavily_not_configured")
        return []
    try:
        response = httpx.post(
            settings.researcher_tavily_base_url,
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": 6,
                "include_answer": False,
                "include_raw_content": False,
            },
            timeout=30.0,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("researcher_tavily_search_failed", query=query, error=str(exc))
        return []

    results: list[dict[str, Any]] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": str(item.get("title") or "")[:200],
                "url": str(item.get("url") or "")[:500],
                "content": str(item.get("content") or "")[:800],
                "query": query,
            }
        )
    return results


def _extract_facts(sources: list[dict[str, Any]]) -> list[ResearchFact]:
    """Extract verified technical facts from research sources."""
    facts: list[ResearchFact] = []
    seen_urls: set[str] = set()

    for source in sources:
        url = source.get("url", "")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        content = source.get("content", "")
        title = source.get("title", "")

        # Standards mentions (RFC, ISO, IEEE, ECMA, W3C)
        for match in re.finditer(
            r"\b(RFC\s*\d+|ISO\s*\d+|IEEE\s*\d+|ECMA-\d+|W3C\s*\w+)\b",
            content,
            re.IGNORECASE,
        ):
            facts.append(
                ResearchFact(
                    value=f"Standard referenced: {match.group(0)}",
                    source_url=url,
                    source_title=title,
                    category="standard",
                )
            )

        # Numeric claims (percentages, sizes, times)
        for match in re.finditer(
            r"\b(\d+(?:\.\d+)?)\s?(percent|%|ms|seconds?|minutes?|GB|MB|KB|px)\b",
            content,
            re.IGNORECASE,
        ):
            facts.append(
                ResearchFact(
                    value=f"{match.group(1)} {match.group(2)}",
                    source_url=url,
                    source_title=title,
                    category="technical",
                )
            )

        # Pain point language
        pain_indicators = [
            "slow", "expensive", "complex", "difficult", "broken",
            "doesn't work", "error", "limitation", "problem",
        ]
        lower = content.lower()
        for indicator in pain_indicators:
            if indicator in lower:
                sentences = re.split(r"[.!?]+", content)
                for sentence in sentences:
                    if indicator in sentence.lower() and len(sentence.strip()) > 20:
                        facts.append(
                            ResearchFact(
                                value=sentence.strip()[:300],
                                source_url=url,
                                source_title=title,
                                category="pain_point",
                            )
                        )
                        break
                break

    # Deduplicate by value
    seen_values: set[str] = set()
    unique_facts: list[ResearchFact] = []
    for fact in facts:
        if fact.value not in seen_values:
            seen_values.add(fact.value)
            unique_facts.append(fact)

    return unique_facts[:20]


async def _call_researcher_provider(
    provider: dict[str, str], system_prompt: str, user_prompt: str, temperature: float = 0.3
) -> str:
    """Call a single researcher LLM provider via OpenAI-compatible chat completions."""
    if not provider["api_key"]:
        raise ResearcherError(f"{provider['name']} API key not configured")

    headers = {
        "Authorization": f"Bearer {provider['api_key']}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": provider["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": 4000,
    }

    response = httpx.post(
        f"{provider['base_url'].rstrip('/')}/chat/completions",
        headers=headers,
        json=payload,
        timeout=120.0,
    )
    response.raise_for_status()
    data = response.json()
    message = data["choices"][0]["message"]
    # Nvidia NIM may return reasoning_content instead of content (or None).
    content = message.get("content") or message.get("reasoning_content") or ""
    # Strip Nemotron thinking tags if present.
    content = re.sub(r"<thinking>.*?</thinking>", "", content, flags=re.DOTALL).strip()
    return content


async def _researcher_llm_failover(
    system_prompt: str, user_prompt: str
) -> tuple[str, str, str]:
    """Try researcher providers in order until one succeeds."""
    last_error = ""
    for provider in RESEARCHER_PROVIDER_CHAIN:
        try:
            text = await asyncio.to_thread(
                _call_researcher_provider, provider, system_prompt, user_prompt
            )
            log.info(
                "researcher_llm_success", provider=provider["name"], model=provider["model"]
            )
            return text, provider["name"], provider["model"]
        except Exception as exc:
            last_error = str(exc)
            log.warning(
                "researcher_llm_provider_failed",
                provider=provider["name"],
                error=last_error,
            )
            continue
    raise ResearcherError(f"All researcher LLM providers failed. Last error: {last_error}")


def _build_keyword_plan(
    tool_title: str, category: str, slug: str, autocomplete: list[str]
) -> KeywordPlan:
    """Build a keyword plan from research data."""
    primary = f"{tool_title} guide"
    secondary = [
        f"{tool_title} online",
        f"{category} tool browser",
        f"how to use {tool_title}",
        f"{tool_title} free",
        f"{tool_title} tutorial",
    ]
    long_tail = list(autocomplete[:6]) or [
        f"how to {tool_title} step by step",
        f"best {tool_title} alternative free",
        f"{tool_title} vs manual method",
        f"{tool_title} common errors fix",
        f"use {tool_title} without signup",
        f"{tool_title} offline vs online",
    ]
    lsi = [
        category,
        "browser tool",
        "online utility",
        "free converter",
        "web application",
        "client-side",
    ]

    return KeywordPlan(
        primary=primary,
        secondary=secondary[:6],
        long_tail=long_tail[:8],
        lsi=lsi[:10],
        search_intent="informational",
    )


async def run_researcher(tool_slug: str, tool_title: str, category: str) -> ResearchBundle:
    """Entry point for Node 2. Returns a ResearchBundle using isolated provider keys."""
    queries = _build_tavily_queries(tool_title, category, tool_slug)

    # Run Tavily searches and Google Autocomplete concurrently.
    tavily_tasks = [_tavily_search(q) for q in queries]
    autocomplete_tasks = [_google_autocomplete(f"{tool_title} {q}") for q in queries[:3]]

    tavily_results, autocomplete_results = await asyncio.gather(
        asyncio.gather(*tavily_tasks),
        asyncio.gather(*autocomplete_tasks),
    )

    # Flatten Tavily results.
    all_sources: list[dict[str, Any]] = []
    for results in tavily_results:
        all_sources.extend(results)

    # Deduplicate sources by URL.
    seen_urls: set[str] = set()
    unique_sources: list[dict[str, Any]] = []
    for source in all_sources:
        url = source.get("url", "")
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique_sources.append(source)

    # Keep only allowlisted technical-docs / standards domains so the writer
    # is never given competitor or utility URLs to cite.
    allowed_sources = filter_sources(unique_sources)

    # Flatten autocomplete suggestions.
    all_autocomplete: list[str] = []
    for suggestions in autocomplete_results:
        all_autocomplete.extend(suggestions)

    # Extract facts.
    facts = _extract_facts(unique_sources[:12])

    # Build keyword plan.
    keywords = _build_keyword_plan(tool_title, category, tool_slug, all_autocomplete)

    bundle = ResearchBundle(
        tool_slug=tool_slug,
        tool_title=tool_title,
        category=category,
        keywords=keywords,
        facts=facts,
        sources=allowed_sources[:12],
        queries=queries,
    )

    log.info(
        "research_complete",
        tool_slug=tool_slug,
        sources=len(unique_sources),
        facts=len(facts),
        autocomplete=len(all_autocomplete),
    )
    return bundle
