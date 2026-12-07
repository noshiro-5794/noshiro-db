"""Schedule catalogue acquisition and reconcile identities backed by source facts."""

import logging
from collections import Counter
from datetime import date
from typing import Any
from uuid import UUID

from celery import shared_task
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.matching import catalogue_reconciliation
from api.contexts.matching.episode_reconciliation import reconcile as reconcile_episodes
from api.contexts.synchronization import campaigns
from api.db import fetch
from api.shared.dispatch import SYNC_TASK, publish
from api.worker import episode_evidence
from api.worker.frontier import highest_stored_id
from api.worker.runtime import run
from api.worker.season_sources import local_today
from api.worker.session import session_scope

logger = logging.getLogger(__name__)
CAMPAIGN_PREFIX = "catalogue-id-delta:"
# Revisit recent IDs for late provider imports without rereading the entire catalogue.
OVERLAP = {"anilist": 256, "mal": 64}


async def due_campaign(session: AsyncSession, provider: str, today: date) -> UUID | None:
    await fetch(
        session,
        "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
        {"key": f"{CAMPAIGN_PREFIX}{provider}"},
    )
    rows = await fetch(
        session,
        """
        SELECT id,idempotency_key,status,
          (lease_expires_at IS NULL OR lease_expires_at<=now())
          AND coalesce(next_run_at,updated_at)<=now()-interval '5 minutes' AS due
        FROM sync_campaign
        WHERE provider_slug=:provider AND campaign_type='incremental'
          AND idempotency_key LIKE :prefix
        ORDER BY created_at DESC,id DESC LIMIT 1
        """,
        {"provider": provider, "prefix": CAMPAIGN_PREFIX + "%"},
    )
    key = f"{CAMPAIGN_PREFIX}{today.isoformat()}"
    if rows:
        latest = rows[0]
        if latest.status not in {"completed", "cancelled", "paused"}:
            return UUID(str(latest.id)) if latest.due else None
        if latest.status == "paused" or latest.idempotency_key == key:
            return None

    completed = await fetch(
        session,
        """
        SELECT parameters->>'watermark' AS watermark
        FROM sync_campaign
        WHERE provider_slug=:provider AND campaign_type='incremental'
          AND idempotency_key LIKE :prefix AND status='completed' AND failed_items=0
          AND NOT coalesce(CAST(quality_report->>'discovery_truncated' AS boolean),false)
        ORDER BY finished_at DESC NULLS LAST,id DESC LIMIT 1
        """,
        {"provider": provider, "prefix": CAMPAIGN_PREFIX + "%"},
    )
    if completed and completed[0].watermark is not None:
        ceiling = int(completed[0].watermark)
    else:
        ceiling = await highest_stored_id(session, provider_slug=provider, namespace_slug="anime")
        if not ceiling:
            # The scheduled delta starts from an installed catalogue. Full imports use a campaign.
            return None
    return await campaigns.create_campaign(
        session,
        provider=provider,
        campaign_type="incremental",
        ai_mode="off",
        idempotency_key=key,
        parameters={
            "discovery_mode": "provider_id",
            "watermark": str(max(0, ceiling - OVERLAP[provider])),
            "page_size": 50,
            "discovery_pages_per_step": 4,
            "fetch_batch_size": 20,
        },
    )


async def schedule() -> dict[str, str]:
    today = local_today()
    tasks: dict[str, str] = {}
    for provider in OVERLAP:
        async with session_scope() as session:
            rows = await fetch(
                session,
                "SELECT id FROM provider WHERE slug=:slug AND is_enabled",
                {"slug": provider},
            )
            identifier = await due_campaign(session, provider, today) if rows else None
        if identifier is not None:
            task = publish(SYNC_TASK, {"campaign_id": str(identifier)}, queue="sync")
            if task is not None:
                tasks[provider] = str(identifier)
    for provider in episode_evidence.PROVIDERS:
        async with session_scope() as session:
            identifier = await episode_evidence.due_campaign(session, provider, today)
        if identifier is not None:
            task = publish(SYNC_TASK, {"campaign_id": str(identifier)}, queue="sync")
            if task is not None:
                tasks[f"episode-evidence:{provider}"] = str(identifier)
    return tasks


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.catalogue.schedule_source_deltas_task",
    queue="sync",
)
def schedule_source_deltas_task() -> dict[str, Any]:
    return {"scheduled": run(schedule())}


async def reconcile_signatures(*, apply: bool) -> dict[str, Any]:
    async with session_scope() as session:
        pairs = await catalogue_reconciliation.discover(session, saved_only=False)
        waiting = await fetch(
            session,
            "SELECT DISTINCT entity_id FROM catalogue_change WHERE phase='match'",
            {},
        )
    pending_works = {row.entity_id for row in waiting}
    pairs.sort(key=lambda row: pending_works.isdisjoint((row.left_id, row.right_id)))
    results: Counter[str] = Counter()
    if apply:
        for checked, pair in enumerate(pairs, 1):
            try:
                async with session_scope() as session:
                    await session.execute(text("SET LOCAL lock_timeout='5s'"))
                    outcome = await catalogue_reconciliation.apply_match(session, pair)
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) not in {"55P03", "40P01", "40001"}:
                    raise
                outcome = "retry_later"
            results[outcome] += 1
            if checked % 100 == 0:
                logger.info("Checked %s source signatures: %s", checked, dict(results))
    async with session_scope() as session:
        episodes = await reconcile_episodes(session, apply=apply)
    return {"candidates": len(pairs), "results": dict(results), "episode_coverage": episodes}


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.catalogue.reconcile_source_signatures_task",
    queue="sync",
    soft_time_limit=3300,
    time_limit=3600,
)
def reconcile_source_signatures_task(*, apply: bool = True) -> dict[str, Any]:
    result: dict[str, Any] = run(reconcile_signatures(apply=apply))
    return result
