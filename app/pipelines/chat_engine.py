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
from app.services import chat_memory, supabase_client
from app.services.competitor_research import build_competitor_context
from app.services.context_builder import (
    get_posts_audit,
    get_site_context,
    get_tools_audit,
)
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
    """The routed mode and structured action for one message."""

    mode: str = GENERAL_CHAT
    topic: str | None = None
    target: str | None = None
    is_greeting: bool = False
    source: str = "heuristic"
    intent: str = "chat"
    entity: str = ""
    scope: str = "one"
    target_hint: str = ""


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
    # An action proposed by Ultron, executed only after admin confirmation.
    pending_action: dict[str, Any] = field(default_factory=dict)
    intent: str = "chat"


# --------------------------------------------------------------------------- #
# Administrative removals (proposal only - the UI executes after confirmation)
# --------------------------------------------------------------------------- #

# kind -> (table, columns used to find and label a row).
DELETE_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "post": ("posts", ("id", "title", "slug")),
    "tool": ("tools", ("id", "title", "slug", "category")),
    "message": ("inbox_messages", ("id", "tool_name", "name", "email")),
    "idea": ("tool_ideas", ("id", "tool_name", "category")),
}

# The registry ships far more tools than Supabase has rows for, so a tool
# removal always travels as "registry-<slug>". The admin UI then hides the
# shipped tool instead of trying to delete a row that may not exist.
REGISTRY_ID_PREFIX = "registry-"

# How many records one proposal may carry. The UI removes them in batches.
MAX_DELETE_BULK = 250

# Plural forms used to read "remove the posts" as "remove every post".
ENTITY_PLURALS: dict[str, str] = {
    "post": "posts",
    "tool": "tools",
    "message": "messages",
    "idea": "ideas",
}

# Number words, so "remove three posts" is a count and not a title.
# These only count when they sit next to a record noun, because several of
# them are ordinary words elsewhere ("do" is the Urdu imperative "kar do").
COUNT_WORDS: dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "fifty": 50, "hundred": 100,
    "ek": 1, "teen": 3, "char": 4, "paanch": 5, "chhe": 6,
    "saat": 7, "aath": 8, "nau": 9, "das": 10,
}

DELETE_CONFIRM_RE = re.compile(
    r"^\s*(?:yes|confirm|allow|approve|do\s+it|haan|han|theek|ok)"
    r"\s+delete\s+(post|tool|message|idea)\s+([\w-]+)\s*$",
    re.IGNORECASE,
)
# A bare approval resolves whatever Ultron proposed last.
DELETE_APPROVE_RE = re.compile(
    r"^\s*(?:allow|yes|confirm|approve|do\s+it|go\s+ahead|haan|han|theek|ok)"
    r"\s*[.!]?\s*$",
    re.IGNORECASE,
)
DELETE_DENY_RE = re.compile(
    r"^\s*(?:no|nope|nahi|nahin|cancel|stop|don't|dont|do\s+not|"
    r"rehne\s*do|ruk\s?o|deny|reject|abort)\b",
    re.IGNORECASE,
)
DELETE_INTENT_RE = re.compile(
    r"\b(?:delete|remove|drop|erase|discard|hatao|hata\s?do|mitao|mita\s?do)\b",
    re.IGNORECASE,
)

# The verbs, the entity nouns and the quantifiers are noise when the goal is
# to work out WHICH record the owner means.
DELETE_VERB_RE = re.compile(
    r"\b(?:delete|remove|drop|erase|discard|"
    r"hata\s?(?:o|na|do|de)|mita\s?(?:o|na|do|de)|"
    r"ker\s?do|kar\s?do|kar\s?de|kardo|karo|karein|karena|kro|kro\s?do|"
    r"de\s?do|dedo)\b",
    re.IGNORECASE,
)
ENTITY_NOUN_RE = re.compile(
    r"\b(?:post|posts|article|articles|blog|blogs|tool|tools|idea|ideas|"
    r"message|messages|request|requests|inbox|category|categories|catagory)\b",
    re.IGNORECASE,
)
QUANTIFIER_RE = re.compile(
    r"\b(?:all|sab|sabhi|sari|saare|saray|teno|tenon|ino|inon|inhein|unhein|"
    r"unho|itne|itni|itna|jitne|jitna|jitni|poora|poori|poore|pur|"
    r"entire|whole|full|every|each|both|them|those|these|it|us|ko|ka|ki|ke|"
    r"se|par|pe|ye|yeh|yhe|woh?)\b",
    re.IGNORECASE,
)

# Low value words that only dilute the title match.
DELETE_STOPWORDS: frozenset[str] = frozenset(
    {
        "please", "kindly", "now", "yaar", "bhi", "this", "that", "the", "a",
        "an", "and", "or", "to", "from", "in", "on", "for", "my", "our", "you",
        "your", "is", "are", "was", "were", "be", "been", "me", "of", "at",
        "by", "with", "about", "just", "also", "there", "here", "sir", "bro",
        "hai", "hain", "kr", "kar", "ker", "kro", "do", "de", "dena", "wala",
    }
)


def _delete_kind(message: str) -> str | None:
    """Which entity the owner wants to remove."""
    text = message.lower()
    if re.search(r"\b(idea|ideas)\b", text):
        return "idea"
    if re.search(r"\b(post|posts|article|articles|blog|blogs)\b", text):
        return "post"
    if re.search(r"\b(tool|tools)\b", text):
        return "tool"
    if re.search(r"\b(message|messages|request|requests|inbox)\b", text):
        return "message"
    return None


def _delete_target(message: str) -> str:
    """Extract the words that identify WHICH record to remove.

    Verbs, entity nouns and quantifiers ("all", "sari", "teno") are stripped,
    so what is left names the record. An empty result means the owner pointed
    back at something that was already discussed.
    """
    quoted = re.search(r"[\"“']([^\"”']{2,120})[\"”']", message)
    if quoted:
        return quoted.group(1).strip()

    text = message.lower()
    text = DELETE_VERB_RE.sub(" ", text)
    text = QUANTIFIER_RE.sub(" ", text)
    text = ENTITY_NOUN_RE.sub(" ", text)
    text = re.sub(r"[^a-z0-9\s@._+-]", " ", text)
    tokens = [
        token
        for token in text.split()
        if token and token not in DELETE_STOPWORDS and not token.isdigit()
    ]
    return " ".join(tokens).strip(" .,!?:;-")[:120]


def _delete_label(kind: str, row: dict[str, Any]) -> str:
    return str(
        row.get("title")
        or row.get("tool_name")
        or row.get("name")
        or row.get("slug")
        or row.get("id")
        or kind
    )


def _safe_select(table: str, columns: str) -> list[dict[str, Any]]:
    """Select rows and return [] when the table cannot be read."""
    try:
        return supabase_client.select(table, columns)
    except Exception as exc:  # noqa: BLE001 - keep the chat usable
        log.warning("ultron_delete_lookup_failed", table=table, error=str(exc))
        return []


def _registry_tool_rows() -> list[dict[str, Any]]:
    """Every shipped tool, in the shape the admin UI expects."""
    try:
        from app.services.tool_registry import load_registry_tools

        return [
            {
                "id": f"{REGISTRY_ID_PREFIX}{tool.get('slug') or ''}",
                "title": tool.get("name") or tool.get("slug") or "",
                "slug": tool.get("slug") or "",
                "category": tool.get("category") or "",
            }
            for tool in load_registry_tools()
            if tool.get("slug")
        ]
    except Exception as exc:  # noqa: BLE001
        log.warning("ultron_registry_lookup_failed", error=str(exc))
        return []


def _delete_rows(kind: str) -> list[dict[str, Any]]:
    """Every record the owner could remove, in the shape the admin UI expects."""
    table, columns = DELETE_TABLES[kind]
    rows = _safe_select(table, ",".join(columns))
    if kind != "tool":
        return rows

    # The registry is the source of truth for live tools, so a tool removal has
    # to include every shipped tool and not only the handful with a row.
    db_by_slug = {
        str(row.get("slug") or ""): row
        for row in rows
        if str(row.get("slug") or "")
    }
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in _registry_tool_rows():
        slug = str(tool.get("slug") or "")
        if not slug:
            continue
        seen.add(slug)
        db_row = db_by_slug.get(slug, {})
        merged.append(
            {
                "id": f"{REGISTRY_ID_PREFIX}{slug}",
                "title": tool.get("title") or slug,
                "slug": slug,
                "category": tool.get("category") or db_row.get("category") or "",
            }
        )
    for slug, row in db_by_slug.items():
        if slug in seen:
            continue
        merged.append(
            {
                "id": str(row.get("id") or ""),
                "title": row.get("title") or slug,
                "slug": slug,
                "category": row.get("category") or "",
            }
        )
    return merged


def _find_delete_targets(
    kind: str,
    target: str,
    scope: str = "one",
) -> list[dict[str, Any]]:
    """Find the rows a removal should cover.

    ``scope="all"`` returns every matching row, so "remove all posts" really
    means every post and not the first five.
    """
    rows = _delete_rows(kind)
    if not target:
        return rows[:MAX_DELETE_BULK] if scope == "all" else []

    columns = DELETE_TABLES[kind][1]
    lowered = target.lower()
    tokens = [token for token in re.findall(r"[a-z0-9]+", lowered) if len(token) > 2]
    matches: list[dict[str, Any]] = []
    for row in rows:
        haystack = " ".join(str(row.get(column) or "") for column in columns).lower()
        overlapping = sum(1 for token in tokens if token in haystack)
        if lowered in haystack or overlapping >= max(1, len(tokens) // 2):
            matches.append(row)
    if scope == "all":
        return matches[:MAX_DELETE_BULK]
    return matches[:5]


ALL_SCOPE_RE = re.compile(
    r"\b(?:all|sab|sabhi|sari|saare|saray|teno|tenon|ino|inon|inhein|unhein|"
    r"unho|itne|itni|itna|jitne|jitna|jitni|poora|poori|poore|pur|"
    r"entire|whole|full|every|each|both)\b",
    re.IGNORECASE,
)
CATEGORY_SCOPE_RE = re.compile(
    r"\b(?:catagory|category|categories)\b", re.IGNORECASE
)
CATEGORY_NAMES = ("security", "image", "converter", "calculator", "code", "file", "text")


def _delete_count(message: str) -> int | None:
    """The exact number of records the owner asked for, if they gave one.

    "remove 3 posts" means three posts, not every post. A bare "all" still
    means every record, so the count is only read when the wording carries a
    number and no "all" style quantifier.

    A spelled-out number only counts when it sits right in front of a record
    noun, because words like "do" are ordinary words elsewhere ("kar do" is
    simply "please remove").
    """
    if ALL_SCOPE_RE.search(message):
        return None

    text = message.lower()

    # A digit is unambiguous: "remove 3 posts", "delete 2 tools".
    match = re.search(r"\b(\d{1,3})\b", text)
    if match:
        count = int(match.group(1))
        return count if 0 < count <= MAX_DELETE_BULK else None

    # A spelled-out number only counts when it quantifies a record noun.
    noun = r"(?:posts?|articles?|blogs?|tools?|ideas?|messages?|requests?)"
    for word, count in COUNT_WORDS.items():
        if re.search(rf"\b{word}\s+{noun}\b", text):
            return count
    return None


def _delete_scope(
    message: str,
    entity: str,
    decision_scope: str,
    has_hint: bool,
) -> str:
    """Work out whether the owner means one record, every record or a category."""
    if CATEGORY_SCOPE_RE.search(message):
        return "category"
    if ALL_SCOPE_RE.search(message):
        return "all"
    if has_hint:
        # A concrete title always means one record, whatever the model guessed.
        return "one"
    if decision_scope in {"all", "category"}:
        return decision_scope
    plural = ENTITY_PLURALS.get(entity, "")
    if plural and re.search(rf"\b{plural}\b", message, re.IGNORECASE):
        return "all"
    if entity == "post" and re.search(r"\b(?:articles|blogs)\b", message, re.IGNORECASE):
        return "all"
    return "one"


def _is_referential(message: str) -> bool:
    """True when the wording only points back at records already discussed."""
    return not _delete_target(message)


# "them", "teno", "sab" - the owner means the whole set.
REFERENTIAL_ALL_RE = re.compile(
    r"\b(?:all|sab|sabhi|sari|saare|saray|teno|tenon|ino|inon|inhein|unhein|"
    r"unho|itne|itni|poora|poori|pur|entire|whole|every|each|both|them|"
    r"those|these)\b",
    re.IGNORECASE,
)
# "it", "ye", "that" - the owner means one record.
REFERENTIAL_ONE_RE = re.compile(
    r"\b(?:it|this|that|ye|yeh|yhe|woh?)\b", re.IGNORECASE,
)


def _plural(word: str, count: int) -> str:
    """A tiny pluraliser so the reply reads like a colleague wrote it."""
    if count == 1:
        return word
    if word.endswith("y") and not word.endswith(("ay", "ey", "iy", "oy", "uy")):
        return f"{word[:-1]}ies"
    if word.endswith(("s", "x", "z", "ch", "sh")):
        return f"{word}es"
    return f"{word}s"


def _detect_entity_by_target(hint: str) -> str:
    """Find which table a title belongs to when the owner did not say.

    A quoted title ("delete \\"Strong Passwords\\"") names the record but not
    its kind, so the tables are searched instead of asking the question again.
    """
    if not hint:
        return ""
    for kind in ("post", "tool", "message", "idea"):
        if _find_delete_targets(kind, hint, "one"):
            return kind
    return ""


def _entity_from_history(history: list[dict[str, str]]) -> str:
    """Find the entity the admin was just talking about."""
    for turn in reversed(history[-8:]):
        if turn.get("role") != "user":
            continue
        entity = _delete_kind(turn.get("content", ""))
        if entity:
            return entity
    return ""


def _hint_from_history(history: list[dict[str, str]]) -> str:
    """Find the title the admin mentioned a moment ago."""
    for turn in reversed(history[-6:]):
        if turn.get("role") != "user":
            continue
        hint = _delete_target(turn.get("content", ""))
        if hint:
            return hint
    return ""


def _resolve_category(text: str) -> str:
    """Read a tool category out of a free-form phrase."""
    lowered = text.lower()
    for name in CATEGORY_NAMES:
        if re.search(rf"\b{name}\b", lowered):
            return name
    return ""


def _category_tool_ids(category: str) -> list[str]:
    """Every shipped tool id that belongs to one category."""
    return [
        str(tool.get("id"))
        for tool in _registry_tool_rows()
        if str(tool.get("category") or "").lower() == category
    ][:MAX_DELETE_BULK]


def _propose_delete(
    entity: str,
    scope: str,
    ids: list[str],
    labels: list[str],
    filter_value: str = "",
) -> ChatResult:
    count = len(ids)
    where = f" in {filter_value}" if filter_value else ""
    return ChatResult(
        reply=(
            f"I found {count} {_plural(entity, count)}{where}. Review the list and "
            "allow the removal if that is right."
        ),
        action="delete_proposal",
        mode=GENERAL_CHAT,
        intent="delete",
        pending_action={
            "op": "delete",
            "entity": entity,
            "scope": scope,
            "ids": ids,
            "labels": labels,
            "count": count,
        },
    )


def _handle_action(
    message: str,
    history: list[dict[str, str]],
    decision: IntentDecision,
    pending: dict[str, Any] | None = None,
) -> ChatResult | None:
    """Resolve a context-aware, confirmation-only admin action."""
    pending = pending or {}
    pending_ids = [str(item) for item in (pending.get("ids") or [])]
    has_pending = bool(pending_ids)

    confirmed = DELETE_CONFIRM_RE.match(message)
    if confirmed:
        entity = confirmed.group(1).lower()
        target_id = confirmed.group(2)
        return ChatResult(
            reply=f"Confirmed - removing that {entity} now.",
            action="delete_approved",
            mode=GENERAL_CHAT,
            intent="delete",
            pending_action={
                "op": "delete",
                "entity": entity,
                "scope": "one",
                "ids": [target_id],
                "labels": [target_id],
                "count": 1,
            },
        )

    # "no" / "cancel" - drop the pending removal without touching the database.
    if has_pending and DELETE_DENY_RE.match(message):
        return ChatResult(
            reply="Cancelled - nothing was removed.",
            action="delete_denied",
            mode=GENERAL_CHAT,
            intent="delete",
            pending_action={},
        )

    # "allow" - approve whatever Ultron proposed last.
    if has_pending and DELETE_APPROVE_RE.match(message):
        entity = str(pending.get("entity") or "record")
        labels = [str(item) for item in (pending.get("labels") or pending_ids)]
        return ChatResult(
            reply=(
                f"Confirmed - removing {len(pending_ids)} {entity}"
                f"{'s' if len(pending_ids) != 1 else ''} now."
            ),
            action="delete_approved",
            mode=GENERAL_CHAT,
            intent="delete",
            pending_action={
                "op": "delete",
                "entity": entity,
                "scope": str(pending.get("scope") or "one"),
                "ids": pending_ids,
                "labels": labels or pending_ids,
                "count": len(pending_ids),
            },
        )

    if decision.intent != "delete" and not DELETE_INTENT_RE.search(message):
        return None

    # "all of them", "teno ko remove ker do" - the owner points back at the
    # records Ultron listed a moment ago. Reuse them instead of asking again.
    if has_pending and _is_referential(message):
        entity = str(pending.get("entity") or "record")
        labels = [str(item) for item in (pending.get("labels") or [])]
        scope = "all" if ALL_SCOPE_RE.search(message) else str(pending.get("scope") or "one")
        if scope == "one" and len(pending_ids) > 1:
            scope = "all"

        # "teno mein se 2 hata do" - the owner narrows the open card down.
        limit = _delete_count(message)
        ids = pending_ids
        if limit is not None and limit < len(ids):
            ids = ids[:limit]
            labels = labels[:limit]
            scope = "one" if limit == 1 else "all"
        return _propose_delete(entity, scope, ids, labels or ids)

    referential = _is_referential(message)
    count = _delete_count(message)

    if referential:
        # No card is open, so the owner is pointing at whatever the
        # conversation was about a moment ago - or at a kind they just named.
        entity = _delete_kind(message) or _entity_from_history(history)
        if not entity:
            return ChatResult(
                reply=(
                    "Tell me which record to remove - a blog post, a tool, an "
                    "inbox message or a saved idea."
                ),
                action="delete_proposal",
                mode=GENERAL_CHAT,
                intent="delete",
            )
        scope = _delete_scope(message, entity, decision.scope, False)
        matches: list[dict[str, Any]] = []
        if scope == "one":
            candidate = _hint_from_history(history)
            matches = _find_delete_targets(entity, candidate, "one")
            if not matches:
                if not history:
                    return ChatResult(
                        reply=(
                            f"Which {entity} should I remove? Give me its title "
                            "or id."
                        ),
                        action="delete_proposal",
                        mode=GENERAL_CHAT,
                        intent="delete",
                    )
                # "remove it" after a list means the whole set.
                scope = "all"
                matches = _find_delete_targets(entity, "", "all")
        else:
            matches = _find_delete_targets(entity, "", "all")

        if count is not None and len(matches) > count:
            # "remove 3 posts" means three posts, not every post.
            matches = matches[:count]
            scope = "one" if count == 1 else "all"

        if not matches:
            return ChatResult(
                reply=f"There are no {entity} records to remove.",
                action="delete_proposal",
                mode=GENERAL_CHAT,
                intent="delete",
            )
        ids = [str(row.get("id") or "") for row in matches if row.get("id")]
        labels = [_delete_label(entity, row) for row in matches]
        return _propose_delete(entity, scope, ids, labels)

    entity = (
        _delete_kind(message)
        or decision.entity
        or str(pending.get("entity") or "")
        or _entity_from_history(history)
    )
    if CATEGORY_SCOPE_RE.search(message) and entity in {"", "post", "message", "idea"}:
        # Tool categories are the only categories we can resolve.
        entity = "tool"

    hint = _delete_target(message) or _delete_target(str(decision.target_hint or ""))

    if not entity:
        # A quoted title names the record but not its kind: search for it.
        entity = _detect_entity_by_target(hint)

    if not entity:
        return ChatResult(
            reply=(
                "Tell me which record to remove - a blog post, a tool, an inbox "
                "message or a saved idea."
            ),
            action="delete_proposal",
            mode=GENERAL_CHAT,
            intent="delete",
        )

    scope = _delete_scope(message, entity, decision.scope, bool(hint))

    if scope == "category":
        category = _resolve_category(f"{hint} {message}")
        if not category:
            return ChatResult(
                reply=(
                    "Which tool category should I remove? For example: image, "
                    "security or code."
                ),
                action="delete_proposal",
                mode=GENERAL_CHAT,
                intent="delete",
            )
        ids = _category_tool_ids(category)
        if not ids:
            return ChatResult(
                reply=f"There are no tools in the {category} category.",
                action="delete_proposal",
                mode=GENERAL_CHAT,
                intent="delete",
            )
        return _propose_delete("tool", "category", ids, ids, category)

    matches = _find_delete_targets(entity, hint, scope)
    if count is not None and len(matches) > count:
        # "remove 3 posts" means three posts, not every post.
        matches = matches[:count]
        scope = "one" if count == 1 else "all"
    if not matches:
        if scope == "all" and not hint:
            return ChatResult(
                reply=f"There are no {entity} records to remove.",
                action="delete_proposal",
                mode=GENERAL_CHAT,
                intent="delete",
            )
        detail = f" matching '{hint}'" if hint else ""
        return ChatResult(
            reply=(
                f"I could not find a {entity}{detail}. Give me its title or id."
            ),
            action="delete_proposal",
            mode=GENERAL_CHAT,
            intent="delete",
        )

    ids = [str(row.get("id") or "") for row in matches if row.get("id")]
    labels = [_delete_label(entity, row) for row in matches]
    return _propose_delete(entity, scope, ids, labels)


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


def _matches_competitor(message: str) -> bool:
    return any(
        re.search(pattern, message, re.IGNORECASE) for pattern in COMPETITOR_PATTERNS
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

Also classify the underlying intent from the conversation, not just keywords:
- "greet" for hellos only; "advice" for strategy discussions; "research" for
  scouting new tool ideas in any wording; "audit" for checking our own data
  (including missing meta titles/descriptions AND competitor comparisons);
  "delete" when the owner wants a record removed; "chat" otherwise.
For "delete", set entity to post, tool, message or idea; scope to one, all or
category; and target_hint to the title, id or category mentioned. Use the
prior conversation turns to resolve words like "teno", "sari", "all of them"
or "inhein" - they usually refer to the records just listed.

Return ONLY this JSON, nothing else:
{{"mode": "<one mode>", "intent": "<greet|advice|research|audit|delete|chat>", "entity": "<post|tool|message|idea|empty>", "scope": "<one|all|category>", "target_hint": "<title, id or category, or empty>", "topic": "<short subject>", "target": "<our post or tool to compare, or empty>", "is_greeting": false}}"""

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


def _research_topic(message: str) -> str:
    """The subject of a research request, without the instruction around it.

    "research CSV tools" and "find new tools for devops" are about "CSV tools"
    and "devops", so the scout searches for the subject rather than for the
    instruction.
    """
    original = (message or "").strip()
    text = original

    # The instruction and the channel can sit in any order ("search on web for
    # csv tools", "net se search karo"), so both are peeled off until the
    # wording stops changing.
    for _ in range(3):
        before = text

        # The instruction itself.
        text = re.sub(
            r"^\s*(?:please\s+)?(?:can\s+you\s+)?"
            r"(?:please\s+)?(?:do\s+)?(?:a\s+)?"
            r"(?:web\s*research|research|web\s*search|search|scout|look\s*up|"
            r"find|discover|explore|check|scan|search\s+for|look\s+on)"
            r"\s*",
            "",
            text,
            flags=re.IGNORECASE,
        )

        # "search on web for csv tools", "net se search karo" - the channel and
        # the preposition in front of the subject.
        text = re.sub(
            r"^\s*(?:on\s+web\s+for|on\s+the\s+web\s+for|from\s+the\s+web\s+for|"
            r"on\s+web|from\s+web|net\s+se|web\s+se|online\s+se)\s+",
            "",
            text,
            flags=re.IGNORECASE,
        )

        if text == before:
            break

    # "tools for devops" is about "devops".
    text = re.sub(
        r"^\s*(?:some\s+|any\s+|new\s+|trending\s+|niche\s+|best\s+|good\s+|"
        r"top\s+)?(?:tools?|ideas?|niches?)\s+(?:for|on|in|about|around)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^\s*(?:some\s+|any\s+|new\s+|trending\s+|niche\s+|best\s+|good\s+|top\s+)?"
        r"(?:tools?|ideas?|niches?)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )

    # The politeness and the command around it.
    text = re.sub(
        r"\s*(?:please|now|for\s+me|kar\s?do|kar\s?de|karo|kro|kr\s?do|"
        r"dena|do\s+it|then)\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s*(?:for|on|about|regarding|around|of)\s*$", "", text, flags=re.IGNORECASE)
    text = text.strip(" .,!?:;-")
    return (text or original)[:200]

def _heuristic_intent(message: str) -> IntentDecision:
    """Classify a message without the model. Used only as a fallback."""
    text = (message or "").strip()
    if not text:
        return IntentDecision(mode=GENERAL_CHAT)

    if GREETING_RE.match(text):
        return IntentDecision(
            mode=GENERAL_CHAT,
            is_greeting=True,
            source="heuristic",
            intent="greet",
        )

    def _matches(patterns: tuple[str, ...]) -> bool:
        return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)

    if DELETE_INTENT_RE.search(text):
        scope = "one"
        if CATEGORY_SCOPE_RE.search(text):
            scope = "category"
        elif ALL_SCOPE_RE.search(text):
            scope = "all"
        else:
            entity = _delete_kind(text) or ""
            plural = ENTITY_PLURALS.get(entity, "")
            if plural and re.search(rf"\b{plural}\b", text, re.IGNORECASE):
                scope = "all"
        return IntentDecision(
            mode=SITE_AUDIT,
            topic=text[:200],
            source="heuristic",
            intent="delete",
            entity=_delete_kind(text) or "",
            scope=scope,
            target_hint=_delete_target(text),
        )

    audit_patterns = (
        r"\b(meta|seo|title|description|missing|audit|check|inspect)\b",
        r"\b(kya|check\s*karo|dekh|batao)\b",
    )
    if _matches(audit_patterns) and (
        _matches(OWN_SITE_PATTERNS) or _matches(SITE_AUDIT_PATTERNS)
    ):
        return IntentDecision(
            mode=COMPETITOR_COMPARE if _matches(COMPETITOR_PATTERNS) else SITE_AUDIT,
            topic=text[:200],
            source="heuristic",
            intent="audit",
            target_hint=text[:120],
        )

    if _matches(OWN_SITE_PATTERNS) and not _matches(RESEARCH_PATTERNS):
        return IntentDecision(
            mode=SITE_AUDIT, topic=text[:200], source="heuristic", intent="audit"
        )

    if _matches(RESEARCH_PATTERNS) or _matches(MARKET_DEMAND_PATTERNS):
        return IntentDecision(
            mode=WEB_RESEARCH,
            topic=_research_topic(text),
            source="heuristic",
            intent="research",
        )

    if _matches(COMPETITOR_PATTERNS):
        return IntentDecision(
            mode=COMPETITOR_COMPARE,
            topic=text[:200],
            source="heuristic",
            intent="audit",
        )

    if _matches(SITE_AUDIT_PATTERNS):
        return IntentDecision(
            mode=SITE_AUDIT, topic=text[:200], source="heuristic", intent="audit"
        )

    return IntentDecision(
        mode=GENERAL_CHAT, topic=text[:200], source="heuristic", intent="chat"
    )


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

    intent = str(parsed.get("intent") or "").strip().lower() or "chat"
    entity = str(parsed.get("entity") or "").strip().lower()
    scope = str(parsed.get("scope") or "one").strip().lower()
    return IntentDecision(
        mode=mode,
        topic=topic,
        target=target,
        is_greeting=is_greeting,
        source="model",
        intent=intent if intent in {"greet", "advice", "research", "audit", "delete", "chat"} else "chat",
        entity=entity if entity in {"post", "tool", "message", "idea"} else "",
        scope=scope if scope in {"one", "all", "category"} else "one",
        target_hint=str(parsed.get("target_hint") or "")[:120],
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
            # The deterministic audit is the fallback: it quotes live numbers
            # even when the model is unreachable.
            reply = _answer_audit(message).reply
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
        intent=decision.intent,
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
        intent="audit",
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
        intent="research",
    )


def _answer_audit(message: str) -> ChatResult:
    """Read-only audit of missing SEO metadata across tools and posts."""
    try:
        posts = get_posts_audit()
        tools = get_tools_audit()
    except Exception as exc:  # noqa: BLE001
        log.warning("ultron_audit_failed", error=str(exc))
        return ChatResult(
            reply="I could not read the audit data just now. Check Supabase and retry.",
            action="audit",
            mode=SITE_AUDIT,
            intent="audit",
        )

    missing_posts = [
        line
        for line in posts.get("lines", [])
        if "seo_title: NO" in line or "seo_description: NO" in line
    ]
    tool_missing = list(dict.fromkeys(
        list(tools.get("missing_seo_title", []))
        + list(tools.get("missing_seo_description", []))
    ))

    lines: list[str] = []
    lines.append(f"Blog: {posts.get('total', 0)} posts, {posts.get('published', 0)} published, {posts.get('drafts', 0)} drafts.")
    lines.append(f"Posts missing a custom SEO title or description: {len(missing_posts)}.")
    lines.extend(f"- {line}" for line in missing_posts[:8])
    lines.append(f"Tools missing a custom SEO title or description: {len(tool_missing)}.")
    lines.extend(f"- {slug}" for slug in tool_missing[:12])
    lines.append("Nothing was changed - this is a read-only audit.")

    return ChatResult(
        reply="\n".join(lines),
        action="audit",
        mode=SITE_AUDIT,
        intent="audit",
    )


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _is_own_site_audit(message: str) -> bool:
    """True when a message is about our own dashboard, not the wider market."""
    own_site = any(
        re.search(pattern, message, re.IGNORECASE) for pattern in OWN_SITE_PATTERNS
    )
    research = any(
        re.search(pattern, message, re.IGNORECASE) for pattern in RESEARCH_PATTERNS
    )
    return own_site and not research


def _apply_intent_family(decision: IntentDecision, message: str) -> None:
    """Let the structured intent decide the family of work for this turn.

    The router already understands free-form wording, so the intent it
    returns wins over the coarser mode: a greeting greets, an advice request
    advises, any research wording scouts the web and an audit reads our data.
    """
    if decision.intent == "greet":
        decision.mode = GENERAL_CHAT
        decision.is_greeting = True
        return
    if decision.intent == "advice":
        decision.mode = GENERAL_CHAT
        return
    if decision.intent == "research":
        # A question about our own dashboard is an audit, not a web scout.
        decision.mode = SITE_AUDIT if _is_own_site_audit(message) else WEB_RESEARCH
        return
    if decision.intent == "audit" and decision.mode not in {
        SITE_AUDIT,
        COMPETITOR_COMPARE,
    }:
        decision.mode = SITE_AUDIT


def _remember(
    session_id: str,
    role: str,
    content: str,
    pending_action: dict[str, Any] | None = None,
) -> None:
    """Persist one turn so the next turn can resolve "teno" and "all of them"."""
    metadata: dict[str, Any] = {}
    if pending_action is not None:
        metadata["pending_action"] = pending_action
    try:
        chat_memory.append_turn(
            session_id,
            role,
            content,
            metadata=metadata or None,
        )
    except Exception as exc:  # noqa: BLE001 - memory must never break the chat
        log.warning("ultron_memory_write_failed", error=str(exc))


async def handle_chat(
    message: str,
    mode: str | None = None,
    history: list[dict[str, str]] | None = None,
    session_id: str = "default",
    pending_action: dict[str, Any] | None = None,
) -> ChatResult:
    """Handle one admin chat turn with Ultron."""
    message = (message or "").strip()
    if not message:
        raise ChatEngineError("Write a message first.")

    # The browser cache is the fast path; Supabase is the durable one.
    stored = chat_memory.load_turns(session_id)
    history_messages = _build_history(stored or history)

    # The open removal card can come from the admin UI or from the durable
    # memory. The UI wins, because it knows which card is on screen.
    pending = dict(pending_action or {})
    remembered = chat_memory.load_pending_action(session_id)
    if not pending.get("ids") and remembered.get("ids"):
        pending = remembered

    decision = await _resolve_intent(message, history_messages, mode)

    # Destructive actions are only proposed here; the authenticated admin UI
    # executes them after an explicit Allow, using the current context.
    action = _handle_action(message, history_messages, decision, pending)
    if action is not None:
        _remember(session_id, "user", message)
        # An executed or denied proposal clears the stored card, so a later
        # "all of them" cannot point at records that are already gone.
        stored_pending = (
            {} if action.action == "delete_approved" else action.pending_action
        )
        _remember(session_id, "assistant", action.reply, stored_pending)
        return action

    _apply_intent_family(decision, message)

    log.info(
        "ultron_routed",
        mode=decision.mode,
        intent=decision.intent,
        source=decision.source,
        greeting=decision.is_greeting,
    )

    _remember(session_id, "user", message)

    if decision.intent == "audit" or decision.mode == SITE_AUDIT:
        # Competitor comparison is part of the audit family.
        if _matches_competitor(message) or decision.mode == COMPETITOR_COMPARE:
            result = await _run_competitor_compare(decision, history_messages, message)
        else:
            result = await _answer_grounded(
                decision, history_messages, SITE_AUDIT, message
            )
    elif decision.mode == WEB_RESEARCH:
        result = await _run_web_research(decision, history_messages, message)
    elif decision.mode == COMPETITOR_COMPARE:
        result = await _run_competitor_compare(decision, history_messages, message)
    elif decision.mode == SITE_AUDIT:
        result = await _answer_grounded(decision, history_messages, SITE_AUDIT, message)
    else:
        result = await _answer_grounded(decision, history_messages, GENERAL_CHAT, message)

    _remember(session_id, "assistant", result.reply, result.pending_action)
    return result
