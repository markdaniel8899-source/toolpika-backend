"""AI Strategist: RAG-aware chat with a conversational intent gate.

The gate runs **before** any web search. Greetings and strategy questions are
answered straight from the tool registry using the primary LLM chain, so
typing "hi" never triggers a Tavily crawl. Only an explicit request to
research or scout new tools starts the research scout.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.config import settings
from app.pipelines.research_scout import run_research_scout
from app.services.context_builder import get_existing_tools_context
from app.services.llm import LLMError, chat_completion

log = structlog.get_logger(__name__)

# A message that is only a greeting. These must never start a web search.
GREETING_RE = re.compile(
    r"^\s*(hi|hey|hello|yo|hiya|sup|heya|howdy|hi\s+there|hello\s+there|"
    r"good\s+(morning|afternoon|evening)|good\s+day|"
    r"how\s+are\s+you|how'?s\s+it\s+going|what'?s\s+up|whats\s+up|"
    r"thanks|thank\s+you|thx|ty|ok|okay|cool|nice|great|awesome|perfect|"
    r"bye|goodbye|see\s+you)\b[\s!.?]*$",
    re.IGNORECASE,
)

# An explicit request to research or scout new tools.
#
# The list is deliberately broad. It has to catch plain English ("research new
# tools"), shorthand ("webresearch", "web search", "search on web"), platform
# names ("reddit", "quora", "twitter", "x.com", "forums") and Roman Urdu or
# casual phrasing ("research karo", "ab ideas batao", "talash karo"). A
# message like "ok now ab webresearch twitter reddit quroa..." must always
# start a research run instead of falling back to a chat reply.
RESEARCH_PATTERNS: tuple[str, ...] = (
    # --- English: research verbs ------------------------------------------
    r"\bresearch(?:ing|ed)?\b",
    r"\bweb[\s\-_]*research\b",
    r"\bweb[\s\-_]*search\b",
    r"\bsearch(?:ing|es)?\s+(?:on|via|through|with|using)?\s*(?:the\s+)?web\b",
    r"\bsearch(?:ing|es)?\s+(?:the\s+)?(?:internet|online)\b",
    r"\bscout(?:ing|s)?\b",
    r"\bdiscover\b",
    r"\bhunt\s+for\b",
    r"\bmarket\s+(?:scan|research)\b",
    r"\b(?:look\s+up|search)\b[^.?!]{0,40}\b(?:reddit|quora|twitter|forums?)\b",
    # --- Sources and platforms --------------------------------------------
    r"\breddit\b",
    # Matches quora and its common typos: quroa, qurora, qoura, qora.
    r"\bq[uio0]?r?o?r?a\b",
    r"\btwitter\b",
    r"\bx\.com\b",
    r"\bhacker\s*news\b",
    r"\bycombinator\b",
    r"\bstack\s*overflow\b",
    r"\b(?:developer\s+)?forums?\b",
    r"\bdiscourse\b",
    # --- Trends and demand --------------------------------------------------
    r"\btrending\b",
    r"\bviral\b",
    r"\buser\s+(?:needs?|pain|complaints?)\b",
    r"\bwhat\s+(?:are\s+)?users?\s+(?:asking|want|need|complain(?:ing)?)",
    r"\bpain\s+points?\b",
    # --- Tool discovery -----------------------------------------------------
    r"\bfind\s+(?:me\s+)?(?:some\s+)?(?:new\s+|fresh\s+|niche\s+)?(?:tools?|ideas?|opportunit(?:y|ies))\b",
    r"\bnew\s+tool\s+ideas?\b",
    r"\btool\s+ideas?\b",
    r"\bideas?\s+(?:to\s+build|for\s+the\s+site|for\s+toolpika)\b",
    r"\bwhat\s+(?:should\s+we|can\s+we)\s+build\b",
    r"\bsuggest(?:ions?)?\s+(?:for\s+)?(?:new\s+)?(?:tools?|ideas?)\b",
    r"\bsearch\s+(?:for\s+)?(?:tools?|ideas?)\b",
    # --- Roman Urdu and casual phrasing -------------------------------------
    r"\b(?:research|search|scout|talash|dhundh\w*|look)\s*(?:karo|kar\s*do|kardo|karein|karna|kare|kr)\b",
    r"\bideas?\s+(?:do|dedo|de\s*do|dikhao|dikha\s*do|batao|bata\s*do)\b",
    r"\b(?:batao|dikhao)\b[^.?!]{0,30}\bideas?\b",
    r"\bnet\s+se\b",
    r"\bonline\s+(?:dhundho|search|talash)\b",
    r"\bgoogle\s+(?:it|karo|par)\b",
    r"\b(?:ab|abhi|haan|ok|okay|chalo|phir|then)\b[^.?!]{0,60}\b(?:research|search|scout|talash|dhundh\w*|reddit|quora|twitter|forums?|ideas?|tools?)\b",
)


class ChatEngineError(RuntimeError):
    """Raised when the strategist model cannot be reached."""


@dataclass
class ChatResult:
    """Outcome of one strategist turn."""

    reply: str
    action: str = "chat"
    topic: str | None = None
    ideas: list[dict[str, Any]] = field(default_factory=list)
    research: dict[str, Any] = field(default_factory=dict)
    context_tool_count: int = 0


def is_research_request(message: str) -> bool:
    """Whether the message asks for a web research run.

    This is the single source of truth for the research gate. The admin UI
    mirrors the same patterns so it can show the right loading state before
    the request is sent.
    """
    text = (message or "").strip()
    if not text:
        return False
    return any(
        re.search(pattern, text, re.IGNORECASE) for pattern in RESEARCH_PATTERNS
    )


def classify_intent(message: str) -> str:
    """Classify a chat message before any web search happens.

    Returns ``"greeting"``, ``"research"`` or ``"strategy"``. Only
    ``"research"`` may reach the scout.
    """
    text = (message or "").strip()
    if not text:
        return "strategy"
    if is_research_request(text):
        return "research"
    if GREETING_RE.match(text):
        return "greeting"
    return "strategy"


def build_system_prompt(existing_tools_context: str) -> str:
    """Build the research-capable system prompt from the live tool catalogue."""
    return (
        "You are Toolpika's AI Strategist. \n"
        f"Current existing tools in our database: {existing_tools_context}\n"
        "Rules: \n"
        "1. Never suggest building a tool that already exists in the list above.\n"
        '2. If the user asks to research or find trends, output a specific JSON command: {"action": "run_research", "topic": "..."}.\n'
        "3. Otherwise, reply conversationally, giving strategic advice on tool building, SEO, and market demand.\n"
        "Keep chat replies concise and practical. Return only the JSON command when researching."
    )


def build_strategy_prompt(existing_tools_context: str) -> str:
    """Build the prompt used for questions that must not trigger a web search."""
    return (
        "You are Toolpika's AI Strategist. Answer the admin's question directly.\n"
        f"Live tool catalogue:\n{existing_tools_context}\n"
        "Rules:\n"
        "1. Use the catalogue above to ground every answer. Name concrete tools, "
        "categories and counts when they are relevant.\n"
        "2. Be concise and practical - 3 to 6 short sentences or a short list.\n"
        "3. Reply in plain prose. Never output JSON, a command or a tool proposal "
        "the admin did not ask for.\n"
        "4. The user asked a question, not for a web search. Do not claim to have "
        "searched the web."
    )


def build_greeting_prompt(existing_tools_context: str) -> str:
    """Build the prompt used for a plain greeting."""
    return (
        "You are Toolpika's AI Strategist. The admin greeted you. Reply in one or "
        "two friendly sentences and point at something concrete they can ask you "
        f"about next.\nLive tool catalogue:\n{existing_tools_context}\n"
        "Reply in plain prose. Never output JSON or a command."
    )


def _strip_fences(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_decision(raw: str, message: str, mode: str | None) -> tuple[str, str | None, str]:
    """Return (action, topic, conversational_reply) from a model response."""
    cleaned = _strip_fences(raw)
    payload: dict[str, Any] | None = None
    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        candidates.append(cleaned[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except Exception:  # noqa: BLE001 - plain text replies are expected
            continue
        if isinstance(parsed, dict):
            payload = parsed
            break

    action = ""
    topic: str | None = None
    if payload:
        action = str(payload.get("action") or "").strip().lower()
        topic = str(payload.get("topic") or "").strip() or None

    if mode == "research" or action == "run_research":
        return "run_research", topic or message.strip() or None, ""

    reply = cleaned
    if not reply:
        reply = "I can help you evaluate tool ideas, spot gaps and plan research."
    return "chat", None, reply


def _clean_direct_reply(raw: str) -> str:
    """Strip a model answer that is actually a command or an empty payload."""
    cleaned = _strip_fences(raw)
    if not cleaned:
        return ""
    if cleaned.startswith("{") and '"action"' in cleaned:
        return ""
    if cleaned.startswith("[") and '"tool_name"' in cleaned:
        return ""
    return cleaned


def _call_model(messages: list[dict[str, str]]) -> str:
    """Send the prompt to the research LLM chain and return its text."""
    try:
        return chat_completion(
            messages,
            temperature=0.4,
            max_tokens=1800,
            purpose="strategist",
        )
    except LLMError as exc:
        raise ChatEngineError(str(exc)) from exc


def _fallback_reply(message: str, intent: str) -> tuple[str, str | None, str]:
    """Offline behaviour when the model is unavailable."""
    if intent == "research":
        return "run_research", message.strip() or None, ""
    return (
        "chat",
        None,
        "I can see the live tool catalogue in context. Ask me about a tool idea, "
        "which category is weakest, an SEO angle or market demand, or tell me to "
        "research trending tools.",
    )


def _count_tools(context: str) -> int:
    """Count the catalogue entries inside a rendered context block."""
    return len(re.findall(r"^- .*\(slug: ", context, flags=re.MULTILINE))


async def _answer_directly(
    history_messages: list[dict[str, str]],
    tools_context: str,
    intent: str,
) -> str:
    """Answer a greeting or strategy question without touching the web."""
    system = (
        build_greeting_prompt(tools_context)
        if intent == "greeting"
        else build_strategy_prompt(tools_context)
    )
    payload: list[dict[str, str]] = [{"role": "system", "content": system}]
    payload.extend(history_messages)

    raw = await asyncio.to_thread(_call_model, payload)
    reply = _clean_direct_reply(raw)
    if reply:
        return reply

    # The model answered with a command despite the instruction. Ask once more.
    retry = payload + [
        {
            "role": "user",
            "content": "Answer in plain prose only. No JSON, no commands, no web search.",
        }
    ]
    raw = await asyncio.to_thread(_call_model, retry)
    return _clean_direct_reply(raw)


async def handle_chat(
    message: str,
    mode: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> ChatResult:
    """Handle one admin chat turn, optionally triggering the research pipeline."""
    message = (message or "").strip()
    if not message:
        raise ChatEngineError("Write a message first.")

    intent = classify_intent(message)
    if mode == "research":
        intent = "research"

    tools_context = await asyncio.to_thread(get_existing_tools_context)
    tool_count = _count_tools(tools_context)

    history_messages: list[dict[str, str]] = []
    for item in (history or [])[-10:]:
        role = "assistant" if item.get("role") == "assistant" else "user"
        content = str(item.get("content") or "").strip()[:2000]
        if content:
            history_messages.append({"role": role, "content": content})

    # ---- Conversational gate: no web search, no Tavily. -------------------
    if intent in {"greeting", "strategy"}:
        conversation = history_messages + [{"role": "user", "content": message}]
        try:
            reply = await _answer_directly(conversation, tools_context, intent)
        except ChatEngineError as exc:
            log.warning("strategist_model_failed", intent=intent, error=str(exc))
            _, _, reply = _fallback_reply(message, intent)
        if not reply:
            _, _, reply = _fallback_reply(message, intent)
        return ChatResult(reply=reply, action="chat", context_tool_count=tool_count)

    # ---- Explicit research request: the scout may run. --------------------
    system_prompt = build_system_prompt(tools_context)
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.extend(history_messages)
    messages.append({"role": "user", "content": message})

    try:
        raw = await asyncio.to_thread(_call_model, messages)
    except ChatEngineError as exc:
        log.warning("strategist_model_failed", intent=intent, error=str(exc))
        action, topic, _ = _fallback_reply(message, intent)
    else:
        action, topic, _ = _parse_decision(raw, message, mode)

    if action != "run_research":
        # The model did not return a research command; use the message itself.
        action, topic = "run_research", topic or message.strip() or None

    log.info("strategist_triggered_research", topic=topic, intent=intent)
    result = await run_research_scout(topic)
    saved = len(result.ideas)
    detail = result.detail or ""
    reply = (
        f"Research complete. I scouted {result.sources_count} sources and saved "
        f"{saved} new tool idea{'s' if saved != 1 else ''} to Saved Research."
    )
    if detail:
        reply = f"{reply} {detail}"
    return ChatResult(
        reply=reply,
        action="run_research",
        topic=result.topic or topic,
        ideas=result.ideas,
        research={
            "sources_count": result.sources_count,
            "queries_run": result.queries_run,
        },
        context_tool_count=tool_count,
    )
