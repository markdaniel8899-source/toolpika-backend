"""Strategy engine tests: RAG context, intent routing and chat endpoint.

The engine no longer exposes the old ``classify_intent`` helper: a message is
routed by the LLM intent router, with a keyword heuristic as the fallback when
the model is unavailable. These tests cover both paths, plus the removal
proposal flow - the backend only ever proposes a removal, the admin UI
executes it after an explicit Allow.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.endpoints import admin
from app.main import app
from app.pipelines import chat_engine, research_scout
from app.pipelines.chat_engine import (
    COMPETITOR_COMPARE,
    GENERAL_CHAT,
    SITE_AUDIT,
    WEB_RESEARCH,
    ChatResult,
    handle_chat,
)
from app.services import context_builder, supabase_client

client = TestClient(app)


# --------------------------------------------------------------------------- #
# Context
# --------------------------------------------------------------------------- #


def test_context_builder_uses_registry_and_supabase(monkeypatch):
    rows = [
        {"slug": "word-counter", "title": "Word Counter", "status": "live"},
        {"slug": "hidden-tool", "title": "Hidden", "status": "hidden"},
        {"slug": "json-formatter", "title": "JSON Formatter", "status": "published"},
        {"slug": "brand-new-tool", "title": "Brand New Tool", "status": "live"},
    ]
    monkeypatch.setattr(supabase_client, "select", lambda *args: rows)
    tools = context_builder.get_existing_tools()
    slugs = {tool["slug"] for tool in tools}

    # The registry is the source of truth for what we ship.
    assert "case-converter" in slugs
    assert len(tools) >= 100
    # Hidden tools stay out, live Supabase-only tools are added.
    assert "hidden-tool" not in slugs
    assert "brand-new-tool" in slugs


def test_context_builder_hides_tools_removed_from_the_catalogue(monkeypatch):
    """A removed tool must never be offered to Ultron again."""

    def fake_select(table, columns):
        if table == "site_settings":
            return [{"key": "hidden_tools", "value": "word-counter,case-converter"}]
        if table == "tools":
            return [{"slug": "json-formatter", "status": "hidden"}]
        return []

    monkeypatch.setattr(supabase_client, "select", fake_select)
    slugs = {tool["slug"] for tool in context_builder.get_existing_tools()}

    assert "word-counter" not in slugs
    assert "case-converter" not in slugs
    assert "json-formatter" not in slugs


def test_context_builder_survives_db_outage(monkeypatch):
    def boom(*_args):
        raise RuntimeError("offline")

    monkeypatch.setattr(supabase_client, "select", boom)
    tools = context_builder.get_existing_tools()
    # The registry still describes the whole catalogue.
    assert len(tools) >= 100
    context = context_builder.get_existing_tools_context()
    assert "word-counter" in context
    assert "Per category:" in context


def test_system_prompt_contains_live_context():
    prompt = chat_engine.build_system_prompt(
        chat_engine.GENERAL_CHAT_PROMPT, "- Word Counter (slug: word-counter)"
    )
    assert "Ultron" in prompt
    assert "word-counter" in prompt
    assert "Never invent data" in prompt


# --------------------------------------------------------------------------- #
# Intent routing (heuristic fallback)
# --------------------------------------------------------------------------- #


def test_heuristic_routes_a_greeting_to_a_greeting():
    decision = chat_engine._heuristic_intent("hi")
    assert decision.intent == "greet"
    assert decision.is_greeting
    assert decision.mode == GENERAL_CHAT


def test_heuristic_routes_research_wording():
    for message in (
        "webresearch",
        "web research please",
        "research new tools",
        "research karo",
        "find trending tools",
        "what is trending",
    ):
        decision = chat_engine._heuristic_intent(message)
        assert decision.mode == WEB_RESEARCH, message


def test_heuristic_keeps_advice_as_a_plain_conversation():
    for message in (
        "hi",
        "which category is weakest?",
        "how do I price a calculator tool?",
        "what SEO angle should we take?",
    ):
        decision = chat_engine._heuristic_intent(message)
        assert decision.mode != WEB_RESEARCH, message


def test_heuristic_routes_own_site_questions_to_an_audit():
    decision = chat_engine._heuristic_intent("how many posts do we have?")
    assert decision.intent == "audit"
    assert decision.mode in {SITE_AUDIT, COMPETITOR_COMPARE}


def test_heuristic_routes_a_removal_to_a_delete():
    decision = chat_engine._heuristic_intent("sari posts remove kar do")
    assert decision.intent == "delete"
    assert decision.entity == "post"
    assert decision.scope == "all"


# --------------------------------------------------------------------------- #
# Chat turns
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _no_memory(monkeypatch):
    """Keep the durable memory out of the tests."""
    monkeypatch.setattr(chat_engine.chat_memory, "load_turns", lambda *a, **k: [])
    monkeypatch.setattr(chat_engine.chat_memory, "load_pending_action", lambda *a, **k: {})
    monkeypatch.setattr(chat_engine.chat_memory, "append_turn", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_router_model(monkeypatch):
    """The tests must never call the live intent router.

    With the router unavailable the engine falls back to the keyword
    heuristic, which is the path these tests exercise.
    """
    monkeypatch.setattr(chat_engine, "_route_with_model", lambda *a, **k: None)


async def test_greeting_never_triggers_research(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_site_context", lambda level: "- Word Counter (slug: word-counter)"
    )
    monkeypatch.setattr(chat_engine, "_call_model", lambda messages: "Hey! What should we look at?")

    async def boom(*_args, **_kwargs):
        raise AssertionError("a greeting must never start a web search")

    monkeypatch.setattr(chat_engine, "run_research_scout", boom)
    result = await handle_chat("hi")
    assert result.action == "chat"
    assert result.ideas == []
    assert "Hey!" in result.reply


async def test_strategy_question_never_triggers_research(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_site_context", lambda level: "- Word Counter (slug: word-counter)"
    )
    monkeypatch.setattr(
        chat_engine, "_call_model", lambda messages: "Calculator is the biggest category."
    )

    async def boom(*_args, **_kwargs):
        raise AssertionError("a strategy question must never start a web search")

    monkeypatch.setattr(chat_engine, "run_research_scout", boom)
    result = await handle_chat("which category is weakest?")
    assert result.action == "chat"
    assert result.ideas == []
    assert "Calculator" in result.reply


async def test_chat_mode_replies_conversationally(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_site_context", lambda level: "- Word Counter (slug: word-counter)"
    )
    monkeypatch.setattr(chat_engine, "_call_model", lambda messages: "A handy idea, but check duplicates.")

    result = await handle_chat("What do you think about a word counter?", "chat")
    assert result.action == "chat"
    assert result.context_tool_count == 1
    assert "duplicates" in result.reply


async def test_research_command_triggers_pipeline(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_site_context", lambda level: "- Word Counter (slug: word-counter)"
    )
    monkeypatch.setattr(
        chat_engine,
        "_call_model",
        lambda messages: '```json\n{"action": "run_research", "topic": "CSV tools"}\n```',
    )

    captured: dict[str, object] = {}

    async def fake_scout(topic=None):
        captured["topic"] = topic
        return research_scout.ResearchResult(
            ideas=[
                {
                    "id": "1",
                    "tool_name": "CSV Splitter",
                    "category": "text",
                    "why_trending": "20 Reddit mentions",
                    "short_description": "Split CSV rows locally.",
                    "estimated_difficulty": "Easy",
                    "search_volume": "High",
                    "competition": "Medium",
                    "report_details": {"target_audience": "Analysts"},
                }
            ],
            sources_count=12,
            queries_run=4,
            topic=topic,
        )

    monkeypatch.setattr(chat_engine, "run_research_scout", fake_scout)
    result = await handle_chat("research CSV tools")
    assert captured["topic"] == "CSV tools"
    assert result.action == WEB_RESEARCH
    assert result.intent == "research"
    assert result.ideas[0]["tool_name"] == "CSV Splitter"
    assert result.research["sources_count"] == 12


# --------------------------------------------------------------------------- #
# Removals: the backend proposes, the admin UI executes
# --------------------------------------------------------------------------- #


POSTS = [
    {"id": "p1", "title": "Convert JSON to CSV", "slug": "json-to-csv"},
    {"id": "p2", "title": "Convert Images to WebP", "slug": "convert-images"},
    {"id": "p3", "title": "Generating Strong Passwords", "slug": "password-generator"},
]
TOOLS = [
    {"id": "registry-word-counter", "title": "Word Counter", "slug": "word-counter", "category": "text"},
    {"id": "registry-image-compressor", "title": "Image Compressor", "slug": "image-compressor", "category": "image"},
]


@pytest.fixture
def catalogue(monkeypatch):
    """A small, predictable catalogue for the removal tests."""
    monkeypatch.setattr(
        chat_engine, "_delete_rows", lambda kind: POSTS if kind == "post" else (TOOLS if kind == "tool" else [])
    )
    monkeypatch.setattr(chat_engine, "_registry_tool_rows", lambda: TOOLS)
    monkeypatch.setattr(
        chat_engine,
        "_category_tool_ids",
        lambda category: [tool["id"] for tool in TOOLS if tool["category"] == category],
    )
    return None


def _propose(message: str, history=None, pending=None):
    decision = chat_engine.IntentDecision(
        mode=SITE_AUDIT, intent="delete", source="heuristic"
    )
    result = chat_engine._handle_action(message, history or [], decision, pending or {})
    assert result is not None, message
    return result


def test_removal_is_only_ever_proposed(catalogue):
    result = _propose("sari posts remove kar do")
    assert result.action == "delete_proposal"
    assert result.pending_action["op"] == "delete"
    assert result.pending_action["entity"] == "post"
    assert result.pending_action["scope"] == "all"
    assert result.pending_action["ids"] == ["p1", "p2", "p3"]
    assert result.pending_action["count"] == 3


def test_removal_resolves_every_match_not_a_handful(catalogue):
    result = _propose("all posts remove")
    assert len(result.pending_action["ids"]) == 3


def test_a_concrete_title_means_one_record(catalogue):
    result = _propose("delete the json to csv post")
    assert result.pending_action["scope"] == "one"
    assert result.pending_action["ids"] == ["p1"]


def test_a_quoted_title_without_a_kind_finds_the_record(catalogue):
    result = _propose('delete "Generating Strong Passwords"')
    assert result.pending_action["entity"] == "post"
    assert result.pending_action["ids"] == ["p3"]


def test_a_shipped_tool_travels_as_a_registry_id(catalogue):
    result = _propose("delete word counter tool")
    assert result.pending_action["entity"] == "tool"
    assert result.pending_action["ids"] == ["registry-word-counter"]


def test_a_category_removal_covers_the_whole_category(catalogue):
    result = _propose("remove the image category")
    assert result.pending_action["entity"] == "tool"
    assert result.pending_action["scope"] == "category"
    assert result.pending_action["ids"] == ["registry-image-compressor"]


def test_an_explicit_count_is_a_count(catalogue):
    result = _propose("remove 2 posts")
    assert result.pending_action["count"] == 2
    assert result.pending_action["ids"] == ["p1", "p2"]


def test_the_urdu_imperative_is_not_a_count(catalogue):
    """"kar do" means "please do it", not "two"."""
    result = _propose("posts remove kar do")
    assert result.pending_action["count"] == 3


@pytest.mark.parametrize(
    "message",
    ["teno ko remove ker do", "all of them", "inhein hata do"],
)
def test_a_follow_up_reuses_the_open_card(catalogue, message):
    pending = {
        "op": "delete",
        "entity": "post",
        "scope": "all",
        "ids": ["p1", "p2", "p3"],
        "labels": ["A", "B", "C"],
        "count": 3,
    }
    result = _propose(message, pending=pending)
    assert result.pending_action["ids"] == ["p1", "p2", "p3"]
    assert result.pending_action["scope"] == "all"


def test_a_follow_up_resolves_from_the_conversation(catalogue):
    history = [{"role": "user", "content": "how many posts do we have?"}]
    result = _propose("teno ko remove ker do", history=history)
    assert result.pending_action["ids"] == ["p1", "p2", "p3"]


def test_allow_approves_the_open_card(catalogue):
    pending = {
        "op": "delete",
        "entity": "post",
        "scope": "all",
        "ids": ["p1", "p2", "p3"],
        "labels": ["A", "B", "C"],
        "count": 3,
    }
    result = _propose("allow", pending=pending)
    assert result.action == "delete_approved"
    assert result.pending_action["ids"] == ["p1", "p2", "p3"]


def test_deny_clears_the_card_without_anything_to_run(catalogue):
    pending = {
        "op": "delete",
        "entity": "post",
        "scope": "all",
        "ids": ["p1", "p2", "p3"],
        "labels": ["A", "B", "C"],
        "count": 3,
    }
    result = _propose("no", pending=pending)
    assert result.action == "delete_denied"
    assert not result.pending_action.get("ids")


def test_a_removal_never_deletes_on_the_backend(catalogue):
    """The proposal carries ids, but no write ever happens here."""
    result = _propose("sari posts remove kar do")
    assert result.pending_action["ids"]
    assert result.action == "delete_proposal"


# --------------------------------------------------------------------------- #
# Endpoint
# --------------------------------------------------------------------------- #


def test_chat_endpoint(monkeypatch):
    async def fake_handle(message, mode=None, history=None, session_id="default", pending_action=None):
        return ChatResult(
            reply="Research complete.",
            action="run_research",
            topic="trends",
            ideas=[
                {
                    "id": "1",
                    "tool_name": "Idea",
                    "category": "text",
                    "why_trending": "signal",
                    "short_description": "desc",
                }
            ],
            research={"sources_count": 5},
            context_tool_count=8,
        )

    monkeypatch.setattr(admin, "handle_chat", fake_handle)
    response = client.post(
        "/api/admin/chat",
        json={"message": "find trending tools", "mode": "research", "history": []},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "run_research"
    assert body["ideas"][0]["tool_name"] == "Idea"
    assert body["context_tool_count"] == 8


def test_chat_endpoint_returns_the_pending_action(monkeypatch):
    async def fake_handle(message, mode=None, history=None, session_id="default", pending_action=None):
        return ChatResult(
            reply="I found 3 posts.",
            action="delete_proposal",
            intent="delete",
            pending_action={
                "op": "delete",
                "entity": "post",
                "scope": "all",
                "ids": ["p1", "p2", "p3"],
                "labels": ["A", "B", "C"],
                "count": 3,
            },
        )

    monkeypatch.setattr(admin, "handle_chat", fake_handle)
    response = client.post(
        "/api/admin/chat",
        json={"message": "sari posts remove kar do", "session_id": "abc"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["intent"] == "delete"
    assert body["pending_action"]["op"] == "delete"
    assert body["pending_action"]["ids"] == ["p1", "p2", "p3"]


def test_status_endpoint_reports_providers():
    response = client.get("/api/admin/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert "tavily" in body
    assert "providers" in body
    assert body["registry_tools"] >= 100
