"""Measure model recommendations for unresolved catalogue backfill candidates."""

import argparse
import asyncio
import json
from collections import Counter, defaultdict, deque
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text

from api.config import settings
from api.contexts.identity.resolution import cluster_ids, resolve
from api.contexts.matching.distinct_works import explicitly_distinct
from api.contexts.matching.prompt import PROMPT_VERSION
from api.contexts.matching.service import USE_CASE, evaluate, matching_input
from api.db import fetch
from api.shared.ai import AIError
from api.shared.ai_availability import provider_available
from api.shared.inference import payload_hash
from api.worker.candidates import ProviderCandidateService
from api.worker.session import session_scope
from scripts.screen_catalogue_matches import PAIRS, signals


def evidence_group(row: Any, attributes: dict[str, dict[str, Any]]) -> str | None:
    features = signals(row, attributes)
    if features is None:
        return None
    left, right = (attributes[str(item)] for item in (row.left_entity_id, row.right_entity_id))
    _, conflicts = ProviderCandidateService._compare(source=left, target=right)
    if conflicts:
        return None
    days = features["release_day_gap"]
    counts = features["episode_counts_match"]
    if days is None and counts is None:
        return None
    if counts is False:
        return "different_episode_counts"
    if days is not None and days > 1:
        return "different_premiere_dates"
    if days is not None and counts:
        return "aligned_date_and_count"
    return "partial_comparable_evidence"


async def plan() -> tuple[int, dict[str, deque[Any]]]:
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='90s'"))
        rows = await fetch(session, PAIRS, {"bangumi_only": False, "backfill_only": True})
    groups: dict[str, deque[Any]] = defaultdict(deque)
    for start in range(0, len(rows), 400):
        batch = rows[start : start + 400]
        identifiers = list(
            dict.fromkeys(
                str(item) for row in batch for item in (row.left_entity_id, row.right_entity_id)
            )
        )
        async with session_scope() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            attributes = await ProviderCandidateService(session)._attributes_for_entities(
                identifiers, include_links=False
            )
        for row in batch:
            if group := evidence_group(row, attributes):
                groups[group].append(row)
    return len(rows), groups


async def completed_inputs(candidate_ids: list[UUID]) -> dict[UUID, set[str]]:
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = await fetch(
            session,
            """
            SELECT p.match_candidate_id AS candidate_id,r.input_hash FROM ai_proposal p
            JOIN ai_run r ON r.id=p.run_id
            WHERE p.match_candidate_id=ANY(:ids) AND p.status='pending'
              AND r.status='succeeded' AND r.use_case=:use_case
              AND r.prompt_version=:version AND r.model=:model
            """,
            {
                "ids": candidate_ids,
                "use_case": USE_CASE,
                "version": PROMPT_VERSION,
                "model": settings.ai_model,
            },
        )
    hashes: dict[UUID, set[str]] = defaultdict(set)
    for row in rows:
        hashes[row.candidate_id].add(row.input_hash)
    return hashes


async def review(row: Any, completed: set[str]) -> str:
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        if completed:
            candidates = await fetch(
                session, "SELECT * FROM match_candidate WHERE id=:id", {"id": row.id}
            )
            if not candidates:
                return "already_resolved"
            payload, _ = await matching_input(session, candidates[0])
            if payload_hash(payload) in completed:
                return "already_reviewed"
        left, right = [
            await resolve(session, item) for item in (row.left_entity_id, row.right_entity_id)
        ]
        if left is None or right is None or left == right:
            return "already_resolved"
        if await explicitly_distinct(
            session, left=await cluster_ids(session, left), right=await cluster_ids(session, right)
        ):
            return "source_distinguishes_works"
    proposal = await evaluate(str(row.id), shadow_only=True)
    if proposal is None:
        return "unavailable_or_evidence_changed"
    async with session_scope() as session:
        (result,) = await fetch(
            session,
            "SELECT payload->>'decision' AS decision FROM ai_proposal WHERE id=CAST(:id AS uuid)",
            {"id": proposal},
        )
    return str(result.decision)


async def run(max_model_calls: int) -> None:
    total, groups = await plan()
    ready = {group: len(queue) for group, queue in groups.items()}
    print(
        json.dumps({"candidates": total, "comparable": ready, "max_model_calls": max_model_calls}),
        flush=True,
    )
    if not max_model_calls:
        return
    if not settings.ai_base_url or not settings.ai_api_key or not await provider_available():
        print(json.dumps({"status": "provider_unavailable"}), flush=True)
        return

    counts: dict[str, Counter[str]] = defaultdict(Counter)
    completed = await completed_inputs([row.id for queue in groups.values() for row in queue])
    submissions = 0
    while submissions < max_model_calls and any(groups.values()):
        for group, queue in sorted(groups.items()):
            if not queue or submissions >= max_model_calls:
                continue
            row = queue.popleft()
            try:
                outcome = await review(row, completed.get(row.id, set()))
            except AIError as error:
                submissions += 1
                counts[group]["provider_error"] += 1
                if error.retryable or error.status_code in {401, 402, 403, 429}:
                    print(
                        json.dumps(
                            {
                                "status": "provider_paused",
                                "review_attempts": submissions,
                                "outcomes": counts,
                            }
                        ),
                        flush=True,
                    )
                    return
            except ValidationError:
                submissions += 1
                counts[group]["invalid_reply"] += 1
            else:
                counts[group][outcome] += 1
                if outcome not in {
                    "already_reviewed",
                    "already_resolved",
                    "source_distinguishes_works",
                }:
                    submissions += 1
    print(json.dumps({"review_attempts": submissions, "outcomes": counts}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-model-calls", type=int, default=0)
    args = parser.parse_args()
    if args.max_model_calls < 0:
        parser.error("--max-model-calls must be non-negative")
    asyncio.run(run(args.max_model_calls))
