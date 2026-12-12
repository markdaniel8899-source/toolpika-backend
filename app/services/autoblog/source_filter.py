"""Source / citation domain filtering for the autoblog pipeline.

Keeps the blog's outbound links honest: only authoritative technical
documentation, open standards, and official specs may be cited, plus
internal ``/tools/`` links.  Competing online tools, free web utilities,
and SEO content farms are strictly blocked.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# --- Always-allowed external citation domains -------------------------------
# Technical documentation, open standards, and official specs only.
ALLOWED_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "developer.mozilla.org",
    "w3.org",
    "ietf.org",
    "iso.org",
    "nist.gov",
    "csrc.nist.gov",
    "web.dev",
    "loc.gov",
    "exif.org",
    "github.com",
    "raw.githubusercontent.com",
)

# --- Blocked domain keywords ------------------------------------------------
# Any domain containing one of these is treated as a competing online tool,
# free web utility, or SEO content farm and must never be linked to.
BLOCKED_DOMAIN_KEYWORDS: tuple[str, ...] = (
    "remover",
    "converter",
    "online-tool",
    "online tool",
    "free-",
    "free tool",
    "sammapix",
    "iloveimg",
    "convertio",
    "smallpdf",
    "image-tool",
    "photo-editor",
    "online-convert",
    "tools.",
    "utility",
    "saas",
    "web-app",
    "webapp",
    "app.",
)

INTERNAL_TOOLS_PREFIX = "/en/tools/"


def _domain(url: str) -> str:
    """Return the lowercase hostname of a URL, or '' if unparsable."""
    try:
        host = urlparse(url).hostname or ""
        return host.lower()
    except Exception:
        return ""


def is_blocked_domain(domain: str) -> bool:
    """True if *domain* matches a blocked competitor/utility keyword."""
    domain = domain.lower()
    return any(keyword in domain for keyword in BLOCKED_DOMAIN_KEYWORDS)


def is_allowed_domain(domain: str) -> bool:
    """True if *domain* is on the technical-docs / standards allowlist."""
    domain = domain.lower()
    return any(
        domain == suffix or domain.endswith("." + suffix)
        for suffix in ALLOWED_DOMAIN_SUFFIXES
    )


def is_allowed_source(url: str) -> bool:
    """Return True if *url* may be cited as an external source.

    Internal ``/tools/`` links are always allowed.  External links are
    allowed only when the host is on the technical-docs allowlist and does
    not contain a blocked keyword.
    """
    if not url:
        return False
    if url.startswith(INTERNAL_TOOLS_PREFIX) or url.startswith("/tools/"):
        return True
    if not url.startswith(("http://", "https://")):
        return False
    domain = _domain(url)
    if not domain:
        return False
    if is_blocked_domain(domain):
        return False
    return is_allowed_domain(domain)


def filter_sources(sources: list[dict[str, str]]) -> list[dict[str, str]]:
    """Return only the sources whose URLs pass the domain filter."""
    kept: list[dict[str, str]] = []
    seen: set[str] = set()
    for source in sources or []:
        url = str(source.get("url", "")).strip()
        if url and is_allowed_source(url) and url not in seen:
            seen.add(url)
            kept.append(source)
    return kept


def disallowed_sources(sources: list[dict[str, str]]) -> list[str]:
    """Return the URLs that fail the filter, for quality-gate reporting."""
    return [
        str(source.get("url", "")).strip()
        for source in sources or []
        if str(source.get("url", "")).strip()
        and not is_allowed_source(str(source.get("url", "")).strip())
    ]


_LINK_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def strip_disallowed_links(html: str) -> str:
    """Strip outbound ``<a>`` links that are not from allowed domains.

    Internal ``/tools/`` links and allowlisted technical-docs links are
    preserved.  Everything else is replaced with its anchor text (the link
    is removed but the text stays).
    """

    def replace(match: re.Match[str]) -> str:
        href = match.group(1)
        inner = match.group(2)
        if is_allowed_source(href):
            return match.group(0)
        return inner

    return _LINK_RE.sub(replace, html or "")
