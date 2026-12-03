"""Research-scout and autoblog pipeline trigger endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.api.models.requests import ResearchRequest
from app.api.models.responses import ResearchResponse
from app.pipelines.research_scout import ResearchScoutError, run_research_scout
from app.services.autoblog.orchestrator import run_pipeline

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


@router.post("/research", response_model=ResearchResponse)
async def research(payload: ResearchRequest | None = None) -> ResearchResponse:
    """Scout the web and store fresh tool ideas for admin review."""
    try:
        result = await run_research_scout(payload.topic if payload else None)
    except ResearchScoutError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ResearchResponse(
        success=True,
        ideas=result.ideas,
        sources_count=result.sources_count,
        queries_run=result.queries_run,
        topic=result.topic,
    )


@router.post("/autoblog/run")
async def run_autoblog() -> dict:
    """Manually trigger the full 6-node autoblog RAG pipeline from admin."""
    try:
        result = await run_pipeline(dry_run=False)
        return {
            "success": True,
            "tool_slug": result.tool_slug,
            "stage": result.stage,
            "score": result.score,
            "published": result.published,
            "post_id": result.post_id,
            "webhook_triggered": result.webhook_triggered,
            "error": result.error,
        }
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Autoblog pipeline failed: {exc}") from exc


@router.post("/autoblog/dry-run")
async def run_autoblog_dry_run() -> dict:
    """Run the autoblog pipeline in dry-run mode (no DB writes, no webhook)."""
    try:
        result = await run_pipeline(dry_run=True)
        return {
            "success": True,
            "tool_slug": result.tool_slug,
            "stage": result.stage,
            "score": result.score,
            "published": False,
            "post_id": None,
            "webhook_triggered": False,
            "error": result.error,
        }
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Autoblog dry-run failed: {exc}") from exc
