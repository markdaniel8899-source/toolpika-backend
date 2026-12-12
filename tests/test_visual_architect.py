"""Tests for the autoblog visual architect: clip-safe SVGs and stock covers."""

from __future__ import annotations

import html
import re

from app.services.autoblog import visual_architect as va


def _texts(svg: str) -> list[tuple[int, str]]:
    """All SVG text nodes as (x, unescaped content)."""
    return [
        (int(float(x)), html.unescape(content))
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
        ("Original file size (KB)", "2450 KB"),
        ("Compressed file size (KB)", "830 KB"),
        ("Compression ratio", "3.0x"),
        ("Processing time (ms)", "145 ms"),
    ]
    svg = va._data_chart_svg("Image Compressor", pairs)

    assert svg, "chart should render when >= 3 genuine numeric pairs exist"
    rects = re.findall(r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)"', svg)
    assert rects
    # Bars all start at the same dynamic label column.
    start_xs = [int(float(x)) for x, _, _ in rects]
    assert len(set(start_xs)) == 1
    assert all(int(float(width)) > 0 for _, _, width in rects)

    row_labels = [
        text
        for x, text in _texts(svg)
        if re.search(r'font-size="13"', svg) and len(text) <= 26
    ]
    assert row_labels
    assert all(len(label) <= 26 for label in row_labels)


def test_chart_value_labels_never_run_off_the_viewbox():
    pairs = [
        ("Original size (KB)", "2450 KB"),
        ("Compressed size (KB)", "830 KB"),
        ("Processing time (ms)", "145 ms"),
    ]
    svg = va._data_chart_svg("Image Compressor", pairs)
    assert svg

    viewbox = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
    assert viewbox
    width = int(viewbox.group(1))

    value_labels = [text for x, text in _texts(svg) if int(x) > 200]
    assert value_labels
    for x, text in _texts(svg):
        if int(x) > 200:
            assert int(x) + len(text) * 6.5 <= width, (text, x, width)


def test_chart_header_is_wrapped_not_truncated():
    pairs = [
        ("Original size (KB)", "2450 KB"),
        ("Compressed size (KB)", "830 KB"),
        ("Processing time (ms)", "145 ms"),
    ]
    svg = va._data_chart_svg(
        "An Extremely Long Tool Name That Would Otherwise Overflow", pairs
    )
    assert svg
    tspans = re.findall(r"<tspan[^>]*>(.*?)</tspan>", svg)
    header = " ".join(html.unescape(t) for t in tspans if "Figures" in t or "Overflow" in t)
    assert "An Extremely Long Tool Name" in header
    assert "…" not in header
    assert all(len(t) <= 58 for t in tspans)


def test_chart_omits_hallucinated_metrics():
    """Fake label/value pairs must never produce a chart."""
    pairs = [
        ("Entropy bits", "128 bits"),
        ("Checked set", "64 bits"),
        ("Processing Location", "100% Client-Side"),
    ]
    assert va._extract_numeric_pairs(
        "<table><tr><td>Entropy bits</td><td>128 bits</td></tr>"
        "<tr><td>Checked set</td><td>64 bits</td></tr></table>"
    ) == []
    assert va._data_chart_svg("Password Generator", pairs) == ""


def test_chart_omitted_when_fewer_than_three_pairs():
    """No chart SVG is generated when the article lacks >= 3 benchmarks."""
    svg = va._data_chart_svg("Tool", [("Only one", "42")])
    assert svg == "", "chart must be omitted with fewer than 3 pairs"


def test_chart_omitted_when_no_pairs():
    svg = va._data_chart_svg("Tool", [])
    assert svg == ""


# --------------------------------------------------------------------------- #
# SVG 2 - tool-specific workflow
# --------------------------------------------------------------------------- #


def test_workflow_header_is_wrapped_not_truncated():
    svg = va._architecture_svg(
        "An Absurdly Long Tool Name That Used To Clip In The Diagram",
        "exif-remover",
        "image",
    )
    assert svg, "workflow diagram should render for image category"
    tspans = [html.unescape(t) for t in re.findall(r"<tspan[^>]*>(.*?)</tspan>", svg)]
    header = " ".join(t for t in tspans if t.startswith("How ") or "Clip" in t)
    assert "An Absurdly Long Tool Name" in header
    assert "…" not in header
    assert all(len(line) <= 42 for line in tspans)


def test_workflow_nodes_are_tool_specific_not_generic():
    """EXIF remover should show marker/segment steps, not 'Pick a file -> Canvas'."""
    svg = va._architecture_svg("EXIF Metadata Remover", "exif-remover", "image")
    assert svg
    text_content = re.sub(r"<[^>]+>", " ", svg)
    text_content = re.sub(r"\s+", " ", text_content)
    # Should name actual EXIF pipeline steps.
    assert "Parse JPEG Markers" in text_content or "Strip APP1 Segment" in text_content
    # Should NOT contain the generic placeholder phrasing.
    assert "Canvas pixels" not in text_content
    assert "Download image" not in text_content


def test_pdf_workflow_nodes_are_tool_specific():
    """PDF tools must not inherit the image/file generic pipeline."""
    svg = va._architecture_svg("Add Watermark to PDF", "pdf-watermark", "file")
    assert svg
    text_content = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", svg))
    assert "Load PDF Page Geometry" in text_content
    assert "Composite Text Watermark" in text_content
    assert "Read File via FileReader API" not in text_content


def test_workflow_badges_are_centred_in_their_cards():
    svg = va._architecture_svg("Word Counter", "word-counter", "text")
    assert svg
    circles = [int(x) for x in re.findall(r'<circle cx="(\d+)" cy="120" r="13"', svg)]
    badges = [
        int(x)
        for x, text in re.findall(r'<text x="(\d+)" y="125"[^>]*>(\d)</text>', svg)
    ]
    # Cards start at 30/310/590 with 220px width + 60px gap, so badges are
    # centred at 140/420/700.
    assert circles == [140, 420, 700]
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
