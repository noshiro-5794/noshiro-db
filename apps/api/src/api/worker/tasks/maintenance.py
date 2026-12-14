"""Worker heartbeat, stale lease recovery, and incremental sync cleanup."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

from celery import shared_task
from sqlalchemy import text

from api.contexts.matching.episode_coverage import reconcile_dated_releases
from api.contexts.matching.episode_sequences import reconcile_sequences
from api.contexts.matching.episode_spans import reconcile_spans
from api.db import fetch
from api.shared.inference import close_replaced_catalogue_runs
from api.worker import jobs
from api.worker.runtime import run
from api.worker.session import session_scope
from api.worker.source_fetches import fetch_archived

logger = logging.getLogger(__name__)


async def _scan_stale_sync_jobs() -> dict[str, int]:
    async with session_scope() as session:
        stale = await jobs.stale_running_jobs(session)
        for row in stale:
            await jobs.mark_failed(
                session,
                job_id=row.id,
                error=(
                    f"Lease expired while running (attempt={row.attempt}, "
                    f"lease_owner={row.lease_owner or ''}, "
                    f"celery_task_id={row.celery_task_id or ''})."
                ),
                current_label="Lease expired",
            )
        recovered = await close_replaced_catalogue_runs(session)
    return {"stale_jobs": len(stale), "superseded_attempts": recovered}


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.maintenance.scan_stale_sync_jobs", queue="realtime"
)
def scan_stale_sync_jobs() -> dict[str, int]:
    result: dict[str, int] = run(_scan_stale_sync_jobs())
    return result


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.maintenance.worker_heartbeat", queue="realtime"
)
def worker_heartbeat() -> dict[str, str | bool]:
    """Publish the beat heartbeat where the API's health page looks for it."""
    from redis import Redis

    now = datetime.now(UTC)
    url = os.environ.get("REDIS_CACHE_URL") or os.environ.get("CELERY_BROKER_URL", "")
    if not url:
        return {"heartbeat_at": now.isoformat(), "published": False}
    Redis.from_url(url).set("noshiro:beat:heartbeat", now.isoformat(), ex=180)
    return {"heartbeat_at": now.isoformat(), "published": True}


async def _scan_stale_sync_states(threshold_seconds: int) -> dict[str, int]:
    from datetime import timedelta

    cutoff = datetime.now(UTC) - timedelta(seconds=max(60, threshold_seconds))
    async with session_scope() as session:
        stale = await fetch(
            session,
            "SELECT DISTINCT task_name FROM sync_state WHERE shard = 'main'"
            " AND status = 'running' AND updated_at < :cutoff",
            {"cutoff": cutoff},
        )
        unlocked = 0
        for row in stale:
            changed = await fetch(
                session,
                "UPDATE sync_state SET status = 'failed', fail_count = fail_count + 1,"
                " updated_at = now() WHERE task_name = :name AND shard = 'main'"
                " AND status = 'running' AND updated_at < :cutoff RETURNING id",
                {"name": row.task_name, "cutoff": cutoff},
            )
            if changed:
                unlocked += 1
                logger.warning("Stale incremental sync state unlocked: %s", row.task_name)
    return {"stale_states": unlocked}


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.maintenance.scan_stale_sync_states", queue="realtime"
)
def scan_stale_sync_states() -> dict[str, int]:
    threshold = int(os.environ.get("SYNC_STALE_STATE_SECONDS", "5400"))
    result: dict[str, int] = run(_scan_stale_sync_states(threshold))
    return result


async def _refresh_popularity() -> dict[str, int]:
    from api.worker import catalogue

    async with session_scope() as session:
        scored = await catalogue.refresh(session, now=datetime.now(UTC))
    return {"scored": scored}


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.index.tasks.popularity.refresh_popularity_task", queue="realtime"
)
def refresh_popularity_task() -> dict[str, int]:
    result: dict[str, int] = run(_refresh_popularity())
    return result


async def _import_mal_media(mal_id: int, job_id: str | None, lease_owner: str) -> dict[str, Any]:
    from api.integrations.providers.mal import MALClient
    from api.worker import mal_import
    from api.worker.importing import import_record

    async def fetch_payload(forbidden: bool) -> dict[str, Any]:
        if not isinstance(mal_id, int) or isinstance(mal_id, bool) or mal_id <= 0:
            raise ValueError("MAL anime ids must be positive integers.")
        client = MALClient()
        client.forbid_storage(forbidden=forbidden)
        try:
            return await fetch_archived(session_scope, client.fetch_anime, mal_id)
        finally:
            client.close()

    return await import_record(
        provider="mal",
        label="MAL",
        external_id=mal_id,
        job_id=job_id,
        lease_owner=lease_owner,
        fetch_payload=fetch_payload,
        project=mal_import.import_anime,
    )


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.mal.import_mal_media_task",
    queue="sync",
    soft_time_limit=900,
    time_limit=960,
)
def import_mal_media_task(mal_id: int, *, job_id: str | None = None) -> dict[str, Any]:
    from celery import current_task

    lease_owner = f"celery:{current_task.request.id}"
    result: dict[str, Any] = run(_import_mal_media(mal_id, job_id, lease_owner))
    return result


async def _reconcile_official_mal_links(limit: int | None) -> dict[str, int]:
    from api.worker import mal_identity

    async with session_scope() as session:
        result = await mal_identity.bind(session, create=True, apply=True, limit=limit)
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await session.execute(text("SET LOCAL lock_timeout='5s'"))
        await session.execute(text("SET LOCAL statement_timeout='45s'"))
        partitions = await reconcile_dated_releases(session)
    result.update({f"episode_coverage_{outcome}": count for outcome, count in partitions.items()})
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await session.execute(text("SET LOCAL lock_timeout='5s'"))
        await session.execute(text("SET LOCAL statement_timeout='45s'"))
        sequences = await reconcile_sequences(session)
    result.update({f"episode_sequence_{outcome}": count for outcome, count in sequences.items()})
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await session.execute(text("SET LOCAL lock_timeout='5s'"))
        await session.execute(text("SET LOCAL statement_timeout='45s'"))
        spans = await reconcile_spans(session)
    result.update({f"episode_span_{outcome}": count for outcome, count in spans.items()})
    return result


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.season.reconcile_official_mal_links_task", queue="sync"
)
def reconcile_official_mal_links_task(limit: int | None = None) -> dict[str, int]:
    """Bind MAL works to their AniList twin through the official id."""
    batch = (
        limit
        if limit is not None
        else int(os.environ.get("MAL_IDENTITY_RECONCILE_BATCH_SIZE", "2000"))
    )
    result: dict[str, int] = run(_reconcile_official_mal_links(max(1, batch)))
    return result


async def _refresh_bangumi_subjects(limit: int) -> dict[str, Any]:
    from api.integrations.providers.bangumi import BangumiClient
    from api.worker import subject_refresh

    async with session_scope() as session:
        policy = await fetch(
            session, "SELECT storage_policy FROM provider WHERE slug='bangumi'", {}
        )
        client = BangumiClient()
        client.forbid_storage(forbidden=bool(policy and policy[0].storage_policy == "forbidden"))
        try:
            return await subject_refresh.refresh(session, client, limit=limit, scope=session_scope)
        finally:
            client.close()


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.refresh.refresh_bangumi_subjects_task",
    queue="sync",
    soft_time_limit=5400,
    time_limit=5700,
)
def refresh_bangumi_subjects_task(limit: int | None = None) -> dict[str, Any]:
    """Re-fetch known Bangumi subjects, legacy rows first."""
    batch = (
        limit
        if limit is not None
        else int(os.environ.get("BANGUMI_SUBJECT_REFRESH_BATCH_SIZE", "500"))
    )
    result: dict[str, Any] = run(_refresh_bangumi_subjects(max(1, batch)))
    return result


async def _import_anilist_media(
    anilist_id: int, job_id: str | None, lease_owner: str
) -> dict[str, Any]:
    from api.integrations.providers.anilist import AniListClient
    from api.worker import anilist_import
    from api.worker.importing import import_record

    async def fetch_payload(forbidden: bool) -> dict[str, Any]:
        if not isinstance(anilist_id, int) or isinstance(anilist_id, bool) or anilist_id <= 0:
            raise ValueError("AniList media IDs must be positive integers.")
        client = AniListClient()
        client.forbid_storage(forbidden=forbidden)
        try:
            return await fetch_archived(session_scope, client.fetch_media, anilist_id)
        finally:
            client.close()

    return await import_record(
        provider="anilist",
        label="AniList",
        external_id=anilist_id,
        job_id=job_id,
        lease_owner=lease_owner,
        fetch_payload=fetch_payload,
        project=anilist_import.import_media,
    )


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.anilist.import_anilist_media_task",
    queue="sync",
    soft_time_limit=900,
    time_limit=960,
)
def import_anilist_media_task(anilist_id: int, *, job_id: str | None = None) -> dict[str, Any]:
    """Import one AniList media by id, under the name the dispatcher publishes."""
    from celery import current_task

    lease_owner = f"celery:{current_task.request.id}"
    result: dict[str, Any] = run(_import_anilist_media(anilist_id, job_id, lease_owner))
    return result


async def _run_airing_daily(
    batch_size: int | None, job_id: str | None, lease_owner: str
) -> dict[str, Any]:
    from api.shared.dispatch import SYNC_TASK, publish
    from api.worker.airing_daily import schedule_refresh
    from api.worker.season_sources import local_today

    async with session_scope() as session:
        if job_id and not await jobs.claim(
            session, job_id=job_id, lease_owner=lease_owner, lease_seconds=2100
        ):
            return {"skipped": True, "reason": "job already claimed"}
        await jobs.mark_running(
            session,
            job_id=job_id,
            total_count=0,
            current_label="Scheduling daily airing refreshes",
            lease_owner=lease_owner,
        )
    try:
        async with session_scope() as session:
            due = await schedule_refresh(
                session,
                today=local_today(),
                batch_size=max(
                    1, batch_size or int(os.environ.get("AIRING_DAILY_BATCH_SIZE", "8"))
                ),
            )
        scheduled = {}
        for provider, campaign in due.items():
            if publish(SYNC_TASK, {"campaign_id": str(campaign)}, queue="sync") is not None:
                scheduled[provider] = str(campaign)
        result = {"scheduled": scheduled}
        async with session_scope() as session:
            await jobs.mark_succeeded(
                session, job_id=job_id, result=result, lease_owner=lease_owner
            )
        return result
    except Exception as error:
        async with session_scope() as session:
            await jobs.mark_failed(session, job_id=job_id, error=error, lease_owner=lease_owner)
        raise


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.sync.tasks.airing.run_airing_daily_task",
    queue="sync",
    soft_time_limit=1800,
    time_limit=2100,
)
def run_airing_daily_task(
    batch_size: int | None = None, job_id: str | None = None
) -> dict[str, Any]:
    """Dispatch durable quarter refresh campaigns for the active board."""
    from celery import current_task

    lease_owner = f"celery:{current_task.request.id}"
    result: dict[str, Any] = run(_run_airing_daily(batch_size, job_id, lease_owner))
    return result
