"""Pydantic request models for the public API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ResearchRequest(BaseModel):
    """Optional topic focus for a manual scout run."""

    topic: str | None = Field(default=None, max_length=200)


class IdeaStatusUpdate(BaseModel):
    """Admin decision on a scouted tool idea."""

    status: Literal["new", "reviewed", "rejected", "building"]


class IdeaDelete(BaseModel):
    """One or more scouted ideas to remove from the inbox."""

    ids: list[str] = Field(min_length=1, max_length=15)


class PostCoverDelete(BaseModel):
    """The blog post whose stored cover image should be removed."""

    slug: str = Field(min_length=1, max_length=200)


class ChatMessage(BaseModel):
    """One prior turn sent by the admin UI for conversational context."""

    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ChatRequest(BaseModel):
    """One Ultron chat turn.

    ``mode`` is optional: when it is omitted (or ``"chat"``) Ultron routes the
    message itself. It can be sent to force a mode, which the admin UI does
    when it already knows what the owner asked for.
    """

    message: str = Field(min_length=1, max_length=4000)
    mode: (
        Literal[
            "chat",
            "research",
            "general_chat",
            "site_audit",
            "competitor_compare",
            "web_research",
        ]
        | None
    ) = None
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)
    session_id: str = Field(default="default", max_length=100)
    # The removal card the admin currently has open. It lets a follow-up like
    # "teno ko remove ker do" resolve the records that were just listed, even
    # when the database memory is not available yet.
    pending_action: dict[str, Any] | None = None
