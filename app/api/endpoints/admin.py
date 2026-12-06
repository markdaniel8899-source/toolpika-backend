"""Admin endpoints for reviewing scouted tool ideas."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.models.requests import (
    ChatRequest,
    IdeaDelete,
    IdeaStatusUpdate,
    PostCoverDelete,
)
from app.api.models.responses import ChatResponse, ToolIdea, as_idea
from app.config import settings
from app.pipelines.chat_engine import ChatEngineError, handle_chat
from app.pipelines.research_scout import ResearchScoutError
from app.services import supabase_client
from app.services.llm import provider_chain
from app.services.r2 import delete_blog_cover
from app.services.tool_registry import load_registry_tools

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/status")
async def status() -> dict[str, Any]:
    """Report backend connectivity so the admin dashboard can show a banner."""
    providers = {provider["name"]: bool(provider["api_key"].strip()) for provider in provider_chain()}
    tavily = bool(
        (settings.researcher_tavily_api_key or settings.tavily_api_key or "").strip()
    )
    supabase_ok = bool(settings.supabase_url and settings.supabase_service_role_key)
    return {
        "ok": supabase_ok and tavily and any(providers.values()),
        "supabase": supabase_ok,
        "tavily": tavily,
        "providers": providers,
        "registry_tools": len(load_registry_tools()),
    }


@router.post("/chat", response_model=ChatResponse)
async def chat(payload: ChatRequest) -> ChatResponse:
    """Chat with Ultron; the model routes the turn and may trigger the scout."""
    history = [item.model_dump() for item in payload.history]
    try:
        result = await handle_chat(
            payload.message,
            payload.mode,
            history,
            payload.session_id,
            payload.pending_action,
        )
    except (ChatEngineError, ResearchScoutError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ChatResponse(
        reply=result.reply,
        action=result.action,
        mode=result.mode,
        topic=result.topic,
        target=result.target,
        ideas=result.ideas,
        research=result.research,
        context_tool_count=result.context_tool_count,
        pending_action=result.pending_action,
        intent=result.intent,
    )


@router.get("/ideas", response_model=list[ToolIdea])
async def list_ideas() -> list[dict[str, Any]]:
    """Return all ideas, newest first."""
    try:
        rows = supabase_client.select("tool_ideas", "*")
    except Exception as exc:  # noqa: BLE001 - surface a clean API error
        raise HTTPException(status_code=502, detail=f"Could not load ideas: {exc}") from exc
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return [as_idea(row) for row in rows]


@router.patch("/ideas/{idea_id}", response_model=ToolIdea)
async def update_idea(idea_id: str, payload: IdeaStatusUpdate) -> dict[str, Any]:
    """Update the review status of one idea."""
    try:
        updated = supabase_client.update(
            "tool_ideas", {"status": payload.status}, {"id": idea_id}
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not update idea: {exc}") from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Idea not found.")
    return as_idea(updated[0])


@router.delete("/ideas", response_model=list[ToolIdea])
async def delete_ideas(payload: IdeaDelete) -> list[dict[str, Any]]:
    """Permanently remove ideas from the inbox, newest first."""
    try:
        deleted = supabase_client.delete_in("tool_ideas", "id", payload.ids)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not delete ideas: {exc}") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="No ideas were removed.")
    deleted.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return [as_idea(row) for row in deleted]


@router.delete("/ideas/{idea_id}")
async def delete_idea(idea_id: str) -> dict[str, Any]:
    """Permanently remove one idea from the inbox."""
    try:
        deleted = supabase_client.delete("tool_ideas", {"id": idea_id})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not delete idea: {exc}") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Idea not found.")
    return {"ok": True, "id": idea_id}


@router.delete("/posts/cover")
async def delete_post_cover(payload: PostCoverDelete) -> dict[str, Any]:
    """Remove the stored cover image of a blog post.

    The admin dashboard calls this after a post was deleted, so the object
    store does not keep an orphan image behind.
    """
    slug = payload.slug.strip()
    if not slug or "/" in slug or ".." in slug:
        raise HTTPException(status_code=400, detail="Invalid post slug.")
    removed = delete_blog_cover(slug)
    return {"ok": True, "slug": slug, "removed": removed}