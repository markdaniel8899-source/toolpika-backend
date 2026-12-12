"""Dry-run validation of the autoblog anti-footprint fixes.

Simulates a pipeline article containing:
  * Competitor / utility outbound links (should be stripped)
  * Raw LaTeX $...$ leaks (should be cleaned)
  * Hallucinated chart metrics (should be flagged)
  * Sources from blocked domains (should be filtered)

Runs the source filter, quality gate, and visual architect checks
without needing LLM API keys or network access.
"""

from __future__ import annotations

import re
import sys

sys.path.insert(0, "C:\\Scrap\\Toolpika Website\\backend")

from app.services.autoblog.source_filter import (
    filter_sources,
    is_allowed_source,
    strip_disallowed_links,
)
from app.services.autoblog.quality_gate import (
    _has_latex_leak,
    _has_hallucinated_chart_metrics,
    run_quality_gate,
)
from app.services.autoblog.visual_architect import (
    _data_chart_svg,
    _extract_numeric_pairs,
)


class _FakeArticle:
    """Minimal stand-in for ArticleDraft used by the gate."""


def make_article(content_html: str, sources: list[dict[str, str]]) -> _FakeArticle:
    a = _FakeArticle()
    a.content_html = content_html
    a.sources_json = sources
    a.title = "How to Strip EXIF Metadata from JPEG Photos"
    a.slug = "strip-exif-metadata-jpeg"
    a.seo_title = "Strip EXIF Metadata from JPEG Photos in Your Browser"
    a.seo_description = "Learn how to remove EXIF metadata from JPEG images locally without uploading to any server."
    a.quick_answer = "Strip EXIF metadata from JPEG photos directly in your browser. No upload required - everything processes client-side for maximum privacy."
    a.faq_json = [
        {"question": "Does this work offline?", "answer": "Yes, all processing happens in your browser."},
        {"question": "Is my data safe?", "answer": "Files never leave your device."},
        {"question": "What formats are supported?", "answer": "JPEG and PNG files are supported."},
        {"question": "How fast is processing?", "answer": "Most images process in under a second."},
        {"question": "Do I need to create an account?", "answer": "No signup required."},
    ]
    a.category = "image"
    a.provider_used = "dry-run"
    a.model_used = "dry-run"
    return a


# --------------------------------------------------------------------------- #
# 1. Source / citation filtering
# --------------------------------------------------------------------------- #

print("=" * 68)
print("1. SOURCE / CITATION FILTERING")
print("=" * 68)

raw_sources = [
    {"title": "MDN Web Docs - FileReader", "url": "https://developer.mozilla.org/en-US/docs/Web/API/FileReader"},
    {"title": "W3C HTML Spec", "url": "https://www.w3.org/TR/html52/"},
    {"title": "NIST Crypto Guidelines", "url": "https://csrc.nist.gov/publications"},
    {"title": "Official GitHub Repo", "url": "https://github.com/toolpika/core"},
    {"title": "EXIF.org Spec", "url": "https://exif.org/Exif2-2.PDF"},
    # Blocked: competitor / utility / SEO content farm domains
    {"title": "Free Online Converter", "url": "https://free-online-converter.com/"},
    {"title": "Image Remover Tool", "url": "https://image-remover.online-tool.net/"},
    {"title": "ILoveIMG", "url": "https://iloveimg.com/"},
    {"title": "Convertio", "url": "https://convertio.co/"},
    {"title": "SaaS Utility", "url": "https://saas-utility.app/"},
    {"title": "Random SEO Farm", "url": "https://best-free-tools-online.net/seo"},
]

allowed = filter_sources(raw_sources)
allowed_urls = [s["url"] for s in allowed]
print(f"  Raw sources:   {len(raw_sources)}")
print(f"  Allowed:       {len(allowed)}")
for s in allowed:
    print(f"    + {s['title']} -> {s['url']}")

# Every allowed URL must pass the domain filter.
for s in allowed:
    assert is_allowed_source(s["url"]), f"Allowed source failed filter: {s['url']}"
# No blocked domain should slip through.
blocked = [s for s in raw_sources if any(
    kw in s["url"] for kw in ["free-online-converter", "image-remover", "iloveimg", "convertio", "saas-utility", "best-free-tools-online"]
)]
for b in blocked:
    assert not is_allowed_source(b["url"]), f"Blocked source passed filter: {b['url']}"
print("  OK: All blocked domains rejected, all allowlisted domains accepted.\n")


# --------------------------------------------------------------------------- #
# 2. Strip disallowed outbound links from article HTML
# --------------------------------------------------------------------------- #

print("=" * 68)
print("2. STRIP DISALLOWED OUTBOUND LINKS (post-generation gate check)")
print("=" * 68)

dirty_html = """
<p>Read the <a href="https://developer.mozilla.org/en-US/docs/Web/API/FileReader" target="_blank">MDN FileReader API</a> for details.</p>
<p>Use <a href="https://free-online-converter.com/image" target="_blank">this free converter</a> to process images.</p>
<p>See <a href="https://iloveimg.com/" target="_blank">ILoveIMG</a> for comparison.</p>
<p>Internal: <a href="/en/tools/exif-remover" target="_blank">EXIF Remover tool</a></p>
"""
cleaned = strip_disallowed_links(dirty_html)
print("  Before:", dirty_html.strip().replace("\n", " ")[:120], "...")
print("  After :", cleaned.strip().replace("\n", " ")[:120], "...")

assert "developer.mozilla.org" in cleaned, "MDN link should be preserved"
assert "/en/tools/exif-remover" in cleaned, "Internal /tools/ link should be preserved"
assert "free-online-converter" not in cleaned, "Blocked converter link should be stripped"
assert "iloveimg" not in cleaned, "Blocked ILoveIMG link should be stripped"
# Anchor text of stripped links should remain as plain text.
assert "this free converter" in cleaned, "Anchor text of stripped link should remain"
print("  OK: Disallowed links stripped, allowed links preserved, anchor text kept.\n")


# --------------------------------------------------------------------------- #
# 3. LaTeX leak detection & cleanup
# --------------------------------------------------------------------------- #

print("=" * 68)
print("3. LATEX $...$ LEAK DETECTION")
print("=" * 68)

latex_html = """
<p>The image is $4032\\times3024$ pixels.</p>
<p>EXIF/TIFF uses $EXIF/TIFF$ format.</p>
<p>Coordinates: $(37^{\\circ}46'29.8\" N)$.</p>
<p>Clean: 4032 x 3024 is fine.</p>
"""
print(f"  Has LaTeX leak: {_has_latex_leak(latex_html)}")
assert _has_latex_leak(latex_html), "Should detect $ wrappers"

# Clean latex HTML should have no leaks
from app.services.autoblog.quality_gate import _strip_raw_latex
cleaned_latex, count = _strip_raw_latex(latex_html)
print(f"  LaTeX blocks removed: {count}")
assert count > 0, "Should have removed LaTeX blocks"
assert not _has_latex_leak(cleaned_latex), "No stray $ should remain after cleaning"
assert "$" not in cleaned_latex.replace("$5", ""), "No stray dollar signs should remain"
print("  OK: LaTeX $ wrappers detected and stripped.\n")


# --------------------------------------------------------------------------- #
# 4. Hallucinated chart metrics
# --------------------------------------------------------------------------- #

print("=" * 68)
print("4. HALLUCINATED CHART METRIC DETECTION")
print("=" * 68)

hallucinated_html = """
<p>Processing Location: 100% Client-Side</p>
<p>Entropy bits: 128 bits</p>
<p>Checked set: 64 bits</p>
"""
clean_html = """
<p>Original file size: 2450 KB</p>
<p>Compressed size: 830 KB</p>
"""
print(f"  Hallucinated page flagged: {_has_hallucinated_chart_metrics(hallucinated_html)}")
print(f"  Clean page flagged: {_has_hallucinated_chart_metrics(clean_html)}")
assert _has_hallucinated_chart_metrics(hallucinated_html), "Should flag hallucinated metrics"
assert not _has_hallucinated_chart_metrics(clean_html), "Should not flag real metrics"
print("  OK: Hallucinated metrics detected, real metrics pass.\n")


# --------------------------------------------------------------------------- #
# 5. Chart generation requires >= 3 genuine numeric pairs
# --------------------------------------------------------------------------- #

print("=" * 68)
print("5. CHART GENERATION GATING (>= 3 genuine benchmarks)")
print("=" * 68)

# Table with 3+ real numeric benchmarks - chart should generate.
rich_table = """
<table>
  <tr><th scope="col">Metric</th><th scope="col">Value</th></tr>
  <tr><td>Original size (KB)</td><td>2450 KB</td></tr>
  <tr><td>Compressed size (KB)</td><td>830 KB</td></tr>
  <tr><td>Processing time (ms)</td><td>145 ms</td></tr>
</table>
"""
pairs_rich = _extract_numeric_pairs(rich_table)
chart_rich = _data_chart_svg("Image Compressor", pairs_rich)
print(f"  Pairs extracted from rich table: {len(pairs_rich)} -> {pairs_rich}")
print(f"  Chart SVG generated: {bool(chart_rich)}")
assert len(pairs_rich) >= 3, "Should extract >= 3 pairs"
assert chart_rich, "Chart should be generated with >= 3 pairs"

# Table with only 1-2 benchmarks - chart should be omitted.
thin_table = """
<table>
  <tr><th scope="col">Metric</th><th scope="col">Value</th></tr>
  <tr><td>Original size (KB)</td><td>2450 KB</td></tr>
</table>
"""
pairs_thin = _extract_numeric_pairs(thin_table)
chart_thin = _data_chart_svg("Tool", pairs_thin)
print(f"  Pairs extracted from thin table: {len(pairs_thin)} -> {pairs_thin}")
print(f"  Chart SVG generated: {bool(chart_thin)}")
assert len(pairs_thin) < 3, "Should extract < 3 pairs"
assert chart_thin == "", "Chart should be omitted with < 3 pairs"
print("  OK: Chart only generated with >= 3 genuine numeric benchmarks.\n")


# --------------------------------------------------------------------------- #
# 6. Full quality gate run on a dirty article
# --------------------------------------------------------------------------- #

print("=" * 68)
print("6. FULL QUALITY GATE (dirty article -> cleaned output)")
print("=" * 68)

dirty_article = make_article(dirty_html + latex_html, raw_sources)
gate = run_quality_gate(dirty_article, "exif-remover")
print(f"  Gate score: {gate.score}/100, passed: {gate.passed}")
print(f"  Failures: {gate.failures}")
print(f"  Warnings: {gate.warnings}")

# After the gate, content_html should be cleaned.
cleaned_html = dirty_article.content_html
assert "developer.mozilla.org" in cleaned_html, "MDN link preserved"
assert "free-online-converter" not in cleaned_html, "Blocked link stripped"
assert "iloveimg" not in cleaned_html, "Blocked link stripped"
assert "/en/tools/exif-remover" in cleaned_html, "Internal link preserved"
assert not _has_latex_leak(cleaned_html), "No LaTeX leaks remain"
assert not _has_hallucinated_chart_metrics(cleaned_html), "No hallucinated metrics"
print("  OK: Gate output contains no competitor links, no LaTeX leaks, no hallucinated metrics.\n")

# --------------------------------------------------------------------------- #
# 7. New fields: FAQ/meta LaTeX, source filtering in gate, rotation diversity
# --------------------------------------------------------------------------- #

print("=" * 68)
print("7. FIELD-WIDE LATEX, SOURCE VALIDATION & TITLE/LAYOUT ROTATION")
print("=" * 68)

from app.services.autoblog.quality_gate import _has_latex_leak_anywhere  # noqa: E402
from app.services.autoblog.text_cleanup import strip_latex_to_plain  # noqa: E402
from app.services.autoblog.writer import rotation_for_slug  # noqa: E402

# FAQ + meta fields with raw LaTex should be cleaned by the gate.
field_article = make_article("<h2>How it works</h2><p>Plain text.</p>", [
    {"title": "MDN", "url": "https://developer.mozilla.org/en-US/docs/Web/API/FileReader"},
    {"title": "W3C", "url": "https://www.w3.org/TR/html52/"},
    {"title": "NIST", "url": "https://csrc.nist.gov/publications"},
])
field_article.quick_answer = "A tool scans $EXIF/TIFF$ tags in a 4032\\times3024 image."
field_article.faq_json = [
    {"question": "What size?", "answer": "It reads $4032\\times3024$ pixels."},
    {"question": "Coordinates?", "answer": "GPS uses $(37^{\\circ}46'29.8\" N)$."},
]
# The gate should clean these fields in place.
from app.services.autoblog.quality_gate import _clean_article_fields  # noqa: E402

cleaned_count = _clean_article_fields(field_article)
print(f"  Field LaTeX wrappers removed: {cleaned_count}")
assert cleaned_count > 0
assert not _has_latex_leak_anywhere(field_article)
assert "4032 x 3024" in field_article.faq_json[0]["answer"]
assert "$" not in field_article.quick_answer
print("  OK: FAQ, quick answer and meta fields contain no raw LaTeX.\n")

# A competitor source must be removed from sources_json by the gate.
competitor_article = make_article("<p>Body copy.</p>", [
    {"title": "MDN", "url": "https://developer.mozilla.org/en-US/docs/Web/API/FileReader"},
    {"title": "Free Converter", "url": "https://free-online-converter.com/"},
])
from app.services.autoblog.source_filter import disallowed_sources  # noqa: E402

assert disallowed_sources(competitor_article.sources_json)
run_quality_gate(competitor_article, "test-tool")
assert not disallowed_sources(competitor_article.sources_json)
print("  OK: Gate filtered competitor URLs out of sources_json.\n")

# Consecutive tool slugs must not share the same layout/title angle.
layouts = [rotation_for_slug(slug) for slug in (
    "exif-metadata-remover", "pdf-merger", "image-compressor", "pdf-watermark"
)]
print(f"  Rotations: {layouts}")
assert len({layout for layout, _ in layouts}) > 1
assert len({angle for _, angle in layouts}) > 1
print("  OK: Title angles and section layouts rotate across tools.\n")

print("=" * 68)
print("ALL DRY-RUN VALIDATIONS PASSED")
print("=" * 68)
