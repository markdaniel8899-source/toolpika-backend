"""Node 4 — Separate Visual & SVG Architect Node.

Takes the completed article from Node 3 and generates:
  - 2 custom inline SVG technical diagrams driven by the article's own
    numbers and concepts (viewBox="0 0 800 320"), never stock photography
  - 1 branded OG cover image (1200x630 PNG via Pillow)
Uploads the cover to Cloudflare R2 (S3/boto3) and returns the public URL.
No Pixabay or external image tags are used anywhere in this node.
"""

from __future__ import annotations

import html
import io
import re
from dataclasses import dataclass
from typing import Any

import structlog

try:
    import boto3
    from botocore.config import Config
    from PIL import Image, ImageDraw, ImageFont
except ImportError as exc:  # pragma: no cover - dependency guard
    raise ImportError(
        "visual_architect requires boto3 and Pillow: pip install boto3 Pillow"
    ) from exc

from app.config import settings

log = structlog.get_logger(__name__)

# Toolpika industrial palette.
INDIGO = "#4F46E5"
NAVY = "#0F172A"
SLATE = "#64748B"
WHITE = "#FFFFFF"
LIGHT_BG = "#F8FAFC"


@dataclass
class VisualProduction:
    """Output of the visual architect node."""

    content_html_with_svg: str
    cover_image_url: str
    svg_diagrams: list[dict[str, str]]


def _svg_wrapper(title: str, desc: str, inner: str) -> str:
    """Wrap SVG content in a responsive figure container."""
    return (
        '<figure class="tp-svg-figure" style="margin: 32px 0; text-align: center;">'
        f'<svg viewBox="0 0 800 320" role="img" aria-label="{title}" '
        'xmlns="http://www.w3.org/2000/svg" style="max-width: 100%; height: auto; display: block; margin: 0 auto;">'
        f"<title>{title}</title>"
        f"<desc>{desc}</desc>"
        + inner +
        "</svg>"
        f'<figcaption style="margin-top: 8px; font-size: 14px; color: var(--muted);">{title}</figcaption>'
        "</figure>"
    )


def _article_signals(content_html: str) -> tuple[list[str], list[str]]:
    """Pull exact numbers and concepts from the written article for the SVGs."""
    text = re.sub(r"<[^>]+>", " ", content_html or "")
    text = re.sub(r"\s+", " ", text).strip()
    metrics: list[str] = []
    for match in re.findall(
        r"\b\d+(?:\.\d+)?\s?(?:%|KB|MB|GB|sec|mins?|chars|words)\b",
        text,
        re.IGNORECASE,
    ):
        if match.lower() not in [m.lower() for m in metrics]:
            metrics.append(match)
        if len(metrics) >= 2:
            break
    headings = [
        re.sub(r"<[^>]+>", "", h).strip()
        for h in re.findall(r"<h2[^>]*>(.*?)</h2>", content_html or "", re.DOTALL | re.IGNORECASE)
    ]
    headings = [h for h in headings if h][:3]
    return metrics or ["100%", "40%"], headings or ["Input", "Processing", "Output"]


def _svg_text(value: str) -> str:
    """Escape article-derived text before embedding it in SVG markup."""
    return html.escape(value or "")


def _compression_chart_svg(tool_title: str, metrics: list[str] | None = None) -> str:
    """SVG bar chart comparing file size before/after compression."""
    reduced = metrics[0] if metrics and len(metrics) > 0 else "~40%"
    final = metrics[1] if metrics and len(metrics) > 1 else "~2%"
    inner = (
        '<rect x="0" y="0" width="800" height="320" fill="none"/>'
        '<text x="40" y="40" fill="#0F172A" font-family="Arial, sans-serif" font-size="20" font-weight="700">'
        f"{_svg_text(tool_title)}: Measured Before vs After</text>"
        '<text x="40" y="62" fill="#64748B" font-family="Arial, sans-serif" font-size="14">'
        "Client-side compression reduces transfer weight without quality loss.</text>"
        # Y axis labels
        '<text x="30" y="190" fill="#475569" font-family="Arial, sans-serif" font-size="12" text-anchor="end">100%</text>'
        '<text x="30" y="255" fill="#475569" font-family="Arial, sans-serif" font-size="12" text-anchor="end">50%</text>'
        '<text x="30" y="300" fill="#475569" font-family="Arial, sans-serif" font-size="12" text-anchor="end">0%</text>'
        # Bars
        '<rect x="120" y="150" width="140" height="140" fill="#4F46E5" rx="6"/>'
        '<text x="190" y="140" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle" font-weight="700">100%</text>'
        '<text x="190" y="315" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">Original</text>'
        '<rect x="340" y="230" width="140" height="60" fill="#22D3EE" rx="6"/>'
        f'<text x="410" y="220" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle" font-weight="700">{_svg_text(reduced)}</text>'
        '<text x="410" y="315" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">Compressed</text>'
        '<rect x="560" y="285" width="140" height="15" fill="#94A3B8" rx="6"/>'
        f'<text x="630" y="275" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle" font-weight="700">{_svg_text(final)}</text>'
        '<text x="630" y="315" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">WebP</text>'
        # Baseline
        '<line x1="60" y1="300" x2="740" y2="300" stroke="#CBD5E1" stroke-width="2"/>'
    )
    return _svg_wrapper(
        f"{tool_title} Compression Comparison",
        "Bar chart showing original vs compressed file size reduction.",
        inner,
    )


def _workflow_diagram_svg(tool_title: str, steps: list[str] | None = None) -> str:
    """SVG flowchart using the article's own section concepts as steps."""
    steps = steps or ["Input", "Processing", "Output"]

    def step(index: int) -> str:
        value = steps[index] if index < len(steps) else ["Input", "Processing", "Output"][index]
        return _svg_text(value[:24] + ("..." if len(value) > 24 else ""))

    inner = (
        '<rect x="0" y="0" width="800" height="320" fill="none"/>'
        '<text x="40" y="40" fill="#0F172A" font-family="Arial, sans-serif" font-size="20" font-weight="700">'
        f"{_svg_text(tool_title)} Client-Side Workflow</text>"
        # Step 1 box
        '<rect x="60" y="90" width="200" height="70" rx="8" fill="#4F46E5"/>'
        f'<text x="160" y="115" fill="#FFFFFF" font-family="Arial, sans-serif" font-size="14" text-anchor="middle" font-weight="700">1. {step(0)}</text>'
        '<text x="160" y="138" fill="#CBD5E1" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">Paste text or upload file</text>'
        # Arrow 1
        '<line x1="260" y1="125" x2="320" y2="125" stroke="#4F46E5" stroke-width="3" marker-end="url(#arrow)"/>'
        # Step 2 box
        '<rect x="330" y="90" width="200" height="70" rx="8" fill="#22D3EE"/>'
        f'<text x="430" y="115" fill="#0F172A" font-family="Arial, sans-serif" font-size="14" text-anchor="middle" font-weight="700">2. {step(1)}</text>'
        '<text x="430" y="138" fill="#0F172A" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">Browser-side computation</text>'
        # Arrow 2
        '<line x1="530" y1="125" x2="590" y2="125" stroke="#22D3EE" stroke-width="3" marker-end="url(#arrow)"/>'
        # Step 3 box
        '<rect x="600" y="90" width="140" height="70" rx="8" fill="#475569"/>'
        f'<text x="670" y="115" fill="#FFFFFF" font-family="Arial, sans-serif" font-size="14" text-anchor="middle" font-weight="700">3. {step(2)}</text>'
        '<text x="670" y="138" fill="#CBD5E1" font-family="Arial, sans-serif" font-size="12" text-anchor="middle">Copy or download</text>'
        # Definitions for arrow markers
        '<defs><marker id="arrow" markerWidth="10" markerHeight="7" refX="0" refY="3.5" orient="auto">'
        '<polygon fill="currentColor" points="0 0, 10 3.5, 0 7"/></marker></defs>'
        # Bottom note
        '<text x="40" y="280" fill="#64748B" font-family="Arial, sans-serif" font-size="13">'
        "Everything runs in your browser. No data is uploaded to any server.</text>"
    )
    return _svg_wrapper(
        f"{tool_title} Workflow",
        "Flowchart showing the client-side input → process → output pipeline.",
        inner,
    )


def _inject_svg_after_headings(content_html: str, svg_diagrams: list[str]) -> str:
    """Insert SVG diagrams after the 1st and 3rd <h2> sections."""
    h2_matches = list(re.finditer(r"<h2[^>]*>.*?</h2>", content_html, re.DOTALL))
    if len(h2_matches) < 1:
        return content_html

    # Insert after 1st h2 (position right after its closing tag)
    if len(svg_diagrams) >= 1:
        first_end = h2_matches[0].end()
        content_html = content_html[:first_end] + svg_diagrams[0] + content_html[first_end:]

        # Re-find h2 positions since content changed length
        h2_matches = list(
            re.finditer(r"<h2[^>]*>.*?</h2>", content_html, re.DOTALL)
        )

    # Insert after 3rd h2 (or last h2 if fewer than 3)
    if len(svg_diagrams) >= 2:
        target_index = min(2, len(h2_matches) - 1)
        third_end = h2_matches[target_index].end()
        content_html = content_html[:third_end] + svg_diagrams[1] + content_html[third_end:]

    return content_html


def _wrap_title_two_lines(article_title: str) -> tuple[Any, list[str]]:
    """Fit the natural article title cleanly onto at most two cover lines."""
    max_width = 1200 - 144
    font = _font(52, bold=True)
    lines = _wrap_text(article_title, font, max_width)
    for size in (46, 40, 34, 28):
        if len(lines) <= 2:
            break
        font = _font(size, bold=True)
        lines = _wrap_text(article_title, font, max_width)
    if len(lines) == 1 and " " in article_title:
        words = article_title.split()
        middle = len(words) // 2
        candidate = [" ".join(words[:middle]), " ".join(words[middle:])]
        if all(font.getlength(line) <= max_width for line in candidate):
            lines = candidate
    return font, lines[:2]


def _generate_branded_cover(tool_title: str, category: str, article_title: str) -> bytes:
    """Generate a branded 1200x630 OG cover PNG via Pillow."""
    width, height = 1200, 630
    # Pillow needs RGB tuples here; passing "#"-stripped hex as a color name fails.
    navy_rgb = tuple(int(NAVY[i : i + 2], 16) for i in (1, 3, 5))
    indigo_rgb = tuple(int(INDIGO[i : i + 2], 16) for i in (1, 3, 5))
    slate_rgb = tuple(int(SLATE[i : i + 2], 16) for i in (1, 3, 5))
    image = Image.new("RGB", (width, height), navy_rgb)
    draw = ImageDraw.Draw(image)

    # Gradient accent band at bottom
    draw.rectangle([0, height - 12, width, height], fill=indigo_rgb)

    # Top left brand mark
    draw.text((72, 52), "TOOLPIKA", fill=WHITE, font=_font(34, bold=True))
    draw.line([72, 100, 190, 100], fill=indigo_rgb, width=5)

    # Category badge (top right)
    category_label = category.upper()
    bbox = draw.textbbox((0, 0), category_label, font=_font(18, bold=True))
    badge_w = bbox[2] - bbox[0] + 40
    badge_x = width - 72 - badge_w
    draw.rounded_rectangle(
        [badge_x, 60, width - 72, 108],
        radius=14,
        fill=indigo_rgb,
    )
    draw.text((badge_x + 20, 72), category_label, fill=WHITE, font=_font(18, bold=True))

    # Article title wrapped cleanly onto at most two centred lines.
    title_font, lines = _wrap_title_two_lines(article_title)
    line_height = int(52 * 1.25)
    block_height = line_height * len(lines)
    start_y = (height - block_height) // 2 - 20
    for i, line in enumerate(lines):
        line_width = title_font.getlength(line)
        draw.text(((width - line_width) / 2, start_y + i * line_height), line, fill=WHITE, font=title_font)

    # Subtitle
    sub_font = _font(22, bold=False)
    sub_text = f"{tool_title} · Free Browser Tool"
    draw.text((72, start_y + block_height + 40), sub_text, fill=SLATE, font=sub_font)

    # Bottom right URL: measure the text so toolpika.cc never clips off the edge.
    url_text = "toolpika.cc"
    url_font = _font(18, bold=True)
    url_bbox = draw.textbbox((0, 0), url_text, font=url_font)
    url_width = url_bbox[2] - url_bbox[0]
    url_x = max(24, width - 72 - url_width)
    draw.text((url_x, height - 46), url_text, fill=SLATE, font=url_font)
    draw.line([url_x - 16, height - 36, width - 72, height - 36], fill=indigo_rgb, width=3)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _font(size: int, bold: bool = True):
    """Load a font with fallbacks."""
    from pathlib import Path

    candidates = []
    # Try common system paths
    candidates.append(Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"))
    candidates.append(Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
    candidates.append(Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"))

    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _wrap_text(text: str, font, max_width: int) -> list[str]:
    """Wrap text to fit within max_width using the given font."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        try:
            w = font.getlength(candidate)
        except AttributeError:
            w = font.getsize(candidate)[0]
        if current and w > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if not lines:
        lines = [text]
    return lines[:4]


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


def run_visual_architect(
    content_html: str,
    tool_title: str,
    category: str,
    article_title: str,
    tool_slug: str,
) -> VisualProduction:
    """Entry point for Node 4. Returns VisualProduction."""
    # Derive both diagrams from the article's exact numbers and concepts.
    metrics, concepts = _article_signals(content_html)
    svg_compression = _compression_chart_svg(tool_title, metrics)
    svg_workflow = _workflow_diagram_svg(tool_title, concepts)
    svg_diagrams = [svg_compression, svg_workflow]

    # Inject SVGs after the 1st and 3rd h2 sections.
    content_with_svg = _inject_svg_after_headings(content_html, svg_diagrams)

    # Generate branded OG cover.
    cover_data = _generate_branded_cover(tool_title, category, article_title)
    cover_key = f"blog-covers/{tool_slug}-cover.png"
    cover_url = _upload_to_r2(cover_data, cover_key, "image/png")

    production = VisualProduction(
        content_html_with_svg=content_with_svg,
        cover_image_url=cover_url,
        svg_diagrams=[
            {"type": "compression_chart", "svg": svg_compression},
            {"type": "workflow_diagram", "svg": svg_workflow},
        ],
    )

    log.info(
        "visual_production_complete",
        tool_slug=tool_slug,
        cover_url=cover_url,
        svg_count=len(svg_diagrams),
    )
    return production
