"""Repair Bangumi anime counts from the current stored source revision."""

import argparse
import asyncio
import json
from collections import Counter
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import fetch
from api.worker.session import session_scope
from api.worker.subject_import import MAPPER, project_subject

REPAIRABLE = """
FROM provider_record record
JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='subject'
JOIN provider p ON p.id=ns.provider_id AND p.slug='bangumi' AND p.is_enabled
  AND p.storage_policy<>'forbidden'
JOIN entity_representation rep ON rep.provider_record_id=record.id AND rep.is_active
JOIN work ON work.entity_id=rep.entity_id AND work.work_type='anime'
JOIN anime_profile profile ON profile.work_id=work.entity_id
JOIN provider_current_observation pointer ON pointer.provider_record_id=record.id
  AND pointer.schema_name='index.work' AND pointer.mapper=:mapper
JOIN provider_observation observation ON observation.id=pointer.observation_id
JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id AND mapping.status='succeeded'
JOIN provider_revision revision ON revision.id=record.latest_revision_id
  AND revision.id=mapping.revision_id
WHERE record.status='active'
  AND jsonb_typeof(revision.payload->'eps')='number'
  AND revision.payload->>'eps' ~ '^[1-9][0-9]*$'
  AND revision.payload->>'total_episodes'=profile.episode_count::text
  AND revision.payload->>'eps'<>profile.episode_count::text
"""


async def reproject(session: AsyncSession, *, record_id: UUID, revision_id: UUID) -> bool:
    """Lock before rechecking the selected revision and projection."""
    await fetch(
        session, "SELECT id FROM provider_record WHERE id=:id FOR UPDATE", {"id": record_id}
    )
    rows = await fetch(
        session,
        "SELECT revision.payload,observation.observed_at "
        + REPAIRABLE
        + " AND record.id=:record AND revision.id=:revision",
        {"mapper": MAPPER, "record": record_id, "revision": revision_id},
    )
    if not rows:
        return False
    (row,) = rows
    await project_subject(session, record_id, row.payload, observed_at=row.observed_at)
    return True


async def run(*, apply: bool, limit: int | None) -> None:
    async with session_scope() as session:
        rows = await fetch(
            session,
            "SELECT record.id,revision.id AS revision_id "
            + REPAIRABLE
            + " ORDER BY record.id LIMIT :limit",
            {"mapper": MAPPER, "limit": limit},
        )
    print(json.dumps({"selected": len(rows), "apply": apply}), flush=True)
    if not apply:
        return

    async def repair(record_id: UUID, revision_id: UUID) -> str:
        try:
            async with session_scope() as session:
                await session.execute(text("SET LOCAL lock_timeout='5s'"))
                changed = await reproject(session, record_id=record_id, revision_id=revision_id)
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) not in {"55P03", "40P01", "40001"}:
                raise
            return "retry_later"
        return "reprojected" if changed else "changed_since_selection"

    counts: Counter[str] = Counter()
    for start in range(0, len(rows), 4):
        counts.update(
            await asyncio.gather(
                *(repair(item.id, item.revision_id) for item in rows[start : start + 4])
            )
        )
        if (start + 4) % 100 == 0:
            print(json.dumps({"status": "running", **counts}), flush=True)
    print(json.dumps({"status": "complete", **counts}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    asyncio.run(run(apply=args.apply, limit=args.limit))
