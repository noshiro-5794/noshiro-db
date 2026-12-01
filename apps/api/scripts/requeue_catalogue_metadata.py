"""Recover deferred catalogue publications from the scanned part of a backfill."""

import argparse
import asyncio
import json
from collections import Counter
from uuid import UUID

from sqlalchemy import text

from api.contexts.identity.resolution import resolve
from api.contexts.presentation.catalogue_refresh import LANGUAGES, published_synopsis_locales
from api.contexts.presentation.metadata_harness import evidence, ready_for_automatic_generation
from api.contexts.synchronization.catalogue_changes import defer_metadata_backfill
from api.db import fetch
from api.worker.session import session_scope

SCANNED = """
WITH selected AS (
    SELECT metadata->'works' AS works,(checkpoint->>'cursor')::integer AS cursor
    FROM agent_run WHERE id=:run AND idempotency_scope='catalogue_synopses'
), attempts AS MATERIALIZED (
    SELECT step.input->>'entity_id' AS work,
           bool_or(ai.error LIKE 'EvidenceChanged:%') AS evidence_changed,
           bool_or(ai.status='failed' AND (ai.error LIKE 'MetadataRejected:%'
             OR ai.error LIKE 'ValueError: description %'
             OR ai.error='ValueError: No synopsis was generated from the available evidence.'))
             AS validation_failed
    FROM agent_step step LEFT JOIN ai_run ai ON ai.agent_step_id=step.id
    WHERE step.run_id=:run AND step.skill_name='metadata_draft'
    GROUP BY 1
)
SELECT work.id::uuid AS id FROM selected
CROSS JOIN LATERAL jsonb_array_elements_text(selected.works) WITH ORDINALITY work(id,position)
LEFT JOIN attempts ON attempts.work=work.id
WHERE work.position<=selected.cursor
  AND (attempts.work IS NULL OR attempts.evidence_changed OR attempts.validation_failed)
ORDER BY work.position
"""


async def recover(run_id: UUID, *, apply: bool) -> dict[str, int]:
    counts: Counter[str] = Counter()
    queue: list[tuple[UUID, bool]] = []
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='45s'"))
        covered = await published_synopsis_locales(session)
        existing = await fetch(
            session,
            """
            SELECT DISTINCT entity_id FROM catalogue_change
            WHERE phase<>'complete' OR (trigger='metadata_backfill' AND event_key=:run
              AND note<>'No eligible synopsis evidence')
            """,
            {"run": str(run_id)},
        )
        queued = {row.entity_id for row in existing}
        rows = await fetch(session, SCANNED, {"run": run_id})
        counts["scanned_without_attempt_or_with_unresolved_validation"] = len(rows)
        visited: set[UUID] = set()
        for row in rows:
            root = await resolve(session, row.id)
            if root is None or root in visited:
                continue
            visited.add(root)
            if all((root, language) in covered for language in LANGUAGES):
                counts["already_covered"] += 1
                continue
            if root in queued or row.id in queued:
                counts["already_queued"] += 1
                continue
            public_work = await fetch(
                session,
                """
                SELECT 1 FROM entity e JOIN work w ON w.entity_id=e.id
                WHERE e.id=:id AND e.lifecycle='active' AND e.visibility='public'
                  AND e.audience<>'adult' AND w.work_type IN ('anime','galgame','game')
                """,
                {"id": root},
            )
            if not public_work:
                counts["out_of_scope"] += 1
                continue
            ready = await ready_for_automatic_generation(session, root)
            if ready:
                bundle = (await evidence(session, entity_id=root, language=LANGUAGES[0]))["bundle"]
                if not bundle["names"]:
                    counts["no_metadata_evidence"] += 1
                    continue
            queue.append((root, ready))
            counts["ready_for_display" if ready else "awaiting_identity"] += 1

    if apply:
        for start in range(0, len(queue), 50):
            async with session_scope() as session:
                for entity_id, ready in queue[start : start + 50]:
                    inserted = await defer_metadata_backfill(
                        session, entity_id, run_id, ready=ready
                    )
                    counts["queued" if inserted else "already_inserted"] += 1
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, type=UUID)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(recover(args.run_id, apply=args.apply))), flush=True)
