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
from api.contexts.matching.distinct_works import DISTINCT_RELATIONS, anime_coverage_conflict
from api.contexts.matching.domain import MatchProposal
from api.contexts.matching.evaluation import PROTOCOL, WORK_FAMILIES, WorkFamily, policy_fingerprint
from api.contexts.matching.evaluation import work_family as candidate_family
from api.contexts.matching.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from api.contexts.matching.service import USE_CASE as MATCHING_USE_CASE
from api.contexts.matching.service import matching_input, release_supported, sources_allow_ai
from api.db import fetch
from api.shared.ai import AIError, complete_json
from api.shared.ai_availability import provider_available
from api.shared.inference import create_run, fail_run, finish_run, payload_hash
from api.worker.candidates import POLICY_VERSION
from api.worker.session import session_scope
from scripts.audit_matching_policy import DISTINCT_WORK, SAME_WORK, SourceLabels, summary
from scripts.holdout_discovery import SourcePair, replay

USE_CASE = "entity_matching_evaluation"


class Case(BaseModel):
    candidate_id: UUID
    source_pair: SourcePair | None = None
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    cohort: Literal["candidate_threshold", "related_distinct"]
    expected: Literal["same", "distinct"]
    work_family: WorkFamily | None = None


class Manifest(BaseModel):
    format: Literal["catalogue-holdout-v2"]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: str
    prompt_version: str
    candidate_policy: str
    minimum_score: Decimal
    minimum_model_confidence: Decimal | None = Field(default=None, ge=0, le=1)
    minimum_margin: Decimal | None = None
    minimum_evidence_types: int | None = None
    required_precision: Decimal | None = None
    work_family: WorkFamily | None = None
    cases: list[Case]

    @property
    def confidence_floor(self) -> Decimal:
        # Earlier frozen manifests used the candidate score for both comparisons.
        if self.minimum_model_confidence is None:
            return self.minimum_score
        return self.minimum_model_confidence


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
    manifest: Manifest,
    case: Case,
    labels: SourceLabels,
    *,
    allow_model: bool,
    release_checks: dict[UUID, bool] | None = None,
) -> tuple[str, MatchProposal | None]:
    async with session_scope() as session:
        candidate: Any
        if case.source_pair:
            ranked = await replay(session, case.source_pair)
            if not ranked or case.source_pair.id != case.candidate_id:
                return "input_changed", None
            candidate, payload, evidence_types = ranked
        else:
            rows = await fetch(
                session,
                """
                SELECT c.*,lhs.work_type AS left_type,rhs.work_type AS right_type
                FROM match_candidate c JOIN work lhs ON lhs.entity_id=c.left_entity_id
                JOIN work rhs ON rhs.entity_id=c.right_entity_id WHERE c.id=:id
                """,
                {"id": case.candidate_id},
            )
            if not rows:
                return "input_changed", None
            candidate = rows[0]
        if candidate.policy_version != manifest.candidate_policy:
            return "input_changed", None
        family = candidate_family(candidate.left_type, candidate.right_type)
        if family is None or (case.work_family is not None and family != case.work_family):
            return "family_changed", None
        if manifest.work_family is not None and family != manifest.work_family:
            return "family_changed", None
        if labels.label(labels.pair(candidate.left_entity_id, candidate.right_entity_id)) != (
            case.expected
        ):
            return "label_changed", None
        if not await sources_allow_ai(session, candidate):
            return "source_policy_changed", None
        if not case.source_pair:
            payload, evidence_types = await matching_input(session, candidate)
        if payload["hard_conflicts"]:
            return "current_conflict", None
        if payload_hash(payload) != case.input_hash:
            return "input_changed", None
        if manifest.minimum_evidence_types is not None and (
            evidence_types < manifest.minimum_evidence_types
        ):
            return "cohort_changed", None
        if manifest.minimum_margin is not None:
            eligible = (
                candidate.score >= manifest.minimum_score
                and candidate.runner_up_margin >= manifest.minimum_margin
            )
            if eligible != (case.cohort == "candidate_threshold"):
                return "cohort_changed", None
        if case.cohort == "candidate_threshold" and await anime_coverage_conflict(
            session, left=candidate.left_entity_id, right=candidate.right_entity_id
        ):
            return "coverage_conflict", None
        if release_checks is not None and case.cohort == "candidate_threshold":
            release_checks[case.candidate_id] = await release_supported(
                session, candidate, candidate.left_type, payload["left_work"], payload["right_work"]
            )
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
            metadata={
                "manifest": manifest.fingerprint,
                "candidate_id": str(case.candidate_id),
                **(
                    {
                        "source_replay": True,
                        "source_entity_id": str(case.source_pair.source),
                        "target_entity_id": str(case.source_pair.target),
                    }
                    if case.source_pair
                    else {}
                ),
            },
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
    families: dict[WorkFamily, Counter[str]] = defaultdict(Counter)
    release_checks: dict[UUID, bool] = {}
    releases: dict[WorkFamily, Counter[str]] = defaultdict(Counter)
    threshold = [case for case in manifest.cases if case.cohort == "candidate_threshold"]
    challenges = [case for case in manifest.cases if case.cohort == "related_distinct"]
    cases = (
        case for pair in zip_longest(threshold, challenges) for case in pair if case is not None
    )
    for case in cases:
        allow_model = counts["model_attempts"] < max_model_calls
        status, proposal = await assess(
            manifest, case, labels, allow_model=allow_model, release_checks=release_checks
        )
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
                and proposal.confidence >= manifest.confidence_floor
            )
            result = f"{'bind' if eligible else 'withhold'}_{case.expected}"
            gated[case.cohort][result] += 1
            if case.work_family and case.cohort == "candidate_threshold":
                families[case.work_family][result] += 1
                accepted = eligible and release_checks[case.candidate_id]
                releases[case.work_family][
                    f"{'bind' if accepted else 'withhold'}_{case.expected}"
                ] += 1
    return {
        "manifest": manifest.fingerprint,
        "cases": len(manifest.cases),
        "status": dict(counts),
        "cohorts": {
            name: {"model": summary(values), "numeric_gate": summary(gated[name])}
            for name, values in votes.items()
        },
        "release_gate": summary(sum(releases.values(), Counter())),
        "family_release_gates": {family: summary(values) for family, values in releases.items()},
        "family_numeric_gates": {family: summary(values) for family, values in families.items()},
    }


def qualification(manifest: Manifest, report: dict[str, Any], policy: Any) -> list[str]:
    if (
        manifest.candidate_policy,
        manifest.minimum_score,
        manifest.confidence_floor,
        manifest.minimum_margin,
        manifest.minimum_evidence_types,
        manifest.required_precision,
    ) != (
        policy.policy_version,
        policy.minimum_score,
        policy.minimum_model_confidence,
        policy.minimum_margin,
        policy.minimum_evidence_types,
        policy.required_evaluation_precision,
    ):
        return ["configuration_changed"]

    problems = []
    if manifest.work_family is not None:
        problems.append("catalogue_scope_required")
    if report["status"].get("scored", 0) + report["status"].get("reused", 0) != len(manifest.cases):
        problems.append("incomplete_holdout")
    for family in WORK_FAMILIES:
        counts = report["family_release_gates"].get(family, {})
        same, distinct = counts.get("bind_same", 0), counts.get("bind_distinct", 0)
        if not same or not (distinct + counts.get("withhold_distinct", 0)):
            problems.append(f"{family}:insufficient_qualified_cases")
        elif Decimal(same) / Decimal(same + distinct) < policy.required_evaluation_precision:
            problems.append(f"{family}:precision_below_requirement")
    return problems


async def record(manifest: Manifest, report: dict[str, Any]) -> dict[str, Any]:
    async with session_scope() as session:
        rows = await fetch(
            session,
            "SELECT * FROM ai_policy WHERE use_case=:use_case FOR SHARE",
            {"use_case": MATCHING_USE_CASE},
        )
        if not rows:
            raise ValueError("Automatic matching policy is missing.")
        (policy,) = rows
        problems = qualification(manifest, report, policy)
        scope = manifest.work_family or "catalogue"
        metrics = {
            **report,
            "protocol": PROTOCOL,
            "scope": scope,
            "model": manifest.model,
            "prompt": manifest.prompt_version,
            "policy_fingerprint": policy_fingerprint(policy),
            "qualification_problems": problems,
        }
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"matching-evaluation:{manifest.fingerprint}"},
        )
        result = await fetch(
            session,
            """
            WITH last_run AS (
                SELECT id, metrics - 'status' AS result FROM ai_evaluation_run
                WHERE use_case=:use_case AND policy_version=:version AND dataset_version=:dataset
                ORDER BY created_at DESC,id DESC LIMIT 1
            )
            INSERT INTO ai_evaluation_run(id,use_case,policy_version,dataset_version,sample_count,
                precision,recall,metrics,passed,created_at)
            SELECT gen_random_uuid(),:use_case,:version,:dataset,:count,:precision,:recall,
                CAST(:metrics AS jsonb),:passed,now()
            WHERE NOT EXISTS (SELECT 1 FROM last_run WHERE result=CAST(:metrics AS jsonb)-'status')
            RETURNING id
            """,
            {
                "use_case": MATCHING_USE_CASE,
                "version": manifest.candidate_policy,
                "dataset": manifest.fingerprint,
                "count": report["status"].get("scored", 0) + report["status"].get("reused", 0),
                "precision": report["release_gate"].get("precision_on_labelled_binds") or 0,
                "recall": report["release_gate"].get("recall_on_labelled_same_works") or 0,
                "metrics": json.dumps(metrics),
                "passed": not problems,
            },
        )
        return {"recorded": bool(result), "passed": not problems, "reasons": problems}


async def run(
    manifest: Manifest,
    max_model_calls: int,
    *,
    record_result: bool,
    probe_confidence: Decimal | None = None,
) -> dict[str, Any]:
    if probe_confidence is not None:
        if record_result or max_model_calls:
            raise ValueError("A confidence probe can only replay cached results.")
        if not probe_confidence.is_finite() or not 0 <= probe_confidence <= 1:
            raise ValueError("Confidence must be between zero and one.")
        replay = manifest.model_copy(update={"minimum_model_confidence": probe_confidence})
        return {
            "probe_confidence": str(probe_confidence),
            "frozen_confidence": str(manifest.confidence_floor),
            **await evaluate(replay, 0),
        }
    report = await evaluate(manifest, max_model_calls)
    if record_result:
        report["evaluation"] = await record(manifest, report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--max-model-calls", type=int, default=0)
    parser.add_argument(
        "--record", action="store_true", help="Record the evaluation in PostgreSQL."
    )
    parser.add_argument(
        "--probe-confidence",
        type=Decimal,
        help="Replay cached proposals at another confidence floor without recording a pass.",
    )
    args = parser.parse_args()
    if args.probe_confidence is not None and (args.record or args.max_model_calls):
        parser.error("--probe-confidence cannot be combined with --record or model calls")
    if args.max_model_calls < 0:
        parser.error("--max-model-calls must be non-negative")
    print(
        json.dumps(
            asyncio.run(
                run(
                    load(args.manifest),
                    args.max_model_calls,
                    record_result=args.record,
                    probe_confidence=args.probe_confidence,
                )
            )
        )
    )
