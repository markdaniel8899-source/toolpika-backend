"""Node 5 — Quality Gate & Auto-Repair.

Scores the post 0-100 across strict checks. If score < 85, runs one
targeted Auto-Repair LLM pass to fix exact failing checks.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.config import settings

log = structlog.get_logger(__name__)

# Reuse the writer's LLM failover for repair.
from .source_filter import (  # noqa: E402
    disallowed_sources,
    filter_sources,
    is_allowed_source,
    strip_disallowed_links,
)
from .text_cleanup import (  # noqa: E402
    clean_text_fields,
    has_latex_leak as has_plain_latex_leak,
    strip_latex_to_plain,
)
from .writer import _write_with_failover, _extract_json_from_response  # noqa: E402


@dataclass
class GateResult:
    """Quality gate outcome."""

    score: int
    passed: bool
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def _word_count(html: str) -> int:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text).strip()
    return len(text.split()) if text else 0


def _quick_answer_words(quick_answer: str) -> int:
    return len((quick_answer or "").split())


LATEX_DOLLAR_RE = re.compile(r"\$+([^$\n]{1,200}?)\$+")


def _strip_raw_latex(value: str) -> tuple[str, int]:
    """Convert unrendered $...$ math into readable semantic HTML."""

    def replace(match: re.Match[str]) -> str:
        inner = html.escape(match.group(1).strip())
        inner = re.sub(r"\^\{(\d+)\}", r"<sup>\1</sup>", inner)
        inner = re.sub(r"\^(\d+)", r"<sup>\1</sup>", inner)
        inner = inner.replace("\\times", "&times;").replace("\\approx", "&approx;")
        inner = inner.replace("\\log", "log").replace("\\frac", "")
        inner = re.sub(r"[\\{}]", "", inner)
        return f"<code>{inner}</code>" if inner else ""

    cleaned, count = LATEX_DOLLAR_RE.subn(replace, value or "")
    # A single unmatched dollar sign is still noise.
    before = cleaned
    cleaned = re.sub(r"\$(?!\d)", "", cleaned)
    count += len(before) - len(cleaned)
    return cleaned, count


SVG_FIGURE_RE = re.compile(r'<figure class="tp-svg-figure".*?</figure>', re.S | re.I)

# Known hallucinated / placeholder metric patterns that must never appear
# in a generated chart or article.
HALLUCINATED_METRIC_RE = re.compile(
    r"\b(Entropy bits|Checked set|Processing Location|100% Client-Side|"
    r"128 bits|64 bits)\b",
    re.IGNORECASE,
)

# Any stray dollar sign that is not part of a number (e.g. "$5") or the
# internal /tools/ route indicates a raw LaTeX leak.
LATEX_LEAK_RE = re.compile(r"\$(?!\d)")


def _preserve_figures(original: str, repaired: str) -> str:
    """Keep the Node 4 diagrams when an LLM repair rewrites the article body."""
    figures = SVG_FIGURE_RE.findall(original or "")
    if not figures:
        return repaired or ""
    result = SVG_FIGURE_RE.sub("", repaired or "")
    for index, figure in enumerate(figures):
        target = 0 if index == 0 else 2
        headings = list(re.finditer(r"<h2\b[^>]*>.*?</h2>", result, re.I | re.S))
        if not headings:
            result += figure
            continue
        at = headings[min(target, len(headings) - 1)].end()
        result = result[:at] + figure + result[at:]
    return result


def _count_svg(markup: str) -> int:
    return len(re.findall(r"<svg\b", markup or "", re.IGNORECASE))


def _count_tables(html: str) -> int:
    return len(re.findall(r"<table\b", html or "", re.IGNORECASE))


def _count_internal_tool_links(html: str, tool_slug: str) -> int:
    """Count links to /en/tools/[slug]."""
    return len(re.findall(rf"/en/tools/{re.escape(tool_slug)}", html or ""))


def _count_faqs(faq_json: list[dict[str, str]]) -> int:
    return len(faq_json or [])


def _is_generic_title(title: str) -> bool:
    """Penalise lazy 'Guide'-only titles and generic meta title openers."""
    value = (title or "").strip().lower()
    return (
        value.endswith(" guide")
        or value.startswith("complete guide to")
        or value.startswith("the complete guide")
        or value.startswith("ultimate guide")
        or value.startswith("the ultimate guide")
        or value.startswith("a complete guide to")
    )


def _has_duplicate_consecutive_words(html: str) -> bool:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text).lower()
    words = text.split()
    for i in range(len(words) - 1):
        if words[i] == words[i + 1]:
            return True
    return False


def _has_duplicate_anchor_text(html: str) -> bool:
    """Detect repeated anchor text like 'Tool Name Tool Name'."""
    anchors = re.findall(r"<a[^>]*>(.*?)</a>", html or "", re.DOTALL | re.IGNORECASE)
    seen: set[str] = set()
    for anchor in anchors:
        clean = re.sub(r"<[^>]+>", "", anchor).strip()
        if clean in seen:
            return True
        seen.add(clean)
    return False


def _has_latex_leak(html: str) -> bool:
    """Return True if raw LaTeX dollar wrappers remain in the HTML."""
    return bool(LATEX_LEAK_RE.search(html or ""))


def _clean_article_fields(article: Any) -> int:
    """Strip raw LaTeX from every stored field before scoring or publishing.

    FAQ questions/answers and meta fields are rendered directly by the
    frontend and JSON-LD, so dollar wrappers there leak just as visibly as in
    the article body.
    """
    payload: dict[str, object] = {
        "title": getattr(article, "title", ""),
        "seo_title": getattr(article, "seo_title", ""),
        "seo_description": getattr(article, "seo_description", ""),
        "quick_answer": getattr(article, "quick_answer", ""),
        "faq_json": getattr(article, "faq_json", []),
        "sources_json": getattr(article, "sources_json", []),
    }
    cleaned, total = clean_text_fields(payload)
    article.title = cleaned["title"]
    article.seo_title = cleaned["seo_title"]
    article.seo_description = cleaned["seo_description"]
    article.quick_answer = cleaned["quick_answer"]
    article.faq_json = cleaned["faq_json"]
    article.sources_json = cleaned["sources_json"]
    return total


def _has_latex_leak_anywhere(article: Any) -> bool:
    """Check every rendered field, not only content_html, for dollar math."""
    for value in (
        getattr(article, "title", ""),
        getattr(article, "seo_title", ""),
        getattr(article, "seo_description", ""),
        getattr(article, "quick_answer", ""),
    ):
        if has_plain_latex_leak(str(value or "")):
            return True
    for faq in getattr(article, "faq_json", []) or []:
        if isinstance(faq, dict):
            for key in ("question", "answer"):
                if has_plain_latex_leak(str(faq.get(key, "") or "")):
                    return True
    return False


def _has_hallucinated_chart_metrics(html: str) -> bool:
    """Return True if known fake/placeholder metric strings appear."""
    return bool(HALLUCINATED_METRIC_RE.search(html or ""))


def run_quality_gate(
    article: Any,
    tool_slug: str,
) -> GateResult:
    """Score the article 0-100. Returns GateResult with failures."""
    failures: list[str] = []
    warnings: list[str] = []

    # Raw LaTeX dollars are never rendered by the frontend. Clean the body and
    # every other rendered field before scoring so nothing leaks to readers or
    # to the FAQ/Article JSON-LD.
    cleaned_html, latex_count = _strip_raw_latex(article.content_html)
    if latex_count:
        article.content_html = cleaned_html
        warnings.append(f"Removed {latex_count} unrendered LaTeX dollar block(s)")
    field_count = _clean_article_fields(article)
    if field_count:
        warnings.append(f"Removed {field_count} LaTeX wrapper(s) from title/meta/FAQ fields")

    # Post-generation validation: strip any outbound link that is not from a
    # technical-documentation/standards domain or an internal /tools/ link.
    original_links = len(re.findall(r'<a\s+[^>]*href=["\']http', article.content_html or "", re.I))
    article.content_html = strip_disallowed_links(article.content_html)
    remaining_links = len(re.findall(r'<a\s+[^>]*href=["\']http', article.content_html or "", re.I))
    if original_links != remaining_links:
        warnings.append(f"Stripped {original_links - remaining_links} disallowed outbound link(s)")

    # Post-generation validation: no competing utility/SEO source may be
    # published in the "Verified sources" section.
    blocked_urls = disallowed_sources(list(article.sources_json or []))
    if blocked_urls:
        article.sources_json = filter_sources(list(article.sources_json or []))
        warnings.append(f"Removed {len(blocked_urls)} disallowed source(s)")

    # H14: No raw LaTeX leaks in body, title, meta, quick answer or FAQs.
    if _has_latex_leak(article.content_html) or _has_latex_leak_anywhere(article):
        failures.append("H14: raw LaTeX dollar wrappers remain in rendered fields")

    # H16: No competitor/utility/SEO sources in the verified sources list.
    if disallowed_sources(list(article.sources_json or [])):
        failures.append("H16: disallowed source URLs remain in sources_json")

    # H15: No hallucinated chart / placeholder metrics.
    if _has_hallucinated_chart_metrics(article.content_html):
        failures.append("H15: hallucinated or placeholder metric detected")

    # H01: Word count 900-1500.
    wc = _word_count(article.content_html)
    wc_ok = 900 <= wc <= 1500
    if not wc_ok:
        failures.append(f"H01: word count is {wc}, need 900-1500")

    # H02: quick_answer 45-60 words.
    qa_w = _quick_answer_words(article.quick_answer)
    qa_ok = 45 <= qa_w <= 60
    if not qa_ok:
        failures.append(f"H02: quick_answer is {qa_w} words, need 45-60")

    # H03: At least 1 SVG diagram.
    svg_count = _count_svg(article.content_html)
    svg_ok = svg_count >= 1
    if not svg_ok:
        failures.append(f"H03: no inline SVG diagrams found (need >= 1)")

    # H04: At least 1 table.
    table_count = _count_tables(article.content_html)
    table_ok = table_count >= 1
    if not table_ok:
        failures.append("H04: no semantic HTML table found")

    # H05: Internal tool links.
    link_count = _count_internal_tool_links(article.content_html, tool_slug)
    link_ok = link_count >= 1
    if not link_ok:
        failures.append(f"H05: no internal link to /en/tools/{tool_slug}")

    # H06: No duplicate consecutive words.
    if _has_duplicate_consecutive_words(article.content_html):
        failures.append("H06: duplicate consecutive words detected")

    # H07: No duplicate anchor text.
    if _has_duplicate_anchor_text(article.content_html):
        failures.append("H07: duplicate anchor text detected")

    # H08: FAQ count 4-5.
    faq_count = _count_faqs(article.faq_json)
    faq_ok = 4 <= faq_count <= 5
    if not faq_ok:
        failures.append(f"H08: {faq_count} FAQs, need 4-5")

    # H09: Sources present.
    sources_count = len(article.sources_json or [])
    sources_ok = sources_count >= 3
    if not sources_ok:
        failures.append(f"H09: {sources_count} sources, need >= 3")

    # H10: Title length 30-70.
    title_len = len(article.title or "")
    title_ok = 30 <= title_len <= 70
    if not title_ok:
        failures.append(f"H10: title is {title_len} chars, need 30-70")

    # H11: Generic 'Guide'-only meta titles are penalised.
    generic_title = _is_generic_title(article.seo_title) or _is_generic_title(article.title)
    if generic_title:
        failures.append(f"H11: generic Guide-only title: {article.seo_title or article.title}")

    # H12/H13: Natural meta title and description lengths.
    seo_title_len = len(article.seo_title or "")
    seo_title_ok = 50 <= seo_title_len <= 60
    if not seo_title_ok:
        failures.append(f"H12: seo_title is {seo_title_len} chars, need 50-60")

    seo_desc_len = len(article.seo_description or "")
    seo_desc_ok = 135 <= seo_desc_len <= 155
    if not seo_desc_ok:
        failures.append(f"H13: seo_description is {seo_desc_len} chars, need 135-155")

    # Scoring: weighted categories.
    weights = {
        "structure": 25,   # H01, H02, H03, H04
        "seo": 20,         # H05, H10
        "quality": 20,     # H06, H07
        "content": 15,     # H08
        "research": 10,    # H09
        "format": 10,      # SVG/table presence
    }

    checks = {
        "structure": [wc_ok, qa_ok, svg_ok, table_ok],
        "seo": [link_ok, title_ok, not generic_title, seo_title_ok, seo_desc_ok],
        "quality": [
            not _has_duplicate_consecutive_words(article.content_html),
            not _has_duplicate_anchor_text(article.content_html),
            not _has_latex_leak(article.content_html),
            not _has_latex_leak_anywhere(article),
            not _has_hallucinated_chart_metrics(article.content_html),
        ],
        "content": [faq_ok],
        "research": [
            sources_ok,
            not disallowed_sources(list(article.sources_json or [])),
        ],
        "format": [svg_ok, table_ok],
    }

    score = 0.0
    for category, weight in weights.items():
        category_checks = checks[category]
        if category_checks:
            passed = sum(1 for c in category_checks if c)
            score += weight * (passed / len(category_checks))

    score = max(0, min(100, round(score)))
    passed = score >= 85 and not failures

    metrics = {
        "word_count": wc,
        "quick_answer_words": qa_w,
        "svg_count": svg_count,
        "table_count": table_count,
        "internal_links": link_count,
        "faq_count": faq_count,
        "sources_count": sources_count,
        "title_length": title_len,
        "seo_title_length": seo_title_len,
        "seo_description_length": seo_desc_len,
        "generic_title": generic_title,
    }

    result = GateResult(
        score=score,
        passed=passed,
        failures=failures,
        warnings=warnings,
        metrics=metrics,
    )

    log.info(
        "quality_gate_scored",
        score=score,
        passed=passed,
        failures=failures,
        metrics=metrics,
    )
    return result


async def auto_repair(
    article: Any,
    tool_slug: str,
    gate_result: GateResult,
    research_bundle: Any,
) -> Any:
    """Run one targeted Auto-Repair LLM pass for failing checks."""
    failures_text = "\n".join(f"- {f}" for f in gate_result.failures)

    repair_prompt = f"""This article failed the quality gate. Fix ONLY these exact failures:

{failures_text}

Current article:
TITLE: {article.title}
SLUG: {article.slug}
QUICK_ANSWER: {article.quick_answer}
CONTENT: {article.content_html[:6000]}
FAQ_JSON: {article.faq_json}
SOURCES_JSON: {article.sources_json}

Tool: {tool_slug}
Research facts available: {len(research_bundle.facts if hasattr(research_bundle, 'facts') else [])}

Return STRICT JSON with the same schema (title, slug, seo_title, seo_description, quick_answer, content_html, faq_json, sources_json).
Fix only what is broken. Preserve everything else.
Keep content_html at 1050-1400 words across 5-6 h2 sections, one table, one contextual tool link.
seo_title must be 50-60 chars and seo_description 135-155 chars in natural English.
Never use a generic "Guide"-only title.
NEVER use raw LaTeX $...$ or $$...$$ anywhere, including FAQ answers: write 4032 x 3024, EXIF/TIFF and 37°46'29.8" N in plain Unicode text.
Never cite a competing online tool, converter, remover or SEO farm. sources_json URLs must be developer.mozilla.org, w3.org, ietf.org, iso.org, nist.gov, web.dev, loc.gov, exif.org, github.com or internal /en/tools/ links."""

    system_prompt = """You are an expert editor fixing quality gate failures.
Return STRICT JSON only. Fix the exact failures listed. Preserve all passing content.
quick_answer must be 45-60 words. Word count 1050-1400 across 5-6 h2 sections.
No duplicate words or anchor text. Include 1 table and 1 internal link to /en/tools/[slug].
FAQ: exactly 5 unique Q&As. seo_title 50-60 chars, seo_description 135-155 chars, natural English.
Never use a generic Guide-only title."""

    try:
        response_text, provider, model = _write_with_failover(system_prompt, repair_prompt)
        data, _ = clean_text_fields(_extract_json_from_response(response_text))
        repaired_html, _ = _strip_raw_latex(
            strip_disallowed_links(str(data.get("content_html", article.content_html)))
        )

        repaired = type(article)(
            title=data.get("title", article.title),
            slug=data.get("slug", article.slug),
            seo_title=data.get("seo_title", article.seo_title),
            seo_description=data.get("seo_description", article.seo_description),
            quick_answer=data.get("quick_answer", article.quick_answer),
            content_html=_preserve_figures(article.content_html, repaired_html),
            faq_json=data.get("faq_json", article.faq_json),
            sources_json=filter_sources(data.get("sources_json", article.sources_json)),
            category=getattr(article, "category", ""),
            cover_image_url=getattr(article, "cover_image_url", ""),
            cover_photo_id=getattr(article, "cover_photo_id", ""),
            provider_used=f"{article.provider_used} -> {provider} (repaired)",
            model_used=model,
        )

        log.info(
            "auto_repair_complete",
            provider=provider,
            model=model,
            original_score=gate_result.score,
        )
        return repaired
    except Exception as exc:
        log.error("auto_repair_failed", error=str(exc))
        return article
