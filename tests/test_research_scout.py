"""Research scout tests - search, exclusion, proposal and persistence."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.pipelines import research_scout
from app.pipelines.research_scout import (
    ExclusionSet,
    ResearchScoutError,
    drop_duplicates,
    drop_high_competition,
    next_topic,
    titles_match,
)


class FakeResponse:
    """Minimal httpx response double."""

    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


def test_search_tavily_uses_researcher_key(monkeypatch):
    seen: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen["payload"] = kwargs["json"]
        return FakeResponse(
            {
                "results": [
                    {
                        "title": "Reddit thread",
                        "url": "https://reddit.com/r/webdev/1",
                        "content": "I wish there was a tool for X",
                    },
                    {"title": "No url", "content": "ignored"},
                ]
            }
        )

    monkeypatch.setattr(research_scout.httpx, "post", fake_post)
    monkeypatch.setattr(research_scout.settings, "researcher_tavily_api_key", "tvly-test")
    monkeypatch.setattr(research_scout.settings, "tavily_api_key", "")
    results = research_scout.search_tavily("need a tool")
    assert seen["url"] == research_scout.settings.researcher_tavily_base_url
    assert seen["payload"]["api_key"] == "tvly-test"
    assert len(results) == 2
    assert results[0]["query"] == "need a tool"


def test_collect_sources_deduplicates(monkeypatch):
    def fake_search(query, _counter=[0]):
        _counter[0] += 1
        url = f"https://example.com/{_counter[0]}"
        return [
            {"url": url, "title": "A", "content": "x", "query": query},
            {"url": url, "title": "A dup", "content": "x", "query": query},
        ]

    queries = ("one", "two", "three")
    monkeypatch.setattr(research_scout, "search_tavily", fake_search)
    sources = research_scout.collect_sources(queries)
    assert len(sources) == len(queries)
    assert len({item["url"] for item in sources}) == len(queries)


def test_queries_use_forum_pain_points():
    queries = research_scout.build_queries("DevOps configuration files")
    joined = " ".join(queries)
    assert "site:reddit.com" in joined
    assert "site:stackoverflow.com" in joined
    assert "site:news.ycombinator.com" in joined
    assert "is there a free online tool" in joined
    assert "without uploading" in joined
    assert "DevOps configuration files" in joined


def test_topic_rotates_across_underserved_categories():
    topics = {
        next_topic(datetime(2026, 1, day, tzinfo=timezone.utc))
        for day in range(1, 15)
    }
    assert len(topics) >= 3
    assert "string" not in next_topic(datetime(2026, 1, 1, tzinfo=timezone.utc)).lower()


def test_exclusions_cover_the_whole_registry(monkeypatch):
    monkeypatch.setattr(research_scout.supabase_client, "select", lambda *args: [])
    exclusions = research_scout.collect_exclusions()
    titles = set(exclusions.titles)
    slugs = set(exclusions.slugs)
    assert "Case Converter" in titles
    assert "Text Diff Checker" in titles
    assert "case-converter" in slugs
    assert len(exclusions.entries) >= 100


def test_titles_match_detects_variants():
    assert titles_match("String Case Converter", "Case Converter")
    assert titles_match("String Diff Checker", "Text Diff Checker")
    assert titles_match("HEIC to AVIF Converter", "HEIC to AVIF Converter")
    assert not titles_match("Docker Compose Validator", "Case Converter")


def test_duplicate_ideas_are_dropped():
    exclusions = ExclusionSet(entries=(("Case Converter", "case-converter"),))
    ideas = [
        {"tool_name": "String Case Converter", "competition": "Low"},
        {"tool_name": "Docker Compose Lint Helper", "competition": "Low"},
    ]
    kept = drop_duplicates(ideas, exclusions)
    assert [idea["tool_name"] for idea in kept] == ["Docker Compose Lint Helper"]


def test_high_competition_ideas_are_dropped():
    ideas = [
        {"tool_name": "Crowded Thing", "competition": "High"},
        {"tool_name": "Niche Thing", "competition": "Low"},
        {"tool_name": "Mid Thing", "competition": "Medium"},
    ]
    kept = drop_high_competition(ideas)
    assert [idea["tool_name"] for idea in kept] == ["Niche Thing", "Mid Thing"]


def test_propose_ideas_parses_fenced_json(monkeypatch):
    ideas_payload = [
        {
            "tool_name": "Syllable Counter",
            "category": "text",
            "why_trending": "Asked 15 times on r/webdev this month",
            "short_description": "Count syllables in a sentence instantly.",
            "estimated_difficulty": "easy",
            "search_volume": "high",
            "competition": "low",
            "target_audience": "Writers and students",
        },
        {
            "tool_name": "Hex to RGB",
            "category": "unknown-category",
            "why_trending": "Repeated Product Hunt requests",
            "short_description": "Convert hex colours to RGB locally.",
            "estimated_difficulty": "Very Hard",
        },
        {
            "tool_name": "Incomplete",
            "why_trending": "",
            "short_description": "missing fields",
        },
    ]
    content = "```json\n" + json.dumps(ideas_payload) + "\n```"
    captured: dict[str, Any] = {}

    def fake_chat(messages, **_kwargs):
        captured["messages"] = messages
        return content

    monkeypatch.setattr(research_scout, "chat_completion", fake_chat)

    ideas = research_scout.propose_ideas(
        [{"url": "https://example.com", "content": "x"}],
        exclusions=ExclusionSet(entries=(("Case Converter", "case-converter"),)),
    )
    assert len(ideas) == 2
    assert ideas[0]["estimated_difficulty"] == "Easy"
    assert ideas[0]["search_volume"] == "High"
    assert ideas[0]["report_details"]["target_audience"] == "Writers and students"
    assert ideas[1]["category"] == "text"
    assert ideas[1]["estimated_difficulty"] == "Medium"

    prompt = captured["messages"][1]["content"]
    assert "Case Converter" in prompt
    assert "NEVER PROPOSE" in prompt


def test_propose_ideas_rejects_empty_output(monkeypatch):
    monkeypatch.setattr(research_scout, "chat_completion", lambda *_a, **_k: "no json here")
    try:
        research_scout.propose_ideas(
            [{"url": "https://example.com"}], exclusions=ExclusionSet()
        )
    except ResearchScoutError as exc:
        assert "JSON array" in str(exc)
    else:
        raise AssertionError("expected ResearchScoutError")


async def test_run_research_scout_saves_ideas(monkeypatch):
    idea = {
        "tool_name": "Percent Calculator",
        "category": "calculator",
        "why_trending": "10 Quora questions",
        "short_description": "Calculate percentages locally.",
        "estimated_difficulty": "Easy",
        "search_volume": "Medium",
        "competition": "Low",
    }
    monkeypatch.setattr(research_scout, "collect_sources", lambda queries=None: [{"url": "u"}])
    monkeypatch.setattr(
        research_scout, "propose_ideas", lambda sources, topic=None, exclusions=None: [idea]
    )
    monkeypatch.setattr(research_scout, "plan_queries", lambda topic, exclusions: ("q",))
    monkeypatch.setattr(
        research_scout, "collect_exclusions", lambda: ExclusionSet()
    )
    saved: list[dict[str, Any]] = []

    def fake_upsert(table, rows, conflict):
        saved.extend(rows)
        return rows

    monkeypatch.setattr(research_scout.supabase_client, "upsert", fake_upsert)
    result = await research_scout.run_research_scout()

    assert result.sources_count == 1
    assert len(result.ideas) == 1
    assert saved[0]["status"] == "new"
    assert saved[0]["tool_name"] == "Percent Calculator"


async def test_run_research_scout_drops_duplicates(monkeypatch):
    idea = {
        "tool_name": "String Case Converter",
        "category": "text",
        "why_trending": "signal",
        "short_description": "Converts case.",
        "estimated_difficulty": "Easy",
        "search_volume": "High",
        "competition": "Low",
    }
    monkeypatch.setattr(research_scout, "collect_sources", lambda queries=None: [{"url": "u"}])
    monkeypatch.setattr(
        research_scout, "propose_ideas", lambda sources, topic=None, exclusions=None: [idea]
    )
    monkeypatch.setattr(research_scout, "plan_queries", lambda topic, exclusions: ("q",))
    monkeypatch.setattr(
        research_scout,
        "collect_exclusions",
        lambda: ExclusionSet(entries=(("Case Converter", "case-converter"),)),
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("duplicates must never be saved")

    monkeypatch.setattr(research_scout.supabase_client, "upsert", boom)
    result = await research_scout.run_research_scout()

    assert result.ideas == []
    assert "duplicate" in result.detail.lower()
