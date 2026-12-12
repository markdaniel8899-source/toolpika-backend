"""Node 4 - Visual Architect.

Produces two clean, responsive inline SVG diagrams from the article's own data
and one unique, text-free 1200x630 cover photo. Cover photos come from Pixabay
(with a Pexels fallback), are cropped without any baked-in text and uploaded to
Cloudflare R2 at ``blog-covers/{slug}.jpg``. Photo ids are recorded on the post
so a second article never reuses the same photograph. A text-free abstract
gradient is used only when neither stock API is reachable.
"""

from __future__ import annotations

import html
import io
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

try:
    import boto3
    from botocore.config import Config
    from PIL import Image, ImageDraw, ImageOps
except ImportError as exc:  # pragma: no cover - dependency guard
    raise ImportError(
        "visual_architect requires boto3 and Pillow: pip install boto3 Pillow"
    ) from exc

from app.config import settings
from app.services import supabase_client

log = structlog.get_logger(__name__)

INDIGO = "#4F46E5"
NAVY = "#0F172A"
DEEP_INDIGO = "#1E1B4B"
CYAN = "#22D3EE"
SLATE = "#475569"

SVG_WIDTH = 800
SVG_HEIGHT = 280

COVER_QUERIES: dict[str, str] = {
    "security": "cybersecurity encryption technology",
    "image": "digital design color abstract",
    "converter": "data digital workspace technology",
    "calculator": "data analytics finance chart",
    "code": "programming code developer workspace",
    "file": "documents files office desk",
    "text": "writing notes desk technology",
}

# When a tool-specific search is too thin, retry with a deliberately broad,
# visual category query. These almost always return plenty of text-free photos.
BROAD_COVER_QUERIES: dict[str, str] = {
    "security": "cybersecurity encryption abstract",
    "code": "programming code screen",
    "image": "digital photography color",
    "converter": "modern minimalist workspace data",
    "calculator": "modern minimalist workspace data",
    "text": "modern minimalist workspace data",
    "file": "modern minimalist workspace data",
}
DEFAULT_BROAD_COVER_QUERY = "modern minimalist workspace data"

MIN_PIXABAY_PHOTOS = 3
MIN_PHOTO_WIDTH = 1000

# Tags that usually mean the photograph contains baked-in text.
TEXT_TAGS = re.compile(
    r"\b(text|quote|sign|poster|banner|logo|caption|typography|lettering|label|slogan)\b",
    re.IGNORECASE,
)


@dataclass
class VisualProduction:
    """Output of the visual architect node."""

    content_html_with_svg: str
    cover_image_url: str
    svg_diagrams: list[dict[str, str]]
    cover_photo_id: str = ""


def _svg_text(value: str) -> str:
    """Escape article-derived text before embedding it in SVG markup."""
    return html.escape(value or "")


def _fit(value: str, limit: int) -> str:
    """Trim article-derived text to ``limit`` characters with a clean ellipsis."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _svg_wrapper(title: str, desc: str, inner: str, width: int = SVG_WIDTH, height: int = SVG_HEIGHT) -> str:
    """Wrap SVG content in a responsive, clip-safe figure container."""
    return (
        '<figure class="tp-svg-figure">'
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{_svg_text(title)}" '
        'xmlns="http://www.w3.org/2000/svg" '
        'style="max-width:100%;height:auto;display:block;margin:0 auto;">'
        f"<title>{_svg_text(title)}</title>"
        f"<desc>{_svg_text(desc)}</desc>"
        + inner
        + "</svg>"
        f'<figcaption>{_svg_text(title)}</figcaption>'
        "</figure>"
    )


def _cell_text(cell: str) -> str:
    return re.sub(r"<[^>]+>", "", cell).strip()


# A genuine benchmark is a number with a concrete, comparable unit. Strings
# such as "100% Client-Side", "128 bits" or "Processing Location" are not
# benchmarks and must never reach a chart.
_NUMERIC_BENCHMARK_RE = re.compile(
    r"^\s*\d+(?:[.,]\d+)?\s*(?:KB|MB|GB|ms|s|sec|seconds?|mins?|minutes?|"
    r"x|pt|px|%|ratio)\s*$",
    re.IGNORECASE,
)


def _is_genuine_benchmark(value: str) -> bool:
    """Only real, unit-bearing figures from the article may drive a chart."""
    value = (value or "").strip()
    if not value or not _NUMERIC_BENCHMARK_RE.match(value):
        return False
    if re.search(r"client-side|processing location|entropy|checked set", value, re.I):
        return False
    return True


def _extract_numeric_pairs(content_html: str) -> list[tuple[str, str]]:
    """Read genuine, unit-bearing metrics from the article's own table.

    Labels and values are kept intact (no ``[:18]`` truncation) so a chart can
    wrap them with ``<tspan>`` instead of clipping them.  Fewer than three
    benchmarks means no chart at all, never placeholder metrics.
    """
    pairs: list[tuple[str, str]] = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", content_html, re.I | re.S):
        cells = [
            _cell_text(cell)
            for cell in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.I | re.S)
        ]
        if len(cells) < 2:
            continue
        label, value = cells[0].strip(), cells[1].strip()
        if _is_genuine_benchmark(value):
            pairs.append((label, value))
            if len(pairs) >= 5:
                break

    if not pairs:
        text = html.unescape(re.sub(r"<[^>]+>", " ", content_html))
        found = re.findall(
            r"([A-Za-z][A-Za-z /-]{2,40}):\s*([^.,;\n]{1,24}\d[^.,;\n]{0,12})",
            text,
        )
        pairs = [
            (name.strip(), value.strip())
            for name, value in found
            if _is_genuine_benchmark(value)
        ][:5]

    # Never fabricate benchmark pairs.  If the article does not contain at
    # least 3 genuine numeric benchmarks, return an empty list so the caller
    # can omit the chart entirely instead of rendering placeholder metrics.
    if len(pairs) < 3:
        return []
    return pairs[:5]


def _numeric_value(value: str) -> float:
    match = re.search(r"\d+(?:\.\d+)?", value)
    return float(match.group(0)) if match else 0.0


def _data_chart_svg(tool_title: str, pairs: list[tuple[str, str]]) -> str:
    """Horizontal comparison chart with safe text wrapping and dynamic width.

    Only called when the article contains at least 3 genuine numeric
    benchmarks (see ``run_visual_architect``).  Titles and labels use
    ``<tspan>`` wrapping so nothing is ever cut off, and the viewBox plus
    right reserve expand dynamically with the longest label/value.
    """
    if not pairs or len(pairs) < 3:
        return ""
    # Defense in depth: never render chart bars from placeholder metrics even
    # if a caller bypasses ``_extract_numeric_pairs``.
    if not all(_is_genuine_benchmark(str(value)) for _, value in pairs):
        return ""

    # ---- Measure text so the canvas never clips ---------------------------
    # Long titles are wrapped onto a second tspan line instead of being
    # truncated with an ellipsis ("...works in the br...").
    title_lines = _wrap_label(f"{tool_title}: Figures From This Guide", 58)
    title_width = max(len(line) for line in title_lines) * 8.5  # ~8.5px/char

    max_label = max((len(label) for label, _ in pairs), default=0)
    max_value = max((len(value) for _, value in pairs), default=0)
    # 6.5px per char at font-size 13; 6px per char at font-size 12.
    label_col_width = min(250, max(180, max_label * 6.5 + 24))
    value_col_width = min(120, max(70, max_value * 6 + 16))
    bar_start = label_col_width
    bar_max = 300
    right_reserve = value_col_width + 24

    svg_width = int(max(700, title_width + 40, bar_start + bar_max + right_reserve + 30))
    header_bottom = 26 + (len(title_lines) - 1) * 20
    row_start = header_bottom + 26
    svg_height = int(row_start + len(pairs) * 46 + 30)

    header_tspans = "".join(
        f'<tspan x="16" dy="{0 if i == 0 else 20}">{_svg_text(line)}</tspan>'
        for i, line in enumerate(title_lines)
    )
    rows: list[str] = []
    rows.append(
        f'<text x="16" y="26" font-size="16" font-weight="700">'
        f"{header_tspans}</text>"
    )
    rows.append(
        f'<line x1="{bar_start}" y1="{header_bottom + 12}" '
        f'x2="{bar_start}" y2="{row_start + (len(pairs) - 1) * 46 + 4}" '
        'stroke="#CBD5E1" stroke-width="1"/>'
    )

    largest = max((_numeric_value(value) for _, value in pairs), default=1.0) or 1.0
    for index, (label, value) in enumerate(pairs):
        y = row_start + index * 46
        bar_y = y - 10
        width = min(bar_max, max(4, int(bar_max * _numeric_value(value) / largest)))

        # Wrapped label as <tspan> lines so long labels never overflow the
        # label column or get cut off with an ellipsis.
        wrapped = _wrap_label(label, int(label_col_width - 32) // 7)
        label_tspans = "".join(
            f'<tspan x="16" dy="{0 if i == 0 else 15}" '
            f'font-size="{13 if i == 0 else 11}" '
            f'fill="{"#0F172A" if i == 0 else "#64748B"}">'
            f"{_svg_text(line)}</tspan>"
            for i, line in enumerate(wrapped)
        )
        rows.append(
            f'<text x="16" y="{y}" font-weight="600">{label_tspans}</text>'
        )

        rows.append(
            f'<rect x="{bar_start}" y="{bar_y}" width="{width}" height="20" rx="5" '
            f'fill="{INDIGO}" opacity="0.9"/>'
        )
        # Value label placed after the bar, clamped inside the viewBox.
        value_x = min(bar_start + width + 10, svg_width - right_reserve)
        rows.append(
            f'<text x="{value_x}" y="{y + 10}" font-size="12" font-weight="700">'
            f"{_svg_text(_fit(value, max_value + 4))}</text>"
        )

    rows.append(
        f'<text x="16" y="{svg_height - 10}" font-size="11" fill="{SLATE}">'
        "Exact figures taken from this guide's comparison table.</text>"
    )
    return _svg_wrapper(
        f"{tool_title}: what the numbers say",
        "Horizontal bar chart of the exact figures published in this guide.",
        "".join(rows),
        width=svg_width,
        height=svg_height,
    )


def _wrap_label(label: str, chars_per_line: int) -> list[str]:
    """Wrap a label into at most two lines using word boundaries."""
    words = str(label).split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= chars_per_line or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) == 2:
                break
    if current and len(lines) < 2:
        lines.append(current)
    if not lines:
        lines = [label[:chars_per_line]]
    return lines[:2]


def _steps_for_tool(tool_slug: str, category: str, inputs: list[str]) -> list[str]:
    """Tool-specific processing steps instead of a generic 3-step template.

    Each step names the actual technical operation (parsing markers,
    stripping segments, reconstructing binary, etc.) so consecutive tool
    posts never share the same diagram skeleton.
    """
    slug = (tool_slug or "").lower()
    first = str(inputs[0]).lower() if inputs else ""

    # --- Document / PDF pipelines ----------------------------------------
    # These are named before the image branch so "pdf-compressor" does not
    # accidentally inherit the image compression template.
    if category == "file" or "pdf" in slug:
        if "merge" in slug:
            return [
                "Parse Each Source PDF",
                "Append Pages in Chosen Order",
                "Write merged.pdf Locally",
            ]
        if "split" in slug:
            return [
                "Select Page Ranges",
                "Copy Pages into New PDFs",
                "Bundle Outputs as ZIP",
            ]
        if "compress" in slug:
            return [
                "Rasterise Pages at Target DPI",
                "Re-encode as JPEG Streams",
                "Rebuild Compressed PDF",
            ]
        if "watermark" in slug:
            return [
                "Load PDF Page Geometry",
                "Composite Text Watermark",
                "Save Watermarked PDF",
            ]
        if "number" in slug:
            return [
                "Read Page Count and Size",
                "Draw Page Numbers per Page",
                "Save Numbered PDF",
            ]
        if "rotate" in slug or "organize" in slug or "delete" in slug:
            return [
                "Map Page Order and Angles",
                "Apply Rotation or Removal",
                "Rebuild Organized PDF",
            ]
        if "protect" in slug or "password" in slug or "unlock" in slug:
            return [
                "Initialise PDF Security Handler",
                "Apply AES-256 Permissions",
                "Write Protected PDF",
            ]
        if "metadata" in slug:
            return [
                "Read Info Dictionary and XMP",
                "Edit or Strip Metadata Fields",
                "Save Clean PDF",
            ]
        if "extract" in slug or "text" in slug:
            return [
                "Parse PDF Text Operators",
                "Collect Text per Page",
                "Export Plain Text File",
            ]
        if "to-jpg" in slug or "to-png" in slug:
            return [
                "Render Page to Canvas",
                "Encode Raster Image",
                "Download Image Set",
            ]
        if "jpg-to-pdf" in slug or "images-to-pdf" in slug:
            return [
                "Decode Each Source Image",
                "Fit Image onto PDF Page",
                "Write images.pdf",
            ]
        return [
            "Parse PDF Page Tree",
            "Apply Document Transform",
            "Write Result PDF",
        ]

    # --- Image-specific pipelines -----------------------------------------
    if category == "image" or "image" in slug or "exif" in slug or "compress" in slug:
        if "exif" in slug or "metadata" in slug:
            return [
                "Parse JPEG Markers",
                "Strip APP1 Segment",
                "Rebuild Binary Stream",
            ]
        if "compress" in slug:
            return [
                "Decode Source Pixels",
                "Quantize DCT Coefficients",
                "Re-encode at Target Quality",
            ]
        return [
            "Load Image into Canvas",
            "Apply Pixel Transform",
            "Encode and Download",
        ]

    # --- Security / crypto pipelines --------------------------------------
    if category == "security" or "password" in slug or "hash" in slug:
        if "password" in slug:
            return [
                "Gather Entropy from Crypto.getRandomValues",
                "Select Characters from Charset",
                "Copy Secret to Clipboard",
            ]
        return [
            "Feed Input to Web Crypto API",
            "Compute Digest in Browser",
            "Display Hex Output",
        ]

    # --- Converter pipelines ----------------------------------------------
    if category == "converter" or "convert" in slug or "unit" in slug:
        return [
            "Parse Source Value and Unit",
            "Apply Conversion Factor",
            "Round and Format Result",
        ]

    # --- Calculator pipelines ---------------------------------------------
    if category == "calculator":
        return [
            "Parse Expression Tokens",
            "Evaluate with Shunting-Yard",
            "Render Numeric Result",
        ]

    # --- Code pipelines ---------------------------------------------------
    if category == "code" or "json" in slug or "formatter" in slug:
        return [
            "Tokenise Input Text",
            "Build Syntax Tree",
            "Emit Pretty-Printed Output",
        ]

    # --- Text pipelines ---------------------------------------------------
    if category == "text" or "word" in slug or "case" in slug:
        return [
            "Read Input into Memory",
            "Apply Regex Transformation",
            "Write Result to Clipboard",
        ]

    # --- File pipelines ---------------------------------------------------
    if category == "file":
        return [
            "Read File via FileReader API",
            "Process Chunks in Browser",
            "Trigger Download of Result",
        ]

    # --- Fallback: generic but still specific to inputs ------------------
    if "file" in first:
        return ["Select Local File", "Process in Browser Memory", "Save Output"]
    if "url" in first:
        return ["Fetch Remote Resource", "Transform Payload", "Return Result"]
    return ["Accept Input", "Transform Locally", "Produce Output"]


def _architecture_svg(
    tool_title: str, tool_slug: str, category: str, inputs: list[str] | None = None
) -> str:
    """Workflow diagram with tool-specific nodes and safe text wrapping.

    Skips the diagram entirely when the tool has no meaningful multi-step
    pipeline (returns an empty string).
    """
    steps = _steps_for_tool(tool_slug or "", category, list(inputs or []))
    if len(steps) < 2:
        return ""

    card_width = 220
    card_height = 132
    gap = 60
    colors = [INDIGO, CYAN, SLATE]
    base_title = str(tool_title or "").strip()
    heading_text = (
        f"{base_title} in the browser"
        if base_title.lower().startswith("how ")
        else f"How {base_title} works in the browser"
    )
    header_lines = _wrap_label(heading_text, 42)
    positions = [30 + index * (card_width + gap) for index in range(len(steps))]
    svg_width = int(
        max(800, positions[-1] + card_width + 40)
    )
    svg_height = int(92 + card_height + 70 + (len(header_lines) - 1) * 20)
    parts: list[str] = []

    # Header is wrapped with <tspan>, never truncated to "How ... works in the br...".
    header_tspans = "".join(
        f'<tspan x="30" dy="{0 if i == 0 else 20}">{_svg_text(line)}</tspan>'
        for i, line in enumerate(header_lines)
    )
    parts.append(
        f'<text x="30" y="26" font-size="16" font-weight="700">'
        f"{header_tspans}</text>"
    )
    parts.append(
        '<defs><marker id="tp-arrow" viewBox="0 0 10 10" refX="8" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 0 L 10 5 L 0 10 z" fill="#94A3B8"/></marker></defs>'
    )

    for index, x in enumerate(positions):
        color = colors[index % len(colors)]
        step_label = steps[index]
        parts.append(
            f'<rect x="{x}" y="92" width="{card_width}" height="{card_height}" '
            f'rx="12" fill="#F8FAFC" stroke="{color}" stroke-width="2"/>'
        )
        badge_x = x + card_width // 2
        parts.append(
            f'<circle cx="{badge_x}" cy="120" r="13" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{badge_x}" y="125" font-size="13" font-weight="700" '
            f'text-anchor="middle" fill="#FFFFFF">{index + 1}</text>'
        )
        # Wrap step text as <tspan> lines so it never clips the card.
        wrapped = _wrap_label(step_label, 26)
        label_tspans = "".join(
            f'<tspan x="{x + 16}" dy="{0 if i == 0 else 20}" font-size="13" '
            f'font-weight="600">{_svg_text(line)}</tspan>'
            for i, line in enumerate(wrapped)
        )
        parts.append(f'<text x="{x + 16}" y="166">{label_tspans}</text>')

        if index < len(steps) - 1:
            next_x = positions[index + 1]
            parts.append(
                f'<line x1="{x + card_width + 4}" y1="152" x2="{next_x - 10}" '
                'y2="152" stroke="#94A3B8" stroke-width="2" '
                'marker-end="url(#tp-arrow)"/>'
            )

    parts.append(
        f'<text x="30" y="{svg_height - 16}" font-size="11" fill="#64748B">'
        "Everything runs locally - your input never leaves the device.</text>"
    )
    return _svg_wrapper(
        f"{tool_title} local workflow",
        f"Tool-specific pipeline: {' -> '.join(steps)}.",
        "".join(parts),
        width=svg_width,
        height=svg_height,
    )


def _inject_svg_after_headings(content_html: str, svg_diagrams: list[str]) -> str:
    """Place the first diagram after H2 #1 and the second after H2 #3."""
    result = content_html
    for diagram, target_index in zip(svg_diagrams, (0, 2)):
        headings = list(re.finditer(r"<h2\b[^>]*>.*?</h2>", result, re.I | re.S))
        if not headings:
            break
        index = min(target_index, len(headings) - 1)
        insert_at = headings[index].end()
        result = result[:insert_at] + diagram + result[insert_at:]
    return result


def _upload_to_r2(data: bytes, key: str, content_type: str) -> str:
    """Upload bytes to Cloudflare R2 and return the public URL."""
    if not settings.r2_access_key_id or not settings.r2_secret_access_key:
        raise RuntimeError("R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY not configured")
    s3 = boto3.client(
        "s3",
        endpoint_url=f"https://{settings.r2_account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=settings.r2_access_key_id,
        aws_secret_access_key=settings.r2_secret_access_key,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )
    s3.put_object(
        Bucket=settings.r2_bucket_name,
        Key=key,
        Body=data,
        ContentType=content_type,
    )
    public_url = settings.r2_public_url.rstrip("/") + "/" + key
    log.info("r2_upload_complete", key=key, url=public_url)
    return public_url


def _used_photo_ids() -> set[str]:
    """Photo ids already attached to posts in Supabase."""
    used: set[str] = set()
    try:
        for row in supabase_client.select("posts", "cover_photo_id"):
            value = str(row.get("cover_photo_id") or "").strip()
            if value:
                used.add(value)
    except Exception as exc:  # noqa: BLE001 - column may not exist yet
        log.warning("cover_photo_id_lookup_failed", error=str(exc))

    try:
        for row in supabase_client.select("posts", "cover_image_url"):
            url = str(row.get("cover_image_url") or "")
            match = re.search(r"[?&]photo=([\w-]+)", url)
            if not match:
                match = re.search(r"/(?:photos|photo)/(\d+)", url)
            if match:
                used.add(match.group(1))
    except Exception as exc:  # noqa: BLE001
        log.warning("cover_url_lookup_failed", error=str(exc))
    return used


def _cover_query(topic: str, category: str) -> str:
    focus = " ".join(str(topic or "").split())[:120]
    base = COVER_QUERIES.get(category.lower(), "abstract technology background")
    return f"{focus} {base}"[:180] if focus else base


def _broad_cover_query(category: str) -> str:
    """Wide visual query used when the tool-specific search is too thin."""
    return BROAD_COVER_QUERIES.get(category.lower(), DEFAULT_BROAD_COVER_QUERY)


def _looks_text_free(text: str) -> bool:
    return not TEXT_TAGS.search(text or "")


def _pixabay_search(query: str) -> tuple[list[dict[str, str]], str]:
    """Run one Pixabay search.

    Returns ``(candidates, reason)``. ``reason`` is empty on success and
    otherwise carries the exact HTTP status or failure detail, so a fallback
    is never silent.
    """
    if not settings.pixabay_api_key:
        return [], "missing PIXABAY_API_KEY"
    try:
        response = httpx.get(
            "https://pixabay.com/api/",
            params={
                "key": settings.pixabay_api_key,
                "q": query,
                "image_type": "photo",
                "orientation": "horizontal",
                "min_width": MIN_PHOTO_WIDTH,
                "per_page": 20,
                "safesearch": "true",
            },
            timeout=25,
        )
        status = getattr(response, "status_code", 200)
        if status != 200:
            return [], f"HTTP {status}"
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - the caller logs and falls back
        return [], f"request failed: {exc}"
    if not isinstance(payload, dict):
        return [], "invalid JSON response"
    if payload.get("error"):
        return [], f"API error: {payload['error']}"

    candidates: list[dict[str, str]] = []
    for hit in payload.get("hits", []):
        # Pixabay reports the original dimensions as imageWidth/imageHeight
        # (and the web version as webformatWidth/webformatHeight). The old
        # width/height lookup always yielded zero, so every photo was rejected
        # and the cover silently fell back to the abstract gradient.
        width = int(
            hit.get("imageWidth")
            or hit.get("webformatWidth")
            or hit.get("width")
            or 0
        )
        height = int(
            hit.get("imageHeight")
            or hit.get("webformatHeight")
            or hit.get("height")
            or 0
        )
        # Landscape only, and wide enough for a 1200x630 crop.
        if width < MIN_PHOTO_WIDTH or width <= height:
            continue
        if not _looks_text_free(str(hit.get("tags") or "")):
            continue
        url = (
            hit.get("largeImageURL")
            or hit.get("imageURL")
            or hit.get("webformatURL")
            or ""
        )
        if url:
            candidates.append({"id": f"pixabay-{hit.get('id')}", "url": url})
    return candidates, ""


def _pixabay_candidates(topic: str, category: str) -> list[dict[str, str]]:
    """Search by tool title, then retry with a broad category query if thin."""
    specific = _cover_query(topic, category)
    broad = _broad_cover_query(category)
    queries = [specific] if broad == specific else [specific, broad]

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    reasons: list[str] = []
    for index, query in enumerate(queries):
        found, reason = _pixabay_search(query)
        if reason:
            reasons.append(f"{query!r}: {reason}")
        for candidate in found:
            if candidate["id"] in seen:
                continue
            seen.add(candidate["id"])
            candidates.append(candidate)
        if len(candidates) >= MIN_PIXABAY_PHOTOS:
            break
        if index == 0 and len(queries) > 1:
            log.warning(
                "pixabay_fallback_triggered",
                stage="broad_category_query",
                category=category,
                query=query,
                photos=len(candidates),
                reason="; ".join(reasons)
                or f"only {len(candidates)} landscape photos with width >= {MIN_PHOTO_WIDTH}",
            )

    if len(candidates) < MIN_PIXABAY_PHOTOS:
        log.warning(
            "pixabay_fallback_triggered",
            stage="insufficient_photos",
            category=category,
            photos=len(candidates),
            reason="; ".join(reasons)
            or f"only {len(candidates)} landscape photos with width >= {MIN_PHOTO_WIDTH}",
        )
    return candidates


def _cache_busted(url: str) -> str:
    """Add a time-based query parameter so a stale gradient is never served."""
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={int(time.time())}"


def _pexels_candidates(topic: str, category: str) -> list[dict[str, str]]:
    if not settings.pexels_api_key:
        return []
    response = httpx.get(
        "https://api.pexels.com/v1/search",
        params={
            "query": _cover_query(topic, category),
            "orientation": "landscape",
            "min_width": 1200,
            "per_page": 20,
        },
        headers={"Authorization": settings.pexels_api_key},
        timeout=25,
    )
    response.raise_for_status()
    candidates: list[dict[str, str]] = []
    for photo in response.json().get("photos", []):
        if int(photo.get("width") or 0) < 1200 or int(photo.get("height") or 0) < 630:
            continue
        if not _looks_text_free(str(photo.get("alt") or "")):
            continue
        url = (photo.get("src") or {}).get("large") or (photo.get("src") or {}).get(
            "original", ""
        )
        if url:
            candidates.append({"id": f"pexels-{photo.get('id')}", "url": url})
    return candidates


def _download_and_crop(url: str) -> bytes:
    """Download a stock photo and crop it to a text-free 1200x630 JPEG."""
    response = httpx.get(
        url,
        timeout=45,
        follow_redirects=True,
        headers={"User-Agent": "ToolpikaAutoblog/1.0"},
    )
    response.raise_for_status()
    with Image.open(io.BytesIO(response.content)) as source:
        image = ImageOps.fit(
            source.convert("RGB"),
            (1200, 630),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88, optimize=True)
    return buffer.getvalue()


def _abstract_cover() -> bytes:
    """Offline fallback: a geometric gradient with no text at all."""
    image = Image.new("RGB", (1200, 630), NAVY)
    draw = ImageDraw.Draw(image, "RGBA")
    top = tuple(int(NAVY[i : i + 2], 16) for i in (1, 3, 5))
    bottom = tuple(int(DEEP_INDIGO[i : i + 2], 16) for i in (1, 3, 5))
    for y in range(630):
        ratio = y / 629
        color = tuple(int(a + (b - a) * ratio) for a, b in zip(top, bottom))
        draw.line((0, y, 1200, y), fill=color + (255,))

    draw.ellipse((780, -160, 1320, 380), fill=(79, 70, 229, 70))
    draw.ellipse((-180, 340, 420, 880), fill=(34, 211, 238, 40))
    for x in range(60, 1200, 90):
        for y in range(60, 630, 90):
            draw.ellipse((x, y, x + 3, y + 3), fill=(255, 255, 255, 26))

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88, optimize=True)
    return buffer.getvalue()


def run_visual_architect(
    content_html: str,
    tool_title: str,
    category: str,
    article_title: str,
    tool_slug: str,
    inputs: list[str] | None = None,
    topic: str | None = None,
    facts: list[Any] | None = None,
) -> VisualProduction:
    """Build SVG diagrams and a unique text-free R2 cover photo.

    The data chart is only emitted when the article contains at least 3
    genuine numeric benchmarks; otherwise it is omitted entirely (no
    placeholder or hallucinated metrics).  The workflow diagram is omitted
    when the tool has no meaningful multi-step pipeline.
    """
    # Only the article's own worked example / comparison table may supply
    # chart data.  Research facts are prose, not benchmark pairs, so they are
    # deliberately never used to fabricate a chart.
    pairs = _extract_numeric_pairs(content_html)

    diagrams: list[dict[str, str]] = []
    chart_svg = _data_chart_svg(tool_title, pairs)
    if chart_svg:
        diagrams.append({"type": "data_comparison", "svg": chart_svg})

    arch_svg = _architecture_svg(tool_title, tool_slug, category, inputs)
    if arch_svg:
        diagrams.append({"type": "tool_architecture", "svg": arch_svg})

    svg_list = [d["svg"] for d in diagrams]
    content_with_svg = _inject_svg_after_headings(content_html, svg_list)

    cover_url = ""
    photo_id = ""
    used = _used_photo_ids()
    candidates: list[dict[str, str]] = []
    try:
        candidates.extend(_pixabay_candidates(topic or article_title, category))
    except Exception as exc:  # noqa: BLE001 - fall through to Pexels/fallback
        log.warning("pixabay_cover_search_failed", error=str(exc))
    try:
        candidates.extend(_pexels_candidates(topic or article_title, category))
    except Exception as exc:  # noqa: BLE001
        log.warning("pexels_cover_search_failed", error=str(exc))

    for candidate in candidates:
        if candidate["id"] in used:
            continue
        try:
            cover_data = _download_and_crop(candidate["url"])
            cover_url = _upload_to_r2(
                cover_data, f"blog-covers/{tool_slug}.jpg", "image/jpeg"
            )
            photo_id = candidate["id"]
            # Persist the id on the post through the cover URL, so existing
            # schema needs no migration and the next run can avoid this photo.
            # The time param busts any cached gradient at the same R2 key.
            cover_url = _cache_busted(f"{cover_url}?photo={photo_id}")
            break
        except Exception as exc:  # noqa: BLE001 - try the next photograph
            log.warning("cover_photo_failed", id=candidate["id"], error=str(exc))

    if not cover_url:
        reason = (
            "no_unused_text_free_stock_photo" if candidates else "no_stock_results"
        )
        log.warning(
            "pixabay_fallback_triggered",
            stage="abstract_cover",
            slug=tool_slug,
            candidates=len(candidates),
            reason=reason,
        )
        cover_url = _cache_busted(
            _upload_to_r2(
                _abstract_cover(), f"blog-covers/{tool_slug}.jpg", "image/jpeg"
            )
        )

    return VisualProduction(
        content_html_with_svg=content_with_svg,
        cover_image_url=cover_url,
        svg_diagrams=diagrams,
        cover_photo_id=photo_id,
    )
