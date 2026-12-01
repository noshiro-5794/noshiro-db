"""Generate and publish a bounded batch of missing catalogue synopses."""

import argparse
import json
from asyncio import gather, sleep
from asyncio import run as run_async
from collections import Counter
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.knowledge.agent_runs import create_run, recover_interrupted
from api.contexts.presentation.catalogue_refresh import (
    LANGUAGES,
    WorkFamily,
    published_synopsis_locales,
    selected_works,
)
from api.contexts.presentation.metadata_harness import (
    EvidenceChanged,
    MetadataInProgress,
    generate,
    ready_for_automatic_generation,
    retryable_provider_error,
)
from api.contexts.synchronization.catalogue_changes import defer_metadata_backfill
from api.db import engine, fetch
from api.shared.ai import AIError
from api.shared.ai_availability import provider_available
from api.worker.session import session_scope

RUN_SCOPE = "catalogue_synopses"
PROVIDER_RETRY_SECONDS = 60


async def run(
    *,
    limit: int,
    saved_only: bool,
    run_key: str | None = None,
    until_complete: bool = False,
    parallel_locales: bool = False,
    work_family: WorkFamily | None = None,
) -> None:
    # Hold a session-level lock without leaving a transaction open during model calls.
    lock = {"scope": RUN_SCOPE}
    async with engine.connect() as connection:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(hashtextextended(:scope, 0))"), lock
        )
        await connection.commit()
        if not acquired:
            print(json.dumps({"status": "already_running"}), flush=True)
            return
        try:
            key = run_key or str(uuid4())
            while True:
                try:
                    more = await process(
                        limit=limit,
                        saved_only=saved_only,
                        run_key=key,
                        parallel_locales=parallel_locales,
                        work_family=work_family,
                    )
                except (AIError, MetadataInProgress) as error:
                    if not until_complete or (
                        isinstance(error, AIError) and not retryable_provider_error(error)
                    ):
                        raise
                    print(
                        json.dumps(
                            {
                                "status": "waiting_for_metadata"
                                if isinstance(error, MetadataInProgress)
                                else "waiting_for_model",
                                "status_code": getattr(error, "status_code", None),
                                "retry_in_seconds": PROVIDER_RETRY_SECONDS,
                            }
                        ),
                        flush=True,
                    )
                    await sleep(PROVIDER_RETRY_SECONDS)
                    continue
                if not more or not until_complete:
                    break
        finally:
            await connection.execute(
                text("SELECT pg_advisory_unlock(hashtextextended(:scope, 0))"), lock
            )


async def process(
    *,
    limit: int,
    saved_only: bool,
    run_key: str,
    parallel_locales: bool = False,
    work_family: WorkFamily | None = None,
) -> bool:
    """Process one batch and report whether this snapshot has another batch."""
    async with session_scope() as session:
        run_id = await create_run(
            session,
            title="Catalogue synopsis backfill",
            scope=RUN_SCOPE,
            key=run_key,
            metadata={"saved_only": saved_only, "work_family": work_family},
            kind="admin_enrich",
        )
        row = (
            await fetch(
                session,
                "SELECT status,metadata,checkpoint FROM agent_run WHERE id=:id",
                {"id": run_id},
            )
        )[0]
        metadata = dict(row.metadata)
        if metadata["saved_only"] != saved_only or metadata.get("work_family") != work_family:
            raise ValueError(
                "Use the original selection options when resuming a catalogue backfill."
            )
        if row.status == "succeeded":
            print(
                json.dumps({"status": "complete", "run_id": str(run_id), **row.checkpoint}),
                flush=True,
            )
            return False
        if row.status == "running":
            await recover_interrupted(session, run_id, "Catalogue backfill worker was interrupted.")
        if "works" not in metadata:
            works = await selected_works(session, saved_only=saved_only, work_family=work_family)
            metadata["works"] = [str(entity_id) for entity_id in works]
        candidates = metadata["works"]
        cursor = int(row.checkpoint.get("cursor", 0))
        counts: Counter[str] = Counter(row.checkpoint.get("counts", {}))
        await fetch(
            session,
            "UPDATE agent_run SET status='running', metadata=CAST(:metadata AS jsonb), "
            "started_at=COALESCE(started_at,now()),finished_at=NULL,error='',updated_at=now() "
            "WHERE id=:id RETURNING id",
            {"id": run_id, "metadata": json.dumps(metadata)},
        )

    async with session_scope() as session:
        covered_locales = await published_synopsis_locales(session)

    async def before_write(session: AsyncSession) -> None:
        active = await fetch(
            session, "SELECT id FROM agent_run WHERE id=:id AND status='running'", {"id": run_id}
        )
        if not active:
            raise RuntimeError("Catalogue synopsis backfill is no longer running.")
        if not await ready_for_automatic_generation(session, entity_id):
            raise EvidenceChanged("Work identity needs another decision before publication.")

    async def generate_locale(locale: str) -> str:
        try:
            outcome = await generate(
                entity_id=entity_id,
                language=locale,
                run_id=run_id,
                before_write=before_write,
                publish=True,
                allow_inference=bool(settings.ai_base_url and settings.ai_api_key)
                and await provider_available(),
                reuse_archived_synopsis=True,
            )
        except EvidenceChanged:
            return "evidence_changed"
        if outcome == "waiting_for_provider":
            raise AIError("Model provider is unavailable.", retryable=True)
        return outcome

    print(
        json.dumps(
            {
                "status": "running",
                "run_id": str(run_id),
                "cursor": cursor,
                "total": len(candidates),
                "limit": limit,
                "parallel_locales": parallel_locales,
            }
        ),
        flush=True,
    )
    first_work_count = counts["works"]
    try:
        while cursor < len(candidates):
            entity_id = UUID(candidates[cursor])
            locales = [locale for locale in LANGUAGES if (entity_id, locale) not in covered_locales]
            if not locales:
                cursor += 1
                continue
            async with session_scope() as session:
                ready = await ready_for_automatic_generation(session, entity_id)
            if not ready:
                counts["awaiting_identity"] += 1
                cursor += 1
                await checkpoint(run_id, cursor, counts, "running", deferred_work=entity_id)
                continue
            prior_evidence_changes = counts["evidence_changed"]
            prior_validation_retries = counts["retry_validation"]
            if parallel_locales:
                results = await gather(
                    *(generate_locale(locale) for locale in locales), return_exceptions=True
                )
                counts.update(outcome for outcome in results if isinstance(outcome, str))
                for outcome in results:
                    if isinstance(outcome, BaseException):
                        raise outcome
            else:
                for locale in locales:
                    counts[await generate_locale(locale)] += 1
            counts["works"] += 1
            cursor += 1
            evidence_changed = counts["evidence_changed"] > prior_evidence_changes
            retry_validation = counts["retry_validation"] > prior_validation_retries
            await checkpoint(
                run_id,
                cursor,
                counts,
                "running",
                deferred_work=entity_id if evidence_changed or retry_validation else None,
                ready_for_retry=retry_validation and not evidence_changed,
            )
            if counts["works"] % 10 == 0:
                print(json.dumps({"status": "running", "cursor": cursor, **counts}), flush=True)
            if counts["works"] - first_work_count >= limit:
                break
    except Exception as error:
        status = (
            "waiting"
            if isinstance(error, MetadataInProgress) or retryable_provider_error(error)
            else "failed"
        )
        await checkpoint(run_id, cursor, counts, status, type(error).__name__)
        raise
    complete = cursor == len(candidates)
    await checkpoint(run_id, cursor, counts, "succeeded" if complete else "waiting")
    print(
        json.dumps({"status": "complete" if complete else "waiting", "cursor": cursor, **counts}),
        flush=True,
    )
    return not complete


async def checkpoint(
    run_id: UUID,
    cursor: int,
    counts: Counter[str],
    status: str,
    error: str = "",
    *,
    deferred_work: UUID | None = None,
    ready_for_retry: bool = False,
) -> None:
    async with session_scope() as session:
        rows = await fetch(
            session,
            """
            UPDATE agent_run SET status=:status,error=:error,checkpoint=CAST(:checkpoint AS jsonb),
                finished_at=CASE WHEN :terminal THEN now() END,
                updated_at=now()
            WHERE id=:id AND status='running' RETURNING id
            """,
            {
                "id": run_id,
                "status": status,
                "terminal": status in {"failed", "succeeded"},
                "checkpoint": json.dumps({"cursor": cursor, "counts": counts}),
                "error": error,
            },
        )
        if rows and deferred_work is not None:
            await defer_metadata_backfill(session, deferred_work, run_id, ready=ready_for_retry)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--saved-only", action="store_true")
    parser.add_argument("--work-family", choices=("anime", "visual-novel"))
    parser.add_argument(
        "--until-complete",
        action="store_true",
        help="Continue through all batches in the snapshot.",
    )
    parser.add_argument(
        "--run-key", help="Resume the same catalogue snapshot from its last checkpoint."
    )
    parser.add_argument(
        "--parallel-locales", action="store_true", help="Generate one work's languages together."
    )
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    if args.run_key is not None and not 1 <= len(args.run_key.strip()) <= 128:
        parser.error("--run-key must contain 1 to 128 characters")
    run_async(
        run(
            limit=args.limit,
            saved_only=args.saved_only,
            run_key=args.run_key,
            until_complete=args.until_complete,
            parallel_locales=args.parallel_locales,
            work_family=args.work_family,
        )
    )


if __name__ == "__main__":
    main()
