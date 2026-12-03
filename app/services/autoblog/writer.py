"""Node 3 — Multi-LLM SEO/AEO/GEO/SXO Writer.

Resilient failover across Groq → Gemini → Nvidia NIM → OpenRouter.
Generates clean semantic HTML + structured JSON metadata with strict
anti-slop copywriting rules.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from app.config import settings

log = structlog.get_logger(__name__)

# Provider order: Groq → Gemini → Nvidia NIM → OpenRouter
# All keys/endpoints are Writer-stage only (isolated from Researcher).
PROVIDER_CHAIN: list[dict[str, str]] = [
    {"name": "groq", "base_url": settings.groq_base_url, "api_key": settings.groq_api_key, "model": settings.groq_model},
    {"name": "gemini", "base_url": settings.gemini_base_url, "api_key": settings.gemini_api_key, "model": settings.gemini_model},
    {"name": "nvidia", "base_url": settings.nvidia_base_url, "api_key": settings.nvidia_api_key, "model": settings.nvidia_model},
    {"name": "openrouter", "base_url": settings.openrouter_base_url, "api_key": settings.openrouter_api_key, "model": settings.openrouter_model},
]


class WriterError(RuntimeError):
    """Raised when all LLM providers fail."""


@dataclass
class ArticleDraft:
    """Complete article draft output from the writer."""

    title: str
    slug: str
    seo_title: str
    seo_description: str
    quick_answer: str
    content_html: str
    faq_json: list[dict[str, str]]
    sources_json: list[dict[str, str]]
    provider_used: str
    model_used: str
    category: str = ""
    cover_image_url: str = ""


def _extract_json_from_response(text: str) -> dict[str, Any]:
    """Extract a JSON object from an LLM response, tolerating markdown fences."""
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise WriterError("Model did not return a JSON object.")
    try:
        # LLM responses sometimes embed raw newlines/tabs inside JSON strings.
        # strict=False accepts those control characters instead of failing.
        return json.loads(cleaned[start : end + 1], strict=False)
    except Exception as exc:
        raise WriterError(f"Could not parse model output: {exc}") from exc


def _strip_thinking_tags(text: str) -> str:
    """Remove NVIDIA Nemotron thinking tags if present."""
    return re.sub(r"<thinking>.*?</thinking>", "", text, flags=re.DOTALL).strip()


def _validate_anti_slop(draft: ArticleDraft) -> list[str]:
    """Check strict anti-slop copywriting rules. Returns list of violations."""
    violations: list[str] = []

    # Quick answer: 45-60 words, standalone.
    qa_words = len(draft.quick_answer.split())
    if qa_words < 45 or qa_words > 60:
        violations.append(f"quick_answer is {qa_words} words (need 45-60)")

    # No duplicate opening paragraph (quick answer repeated in first h2).
    first_h2_match = re.search(r"<h2[^>]*>(.*?)</h2>", draft.content_html, re.DOTALL)
    if first_h2_match:
        first_h2_text = re.sub(r"<[^>]+>", "", first_h2_match.group(1)).strip()
        qa_clean = re.sub(r"\s+", " ", draft.quick_answer).strip()
        if first_h2_text.lower() == qa_clean.lower():
            violations.append("first H2 repeats the quick answer verbatim")

    # No duplicate anchor text (Tool Name Tool Name).
    if re.search(r"\b(\w+)\s+\1\b", draft.title, re.IGNORECASE):
        violations.append("title has duplicate adjacent words")

    # At least one table.
    if "<table" not in draft.content_html:
        violations.append("no semantic HTML table found")

    # At least one worked example.
    if not re.search(r"(example|for instance|step|step-by-step)", draft.content_html, re.IGNORECASE):
        violations.append("no concrete worked example found")

    # FAQ count 4-5.
    if len(draft.faq_json) < 4 or len(draft.faq_json) > 5:
        violations.append(f"faq_json has {len(draft.faq_json)} items (need 4-5)")

    # FAQ answers must not copy body paragraphs.
    body_text = re.sub(r"<[^>]+>", " ", draft.content_html)
    for faq in draft.faq_json:
        answer = faq.get("answer", "").strip()
        if answer and answer in body_text:
            violations.append(f"FAQ answer copies body text: {answer[:50]}...")

    return violations


def _call_provider(
    provider: dict[str, str], system_prompt: str, user_prompt: str, temperature: float = 0.4
) -> str:
    """Call a single LLM provider via OpenAI-compatible chat completions."""
    if not provider["api_key"]:
        raise WriterError(f"{provider['name']} API key not configured")

    headers = {
        "Authorization": f"Bearer {provider['api_key']}",
        "Content-Type": "application/json",
    }
    if provider["name"] == "openrouter":
        headers["HTTP-Referer"] = settings.frontend_url
        headers["X-Title"] = "Toolpika Autoblog"

    payload = {
        "model": provider["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": 8000,
    }

    # Gemini uses a different base URL pattern.
    if provider["name"] == "gemini":
        url = f"{provider['base_url']}models/{provider['model']}:generateContent"
        # Gemini 1.5 uses a different request format; we still try OpenAI-compatible.
        url = f"{provider['base_url'].rstrip('/')}/chat/completions"

    response = httpx.post(
        f"{provider['base_url'].rstrip('/')}/chat/completions",
        headers=headers,
        json=payload,
        timeout=120.0,
    )
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    return _strip_thinking_tags(content)


def _write_with_failover(system_prompt: str, user_prompt: str) -> tuple[str, str, str]:
    """Try providers in order until one succeeds. Returns (text, provider, model)."""
    last_error = ""
    for provider in PROVIDER_CHAIN:
        try:
            text = _call_provider(provider, system_prompt, user_prompt)
            log.info("llm_success", provider=provider["name"], model=provider["model"])
            return text, provider["name"], provider["model"]
        except Exception as exc:
            last_error = str(exc)
            log.warning("llm_provider_failed", provider=provider["name"], error=last_error)
            continue
    raise WriterError(f"All LLM providers failed. Last error: {last_error}")


SYSTEM_PROMPT = """You are Toolpika's senior SEO/AEO/GEO/SXO writer.
Write a publishable, tool-grounded article for Toolpika (toolpika.site),
a privacy-first browser tools site. Return STRICT JSON only:

{
  "title": "60 char max SEO title",
  "slug": "lowercase-ascii-slug",
  "seo_title": "50-60 char meta title",
  "seo_description": "150-160 char meta description with CTA",
  "quick_answer": "Standalone 45-60 word answer-first summary (zero preamble)",
  "content_html": "Clean semantic HTML with h2, h3, p, ul, li, table, code, blockquote",
  "faq_json": [{"question": "...", "answer": "..."} x 4-5],
  "sources_json": [{"title": "...", "url": "..."} x 3-5]
}

STRICT ANTI-SLOP RULES (NON-NEGOTIABLE):
1. quick_answer: Exactly 45-60 words. Answer-first, zero preamble, standalone.
2. NEVER repeat the quick answer in the first <h2> or opening paragraph.
3. NO keyword stuffing at the end of sections.
4. NO duplicate anchor text (never "Tool Name Tool Name").
5. Include at least 1 rich semantic HTML <table> with real data.
6. Include at least 1 concrete worked example with steps.
7. faq_json: 4-5 unique edge-case Q&As. Never copy body paragraphs into FAQs.
8. Every FAQ answer must add new value not in the body.
9. Use /en/tools/[slug] style internal links to the live tool.
10. No em dashes. No "delve", "landscape", "realm", "tapestry", "unlock", "elevate", "seamless".
11. No "as an AI", "I tried", "in my experience", or fake personal claims.
12. No clickbait, no invented statistics, no fake experts.
13. Word count: 900-1500 words in content_html.
14. Every numeric claim must have a corresponding source in sources_json.
15. Content must be specific to the tool - not generic filler.

HTML TAGS ALLOWED: h2, h3, p, ul, ol, li, strong, em, a, blockquote, table, thead, tbody, tr, th, td, caption, code, pre.
No h1, no img, no figure, no svg in the writer (visuals added by Node 4).
All <th> must have scope="col" or scope="row".
Tables wrapped in <div style="overflow-x-auto"> for responsive containers.
"""

USER_PROMPT_TEMPLATE = """Write an article about this Toolpika tool:

Tool: {tool_title}
Slug: {tool_slug}
Category: {category}
Description: {tool_description}
Inputs: {inputs}
Client-side only: {client_side}
Related tools: {related_tools}
Key formulas: {key_formulas}
Limits: {limits}

Research facts to ground the article:
{facts}

Research sources (cite these in sources_json):
{sources}

Target keywords:
- Primary: {primary_keyword}
- Secondary: {secondary_keywords}
- Long-tail: {long_tail_keywords}
- LSI: {lsi_keywords}

Return the JSON object now."""


def generate_article(bundle: Any) -> ArticleDraft:
    """Entry point for Node 3. Returns an ArticleDraft."""
    facts_text = "\n".join(
        f"- {f.value} ({f.source_title})" for f in bundle.facts[:10]
    ) or "- No verified facts found; write from tool description only."

    sources_text = "\n".join(
        f"- {s.get('title', 'Unknown')} | {s.get('url', '')}"
        for s in bundle.sources[:8]
    ) or "- No sources available."

    user_prompt = USER_PROMPT_TEMPLATE.format(
        tool_title=bundle.tool_title,
        tool_slug=bundle.tool_slug,
        category=bundle.category,
        tool_description=bundle.description if hasattr(bundle, "description") else "",
        inputs=", ".join(getattr(bundle, "inputs", []) or []) or "text",
        client_side="Yes" if getattr(bundle, "client_side", True) else "No",
        related_tools=", ".join(getattr(bundle, "related_tools", []) or []) or "none",
        key_formulas=", ".join(getattr(bundle, "key_formulas", []) or []) or "none",
        limits=", ".join(getattr(bundle, "limits", []) or []) or "none",
        facts=facts_text,
        sources=sources_text,
        primary_keyword=bundle.keywords.primary,
        secondary_keywords=", ".join(bundle.keywords.secondary),
        long_tail_keywords=", ".join(bundle.keywords.long_tail),
        lsi_keywords=", ".join(bundle.keywords.lsi),
    )

    response_text, provider, model = _write_with_failover(SYSTEM_PROMPT, user_prompt)
    data = _extract_json_from_response(response_text)

    # Extract fields with defaults.
    title = data.get("title", bundle.tool_title)
    slug = data.get("slug", bundle.tool_slug)
    seo_title = data.get("seo_title", title[:60])
    seo_description = data.get("seo_description", "")
    quick_answer = data.get("quick_answer", "")
    content_html = data.get("content_html", "")
    faq_json = data.get("faq_json", [])
    sources_json = data.get("sources_json", [])

    # Validate anti-slop rules.
    draft = ArticleDraft(
        title=title,
        slug=slug,
        seo_title=seo_title,
        seo_description=seo_description,
        quick_answer=quick_answer,
        content_html=content_html,
        faq_json=faq_json,
        sources_json=sources_json,
        provider_used=provider,
        model_used=model,
    )

    violations = _validate_anti_slop(draft)
    if violations:
        log.warning("anti_slop_violations", violations=violations)
        # Don't fail - quality gate will catch and trigger repair.
        log.info("draft_generated_with_warnings", violations=violations)

    log.info(
        "article_draft_generated",
        title=title,
        slug=slug,
        provider=provider,
        model=model,
        quick_answer_words=len(quick_answer.split()),
        faq_count=len(faq_json),
    )
    return draft
