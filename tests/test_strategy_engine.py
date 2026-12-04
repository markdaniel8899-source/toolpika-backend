"""Strategy engine tests: RAG context, intent routing and chat endpoint."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.endpoints import admin
from app.main import app
from app.pipelines import chat_engine, research_scout
from app.pipelines.chat_engine import ChatResult, classify_intent, handle_chat
from app.services import context_builder, supabase_client

client = TestClient(app)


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


def test_context_builder_survives_db_outage(monkeypatch):
    def boom(*_args):
        raise RuntimeError("offline")

    monkeypatch.setattr(supabase_client, "select", boom)
    tools = context_builder.get_existing_tools()
    # The registry still describes the whole catalogue.
    assert len(tools) == 100
    context = context_builder.get_existing_tools_context()
    assert "word-counter" in context
    assert "Per category:" in context


def test_system_prompt_contains_live_context():
    prompt = chat_engine.build_system_prompt("- Word Counter (slug: word-counter)")
    assert "AI Strategist" in prompt
    assert "word-counter" in prompt
    assert "run_research" in prompt
    assert "Never suggest building a tool that already exists" in prompt


def test_intent_classification():
    assert classify_intent("hi") == "greeting"
    assert classify_intent("Hello!") == "greeting"
    assert classify_intent("thanks") == "greeting"
    assert classify_intent("which category is weakest?") == "strategy"
    assert classify_intent("what SEO angle should we take?") == "strategy"
    assert classify_intent("research new tools") == "research"
    assert classify_intent("find trending tools") == "research"
    assert classify_intent("scout some niche ideas") == "research"


def test_intent_classification_catches_shorthand_and_platforms():
    for message in (
        "webresearch",
        "web research please",
        "web search for tax tools",
        "search on web for csv tools",
        "check reddit for this",
        "look on quora",
        "scan twitter for complaints",
        "look at x.com threads",
        "check the forums",
        "what is trending",
        "find new tools for devops",
        "new tool ideas please",
        "what is the user need here",
    ):
        assert classify_intent(message) == "research", message


def test_intent_classification_catches_roman_urdu():
    for message in (
        "ok now ab webresearch twitter reddit quroa",
        "research karo",
        "search karo please",
        "scout kar do",
        "ab ideas batao",
        "talash karo new tools",
        "net se search karo",
    ):
        assert classify_intent(message) == "research", message


def test_intent_classification_keeps_chat_for_questions():
    for message in (
        "hi",
        "which category is weakest?",
        "how do I price a calculator tool?",
        "what SEO angle should we take?",
    ):
        assert classify_intent(message) != "research", message


async def test_greeting_never_triggers_research(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_existing_tools_context", lambda: "- Word Counter (slug: word-counter)"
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
        chat_engine, "get_existing_tools_context", lambda: "- Word Counter (slug: word-counter)"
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
        chat_engine, "get_existing_tools_context", lambda: "- Word Counter (slug: word-counter)"
    )
    monkeypatch.setattr(chat_engine, "_call_model", lambda messages: "A handy idea, but check duplicates.")

    result = await handle_chat("What do you think about a word counter?", "chat")
    assert result.action == "chat"
    assert result.context_tool_count == 1
    assert "duplicates" in result.reply


async def test_research_command_triggers_pipeline(monkeypatch):
    monkeypatch.setattr(
        chat_engine, "get_existing_tools_context", lambda: "- Word Counter (slug: word-counter)"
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
    assert result.action == "run_research"
    assert result.ideas[0]["tool_name"] == "CSV Splitter"
    assert result.research["sources_count"] == 12


def test_chat_endpoint(monkeypatch):
    async def fake_handle(message, mode=None, history=None):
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


def test_status_endpoint_reports_providers():
    response = client.get("/api/admin/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert "tavily" in body
    assert "providers" in body
    assert body["registry_tools"] >= 100
