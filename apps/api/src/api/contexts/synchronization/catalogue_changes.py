"""Durable, idempotent catalogue events that are acknowledged by their lease owner."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.synchronization.domain import LeaseLost
from api.db import fetch

type Phase = Literal["refresh", "match", "display", "complete"]
type Trigger = Literal["new_work", "quarter_exit", "identity_change", "metadata_backfill"]


@dataclass(frozen=True, slots=True)
class Change:
    id: UUID
    entity_id: UUID
    phase: Phase
    lease_token: UUID
    attempts: int
    trigger: Trigger
    created_at: datetime


async def new_work(session: AsyncSession, entity_id: UUID) -> None:
    await fetch(
        session,
        """
        INSERT INTO catalogue_change(entity_id,trigger,event_key,phase)
        VALUES (:id,'new_work','created','match')
        ON CONFLICT (entity_id,trigger,event_key) DO NOTHING RETURNING id
        """,
        {"id": entity_id},
    )


async def defer_metadata_backfill(
    session: AsyncSession,
    entity_id: UUID,
    run_id: UUID,
    *,
    ready: bool = False,
) -> bool:
    rows = await fetch(
        session,
        """
        INSERT INTO catalogue_change(entity_id,trigger,event_key,phase,note)
        SELECT e.id,'metadata_backfill',:run,:phase,:note FROM entity e WHERE e.id=:id
        ON CONFLICT (entity_id,trigger,event_key) DO UPDATE SET
            phase=EXCLUDED.phase,note=EXCLUDED.note,available_at=now(),updated_at=now()
        WHERE catalogue_change.phase='complete'
          AND catalogue_change.note='No eligible synopsis evidence'
        RETURNING id
        """,
        {
            "id": entity_id,
            "run": str(run_id),
            "phase": "display" if ready else "match",
            "note": "" if ready else "Awaiting identity decisions",
        },
    )
    return bool(rows)


async def identity_changed(
    session: AsyncSession, entity_ids: list[UUID], *, event_id: UUID
) -> None:
    """Refresh current metadata after the membership transaction commits."""
    await fetch(
        session,
        """
        INSERT INTO catalogue_change(entity_id,trigger,event_key,phase)
        SELECT e.id,'identity_change',:event,'display'
        FROM entity e JOIN work w ON w.entity_id=e.id
        WHERE e.id=ANY(:ids) AND e.lifecycle='active' AND e.visibility='public'
          AND e.audience<>'adult' AND w.work_type IN ('anime','galgame','game')
        ON CONFLICT (entity_id,trigger,event_key) DO NOTHING RETURNING id
        """,
        {"ids": entity_ids, "event": str(event_id)},
    )


async def quarter_exits(
    session: AsyncSession,
    *,
    previous: UUID,
    current: UUID,
    season_key: str,
    start: date,
    end: date,
) -> int:
    rows = await fetch(
        session,
        """
        WITH RECURSIVE previous_work(id) AS (
            SELECT work_id FROM airing_board_entry WHERE board_id=:previous
            UNION
            SELECT work_id FROM anime_profile WHERE premiered_on>=:start AND premiered_on<:end
        ), remaining_work(id) AS (
            SELECT work_id FROM airing_board_entry WHERE board_id=:current
            UNION
            SELECT work_id FROM anime_profile
            WHERE premiered_on<:end AND ended_on>=:end
        ), chain(entity_id,old,depth) AS (
            SELECT id,true,0 FROM previous_work
            UNION ALL
            SELECT id,false,0 FROM remaining_work
            UNION ALL
            SELECT m.target_entity_id,chain.old,chain.depth+1
            FROM chain JOIN entity_identity_membership m
              ON m.source_entity_id=chain.entity_id AND m.is_active
            WHERE chain.depth<32
        ), roots AS (
            SELECT entity_id,bool_and(old) AS exited FROM chain
            WHERE NOT EXISTS (SELECT 1 FROM entity_identity_membership m
                              WHERE m.source_entity_id=chain.entity_id AND m.is_active)
            GROUP BY entity_id
        )
        INSERT INTO catalogue_change(entity_id,trigger,event_key,phase)
        SELECT root.entity_id,'quarter_exit',:season,'refresh'
        FROM roots root JOIN entity e ON e.id=root.entity_id AND e.lifecycle='active'
        JOIN work w ON w.entity_id=e.id AND w.work_type='anime'
        WHERE root.exited
        ON CONFLICT (entity_id,trigger,event_key) DO NOTHING RETURNING id
        """,
        {
            "previous": previous,
            "current": current,
            "season": season_key,
            "start": start,
            "end": end,
        },
    )
    return len(rows)


async def claim(
    session: AsyncSession,
    *,
    phase: Phase | None = None,
    trigger: Trigger | None = None,
    prefer_fresh_display: bool = False,
    prefer_incremental_match: bool = False,
) -> Change | None:
    rows = await fetch(
        session,
        """
        WITH due AS (
            SELECT id FROM catalogue_change
            WHERE phase<>'complete' AND available_at<=now()
              AND (CAST(:phase AS text) IS NULL OR phase=:phase)
              AND (CAST(:trigger AS text) IS NULL OR trigger=:trigger)
              AND (lease_until IS NULL OR lease_until<=now())
            ORDER BY (phase='display') DESC,
                (:incremental AND phase='match' AND trigger<>'metadata_backfill') DESC,
                (trigger='quarter_exit' AND (phase<>'match' OR :incremental)) DESC,
                (:prefer_fresh AND phase='display' AND attempts=0 AND (
                    trigger='new_work' OR (
                        trigger='identity_change' AND created_at>now()-interval '2 hours'
                    )
                )) DESC,
                available_at,id
            LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE catalogue_change change
        SET lease_token=gen_random_uuid(),lease_until=now()+interval '15 minutes',updated_at=now()
        FROM due WHERE change.id=due.id
        RETURNING change.id,change.entity_id,change.phase,change.lease_token,change.attempts,
            change.trigger,change.created_at
        """,
        {
            "phase": phase,
            "trigger": trigger,
            "prefer_fresh": prefer_fresh_display,
            "incremental": prefer_incremental_match,
        },
    )
    return Change(*rows[0]) if rows else None


async def own(session: AsyncSession, change: Change) -> None:
    rows = await fetch(
        session,
        """
        SELECT id FROM catalogue_change
        WHERE id=:id AND lease_token=:token AND lease_until>clock_timestamp()
        FOR UPDATE
        """,
        {"id": change.id, "token": change.lease_token},
    )
    if not rows:
        raise LeaseLost("Catalogue change lease expired.")


async def refresh_progress(session: AsyncSession, change: Change) -> dict[str, str]:
    await own(session, change)
    (row,) = await fetch(
        session, "SELECT refresh_progress FROM catalogue_change WHERE id=:id", {"id": change.id}
    )
    return dict(row.refresh_progress)


async def finish_source_refresh(
    session: AsyncSession, change: Change, *, source: str, note: str = ""
) -> None:
    rows = await fetch(
        session,
        """
        UPDATE catalogue_change
        SET refresh_progress=refresh_progress||jsonb_build_object(
            CAST(:source AS text),CAST(:note AS text)),updated_at=now()
        WHERE id=:id AND phase='refresh' AND lease_token=:token
          AND lease_until>clock_timestamp() RETURNING id
        """,
        {"id": change.id, "token": change.lease_token, "source": source, "note": note},
    )
    if not rows:
        raise LeaseLost("Catalogue refresh lease expired.")


async def finish_phase(
    session: AsyncSession,
    change: Change,
    *,
    following: Phase,
    note: str = "",
    delay: int = 0,
) -> None:
    await own(session, change)
    await fetch(
        session,
        """
        UPDATE catalogue_change SET phase=:phase, note=:note,updated_at=now(),
          attempts=:attempts,available_at=now()+make_interval(secs=>:delay),
          refresh_progress=CASE WHEN :phase='refresh' THEN refresh_progress ELSE '{}'::jsonb END,
          lease_token=NULL,lease_until=NULL
        WHERE id=:id RETURNING id
        """,
        {
            "id": change.id,
            "phase": following,
            "note": note,
            "attempts": change.attempts + 1 if delay else 0,
            "delay": delay,
        },
    )
