"""Tests for the autoblog visual architect: clip-safe SVGs and stock covers."""

from __future__ import annotations

import html
import re

from app.services.autoblog import visual_architect as va


def _texts(svg: str) -> list[tuple[int, str]]:
    """All SVG text nodes as (x, unescaped content)."""
    return [
        (int(x), html.unescape(content))
        for x, content in re.findall(r'<text x="([\d.]+)"[^>]*>(.*?)</text>', svg)
    ]


# --------------------------------------------------------------------------- #
# Text fitting
# --------------------------------------------------------------------------- #


def test_fit_trims_with_a_clean_ellipsis():
    assert va._fit("abcdefghij", 5) == "abcd…"
    assert va._fit("a  b   c", 10) == "a b c"
    assert va._fit("short", 10) == "short"


# --------------------------------------------------------------------------- #
# SVG 1 - horizontal bar chart
# --------------------------------------------------------------------------- #


def test_chart_labels_are_capped_and_bars_leave_room_for_values():
    pairs = [
        ("A very long metric label that used to overflow", "100% Client-Side"),
        ("Entropy bits", "128 bits"),
        ("Another excessively long comparison label", "98% on device"),
    ]
    svg = va._data_chart_svg("Password Generator", pairs)

    rects = re.findall(r'<rect x="(\d+)" y="(\d+)" width="(\d+)"', svg)
    assert rects
    assert all(int(x) == 230 for x, _, _ in rects)
    assert all(int(width) <= 410 for _, _, width in rects)

    row_labels = [
        text
        for x, text in _texts(svg)
        if x == 8 and re.search(r'font-size="13"', svg) and len(text) <= 26
    ]
    assert row_labels
    assert all(len(label) <= 26 for label in row_labels)


def test_chart_value_labels_never_run_off_the_viewbox():
    pairs = [("Long label here", "100% Client-Side"), ("Short", "12 bits")]
    svg = va._data_chart_svg("Tool", pairs)

    value_labels = [text for x, text in _texts(svg) if x > va.LABEL_X]
    assert value_labels
    for x, text in _texts(svg):
        if x > va.LABEL_X:
            # A 12px character is at most ~6.5px wide.
            assert x + len(text) * 6.5 <= 800, (text, x)


def test_chart_header_is_truncated_too():
    svg = va._data_chart_svg("An Extremely Long Tool Name That Would Otherwise Overflow", [])
    header = next(text for x, text in _texts(svg) if x == 8 and "Figures" in text)
    assert len(header) <= 72


# --------------------------------------------------------------------------- #
# SVG 2 - three-step workflow
# --------------------------------------------------------------------------- #


def test_workflow_header_is_capped_at_42_characters():
    svg = va._architecture_svg(
        "An Absurdly Long Tool Name That Used To Clip In The Diagram", "text"
    )
    header = re.search(
        r'<text x="30" y="26"[^>]*>(.*?)</text>', svg, re.S
    ).group(1)
    header = html.unescape(header)
    assert header.startswith("How ")
    assert len(header) <= 42


def test_workflow_badges_are_centred_in_their_cards():
    svg = va._architecture_svg("Word Counter", "text")

    circles = [int(x) for x in re.findall(r'<circle cx="(\d+)" cy="120" r="13"', svg)]
    badges = [
        int(x)
        for x, text in re.findall(r'<text x="(\d+)" y="125"[^>]*>(\d)</text>', svg)
    ]
    assert circles == [140, 400, 660]
    assert badges == circles


# --------------------------------------------------------------------------- #
# Stock photo parsing
# --------------------------------------------------------------------------- #


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def test_pixabay_uses_the_dimension_fields_the_api_actually_returns(monkeypatch):
    payload = {
        "hits": [
            {
                "id": 1,
                "imageWidth": 1920,
                "imageHeight": 1080,
                "tags": "computer, security, padlock",
                "largeImageURL": "https://pixabay.com/photos/one.jpg",
            },
            {
                "id": 2,
                "imageWidth": 800,
                "imageHeight": 600,
                "tags": "computer, security",
                "largeImageURL": "https://pixabay.com/photos/small.jpg",
            },
            {
                "id": 3,
                "imageWidth": 1920,
                "imageHeight": 1080,
                "tags": "text, poster, sign",
                "largeImageURL": "https://pixabay.com/photos/written.jpg",
            },
        ]
    }
    monkeypatch.setattr(va.settings, "pixabay_api_key", "test-key")
    monkeypatch.setattr(va.httpx, "get", lambda *a, **k: FakeResponse(payload))

    assert va._pixabay_candidates("topic", "security") == [
        {"id": "pixabay-1", "url": "https://pixabay.com/photos/one.jpg"}
    ]


def test_pexels_candidates_accept_a_landscape_photo(monkeypatch):
    payload = {
        "photos": [
            {
                "id": 9,
                "width": 1600,
                "height": 900,
                "alt": "a desk with a laptop",
                "src": {"large": "https://images.pexels.com/photos/9/photo.jpeg"},
            }
        ]
    }
    monkeypatch.setattr(va.settings, "pexels_api_key", "test-key")
    monkeypatch.setattr(va.httpx, "get", lambda *a, **k: FakeResponse(payload))

    assert va._pexels_candidates("topic", "text") == [
        {"id": "pexels-9", "url": "https://images.pexels.com/photos/9/photo.jpeg"}
    ]


# --------------------------------------------------------------------------- #
# Broad-query retry, reason logging and cache busting
# --------------------------------------------------------------------------- #


def _hit(photo_id: int) -> dict:
    return {
        "id": photo_id,
        "imageWidth": 1600,
        "imageHeight": 900,
        "tags": "abstract technology background",
        "largeImageURL": f"https://pixabay.com/photos/{photo_id}.jpg",
    }


def test_a_thin_specific_search_retries_with_the_broad_category_query(monkeypatch):
    queries: list[str] = []

    def fake_get(_url, params, **_kwargs):
        query = str(params["q"])
        queries.append(query)
        hits = [_hit(1)] if "Word Counter" in query else [_hit(2), _hit(3), _hit(4)]
        return FakeResponse({"hits": hits})

    monkeypatch.setattr(va.settings, "pixabay_api_key", "test-key")
    monkeypatch.setattr(va.httpx, "get", fake_get)

    candidates = va._pixabay_candidates("Word Counter", "security")

    assert len(queries) == 2
    assert queries[1] == "cybersecurity encryption abstract"
    assert len(candidates) == 4


def test_fallback_warning_carries_the_exact_http_status(monkeypatch):
    class RateLimited(FakeResponse):
        status_code = 429

    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(va.settings, "pixabay_api_key", "test-key")
    monkeypatch.setattr(va.httpx, "get", lambda *a, **k: RateLimited({"hits": []}))
    monkeypatch.setattr(
        va.log, "warning", lambda event, **kwargs: warnings.append((event, kwargs))
    )

    va._pixabay_candidates("topic", "code")

    assert any(
        event == "pixabay_fallback_triggered" and "429" in str(kwargs.get("reason"))
        for event, kwargs in warnings
    )


def test_cache_buster_appends_the_time_param_once():
    plain = va._cache_busted("https://cdn/r2.dev/blog-covers/a.jpg")
    with_photo = va._cache_busted(
        "https://cdn/r2.dev/blog-covers/a.jpg?photo=pixabay-1"
    )

    assert re.search(r"\?v=\d+$", plain)
    assert re.search(r"\?photo=pixabay-1&v=\d+$", with_photo)


def test_pixabay_key_falls_back_to_the_process_environment(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("PIXABAY_API_KEY", "from-process-env")
    assert Settings().pixabay_api_key == "from-process-env"
