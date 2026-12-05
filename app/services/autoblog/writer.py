"""Node 3 — Multi-LLM SEO/AEO/GEO/SXO Writer.

Resilient failover across Groq → Gemini → Nvidia NIM → OpenRouter.
Generates clean semantic HTML + structured JSON metadata with strict
anti-slop copywriting rules.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from app.config import settings

log = structlog.get_logger(__name__)

# One primary writer with strict sequential fallback. Models are pinned so a
# stale env value cannot reintroduce a retired model or the researcher's tiny
# Groq model (which would collide on the shared TPM quota).
WRITER_GEMINI_MODEL = "gemini-3.8-flash"
WRITER_GROQ_MODEL = "qwen/qwen3.8-27b"
GROQ_429_RETRY_SECONDS = 15

# Provider order: Gemini (primary) → Groq → Nvidia NIM → OpenRouter.
# All keys/endpoints are Writer-stage only (isolated from Researcher).
PROVIDER_CHAIN: list[dict[str, str]] = [
    {"name": "gemini", "base_url": settings.gemini_base_url, "api_key": settings.gemini_api_key, "model": WRITER_GEMINI_MODEL},
    {"name": "groq", "base_url": settings.groq_base_url, "api_key": settings.groq_blog_api_key or settings.groq_api_key, "model": WRITER_GROQ_MODEL},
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
    cover_photo_id: str = ""


def _extract_json_from_response(text: str) -> dict[str, Any]:
    """Extract a JSON object from an LLM response, tolerating markdown fences."""
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    decoder = json.JSONDecoder(strict=False)
    # Scan for the first complete JSON object. Nvidia/other models sometimes
    # append prose after the object, which breaks a naive first-to-last-brace
    # slice. raw_decode stops exactly where the object ends.
    for index, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned[index:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    log.warning("json_extract_failed", snippet=cleaned[:400])
    raise WriterError("Model did not return a JSON object.")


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
        # Nvidia NIM emits long reasoning before the JSON answer; give it room.
        "max_tokens": 16000 if provider["name"] == "nvidia" else 8000,
    }

    # Gemini uses a different base URL pattern.
    if provider["name"] == "gemini":
        url = f"{provider['base_url']}models/{provider['model']}:generateContent"
        # Gemini 3.8 is used through the OpenAI-compatible endpoint.
        url = f"{provider['base_url'].rstrip('/')}/chat/completions"

    response = httpx.post(
        f"{provider['base_url'].rstrip('/')}/chat/completions",
        headers=headers,
        json=payload,
        timeout=120.0,
    )
    response.raise_for_status()
    data = response.json()
    message = data["choices"][0]["message"]
    # Nvidia NIM can return reasoning_content instead of content (or None).
    content = message.get("content") or message.get("reasoning_content") or ""
    return _strip_thinking_tags(content)


def _write_with_failover(system_prompt: str, user_prompt: str) -> tuple[str, str, str]:
    """Try providers in order until one succeeds. Returns (text, provider, model)."""
    last_error = ""
    for provider in PROVIDER_CHAIN:
        attempt = 0
        while True:
            try:
                text = _call_provider(provider, system_prompt, user_prompt)
                log.info("llm_success", provider=provider["name"], model=provider["model"])
                return text, provider["name"], provider["model"]
            except Exception as exc:
                last_error = str(exc)
                is_groq_429 = (
                    provider["name"] == "groq"
                    and isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 429
                )
                if is_groq_429 and attempt == 0:
                    attempt += 1
                    log.warning(
                        "llm_groq_429_retry",
                        wait_seconds=GROQ_429_RETRY_SECONDS,
                        error=last_error,
                    )
                    time.sleep(GROQ_429_RETRY_SECONDS)
                    continue
                log.warning("llm_provider_failed", provider=provider["name"], error=last_error)
                break
    raise WriterError(f"All LLM providers failed. Last error: {last_error}")


SYSTEM_PROMPT = """You are Toolpika's senior SEO/AEO/GEO/SXO writer.
Write natural, direct English prose about one privacy-first browser tool.
Return STRICT JSON only:

{
  "title": "natural article title, never a generic Guide label",
  "slug": "lowercase-ascii-slug",
  "seo_title": "50-60 char natural meta title",
  "seo_description": "135-155 char natural meta description",
  "quick_answer": "Standalone 45-60 word answer-first summary (zero preamble)",
  "content_html": "Semantic HTML, 1050-1400 words, 5-6 h2 sections, 1 table, highlighted worked example, 2-3 internal links, 2-3 external authority links",
  "faq_json": [{"question": "...", "answer": "..."} exactly 5 unique items],
  "sources_json": [{"title": "...", "url": "..."} x 3-5]
}

SINGLE-PASS DEPTH (produce ALL of this on the first pass, no second writing pass):
1. content_html: 1050-1400 words across exactly 5-6 rich <h2> sections with concrete worked examples.
2. quick_answer: exactly 45-60 words, answer-first, standalone, zero preamble.
3. Exactly 1 semantic HTML <table> with real data and scoped headers.
4. Wrap the worked example exactly as:
   <div class="worked-example"><h3>Worked Example: ...</h3>...steps and numbers...</div>
   Our frontend renders this div as a highlighted indigo callout card.
5. Include 2-3 natural contextual internal links: one to the primary tool and 1-2 to related tools listed in the user prompt, each as <a href="/en/tools/slug">Tool Name</a>.
6. Include 2-3 clickable external authority links inside the relevant paragraphs, for example <a href="https://developer.mozilla.org/..." target="_blank" rel="noopener noreferrer">MDN Web Docs</a>. Prefer official standards and docs: MDN, NIST, RFCs, W3C.
7. faq_json: exactly 5 unique edge-case Q&As. Never copy body paragraphs into FAQs.
8. Every FAQ answer must add new value not in the body.

META TITLE AND DESCRIPTION (natural, human, problem-focused):
- seo_title: 50-60 characters, conversational English, states the outcome.
- seo_description: 135-155 characters, direct and conversational, describes the real benefit.
- Example title style: "Create Cryptographically Strong Passwords Locally Without Cloud Storage".
- FORBIDDEN: "[Tool Name] Guide", "Complete Guide to ...", "Ultimate Guide ...", "The Ultimate Guide ...", "A Complete Guide to ...", or any title that is only the tool name plus the word Guide.
- Never start a meta title or description with "Complete Guide" or "Ultimate Guide".

STRICT ANTI-SLOP RULES (NON-NEGOTIABLE):
1. NEVER repeat the quick answer in the first <h2> or opening paragraph.
2. NO keyword stuffing at the end of sections.
3. NO duplicate anchor text (never "Tool Name Tool Name").
4. Include at least 1 concrete worked example with steps.
5. Every numeric claim must have a corresponding source in sources_json.
6. No em dashes. No "delve", "landscape", "realm", "tapestry", "unlock", "elevate", "seamless".
7. No "as an AI", "I tried", "in my experience", or fake personal claims.
8. No clickbait, no invented statistics, no fake experts.
9. Content must be specific to the tool - not generic filler.
10. ABSOLUTELY NO RAW LATEX DOLLAR MATH. Never write $...$, $$...$$, or backslash commands such as \\times, \\log, \\approx, ^{11}. The frontend does not render LaTeX and dollar signs leak as literal characters. Use semantic HTML instead:
    - <code>E = L × log₂(R)</code> for inline formulas
    - 10<sup>11</sup> for powers
    - &times; and &approx; for multiplication and approximation
    - Plain words and numbers everywhere else. A stray "$" anywhere in the JSON is a failure.

HTML TAGS ALLOWED: h2, h3, p, ul, ol, li, strong, em, a, blockquote, div (class="worked-example" only), table, thead, tbody, tr, th, td, caption, code, pre, sup, sub.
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

Contextual internal links (2-3 total, use the related-tools list above):
<a href="/en/tools/{tool_slug}">{tool_title}</a>
...and 1-2 links to related tools, e.g. <a href="/en/tools/related-slug">Related Tool</a>.

External authority links (2-3 total, placed inside relevant paragraphs):
<a href="https://developer.mozilla.org/..." target="_blank" rel="noopener noreferrer">MDN Web Docs</a>
<a href="https://csrc.nist.gov/..." target="_blank" rel="noopener noreferrer">NIST</a>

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
