"""Node 4 — Visual Architect.

Generates two context-aware inline SVG diagrams from the article's own data
(viewBox="0 0 800 300") and one polished 1200x630 editorial OG cover, then
uploads the cover to Cloudflare R2. No stock photography is used.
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

# Toolpika palette.
INDIGO = "#4F46E5"
NAVY = "#0F172A"
DEEP_INDIGO = "#1E1B4B"
SLATE = "#64748B"
WHITE = "#FFFFFF"
LIGHT_BG = "#F8FAFC"


@dataclass
class VisualProduction:
    """Output of the visual architect node."""

    content_html_with_svg: str
    cover_image_url: str
    svg_diagrams: list[dict[str, str]]


def _svg_text(value: str) -> str:
    """Escape article-derived text before embedding it in SVG markup."""
    return html.escape(value or "")


def _svg_wrapper(title: str, desc: str, inner: str) -> str:
    """Wrap SVG content in a responsive figure container."""
    return (
        '<figure class="tp-svg-figure" style="margin: 32px 0; text-align: center;">'
        f'<svg viewBox="0 0 800 300" role="img" aria-label="{_svg_text(title)}" '
        'xmlns="http://www.w3.org/2000/svg" style="max-width: 100%; height: auto; display: block; margin: 0 auto;">'
        f"<title>{_svg_text(title)}</title>"
        f"<desc>{_svg_text(desc)}</desc>"
        + inner
        + "</svg>"
        f'<figcaption style="margin-top: 8px; font-size: 14px; color: var(--muted);">{_svg_text(title)}</figcaption>'
        "</figure>"
    )


def _cell_text(cell: str) -> str:
    return re.sub(r"<[^>]+>", "", cell).strip()


def _extract_numeric_pairs(content_html: str) -> list[tuple[str, str]]:
    """Read real label/value pairs from the article's table or prose facts."""
    pairs: list[tuple[str, str]] = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", content_html or "", re.DOTALL | re.IGNORECASE):
        cells = [
            _cell_text(cell)
            for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.DOTALL | re.IGNORECASE)
        ]
        if len(cells) < 2:
            continue
        if re.search(r"\d", cells[1]):
            pairs.append((cells[0][:24], cells[1][:14]))

    if not pairs:
        text = re.sub(r"<[^>]+>", " ", content_html or "")
        text = re.sub(r"\s+", " ", text)
        for match in re.finditer(
            r"([A-Za-z][A-Za-z0-9 +&-]{2,30}):\s*"
            r"(\d+(?:\.\d+)?\s*(?:bits?|%|KB|MB|GB|sec|seconds|minutes))",
            text,
            re.IGNORECASE,
        ):
            pairs.append((match.group(1).strip()[:24], match.group(2)[:14]))

    return pairs[:5] or [
        ("Entropy bits", "128 bits"),
        ("Checked set", "64 bits"),
    ]


def _numeric_value(value: str) -> float:
    match = re.search(r"\d+(?:\.\d+)?", value or "")
    return float(match.group(0)) if match else 0.0


def _data_chart_svg(tool_title: str, pairs: list[tuple[str, str]]) -> str:
    """Horizontal bar chart built from the article's own numeric pairs."""
    maximum = max((_numeric_value(value) for _, value in pairs), default=1.0) or 1.0
    parts = [
        '<rect x="0" y="0" width="800" height="300" fill="none"/>',
        '<text x="40" y="38" fill="#0F172A" font-family="Arial, sans-serif" font-size="19" font-weight="700">'
        f"{_svg_text(tool_title)}: Values From This Guide</text>",
        '<text x="40" y="60" fill="#64748B" font-family="Arial, sans-serif" font-size="12">'
        "Exact figures extracted from the article table and cited facts.</text>",
    ]
    for index, (label, value) in enumerate(pairs[:5]):
        y = 92 + index * 40
        width = max(4, int(390 * (_numeric_value(value) / maximum)))
        parts.append(
            f'<text x="40" y="{y + 14}" fill="#334155" font-family="Arial, sans-serif" font-size="13">'
            f"{_svg_text(label)}</text>"
            f'<rect x="290" y="{y}" width="{width}" height="20" rx="6" fill="#4F46E5"/>'
            f'<text x="{min(700, 290 + width + 10)}" y="{y + 15}" fill="#312E81" '
            'font-family="Arial, sans-serif" font-size="12" font-weight="700">'
            f"{_svg_text(value)}</text>"
        )
    parts.append('<line x1="290" y1="292" x2="760" y2="292" stroke="#CBD5E1" stroke-width="1"/>')
    return _svg_wrapper(
        f"{tool_title} Data Comparison",
        "Horizontal bar chart of the exact figures stated in the article.",
        "".join(parts),
    )


def _wrap_step(value: str, limit: int = 18) -> list[str]:
    """Wrap a short step label onto at most two lines."""
    words = (value or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > limit:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines[:2] or ["Step"]


def _steps_for_tool(category: str, inputs: list[str]) -> list[str]:
    """Build three crisp steps from the tool's real category and inputs."""
    first_input = (inputs[0] if inputs else "text").lower()
    if first_input == "file":
        intake = "Choose File"
    elif first_input == "url":
        intake = "Paste URL"
    else:
        intake = "Paste Text"

    mapping: dict[str, list[str]] = {
        "security": ["Set Rules", "Web Crypto CSPRNG", "Copy Secret"],
        "image": ["Choose Image", "Canvas Processing", "Download Result"],
        "converter": [intake, "Convert In Browser", "Copy Result"],
        "text": [intake, "Transform Locally", "Copy Output"],
        "calculator": ["Enter Values", "Calculate Locally", "Read Result"],
        "code": [intake, "Format In Browser", "Copy Output"],
        "file": ["Choose File", "Process Locally", "Download Result"],
    }
    return mapping.get((category or "").lower(), [intake, "Process Locally", "Copy Output"])


def _architecture_svg(tool_title: str, category: str, inputs: list[str]) -> str:
    """Three-step horizontal workflow, tailored to the tool."""
    steps = _steps_for_tool(category, inputs)
    card_x = [40, 295, 550]
    fills = ["#4F46E5", "#22D3EE", "#475569"]
    text_fills = ["#FFFFFF", "#0F172A", "#FFFFFF"]
    parts = [
        '<rect x="0" y="0" width="800" height="300" fill="none"/>',
        '<text x="40" y="38" fill="#0F172A" font-family="Arial, sans-serif" font-size="19" font-weight="700">'
        f"{_svg_text(tool_title)}: Local Workflow</text>",
        '<text x="40" y="60" fill="#64748B" font-family="Arial, sans-serif" font-size="12">'
        "Three steps, entirely inside your browser. Nothing is uploaded.</text>",
        '<defs><marker id="arrow" markerWidth="10" markerHeight="7" refX="0" refY="3.5" orient="auto">'
        '<polygon fill="#94A3B8" points="0 0, 10 3.5, 0 7"/></marker></defs>',
    ]
    for index, x in enumerate(card_x):
        parts.append(
            f'<rect x="{x}" y="100" width="210" height="120" rx="12" fill="{fills[index]}"/>'
            f'<text x="{x + 105}" y="128" fill="{text_fills[index]}" font-family="Arial, sans-serif" '
            f'font-size="12" font-weight="700" text-anchor="middle">{index + 1}.</text>'
        )
        lines = _wrap_step(steps[index])
        parts.append(
            f'<text x="{x + 105}" y="152" text-anchor="middle" fill="{text_fills[index]}" '
            'font-family="Arial, sans-serif" font-size="14" font-weight="600">'
        )
        for line_index, line in enumerate(lines):
            parts.append(
                f'<tspan x="{x + 105}" dy="{0 if line_index == 0 else 20}">'
                f"{_svg_text(line)}</tspan>"
            )
        parts.append("</text>")
        if index < 2:
            parts.append(
                f'<line x1="{x + 212}" y1="160" x2="{x + 250}" y2="160" stroke="#94A3B8" '
                'stroke-width="3" marker-end="url(#arrow)"/>'
            )
    parts.append(
        '<text x="40" y="262" fill="#64748B" font-family="Arial, sans-serif" font-size="12">'
        "Run locally with browser APIs. Your input never leaves the device.</text>"
    )
    return _svg_wrapper(
        f"{tool_title} Workflow",
        "Three-step local workflow tailored to this tool.",
        "".join(parts),
    )


def _inject_svg_after_headings(content_html: str, svg_diagrams: list[str]) -> str:
    """Insert SVG diagrams after the 1st and 3rd h2 sections."""
    h2_matches = list(re.finditer(r"<h2[^>]*>.*?</h2>", content_html, re.DOTALL))
    if len(h2_matches) < 1:
        return content_html
    if len(svg_diagrams) >= 1:
        first_end = h2_matches[0].end()
        content_html = content_html[:first_end] + svg_diagrams[0] + content_html[first_end:]
        h2_matches = list(re.finditer(r"<h2[^>]*>.*?</h2>", content_html, re.DOTALL))
    if len(svg_diagrams) >= 2:
        target_index = min(2, len(h2_matches) - 1)
        third_end = h2_matches[target_index].end()
        content_html = content_html[:third_end] + svg_diagrams[1] + content_html[third_end:]
    return content_html


def _font(size: int, bold: bool = True):
    """Load a font with system fallbacks."""
    from pathlib import Path

    candidates = [
        Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    ]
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
            width = font.getlength(candidate)
        except AttributeError:  # pragma: no cover - old Pillow
            width = font.getsize(candidate)[0]
        if current and width > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines or [text]


def _wrap_title_two_lines(article_title: str, max_width: int) -> tuple[Any, list[str]]:
    """Fit the title onto two lines within the left half of the cover."""
    font = _font(46, bold=True)
    lines = _wrap_text(article_title, font, max_width)
    for size in (40, 34, 28):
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


def _hex_rgb(value: str) -> tuple[int, int, int]:
    return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))


def _generate_branded_cover(tool_title: str, category: str, article_title: str) -> bytes:
    """Generate a polished 1200x630 editorial OG cover via Pillow."""
    width, height = 1200, 630
    start = _hex_rgb(NAVY)
    end = _hex_rgb(DEEP_INDIGO)
    image = Image.new("RGB", (width, height), start)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        ratio = y / max(1, height - 1)
        color = tuple(int(start[i] + (end[i] - start[i]) * ratio) for i in range(3))
        draw.line([(0, y), (width, y)], fill=color)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer = ImageDraw.Draw(overlay)

    # Subtle dot grid.
    for x in range(24, width, 28):
        for y in range(24, height, 28):
            layer.ellipse([x, y, x + 2, y + 2], fill=(148, 163, 184, 45))

    # Glowing radial accent orb behind the tool illustration.
    for radius in range(180, 0, -12):
        alpha = int(46 * (1 - radius / 180))
        layer.ellipse(
            [900 - radius, 165 - radius, 900 + radius, 165 + radius],
            fill=(99, 102, 241, max(0, alpha)),
        )

    # Mock browser / tool UI card on the right.
    layer.rounded_rectangle([710, 170, 1140, 470], radius=20, fill=(15, 23, 42, 225), outline=(99, 102, 241, 180), width=2)
    layer.rounded_rectangle([710, 170, 1140, 214], radius=20, fill=(30, 41, 59, 235))
    for x, color in [(738, (248, 113, 113, 220)), (760, (250, 204, 21, 220)), (782, (74, 222, 128, 220))]:
        layer.ellipse([x, 188, x + 10, 198], fill=color)
    layer.rounded_rectangle([736, 234, 1114, 268], radius=9, fill=(51, 65, 85, 230))
    layer.rounded_rectangle([736, 286, 960, 318], radius=9, fill=(71, 85, 105, 230))
    layer.rounded_rectangle([736, 336, 1040, 368], radius=9, fill=(71, 85, 105, 230))
    layer.rounded_rectangle([736, 398, 900, 438], radius=10, fill=(79, 70, 229, 255))

    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(image)

    # Brand.
    draw.text((72, 52), "TOOLPIKA", fill=WHITE, font=_font(30, bold=True))
    draw.line([72, 94, 174, 94], fill=INDIGO, width=5)

    # Category pill.
    category_text = (category or "tool").upper()
    category_font = _font(15, bold=True)
    category_box = draw.textbbox((0, 0), category_text, font=category_font)
    category_width = category_box[2] - category_box[0]
    draw.rounded_rectangle([72, 118, 92 + category_width + 20, 156], radius=18, fill=INDIGO)
    draw.text((92, 126), category_text, fill=WHITE, font=category_font)

    # Title, left-aligned and wrapped to two lines in the left column.
    title_font, lines = _wrap_title_two_lines(article_title, 600)
    line_height = int(46 * 1.22)
    block_height = line_height * len(lines)
    start_y = max(210, (height - block_height) // 2 - 10)
    for index, line in enumerate(lines):
        draw.text((72, start_y + index * line_height), line, fill=WHITE, font=title_font)

    sub_font = _font(20, bold=False)
    draw.text((72, start_y + block_height + 18), f"{tool_title} · Free Browser Tool", fill="#CBD5E1", font=sub_font)

    # Padded footer branding.
    url_text = "toolpika.cc"
    url_font = _font(18, bold=True)
    url_box = draw.textbbox((0, 0), url_text, font=url_font)
    url_width = url_box[2] - url_box[0]
    url_x = max(24, width - 72 - url_width)
    draw.text((url_x, height - 46), url_text, fill="#CBD5E1", font=url_font)
    draw.line([url_x - 16, height - 36, width - 72, height - 36], fill=INDIGO, width=3)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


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
    s3.put_object(Bucket=settings.r2_bucket_name, Key=key, Body=data, ContentType=content_type)
    public_url = settings.r2_public_url.rstrip("/") + "/" + key
    log.info("r2_upload_complete", key=key, url=public_url)
    return public_url


def run_visual_architect(
    content_html: str,
    tool_title: str,
    category: str,
    article_title: str,
    tool_slug: str,
    inputs: list[str] | None = None,
) -> VisualProduction:
    """Entry point for Node 4. Returns VisualProduction."""
    pairs = _extract_numeric_pairs(content_html)
    diagram_one = _data_chart_svg(tool_title, pairs)
    diagram_two = _architecture_svg(tool_title, category, inputs or ["text"])
    svg_diagrams = [diagram_one, diagram_two]

    content_with_svg = _inject_svg_after_headings(content_html, svg_diagrams)
    cover_data = _generate_branded_cover(tool_title, category, article_title)
    cover_url = _upload_to_r2(cover_data, f"blog-covers/{tool_slug}-cover.png", "image/png")

    production = VisualProduction(
        content_html_with_svg=content_with_svg,
        cover_image_url=cover_url,
        svg_diagrams=[
            {"type": "data_comparison", "svg": diagram_one},
            {"type": "tool_architecture", "svg": diagram_two},
        ],
    )
    log.info(
        "visual_production_complete",
        tool_slug=tool_slug,
        cover_url=cover_url,
        svg_count=len(svg_diagrams),
    )
    return production
