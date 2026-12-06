"""Pydantic response models for the public API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Liveness response."""

    status: str
    version: str
    uptime: float


class ReadyResponse(BaseModel):
    """Readiness response with provider checks."""

    ready: bool
    checks: dict[str, bool]


class ToolIdea(BaseModel):
    """One AI-scouted tool idea waiting for review."""

    id: str
    tool_name: str
    category: str
    why_trending: str
    short_description: str
    estimated_difficulty: str = "Medium"
    search_volume: str = "N/A"
    competition: str = "N/A"
    report_details: dict[str, Any] = Field(default_factory=dict)
    status: str = "new"
    created_at: str | None = None

    model_config = {"extra": "ignore"}


class ResearchResponse(BaseModel):
    """Result of a manual scout run."""

    success: bool
    ideas: list[ToolIdea] = Field(default_factory=list)
    sources_count: int = 0
    queries_run: int = 0
    topic: str | None = None
    detail: str = ""

    model_config = {"extra": "ignore"}


class ChatResponse(BaseModel):
    """Result of one Ultron chat turn."""

    reply: str
    action: str = "chat"
    mode: str = "general_chat"
    topic: str | None = None
    target: str | None = None
    ideas: list[ToolIdea] = Field(default_factory=list)
    research: dict[str, Any] = Field(default_factory=dict)
    context_tool_count: int = 0
    pending_action: dict[str, Any] = Field(default_factory=dict)
    intent: str = "chat"

    model_config = {"extra": "ignore"}


def as_idea(row: dict[str, Any]) -> dict[str, Any]:
    """Normalise a Supabase row for the ToolIdea response model.

    Older rows predate some columns, and the optional ones may be NULL. Every
    field is coerced to the model default so a single sparse row can never
    turn the whole ideas listing into a validation error.
    """
    payload: dict[str, Any] = {}
    for key in ToolIdea.model_fields:
        if key not in row:
            continue
        value = row[key]
        if value is None:
            continue
        if key == "report_details" and not isinstance(value, dict):
            continue
        if key in {"estimated_difficulty", "search_volume", "competition", "status"}:
            value = str(value)
        payload[key] = value
    return payload
