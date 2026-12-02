"""Refresh active-quarter anime and continuing works on the airing board."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.synchronization import campaigns, work_items
from api.db import fetch

SUPPORTED_PROVIDER_SLUGS = ("bangumi", "anilist", "mal")
CAMPAIGN_PREFIX = "quarter-refresh:"


@dataclass(frozen=True)
class AiringTarget:
    provider_slug: str
    external_id: str
    work_id: Any


def quarter_bounds(season_key: str) -> tuple[date | None, date | None]:
    year, separator, quarter = season_key.partition("Q")
    if not separator or len(year) != 4 or not year.isascii() or not year.isdigit():
        return None, None
    if quarter not in {"1", "2", "3", "4"} or not 1 <= int(year) < 9999:
        return None, None
    start = date(int(year), (int(quarter) - 1) * 3 + 1, 1)
    end = date(start.year + 1, 1, 1) if start.month == 10 else date(start.year, start.month + 3, 1)
    return start, end


async def board_targets(session: AsyncSession) -> tuple[list[AiringTarget], str | None]:
    boards = await fetch(
        session,
        "SELECT id, season_key, observation_id FROM airing_board WHERE status = 'active' LIMIT 1",
        {},
    )
    if not boards:
        return [], None
    board = boards[0]
    start, end = quarter_bounds(board.season_key)
    rows = await fetch(
        session,
        """
        WITH RECURSIVE seed(id) AS (
            SELECT work_id FROM airing_event WHERE observation_id=:observation
            UNION
            SELECT work_id FROM airing_board_entry WHERE board_id=:board
            UNION
            SELECT work_id FROM anime_profile
            WHERE premiered_on>=CAST(:start AS date) AND premiered_on<CAST(:end AS date)
        ), included(id) AS (
            SELECT id FROM seed
            UNION
            SELECT CASE WHEN m.source_entity_id=included.id THEN m.target_entity_id
                        ELSE m.source_entity_id END
            FROM included JOIN entity_identity_membership m
              ON m.is_active AND included.id IN (m.source_entity_id,m.target_entity_id)
        )
        SELECT p.slug AS provider_slug, r.external_id AS external_id,
               rep.entity_id AS work_id
        FROM included JOIN entity_representation AS rep ON rep.entity_id=included.id
        JOIN provider_record AS r ON r.id = rep.provider_record_id
        JOIN provider_namespace AS ns ON ns.id = r.namespace_id
        JOIN provider AS p ON p.id = ns.provider_id
        JOIN entity e ON e.id=rep.entity_id AND e.lifecycle='active'
        WHERE rep.is_active AND r.status='active' AND p.is_enabled
          AND ((p.slug='bangumi' AND ns.slug='subject')
            OR (p.slug IN ('mal','anilist') AND ns.slug='anime'))
        ORDER BY p.slug,r.external_id,rep.entity_id
        """,
        {"observation": board.observation_id, "board": board.id, "start": start, "end": end},
    )
    seen: set[str] = set()
    targets: list[AiringTarget] = []
    for row in rows:
        key = f"{row.provider_slug}:{row.external_id}"
        if key in seen:
            continue
        seen.add(key)
        targets.append(
            AiringTarget(
                provider_slug=row.provider_slug,
                external_id=row.external_id,
                work_id=row.work_id,
            )
        )
    targets.sort(key=lambda item: (item.provider_slug, item.external_id))
    return targets, board.season_key


async def schedule_refresh(
    session: AsyncSession, *, today: date, batch_size: int
) -> dict[str, UUID]:
    """Freeze a provider's current season targets before handing them to its campaign."""
    from api.worker import board_projection

    unprojected = await fetch(
        session,
        "SELECT b.id FROM airing_board b WHERE b.status='active' "
        "AND NOT EXISTS (SELECT 1 FROM airing_board_entry e WHERE e.board_id=b.id) "
        "AND NOT EXISTS (SELECT 1 FROM airing_event e WHERE e.observation_id=b.observation_id) "
        "LIMIT 1",
        {},
    )
    if unprojected:
        await board_projection.rebuild(session, now=datetime.combine(today, time.min, tzinfo=UTC))
    targets, season = await board_targets(session)
    if season is None:
        return {}
    prefix = f"{CAMPAIGN_PREFIX}{season}:"
    key = prefix + today.isoformat()
    await fetch(
        session,
        """
        UPDATE sync_campaign SET status='cancelled',finished_at=now(),updated_at=now(),
            next_run_at=NULL,lease_owner='',lease_expires_at=NULL
        WHERE idempotency_key LIKE :all_seasons AND idempotency_key NOT LIKE :active_season
          AND status=ANY(CAST(:statuses AS text[])) RETURNING id
        """,
        {
            "all_seasons": CAMPAIGN_PREFIX + "%",
            "active_season": prefix + "%",
            "statuses": ["queued", "discovering", "fetching"],
        },
    )
    due = {}
    for provider in SUPPORTED_PROVIDER_SLUGS:
        identifiers = [target.external_id for target in targets if target.provider_slug == provider]
        if not identifiers:
            continue
        await fetch(
            session,
            "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
            {"key": CAMPAIGN_PREFIX + provider},
        )
        rows = await fetch(
            session,
            """
            SELECT c.id,c.status,c.idempotency_key,
                (c.lease_expires_at IS NULL OR c.lease_expires_at<=now())
                AND coalesce(c.next_run_at,c.updated_at)<=now()-interval '5 minutes' AS due
            FROM sync_campaign c JOIN provider p ON p.slug=c.provider_slug
            WHERE c.provider_slug=:provider AND c.idempotency_key LIKE :prefix
              AND p.is_enabled AND p.storage_policy<>'forbidden'
            ORDER BY c.created_at DESC,c.id DESC LIMIT 1
            """,
            {"provider": provider, "prefix": prefix + "%"},
        )
        if rows:
            latest = rows[0]
            if latest.status == "paused":
                continue
            if latest.status not in {"completed", "failed", "cancelled"}:
                if latest.due:
                    due[provider] = latest.id
                continue
            if latest.idempotency_key == key:
                continue
        allowed = await fetch(
            session,
            "SELECT 1 FROM provider WHERE slug=:slug AND is_enabled "
            "AND storage_policy<>'forbidden'",
            {"slug": provider},
        )
        if not allowed:
            continue
        campaign = await campaigns.create_campaign(
            session,
            provider=provider,
            campaign_type="incremental",
            ai_mode="off",
            idempotency_key=key,
            parameters={
                "airing_refresh": True,
                "fetch_batch_size": batch_size,
                "step_budget_seconds": 90,
            },
        )
        if await campaigns.transition(session, campaign, "queued", "discovering"):
            await work_items.enqueue_page(session, campaign, 0, identifiers)
            await campaigns.transition(session, campaign, "discovering", "fetching")
            due[provider] = campaign
    return due
