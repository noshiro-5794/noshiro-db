"""Verify or score a frozen matching holdout without writing identity decisions."""

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text

from api.config import settings
from api.contexts.matching.distinct_works import DISTINCT_RELATIONS
from api.contexts.matching.domain import MatchProposal
from api.contexts.matching.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from api.contexts.matching.service import matching_input, sources_allow_ai
from api.db import fetch
from api.shared.ai import AIError, complete_json
from api.shared.ai_availability import provider_available
from api.shared.inference import create_run, fail_run, finish_run, payload_hash
from api.worker.candidates import POLICY_VERSION
from api.worker.session import session_scope
from scripts.audit_matching_policy import DISTINCT_WORK, SAME_WORK, SourceLabels, summary

USE_CASE = "entity_matching_evaluation"


class Case(BaseModel):
    candidate_id: UUID
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    cohort: Literal["candidate_threshold", "related_distinct"]
    expected: Literal["same", "distinct"]


class Manifest(BaseModel):
    format: Literal["catalogue-holdout-v2"]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: str
    prompt_version: str
    candidate_policy: str
    minimum_score: Decimal
    cases: list[Case]


def load(path: Path) -> Manifest:
    raw = json.loads(path.read_text(encoding="utf-8"))
    manifest = Manifest.model_validate(raw)
    if payload_hash({key: value for key, value in raw.items() if key != "fingerprint"}) != (
        manifest.fingerprint
    ):
        raise ValueError("Holdout fingerprint does not match its contents.")
    if (manifest.model, manifest.prompt_version, manifest.candidate_policy) != (
        settings.ai_model,
        PROMPT_VERSION,
        POLICY_VERSION,
    ):
        raise ValueError("Holdout model, prompt or candidate policy is no longer current.")
    ids = {case.candidate_id for case in manifest.cases}
    if len(ids) != len(manifest.cases) or any(
        case.cohort == "related_distinct" and case.expected != "distinct" for case in manifest.cases
    ):
        raise ValueError("Holdout contains repeated candidates or invalid labels.")
    return manifest


async def assess(
    manifest: Manifest, case: Case, labels: SourceLabels, *, allow_model: bool
) -> tuple[str, MatchProposal | None]:
    async with session_scope() as session:
        rows = await fetch(
            session, "SELECT * FROM match_candidate WHERE id=:id", {"id": case.candidate_id}
        )
        if not rows:
            return "input_changed", None
        candidate = rows[0]
        if candidate.policy_version != manifest.candidate_policy:
            return "input_changed", None
        if labels.label(labels.pair(candidate.left_entity_id, candidate.right_entity_id)) != (
            case.expected
        ):
            return "label_changed", None
        if not await sources_allow_ai(session, candidate):
            return "source_policy_changed", None
        payload, _ = await matching_input(session, candidate)
        if payload_hash(payload) != case.input_hash:
            return "input_changed", None
        parameters = {
            "use_case": USE_CASE,
            "model": manifest.model,
            "prompt": manifest.prompt_version,
            "manifest": manifest.fingerprint,
            "id": str(case.candidate_id),
            "hash": case.input_hash,
        }
        if allow_model:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"matching-holdout:{manifest.fingerprint}:{case.candidate_id}"},
            )
        previous = await fetch(
            session,
            """
            SELECT status,output FROM ai_run WHERE use_case=:use_case AND model=:model
              AND prompt_version=:prompt AND input_hash=:hash
              AND input_metadata->>'manifest'=:manifest AND input_metadata->>'candidate_id'=:id
              AND (status='succeeded' OR (
                  status='running' AND created_at>now()-interval '15 minutes'))
            ORDER BY (status='succeeded') DESC,created_at DESC LIMIT 1
            """,
            parameters,
        )
        if previous:
            if previous[0].status == "running":
                return "in_progress", None
            return "reused", MatchProposal.model_validate(previous[0].output)
        if not allow_model:
            return "ready", None
        if not settings.ai_base_url or not settings.ai_api_key or not await provider_available():
            return "waiting_for_provider", None
        run = await create_run(
            session,
            payload=payload,
            use_case=USE_CASE,
            prompt_version=manifest.prompt_version,
            model=manifest.model,
            metadata={"manifest": manifest.fingerprint, "candidate_id": str(case.candidate_id)},
        )

    usage: dict[str, Any] = {}
    try:
        response, usage = await complete_json(
            system=SYSTEM_PROMPT, payload=payload, disable_reasoning=True
        )
        proposal = MatchProposal.model_validate(response)
    except (AIError, ValueError) as error:
        await fail_run(run, error, usage=usage)
        if isinstance(error, AIError) and (
            error.retryable or error.status_code in {401, 402, 403, 429}
        ):
            return "provider_error", None
        return "model_error", None
    await finish_run(run, proposal.model_dump(mode="json"), usage)
    return "scored", proposal


async def evaluate(manifest: Manifest, max_model_calls: int) -> dict[str, Any]:
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='90s'"))
        same = await fetch(session, SAME_WORK, {})
        distinct = await fetch(session, DISTINCT_WORK, {"relations": list(DISTINCT_RELATIONS)})
    labels = SourceLabels(same, distinct)
    counts: Counter[str] = Counter()
    votes: dict[str, Counter[str]] = defaultdict(Counter)
    gated: dict[str, Counter[str]] = defaultdict(Counter)
    threshold = [case for case in manifest.cases if case.cohort == "candidate_threshold"]
    challenges = [case for case in manifest.cases if case.cohort == "related_distinct"]
    cases = (
        case for pair in zip_longest(threshold, challenges) for case in pair if case is not None
    )
    for case in cases:
        allow_model = counts["model_attempts"] < max_model_calls
        status, proposal = await assess(manifest, case, labels, allow_model=allow_model)
        counts[status] += 1
        if status in {"scored", "provider_error", "model_error"}:
            counts["model_attempts"] += 1
        if status in {"waiting_for_provider", "provider_error"}:
            break
        if proposal is not None:
            bind = proposal.decision == "bind"
            votes[case.cohort][f"{'bind' if bind else 'withhold'}_{case.expected}"] += 1
            eligible = (
                bind
                and case.cohort == "candidate_threshold"
                and proposal.confidence >= manifest.minimum_score
            )
            gated[case.cohort][f"{'bind' if eligible else 'withhold'}_{case.expected}"] += 1
    return {
        "manifest": manifest.fingerprint,
        "cases": len(manifest.cases),
        "status": dict(counts),
        "cohorts": {
            name: {"model": summary(values), "numeric_gate": summary(gated[name])}
            for name, values in votes.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--max-model-calls", type=int, default=0)
    args = parser.parse_args()
    if args.max_model_calls < 0:
        parser.error("--max-model-calls must be non-negative")
    print(json.dumps(asyncio.run(evaluate(load(args.manifest), args.max_model_calls))))
