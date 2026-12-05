"""Orchestrator — chains all 6 autoblog nodes into a single pipeline run.

Usage:
    python -m app.services.autoblog.orchestrator
    # or via the CLI runner:
    python scripts/run_autoblog.py [--dry-run]
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import structlog

from app.config import settings
from app.services.autoblog.quality_gate import run_quality_gate, auto_repair
from app.services.autoblog.publisher import publish_article
from app.services.autoblog.rag_indexer import run_rag_indexer
from app.services.autoblog.researcher import run_researcher
from app.services.autoblog.visual_architect import run_visual_architect
from app.services.autoblog.writer import generate_article

log = structlog.get_logger(__name__)


class PipelineResult:
    """Outcome of a full pipeline run."""

    def __init__(self) -> None:
        self.tool_slug: str | None = None
        self.stage: str | None = None
        self.score: int | None = None
        self.published: bool = False
        self.error: str | None = None
        self.post_id: str | None = None
        self.webhook_triggered: bool = False


async def run_pipeline(dry_run: bool = False) -> PipelineResult:
    """Execute all 6 nodes in sequence.

    If dry_run=True, generation happens but nothing is written to Supabase
    and no webhook is fired.
    """
    result = PipelineResult()

    # ── Node 1: RAG Indexer ──────────────────────────────────────────
    log.info("pipeline_node_1", node="rag_indexer")
    tool_profile = await run_rag_indexer()
    if tool_profile is None:
        log.info("pipeline_skipped", reason="all tools already have articles")
        result.stage = "rag_indexer"
        result.error = "No uncovered live tool found"
        return result

    result.tool_slug = tool_profile.slug
    log.info("node_1_selected", slug=tool_profile.slug, title=tool_profile.title)

    # ── Node 2: Researcher ───────────────────────────────────────────
    log.info("pipeline_node_2", node="researcher")
    research = await run_researcher(
        tool_slug=tool_profile.slug,
        tool_title=tool_profile.title,
        category=tool_profile.category,
    )

    # Attach profile metadata to the research bundle for the writer.
    research.category = tool_profile.category
    research.inputs = tool_profile.inputs
    research.client_side = tool_profile.client_side
    research.related_tools = tool_profile.related_tools
    research.key_formulas = tool_profile.key_formulas
    research.limits = tool_profile.limits
    research.description = tool_profile.description

    # ── Node 3: Writer ───────────────────────────────────────────────
    log.info("pipeline_node_3", node="writer")
    article = generate_article(research)
    article.category = tool_profile.category

    # ── Node 4: Visual Architect ─────────────────────────────────────
    log.info("pipeline_node_4", node="visual_architect")
    visuals = run_visual_architect(
        content_html=article.content_html,
        tool_title=tool_profile.title,
        category=tool_profile.category,
        article_title=article.title,
        tool_slug=tool_profile.slug,
        inputs=tool_profile.inputs,
        topic=tool_profile.description,
        facts=research.facts,
    )
    article.content_html = visuals.content_html_with_svg
    article.cover_image_url = visuals.cover_image_url
    article.cover_photo_id = visuals.cover_photo_id

    # ── Node 5: Quality Gate ─────────────────────────────────────────
    log.info("pipeline_node_5", node="quality_gate")
    gate = run_quality_gate(article, tool_profile.slug)

    if gate.score < 85:
        log.info("pipeline_node_5_repair", node="quality_gate_repair")
        article = await auto_repair(
            article=article,
            tool_slug=tool_profile.slug,
            gate_result=gate,
            research_bundle=research,
        )
        gate = run_quality_gate(article, tool_profile.slug)
        log.info("pipeline_node_5_after_repair", score=gate.score)

    result.score = gate.score

    # ── Node 6: Publisher ────────────────────────────────────────────
    if dry_run:
        log.info("pipeline_dry_run", reason="skipping Supabase upsert and webhook")
        result.stage = "publisher"
        result.published = False
        result.error = None
        log.info(
            "pipeline_dry_run_complete",
            slug=tool_profile.slug,
            score=gate.score,
        )
        return result

    log.info("pipeline_node_6", node="publisher")
    publish_result = await publish_article(
        article=article,
        tool_slug=tool_profile.slug,
        score=gate.score,
        cover_image_url=visuals.cover_image_url,
    )

    result.published = publish_result.published
    result.post_id = publish_result.post_id
    result.webhook_triggered = publish_result.webhook_triggered
    result.stage = "complete"

    log.info(
        "pipeline_complete",
        slug=tool_profile.slug,
        post_id=publish_result.post_id,
        score=gate.score,
        webhook_triggered=publish_result.webhook_triggered,
    )
    return result


def main(dry_run: bool = False) -> None:
    """Synchronous entry point for CLI and scheduler."""
    try:
        result = asyncio.run(run_pipeline(dry_run=dry_run))
        if result.error:
            print(f"PIPELINE: {result.error}")
            sys.exit(1)
        if result.published:
            print(
                f"PIPELINE: published {result.tool_slug} "
                f"(score={result.score}, post_id={result.post_id})"
            )
        else:
            print(
                f"PIPELINE: dry-run complete for {result.tool_slug} "
                f"(score={result.score})"
            )
    except Exception as exc:  # noqa: BLE001
        log.error("pipeline_failed", error=str(exc))
        print(f"PIPELINE FAILED: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
