"""Cron jobs for the research scout. No build/QA/translation jobs exist."""

from __future__ import annotations

from datetime import timezone

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import settings
from app.pipelines.research_scout import next_topic, run_research_scout
from app.services import chat_memory

log = structlog.get_logger(__name__)

scheduler = AsyncIOScheduler(timezone=timezone.utc)


async def daily_research() -> None:
    """Run the scout once and keep the scheduler alive on failure."""
    # No fixed topic: the scout rotates through the underserved categories so
    # each day looks at a different corner of the catalogue.
    topic = next_topic()
    log.info("cron_research_scout_started", topic=topic)
    try:
        result = await run_research_scout(topic)
        log.info(
            "cron_research_scout_finished",
            ideas=len(result.ideas),
            sources=result.sources_count,
        )
    except Exception as exc:  # noqa: BLE001 - scheduler must not die
        log.error("cron_research_scout_failed", error=str(exc))


async def purge_chat_memory() -> None:
    """Drop the Ultron chat turns that fell out of the 24-hour window."""
    try:
        chat_memory.purge_expired()
    except Exception as exc:  # noqa: BLE001 - the scheduler must not die
        log.error("cron_chat_memory_purge_failed", error=str(exc))


def start_scheduler() -> None:
    """Start the scheduler and register the daily 03:00 UTC job."""
    if not settings.cron_research_enabled:
        log.info("cron_research_scout_disabled")
        return
    try:
        trigger = CronTrigger.from_crontab(
            settings.cron_research_schedule, timezone=timezone.utc
        )
    except Exception:  # noqa: BLE001 - fall back to the documented default
        log.warning(
            "invalid_cron_schedule",
            value=settings.cron_research_schedule,
            fallback="0 3 * * *",
        )
        trigger = CronTrigger(hour=3, minute=0, timezone=timezone.utc)

    scheduler.add_job(
        daily_research,
        trigger=trigger,
        id="cron:research_scout",
        replace_existing=True,
    )

    # The chat memory is only useful for 24 hours, so the expired turns are
    # dropped once a day.
    scheduler.add_job(
        purge_chat_memory,
        trigger=CronTrigger(hour=4, minute=30, timezone=timezone.utc),
        id="cron:chat_memory_purge",
        replace_existing=True,
    )

    if not scheduler.running:
        scheduler.start()
    log.info("cron_research_scout_installed", schedule=settings.cron_research_schedule)


def stop_scheduler() -> None:
    """Stop the scheduler during application shutdown."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        log.info("cron_scheduler_stopped")
