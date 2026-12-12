"""Plain-text cleanup for autoblog fields.

The frontend has no LaTeX renderer, so any ``$...$`` wrapper that survives the
writer leaks literal dollar signs to readers.  This module converts the common
math wrappers into plain Unicode text (dimensions, coordinates, acronyms and
powers) and removes stray dollar signs everywhere else.
"""

from __future__ import annotations

import html
import re

# $...$ or $$...$$ on a single line, up to a sane length.
_LATEX_RE = re.compile(r"\$+([^$\n]{1,240}?)\$+")
# A dollar sign that is not part of a currency amount, e.g. "$5".
_STRAY_DOLLAR_RE = re.compile(r"\$(?!\d)")

# LaTeX fragments seen in generated articles, mapped to plain Unicode.
_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\\times", re.I), " x "),
    (re.compile(r"\\cdot", re.I), " x "),
    (re.compile(r"\\approx", re.I), " approximately "),
    (re.compile(r"\\circ", re.I), "°"),
    (re.compile(r"\\deg", re.I), "°"),
    (re.compile(r"\\frac\{([^{}]*)\}\{([^{}]*)\}", re.I), r"\1/\2"),
    (re.compile(r"\\log_?\{?(\d+)\}?", re.I), r"log\1"),
    (re.compile(r"\\sqrt\{([^{}]*)\}", re.I), r"sqrt(\1)"),
    (re.compile(r"\^\{(\d+)\}", re.I), r"^\1"),
    (re.compile(r"_\{(\d+)\}", re.I), r"_\1"),
    (re.compile(r"\\([A-Za-z]+)"), r"\1"),
    (re.compile(r"[{}]"), ""),
)


def has_latex_leak(value: str) -> bool:
    """True when the value still contains a raw LaTeX dollar wrapper."""
    return bool(_LATEX_RE.search(value or "") or _STRAY_DOLLAR_RE.search(value or ""))


def strip_latex_to_plain(value: str) -> tuple[str, int]:
    """Return ``(plain_text, replacements)`` with math wrappers removed.

    Unlike the HTML-specific gate helper, this keeps output readable as plain
    text: ``$4032\\times3024$`` becomes ``4032 x 3024`` and ``$EXIF/TIFF$``
    becomes ``EXIF/TIFF``.  Entities are unescaped so FAQ/schema payloads do
    not contain encoded markup.
    """
    text = str(value or "")

    def replace(match: re.Match[str]) -> str:
        inner = html.unescape(match.group(1)).strip()
        for pattern, replacement in _REPLACEMENTS:
            inner = pattern.sub(replacement, inner)
        inner = re.sub(r"\s{2,}", " ", inner).strip()
        return inner

    cleaned, count = _LATEX_RE.subn(replace, text)
    cleaned, stray = _STRAY_DOLLAR_RE.subn("", cleaned)
    return cleaned, count + stray


def clean_text_fields(payload: dict[str, object]) -> tuple[dict[str, object], int]:
    """Clean every string field in a writer payload, including FAQs/sources.

    Only top-level strings and the known ``question``/``answer``/``title``
    keys of list items are touched so structured data stays intact.
    """
    cleaned = dict(payload)
    total = 0
    for key, value in list(cleaned.items()):
        if isinstance(value, str):
            result, count = strip_latex_to_plain(value)
            cleaned[key] = result
            total += count
        elif key in {"faq_json", "sources_json"} and isinstance(value, list):
            items: list[object] = []
            for item in value:
                if isinstance(item, dict):
                    row = dict(item)
                    for field in ("question", "answer", "title"):
                        if isinstance(row.get(field), str):
                            row[field], n = strip_latex_to_plain(row[field])
                            total += n
                    items.append(row)
                else:
                    items.append(item)
            cleaned[key] = items
    return cleaned, total
