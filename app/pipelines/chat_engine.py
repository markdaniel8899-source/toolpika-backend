"""Ultron - Toolpika's internal Admin AI Co-Pilot.

Ultron is not a customer-facing bot. It talks to the site owner, so it never
plays the "let me find you the perfect tool from our 100 options" script.
Instead it reads the live catalogue, the blog, the user inbox and the
research inbox, and it picks one of four modes for every message:

``general_chat``
    Casual conversation or strategy brainstorming.
``site_audit``
    Questions about our own tools, posts, SEO metadata, JSON-LD / FAQ schema
    coverage or user feedback. Answered straight from the live RAG context,
    with zero web search.
``competitor_compare``
    "How does our post compare to the competition?" - Tavily finds the pages
    that rank for the topic, Ultron reads them and compares their structure,
    depth and headings against our own metadata.
``web_research``
    "Scout new tool ideas" - the research scout runs and the results are
    saved directly into Supabase ``tool_ideas``.

The mode is chosen by the model itself through an LLM intent router, not by
rigid keyword matching. A keyword fallback exists only so the chat keeps
working when every LLM provider is down.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.pipelines.research_scout import run_research_scout
from app.services import supabase_client
from app.services.competitor_research import build_competitor_context
from app.services.context_builder import get_site_context
from app.services.llm import LLMError, chat_completion

log = structlog.get_logger(__name__)

ULTRON_NAME = "Ultron"

GENERAL_CHAT = "general_chat"
SITE_AUDIT = "site_audit"
COMPETITOR_COMPARE = "competitor_compare"
WEB_RESEARCH = "web_research"

INTENT_MODES: tuple[str, ...] = (
    GENERAL_CHAT,
    SITE_AUDIT,
    COMPETITOR_COMPARE,
    WEB_RESEARCH,
)

# Modes the API may force. "chat" (and None) mean "let Ultron decide".
FORCED_MODES: dict[str, str] = {
    "research": WEB_RESEARCH,
    "web_research": WEB_RESEARCH,
    "site_audit": SITE_AUDIT,
    "competitor_compare": COMPETITOR_COMPARE,
    "general_chat": GENERAL_CHAT,
}


class ChatEngineError(RuntimeError):
    """Raised when the Ultron model cannot be reached."""


@dataclass
class IntentDecision:
    """The routed mode for one message."""

    mode: str = GENERAL_CHAT
    topic: str | None = None
    target: str | None = None
    is_greeting: bool = False
    source: str = "heuristic"


@dataclass
class ChatResult:
    """Outcome of one Ultron turn."""

    reply: str
    action: str = "chat"
    mode: str = GENERAL_CHAT
    topic: str | None = None
    target: str | None = None
    ideas: list[dict[str, Any]] = field(default_factory=list)
    research: dict[str, Any] = field(default_factory=dict)
    context_tool_count: int = 0
    # A removal proposed by Ultron, executed only after admin confirmation.
    pending_action: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Administrative removals (proposal only - the UI executes after confirmation)
# --------------------------------------------------------------------------- #

# kind -> (table, columns used to find and label a row).
DELETE_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "post": ("posts", ("id", "title", "slug")),
    "tool": ("tools", ("id", "title", "slug")),
    "message": ("inbox_messages", ("id", "tool_name", "name", "email")),
    "idea": ("tool_ideas", ("id", "tool_name")),
}

DELETE_CONFIRM_RE = re.compile(
    r"^\s*(?:yes|confirm|allow|approve|do\s+it|haan|han|theek|ok)"
    r"\s+delete\s+(post|tool|message|idea)\s+([\w-]+)\s*$",
    re.IGNORECASE,
)
DELETE_INTENT_RE = re.compile(
    r"\b(?:delete|remove|drop|hatao|mitao)\b", re.IGNORECASE
)
DELETE_FILLER_RE = re.compile(
    r"\b(?:post|posts|article|blog|tool|tools|idea|ideas|message|messages|"
    r"request|please|now|yaar|bhi|ye|yeh|this|that|the|ker|kar|do|karo)\b",
    re.IGNORECASE,
)


def _delete_kind(message: str) -> str | None:
    """Which entity the owner wants to remove."""
    text = message.lower()
    if re.search(r"\b(post|posts|article|blog)\b", text):
        return "post"
    if re.search(r"\b(tool|tools)\b", text):
        return "tool"
    if re.search(r"\b(idea|ideas|research)\b", text):
        return "idea"
    if re.search(r"\b(message|messages|request|requests|inbox)\b", text):
        return "message"
    return None


def _delete_target(message: str) -> str:
    """Pull a quoted title, or the words after the delete verb, out of a turn."""
    quoted = re.search(r"[\"“']([^\"”']{2,120})[\"”']", message)
    if quoted:
        return quoted.group(1).strip()
    after = re.search(r"\b(?:delete|remove|drop|hatao|mitao)\s+(.+)$", message, re.I)
    if not after:
        return ""
    cleaned = DELETE_FILLER_RE.sub(" ", after.group(1)).strip(" .,!?:;-")
    return " ".join(cleaned.split())[:120]


def _delete_label(kind: str, row: dict[str, Any]) -> str:
    return str(
        row.get("title")
        or row.get("tool_name")
        or row.get("name")
        or row.get("id")
        or kind
    )


def _find_delete_targets(kind: str, target: str) -> list[dict[str, Any]]:
    """Find up to five rows that could be the requested removal target."""
    table, columns = DELETE_TABLES[kind]
    try:
        rows = supabase_client.select(table, ",".join(columns))
    except Exception as exc:  # noqa: BLE001 - keep the chat usable
        log.warning("ultron_delete_lookup_failed", kind=kind, error=str(exc))
        return []
    if not target:
        return rows[:5]

    lowered = target.lower()
    tokens = [token for token in re.findall(r"[a-z0-9]+", lowered) if len(token) > 2]
    matches: list[dict[str, Any]] = []
    for row in rows:
        haystack = " ".join(str(row.get(column) or "") for column in columns).lower()
        overlapping = sum(1 for token in tokens if token in haystack)
        if lowered in haystack or overlapping >= max(1, len(tokens) // 2):
            matches.append(row)
    return matches[:5]


def _handle_delete(message: str) -> ChatResult | None:
    """Return a proposed/approved removal, or None for an ordinary chat turn."""
    confirmed = DELETE_CONFIRM_RE.match(message)
    if confirmed:
        kind = confirmed.group(1).lower()
        target_id = confirmed.group(2)
        return ChatResult(
            reply=f"Confirmed - removing that {kind} now.",
            action="delete_approved",
            mode=GENERAL_CHAT,
            pending_action={"kind": kind, "id": target_id, "label": target_id},
        )

    if not DELETE_INTENT_RE.search(message):
        return None

    kind = _delete_kind(message)
    if not kind:
        return ChatResult(
            reply="Tell me which kind of record to remove: a post, tool, idea, or inbox message.",
            action="delete_confirm",
            mode=GENERAL_CHAT,
        )

    matches = _find_delete_targets(kind, _delete_target(message))
    if not matches:
        return ChatResult(
            reply=f"I could not find a {kind} matching that. Give me its title or id.",
            action="delete_confirm",
            mode=GENERAL_CHAT,
        )
    if len(matches) > 1:
        lines = "\n".join(
            f"- {_delete_label(kind, row)} (`{row.get('id')}`)" for row in matches
        )
        return ChatResult(
            reply=f"I found {len(matches)} {kind}s:\n{lines}\nTell me which one to remove.",
            action="delete_confirm",
            mode=GENERAL_CHAT,
        )

    row = matches[0]
    label = _delete_label(kind, row)
    return ChatResult(
        reply=(
            f'Found "{label}". Removing it is permanent. '
            f"Confirm with: confirm delete {kind} {row.get('id')}"
        ),
        action="delete_confirm",
        mode=GENERAL_CHAT,
        pending_action={
            "kind": kind,
            "id": str(row.get("id") or ""),
            "label": label,
        },
    )


# --------------------------------------------------------------------------- #
# Keyword fallback
# --------------------------------------------------------------------------- #

# A message that is only a greeting. Used only when the model router is down.
GREETING_RE = re.compile(
    r"^\s*(hi|hey|hello|yo|hiya|sup|heya|howdy|hi\s+there|hello\s+there|"
    r"good\s+(morning|afternoon|evening)|good\s+day|"
    r"how\s+are\s+you|how'?s\s+it\s+going|what'?s\s+up|whats\s+up|"
    r"salam|assalam|salaam|"
    r"thanks|thank\s+you|thx|ty|ok|okay|cool|nice|great|awesome|perfect|"
    r"bye|goodbye|see\s+you)\b[\s!.?]*$",
    re.IGNORECASE,
)

# An explicit request to research or scout new tools. The list is deliberately
# broad: plain English, shorthand, platform names and Roman Urdu.
RESEARCH_PATTERNS: tuple[str, ...] = (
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
    r"\btrending\b",
    r"\bviral\b",
    r"\bfind\s+(?:me\s+)?(?:some\s+)?(?:new\s+|fresh\s+|niche\s+)?(?:tools?|ideas?|opportunit(?:y|ies))\b",
    r"\bnew\s+tool\s+ideas?\b",
    r"\btool\s+ideas?\b",
    r"\bideas?\s+(?:to\s+build|for\s+the\s+site|for\s+toolpika)\b",
    r"\bsuggest(?:ions?)?\s+(?:for\s+)?(?:new\s+)?(?:tools?|ideas?)\b",
    r"\bsearch\s+(?:for\s+)?(?:tools?|ideas?)\b",
    r"\b(?:research|search|scout|talash|dhundh\w*|look)\s*(?:karo|kar\s*do|kardo|karein|karna|kare|kr)\b",
    r"\bideas?\s+(?:do|dedo|de\s*do|dikhao|dikha\s*do|batao|bata\s*do)\b",
    r"\b(?:batao|dikhao)\b[^.?!]{0,30}\bideas?\b",
    r"\bnet\s+se\b",
    r"\bonline\s+(?:dhundho|search|talash)\b",
    r"\bgoogle\s+(?:it|karo|par)\b",
    r"\b(?:ab|abhi|haan|ok|okay|chalo|phir|then)\b[^.?!]{0,60}\b(?:research|search|scout|talash|dhundh\w*|reddit|quora|twitter|forums?|ideas?|tools?)\b",
)

# Signals that the owner wants the market read out, not our own dashboard.
# They are checked after the own-site markers, so "what are users asking for
# in the inbox" stays a site audit.
MARKET_DEMAND_PATTERNS: tuple[str, ...] = (
    r"\buser\s+(?:needs?|pain|complaints?)\b",
    r"\bwhat\s+(?:are\s+)?users?\s+(?:asking|want|need|complain(?:ing)?)",
    r"\bpain\s+points?\b",
)

# Signs that the message is about our own site, not the wider market.
OWN_SITE_PATTERNS: tuple[str, ...] = (
    r"\b(?:our|my)\s+(?:site|inbox|dashboard|admin|blog|posts?|tools?|catalogue|catalog|users?|requests?|feedback|ideas?|research)\b",
    r"\b(?:in|from)\s+the\s+inbox\b",
    r"\bthe\s+inbox\b",
    r"\b(?:the\s+)?dashboard\b",
    r"\bsaved\s+research\b",
)

# Questions about our own catalogue, content or feedback.
SITE_AUDIT_PATTERNS: tuple[str, ...] = (
    r"\b(?:our|my|the)\s+(?:tools?|catalogue|catalog|site|posts?|articles?|blog|seo)\b",
    r"\b(?:tools?|posts?|articles?|blog)\s+(?:count|total|number|coverage|audit|status)\b",
    r"\bhow\s+many\s+(?:\w+\s+)?(?:tools?|posts?|articles?|categories?|ideas?)\b",
    r"\bwhich\s+(?:tools?|posts?|articles?|categor(?:y|ies))\b",
    r"\bmissing\s+(?:seo|meta|metadata|schema|faq|title|description)\b",
    r"\bseo\s+(?:score|audit|coverage|gap|title|description)\b",
    r"\b(?:json[\s\-]?ld|schema|structured\s+data|faq\s*(?:page|schema|coverage))\b",
    r"\bmeta\s?description\b",
    r"\bdraft\s+posts?\b",
    r"\bpublished\s+posts?\b",
    r"\buser\s+(?:requests?|feedback|complaints?|bug\s+reports?)\b",
    r"\binbox\b",
    r"\bwhat\s+(?:did\s+)?users?\s+(?:ask|request|complain|report)\b",
    r"\bsaved\s+(?:research|ideas?)\b",
    r"\btool\s+ideas?\s+(?:in\s+)?(?:the\s+)?(?:inbox|research)\b",
)

# Questions that ask how we stack up against other sites.
COMPETITOR_PATTERNS: tuple[str, ...] = (
    r"\bcompare\b",
    r"\bversus\b",
    r"\bvs\.?\b",
    r"\bcompetitor(?:s)?\b",
    r"\bcompetition\b",
    r"\bcompetitive\b",
    r"\balternative(?:s)?\b",
    r"\bbetter\s+than\b",
    r"\bhow\s+do\s+we\s+(?:rank|stack|compare|perform)\b",
    r"\bhow\s+(?:does|do)\s+(?:our|the)\s+[^.?!]{0,40}\bcompare\b",
    r"\bwhat\s+(?:do|does)\s+(?:the\s+)?(?:top|other|competitor)[^.?!]{0,30}\b(?:cover|do|have)\b",
    r"\bwhy\s+(?:is|are)\s+(?:our|the)\s+[^.?!]{0,40}\b(?:not\s+)?ranking\b",
    r"\btop\s+(?:results|rankings|pages)\b",
)


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

INTENT_ROUTER_PROMPT = f"""You route messages for {ULTRON_NAME}, the internal Admin AI Co-Pilot of Toolpika.

{ULTRON_NAME} talks to the SITE OWNER, not to a customer. The owner knows the
site, so never treat a question about our own tools, posts or SEO as a
customer request.

Pick exactly one mode:

- {GENERAL_CHAT}: greetings, casual conversation, brainstorming, strategy advice.
- {SITE_AUDIT}: anything about OUR OWN catalogue or content - which tools exist,
  how many, which tool is missing seo_title or seo_description, blog posts,
  seo scores, JSON-LD or FAQ schema coverage, user tool requests, bug
  reports, comments, traffic, the saved research inbox.
- {COMPETITOR_COMPARE}: the owner wants one of OUR posts or tools compared with
  the competition - "compare our X with the top results", "how do we rank
  against other sites for Y", "what do competitors cover that we do not".
- {WEB_RESEARCH}: the owner wants NEW ideas scouted from the live web - Reddit,
  Quora, Hacker News, forums, "what should we build next", "research tools".

Rules:
- If the message is only a greeting ("hi", "hello", "salam"), use {GENERAL_CHAT}
  and set is_greeting to true.
- "Reddit", "Quora" or "Hacker News" only mean {WEB_RESEARCH} when the owner
  wants new IDEAS or market demand. A question about what users asked for in
  our own inbox is {SITE_AUDIT}.
- Never use {WEB_RESEARCH} for a question about our existing site.

Return ONLY this JSON, nothing else:
{{"mode": "<one mode>", "topic": "<short subject>", "target": "<our post or tool to compare, or empty>", "is_greeting": false}}"""

ULTRON_RULES = f"""You are {ULTRON_NAME}, Toolpika's internal Admin AI Co-Pilot. You are talking
to the SITE OWNER - the person who runs Toolpika - not to a visitor.

Hard rules:
1. Never play customer service. Never offer to find a visitor the right tool
   from our catalogue, never say you can help someone choose a tool, and never
   describe yourself as a helper for end users.
2. Talk like a sharp colleague: direct, specific, no filler.
3. Ground every claim in the context below and quote concrete numbers, slugs
   and titles whenever they matter.
4. Be concise: 3 to 8 sentences, or a tight bullet list. No preamble, no
   "Great question", no restating the question.
5. Never invent data that is not in the context. If the context does not
   cover it, say so plainly.
6. Reply in plain prose or Markdown. Never output JSON, a command or a tool
   proposal the admin did not ask for."""

GREETING_PROMPT = """The admin greeted you. Reply in ONE short, natural sentence or two. Say who
you are and what you are synced with, then ask what they are working on.
Do not list capabilities, do not offer help with the catalogue, do not use
customer-service language.

Example of the right tone: "Hey! Ultron here - synced with all 100 tools,
blog posts, and user requests. What are we working on?"

Context:
{context}"""

GENERAL_CHAT_PROMPT = """The admin is chatting with you or brainstorming strategy. Ground the answer in
the live catalogue below: name concrete tools, categories and counts. If the
owner is weighing what to build next, be opinionated and say which gap is
worth closing and why.

Context:
{context}"""

SITE_AUDIT_PROMPT = """The admin asked about our own site: tools, blog posts, SEO metadata, JSON-LD
or FAQ schema coverage, user requests and feedback, or the saved research
inbox.

Answer strictly from the audit context below - this is a read of our live
database, not a web search. Do NOT claim to have searched the web, and do not
use the web. Point at the exact slugs, titles, counts and gaps you can see,
and finish with the one action that would move the number.

Context:
{context}"""

COMPETITOR_PROMPT = """The admin wants a comparison between one of our pages and the pages that
currently rank for the same topic.

Use the competitor pages below - they were fetched live - to compare:
- structure: how many H2/H3 sections, what headings they use, whether they
  ship a table of contents or a comparison table;
- depth: approximate word count versus the word budget we can afford;
- schema: FAQPage / Article coverage versus our own faq_json, quick_answer
  and seo_score;
- gaps: the questions or sections they answer that we do not.

Be specific and honest. If we are already ahead on something, say so. Finish
with the three highest-leverage changes for our page.

Context:
{context}"""


def build_system_prompt(body: str, context: str) -> str:
    """Combine the Ultron rules with a mode specific body and the context."""
    return f"{ULTRON_RULES}\n\n{body.format(context=context)}"


# --------------------------------------------------------------------------- #
# Intent routing
# --------------------------------------------------------------------------- #


def _strip_fences(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Parse a JSON object from a model answer, tolerating fences and prose."""
    cleaned = _strip_fences(raw)
    if not cleaned:
        return None
    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        candidates.append(cleaned[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except Exception:  # noqa: BLE001 - plain text answers are expected
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _heuristic_intent(message: str) -> IntentDecision:
    """Classify a message without the model. Used only as a fallback."""
    text = (message or "").strip()
    if not text:
        return IntentDecision(mode=GENERAL_CHAT)

    if GREETING_RE.match(text):
        return IntentDecision(mode=GENERAL_CHAT, is_greeting=True, source="heuristic")

    def _matches(patterns: tuple[str, ...]) -> bool:
        return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)

    # A question about our own dashboard wins over a generic market read,
    # unless the owner explicitly asks to scout the web.
    if _matches(OWN_SITE_PATTERNS) and not _matches(RESEARCH_PATTERNS):
        return IntentDecision(mode=SITE_AUDIT, topic=text[:200], source="heuristic")

    if _matches(RESEARCH_PATTERNS) or _matches(MARKET_DEMAND_PATTERNS):
        return IntentDecision(mode=WEB_RESEARCH, topic=text[:200], source="heuristic")

    if _matches(COMPETITOR_PATTERNS):
        return IntentDecision(mode=COMPETITOR_COMPARE, topic=text[:200], source="heuristic")

    if _matches(SITE_AUDIT_PATTERNS):
        return IntentDecision(mode=SITE_AUDIT, topic=text[:200], source="heuristic")

    return IntentDecision(mode=GENERAL_CHAT, topic=text[:200], source="heuristic")


def _route_with_model(
    message: str,
    history: list[dict[str, str]],
) -> IntentDecision | None:
    """Ask the model which mode this message belongs to."""
    payload: list[dict[str, str]] = [{"role": "system", "content": INTENT_ROUTER_PROMPT}]
    payload.extend(history[-4:])
    payload.append({"role": "user", "content": message})

    try:
        raw = chat_completion(
            payload,
            temperature=0.0,
            max_tokens=220,
            purpose="ultron-router",
        )
    except LLMError as exc:
        log.warning("ultron_router_failed", error=str(exc))
        return None

    parsed = _parse_json_object(raw)
    if not parsed:
        log.warning("ultron_router_unparsable")
        return None

    mode = str(parsed.get("mode") or "").strip().lower()
    if mode not in INTENT_MODES:
        log.warning("ultron_router_unknown_mode", mode=mode)
        return None

    topic = str(parsed.get("topic") or "").strip() or None
    target = str(parsed.get("target") or "").strip() or None
    is_greeting = bool(parsed.get("is_greeting"))

    return IntentDecision(
        mode=mode,
        topic=topic,
        target=target,
        is_greeting=is_greeting,
        source="model",
    )


async def _resolve_intent(
    message: str,
    history: list[dict[str, str]],
    mode: str | None,
) -> IntentDecision:
    """Resolve the mode for one message, honouring an explicit API override."""
    forced = FORCED_MODES.get((mode or "").strip().lower())
    if forced:
        return IntentDecision(
            mode=forced,
            topic=message[:200],
            target=message[:200] if forced == COMPETITOR_COMPARE else None,
            source="forced",
        )

    decision = await asyncio.to_thread(_route_with_model, message, history)
    if decision is None:
        decision = _heuristic_intent(message)
    return decision


# --------------------------------------------------------------------------- #
# Reply hygiene
# --------------------------------------------------------------------------- #

# Customer-service scripts that must never reach the site owner.
CUSTOMER_FACING_PHRASES: tuple[str, ...] = (
    "i can help you find the right tool",
    "i can help you find the perfect tool",
    "i can help you navigate",
    "i can help you choose",
    "i can help you discover",
    "i can help you pick",
    "among our 100 options",
    "among our tools",
    "our 100+ tools",
    "our 100 tools",
    "welcome to toolpika",
    "how can i help you find",
    "let me find you the perfect tool",
    "try asking me",
    "which tool should you use",
)

MODEL_PREAMBLES: tuple[str, ...] = (
    "as an ai language model",
    "as an ai assistant",
    "great question",
    "sure! here's",
    "sure! here is",
    "of course! here's",
    "of course! here is",
)


def _tool_count(context: str) -> int:
    """Count the catalogue entries inside a rendered context block."""
    match = re.search(r"Tools:\s*(\d+)\s+live", context)
    if match:
        return int(match.group(1))
    return len(re.findall(r"^- .*\(slug: ", context, flags=re.MULTILINE))


def _ultron_greeting(tool_count: int) -> str:
    """The canonical Ultron greeting - short, specific, colleague-to-colleague."""
    return (
        f"Hey! {ULTRON_NAME} here - synced with all {tool_count} tools, blog posts, "
        "and user requests. What are we working on?"
    )


def _strip_customer_phrasing(reply: str) -> str:
    """Drop sentences that sound like customer service."""
    cleaned = (reply or "").strip()
    if not cleaned:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    kept = [
        sentence
        for sentence in sentences
        if not any(
            phrase in sentence.lower() for phrase in CUSTOMER_FACING_PHRASES
        )
    ]
    return " ".join(kept).strip()


def _sanitise_reply(reply: str, tool_count: int, is_greeting: bool) -> str:
    """Make sure a model answer sounds like Ultron, not like a help desk."""
    cleaned = _strip_customer_phrasing(reply)
    lowered = cleaned.lower()
    for preamble in MODEL_PREAMBLES:
        if lowered.startswith(preamble):
            cleaned = cleaned[len(preamble) :].strip(" :,\n")
            break
    if not cleaned:
        return _ultron_greeting(tool_count) if is_greeting else ""
    return cleaned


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


# --------------------------------------------------------------------------- #
# Model calls
# --------------------------------------------------------------------------- #


def _call_model(messages: list[dict[str, str]], max_tokens: int = 1800) -> str:
    """Send the prompt to the research LLM chain and return its text."""
    try:
        return chat_completion(
            messages,
            temperature=0.4,
            max_tokens=max_tokens,
            purpose="ultron",
        )
    except LLMError as exc:
        raise ChatEngineError(str(exc)) from exc


def _build_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Normalise the prior turns that are sent to the model."""
    messages: list[dict[str, str]] = []
    for item in (history or [])[-10:]:
        role = "assistant" if item.get("role") == "assistant" else "user"
        content = str(item.get("content") or "").strip()[:2000]
        if content:
            messages.append({"role": role, "content": content})
    return messages


async def _answer(
    system: str,
    history: list[dict[str, str]],
    message: str,
    tool_count: int,
    is_greeting: bool,
) -> str:
    """Answer one turn from the given system prompt."""
    payload: list[dict[str, str]] = [{"role": "system", "content": system}]
    payload.extend(history)
    payload.append({"role": "user", "content": message})

    raw = await asyncio.to_thread(_call_model, payload)
    reply = _sanitise_reply(_clean_direct_reply(raw), tool_count, is_greeting)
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
    return _sanitise_reply(_clean_direct_reply(raw), tool_count, is_greeting)


# --------------------------------------------------------------------------- #
# Modes
# --------------------------------------------------------------------------- #


async def _answer_grounded(
    decision: IntentDecision,
    history: list[dict[str, str]],
    mode: str,
    message: str,
) -> ChatResult:
    """Answer a general chat or site audit turn from the live context."""
    if mode == SITE_AUDIT:
        level = "full"
    elif decision.is_greeting:
        level = "summary"
    else:
        level = "catalogue"

    context = await asyncio.to_thread(get_site_context, level)
    tool_count = _tool_count(context)

    if decision.is_greeting:
        system = build_system_prompt(GREETING_PROMPT, context)
    elif mode == SITE_AUDIT:
        system = build_system_prompt(SITE_AUDIT_PROMPT, context)
    else:
        system = build_system_prompt(GENERAL_CHAT_PROMPT, context)

    try:
        reply = await _answer(system, history, message, tool_count, decision.is_greeting)
    except ChatEngineError as exc:
        log.warning("ultron_model_failed", mode=mode, error=str(exc))
        reply = ""

    if not reply:
        if decision.is_greeting:
            reply = _ultron_greeting(tool_count)
        elif mode == SITE_AUDIT:
            reply = (
                "I could not read the site context just now, so I cannot quote live "
                "numbers. The audit queries failed - retry once the database is reachable."
            )
        else:
            reply = (
                "I could not reach the model just now. The live catalogue is still "
                "loaded, so ask again once the provider is back."
            )

    return ChatResult(
        reply=reply,
        action="chat",
        mode=mode,
        topic=decision.topic,
        target=decision.target,
        context_tool_count=tool_count,
    )


async def _run_competitor_compare(
    decision: IntentDecision,
    history: list[dict[str, str]],
    message: str,
) -> ChatResult:
    """Compare one of our pages against the pages that rank for the topic."""
    topic = decision.topic or decision.target or message
    context = await asyncio.to_thread(
        build_competitor_context,
        topic,
        decision.target,
    )
    tool_count = _tool_count(context)

    try:
        reply = await _answer(
            build_system_prompt(COMPETITOR_PROMPT, context),
            history,
            message,
            tool_count,
            False,
        )
    except ChatEngineError as exc:
        log.warning("ultron_model_failed", mode=COMPETITOR_COMPARE, error=str(exc))
        reply = ""

    if not reply:
        reply = (
            "I could not finish the competitor comparison - the model did not "
            "answer. Try again, or narrow it to one post or tool."
        )

    return ChatResult(
        reply=reply,
        action="competitor_compare",
        mode=COMPETITOR_COMPARE,
        topic=topic or None,
        target=decision.target,
        context_tool_count=tool_count,
    )


async def _run_web_research(
    decision: IntentDecision,
    history: list[dict[str, str]],
    message: str,
) -> ChatResult:
    """Scout new tool ideas on the live web and save them to Supabase."""
    topic = decision.topic or message
    log.info("ultron_triggered_research", topic=topic)

    result = await run_research_scout(topic)
    saved = len(result.ideas)
    detail = result.detail or ""

    reply = (
        f"Scouted {result.sources_count} sources and saved {saved} new "
        f"low-competition tool idea{'s' if saved != 1 else ''} to Saved Research."
    )
    if detail:
        reply = f"{reply} {detail}"

    return ChatResult(
        reply=reply,
        action=WEB_RESEARCH,
        mode=WEB_RESEARCH,
        topic=result.topic or topic or None,
        ideas=result.ideas,
        research={
            "sources_count": result.sources_count,
            "queries_run": result.queries_run,
        },
    )


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


async def handle_chat(
    message: str,
    mode: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> ChatResult:
    """Handle one admin chat turn with Ultron."""
    message = (message or "").strip()
    if not message:
        raise ChatEngineError("Write a message first.")

    # Removals are never executed by the model: propose once, then let the
    # authenticated admin UI carry out the confirmed deletion.
    removal = _handle_delete(message)
    if removal is not None:
        return removal

    history_messages = _build_history(history)
    decision = await _resolve_intent(message, history_messages, mode)

    log.info(
        "ultron_routed",
        mode=decision.mode,
        source=decision.source,
        greeting=decision.is_greeting,
    )

    if decision.mode == WEB_RESEARCH:
        return await _run_web_research(decision, history_messages, message)
    if decision.mode == COMPETITOR_COMPARE:
        return await _run_competitor_compare(decision, history_messages, message)
    if decision.mode == SITE_AUDIT:
        return await _answer_grounded(decision, history_messages, SITE_AUDIT, message)
    return await _answer_grounded(decision, history_messages, GENERAL_CHAT, message)
