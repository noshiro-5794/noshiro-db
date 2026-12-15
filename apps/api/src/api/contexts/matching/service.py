"""Durable AI matching runs, proposals and conservative binding policy."""

from __future__ import annotations

from time import monotonic
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.identity.vndb import compatible_references
from api.contexts.index import resolution
from api.contexts.matching.distinct_works import anime_coverage_conflict, explicitly_distinct
from api.contexts.matching.domain import MatchProposal, bind_allowed, corroborated_release
from api.contexts.matching.evaluation import PROTOCOL, policy_fingerprint
from api.contexts.matching.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from api.db import fetch
from api.shared.ai import AIError, AIResponseFormatError, complete_json
from api.shared.ai_availability import provider_available
from api.shared.inference import create_run, fail_run, payload_hash, store_result
from api.worker.candidates import ProviderCandidateService
from api.worker.session import session_scope

USE_CASE = "entity_matching"


async def policy_for(session: AsyncSession, version: str) -> Any:
    await fetch(
        session,
        """
        INSERT INTO ai_policy (use_case, policy_version, shadow_mode, minimum_score,
          minimum_margin, minimum_evidence_types, required_evaluation_precision,
          is_enabled, created_at, updated_at)
        VALUES (:use_case, :version, true, 0.9950, 0.0500, 2, 0.9990, true, now(), now())
        ON CONFLICT (use_case) DO NOTHING RETURNING id
    """,
        {"use_case": USE_CASE, "version": version},
    )
    rows = await fetch(
        session, "SELECT * FROM ai_policy WHERE use_case = :use_case", {"use_case": USE_CASE}
    )
    return rows[0]


async def finish_proposal(
    session: AsyncSession, proposal_id: Any, status: str, reason: str
) -> None:
    await fetch(
        session,
        """
        UPDATE ai_proposal SET status = :status, policy_reason = :reason, decided_at = now()
        WHERE id = :id RETURNING id
    """,
        {"id": proposal_id, "status": status, "reason": reason},
    )


async def automatic_policy_ready(session: AsyncSession, policy: Any, version: str) -> bool:
    if not policy.is_enabled or policy.shadow_mode or policy.policy_version != version:
        return False
    rows = await fetch(
        session,
        """
        SELECT sample_count, precision, passed FROM ai_evaluation_run
        WHERE use_case = :use_case AND policy_version = :version
          AND metrics->>'protocol'=:protocol AND metrics->>'scope'='catalogue'
          AND metrics->>'policy_fingerprint'=:fingerprint
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        {
            "use_case": USE_CASE,
            "version": version,
            "protocol": PROTOCOL,
            "fingerprint": policy_fingerprint(policy),
        },
    )
    return bool(
        rows
        and rows[0].passed
        and rows[0].sample_count > 0
        and rows[0].precision >= policy.required_evaluation_precision
    )


async def enabled_policy(session: AsyncSession) -> Any | None:
    rows = await fetch(
        session, "SELECT * FROM ai_policy WHERE use_case=:use_case", {"use_case": USE_CASE}
    )
    if rows and rows[0].is_enabled:
        return rows[0]
    return None


async def defer_proposal(session: AsyncSession, proposal_id: Any, reason: str) -> None:
    await fetch(
        session,
        "UPDATE ai_proposal SET policy_reason=:reason WHERE id=:id"
        " AND policy_reason IS DISTINCT FROM :reason RETURNING id",
        {"id": proposal_id, "reason": reason},
    )


async def release_supported(
    session: AsyncSession,
    candidate: Any,
    work_type: str,
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    """Check the same source facts at evaluation, scheduling and commit time."""
    if not corroborated_release(left, right, work_type):
        return False
    if work_type == "anime":
        return True
    return await compatible_references(session, candidate.left_entity_id, candidate.right_entity_id)


async def apply_policy(
    session: AsyncSession,
    candidate: Any,
    policy: Any,
    proposal: MatchProposal,
    proposal_id: Any,
    evidence_types: int,
) -> None:
    if candidate.status != "pending":
        await finish_proposal(
            session, proposal_id, "abstained", "Candidate was already decided by another run."
        )
        return
    ready = await automatic_policy_ready(session, policy, candidate.policy_version)
    if not ready:
        await defer_proposal(
            session,
            proposal_id,
            "Shadow proposal only; policy is disabled, version-mismatched, "
            "or has not passed its production evaluation gate.",
        )
        return
    endpoints = (candidate.left_entity_id, candidate.right_entity_id)
    roots = [await resolution.resolve(session, identifier) for identifier in endpoints]
    if roots[0] == roots[1]:
        await defer_proposal(session, proposal_id, "Candidate already resolves to one work.")
        return
    await fetch(
        session,
        "SELECT id FROM entity WHERE id=ANY(:roots) ORDER BY id FOR UPDATE",
        {"roots": roots},
    )
    if roots != [await resolution.resolve(session, identifier) for identifier in endpoints]:
        await defer_proposal(session, proposal_id, "Identity changed during application.")
        return
    left, right = [await resolution.cluster_ids(session, root) for root in roots]
    types = await fetch(
        session,
        "SELECT entity_id, work_type FROM work WHERE entity_id = ANY(:ids)",
        {"ids": list(left | right)},
    )
    entities = await fetch(
        session,
        "SELECT id, kind FROM entity WHERE id = ANY(:ids)",
        {"ids": [candidate.left_entity_id, candidate.right_entity_id]},
    )
    kinds = {row.id: row.kind for row in entities}
    conflicts = await fetch(
        session,
        """
        WITH sources AS (
            SELECT DISTINCT namespace.provider_id,representation.entity_id=ANY(:left) AS lhs
            FROM entity_representation representation
            JOIN provider_record record ON record.id=representation.provider_record_id
              AND record.status='active'
            JOIN provider_namespace namespace ON namespace.id=record.namespace_id
            WHERE representation.is_active
              AND (representation.entity_id=ANY(:left) OR representation.entity_id=ANY(:right))
        )
        SELECT EXISTS (SELECT 1 FROM sources GROUP BY provider_id HAVING count(*)>1)
            OR EXISTS (
                SELECT 1 FROM match_candidate c JOIN candidate_decision d ON d.candidate_id=c.id
                WHERE d.outcome IN ('reject','group')
                  AND ((c.left_entity_id=ANY(:left) AND c.right_entity_id=ANY(:right))
                    OR (c.left_entity_id=ANY(:right) AND c.right_entity_id=ANY(:left)))
            ) AS incompatible,
            EXISTS (
                SELECT 1 FROM user_library_entry a JOIN user_library_entry b ON a.user_id=b.user_id
                WHERE a.entity_id=ANY(:left) AND b.entity_id=ANY(:right)
            ) AS library_conflict
    """,
        {"left": list(left), "right": list(right)},
    )
    if conflicts[0].incompatible:
        await defer_proposal(
            session, proposal_id, "The current identity groups cannot be combined."
        )
        return
    allowed = bind_allowed(
        proposal=proposal,
        candidate=candidate,
        policy=policy,
        evidence_types=evidence_types,
        left_kind=kinds.get(candidate.left_entity_id, ""),
        right_kind=kinds.get(candidate.right_entity_id, ""),
        left_types={row.work_type for row in types if row.entity_id in left},
        right_types={row.work_type for row in types if row.entity_id in right},
        library_conflict=conflicts[0].library_conflict,
    )
    distinct = allowed and await explicitly_distinct(session, left=left, right=right)
    if not allowed or distinct:
        await defer_proposal(
            session,
            proposal_id,
            "Current catalogue relationships identify the entries as distinct works."
            if distinct
            else "No automatic decision: the proposal did not meet the bind requirements.",
        )
        return
    if await anime_coverage_conflict(session, left=endpoints[0], right=endpoints[1]):
        await defer_proposal(
            session, proposal_id, "The sources describe different episode coverage."
        )
        return
    work_type = next(row.work_type for row in types if row.entity_id == endpoints[0])
    attrs = await current_work_attributes(session, list(map(str, endpoints)))
    if not await release_supported(
        session, candidate, work_type, attrs[str(endpoints[0])], attrs[str(endpoints[1])]
    ):
        await defer_proposal(session, proposal_id, "Insufficient independent release evidence.")
        return
    reason = "Passed calibrated conservative auto-bind gate."
    await resolution.decide(
        session,
        candidate_id=candidate.id,
        outcome="bind",
        reason=reason,
        decided_by="ai_policy",
    )
    await finish_proposal(session, proposal_id, "accepted", reason)


async def locked_candidate(session: AsyncSession, candidate_id: UUID) -> Any:
    rows = await fetch(
        session, "SELECT * FROM match_candidate WHERE id=:id FOR UPDATE", {"id": candidate_id}
    )
    if not rows:
        raise resolution.CandidateNotFound(str(candidate_id))
    return rows[0]


async def sources_allow_ai(session: AsyncSession, candidate: Any) -> bool:
    sources = await fetch(
        session,
        """
        SELECT count(DISTINCT e.entity_id)=2
               AND bool_and(p.ai_usage_policy='allowed' AND p.is_enabled) AS permitted
        FROM entity_representation e
        JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        JOIN provider p ON p.id=n.provider_id
        WHERE e.entity_id=ANY(:ids) AND e.is_active
        """,
        {"ids": [candidate.left_entity_id, candidate.right_entity_id]},
    )
    return bool(sources[0].permitted)


async def current_work_attributes(
    session: AsyncSession, identifiers: list[str]
) -> dict[str, dict[str, Any]]:
    return await ProviderCandidateService(session)._attributes_for_entities(identifiers)


async def matching_input(
    session: AsyncSession,
    candidate: Any,
    *,
    attributes: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int]:
    rows = await fetch(
        session,
        """
        SELECT evidence_type,value,weight FROM match_evidence evidence
        WHERE candidate_id=:id AND (
            evidence.observation_id IS NULL OR EXISTS (
                SELECT 1 FROM provider_current_observation current
                JOIN provider_record record ON record.id=current.provider_record_id
                WHERE current.observation_id=evidence.observation_id AND record.status='active'
            )
        ) ORDER BY evidence_type,id
        """,
        {"id": candidate.id},
    )
    evidence = [
        {"evidence_type": row.evidence_type, "value": row.value, "weight": str(row.weight)}
        for row in rows
    ]
    left_id, right_id = str(candidate.left_entity_id), str(candidate.right_entity_id)
    if attributes is None:
        attributes = await current_work_attributes(session, [left_id, right_id])
    return matching_payload(candidate, attributes, evidence)


def matching_payload(
    candidate: Any, attributes: dict[str, dict[str, Any]], evidence: list[dict[str, Any]]
) -> tuple[dict[str, Any], int]:
    left_id, right_id = str(candidate.left_entity_id), str(candidate.right_entity_id)
    left, right = attributes[left_id], attributes[right_id]
    comparison, current_conflicts = ProviderCandidateService._compare(source=left, target=right)
    hard_conflicts = list(candidate.hard_conflicts)
    hard_conflicts.extend(
        conflict for conflict in current_conflicts if conflict not in hard_conflicts
    )
    return {
        "left_entity_id": left_id,
        "right_entity_id": right_id,
        "resolver_score": str(candidate.score),
        "runner_up_margin": str(candidate.runner_up_margin),
        "hard_conflicts": hard_conflicts,
        "left_work": left,
        "right_work": right,
        "comparison": comparison,
        "evidence": [
            item
            for item in evidence
            if item["evidence_type"] not in {"work_attributes", "title_similarity"}
        ],
    }, len({row["evidence_type"] for row in evidence})


async def save_proposal(
    session: AsyncSession,
    candidate: Any,
    run_id: UUID,
    proposal: MatchProposal,
    evidence_types: int,
    *,
    shadow_only: bool = False,
) -> str:
    rows = await fetch(
        session,
        """
        INSERT INTO ai_proposal (id,run_id,match_candidate_id,proposal_type,
          payload,confidence,status,policy_reason,created_at)
        VALUES (gen_random_uuid(),:run,:candidate,:type,CAST(:payload AS jsonb),
          :confidence,'pending',:reason,clock_timestamp()) RETURNING id
        """,
        {
            "run": run_id,
            "candidate": candidate.id,
            "type": USE_CASE,
            "payload": proposal.model_dump_json(),
            "confidence": proposal.confidence,
            "reason": "Shadow review of catalogue backfill." if shadow_only else "",
        },
    )
    proposal_id = rows[0].id
    if not shadow_only:
        policy = await policy_for(session, candidate.policy_version)
        await apply_policy(session, candidate, policy, proposal, proposal_id, evidence_types)
    return str(proposal_id)


async def evaluate(
    candidate_id: str, *, shadow_only: bool = False, allow_inference: bool = True
) -> str | None:
    identifier = UUID(candidate_id)
    async with session_scope() as session:
        candidate = await locked_candidate(session, identifier)
        if candidate.status != "pending":
            rows = await fetch(
                session,
                """
                SELECT p.id FROM ai_proposal p JOIN ai_run r ON r.id=p.run_id
                WHERE p.match_candidate_id=:id AND p.proposal_type=:use_case
                  AND r.status='succeeded'
                ORDER BY p.created_at DESC,p.id DESC LIMIT 1
                """,
                {"id": identifier, "use_case": USE_CASE},
            )
            return str(rows[0].id) if rows else None
        if not await sources_allow_ai(session, candidate):
            return None
        payload, evidence_types = await matching_input(session, candidate)
        if payload["hard_conflicts"]:
            return None
        digest = payload_hash(payload)
        cached = await fetch(
            session,
            """
            SELECT r.id,r.status,r.output,p.id AS proposal_id
            FROM ai_run r LEFT JOIN ai_proposal p ON p.run_id=r.id
              AND p.match_candidate_id=:id AND p.proposal_type=:use_case AND p.status='pending'
            WHERE r.input_hash=:hash AND r.prompt_version=:prompt AND r.model=:model
              AND r.use_case=:use_case AND r.input_metadata->>'candidate_id'=:candidate
              AND (r.status='succeeded'
                OR (r.status='running' AND r.created_at>clock_timestamp()-interval '15 minutes'))
            ORDER BY (r.status='succeeded') DESC,(p.id IS NOT NULL) DESC,r.created_at DESC
            LIMIT 1
            """,
            {
                "id": identifier,
                "candidate": candidate_id,
                "hash": digest,
                "use_case": USE_CASE,
                "prompt": PROMPT_VERSION,
                "model": settings.ai_model,
            },
        )
        if cached:
            current = cached[0]
            if current.proposal_id is not None:
                if not shadow_only:
                    policy = await policy_for(session, candidate.policy_version)
                    await apply_policy(
                        session,
                        candidate,
                        policy,
                        MatchProposal.model_validate(current.output),
                        current.proposal_id,
                        evidence_types,
                    )
                return str(current.proposal_id)
            if current.status == "succeeded":
                return await save_proposal(
                    session,
                    candidate,
                    current.id,
                    MatchProposal.model_validate(current.output),
                    evidence_types,
                    shadow_only=shadow_only,
                )
            return None
        if not allow_inference:
            return None
        run_id = await create_run(
            session,
            payload=payload,
            use_case=USE_CASE,
            prompt_version=PROMPT_VERSION,
            metadata={"candidate_id": candidate_id, "shadow_review": shadow_only},
        )

    usage: dict[str, Any] = {}
    try:
        if not await provider_available():
            raise AIError("AI provider is in account-failure cooldown")
        started = monotonic()
        raw, usage = await complete_json(
            system=SYSTEM_PROMPT, payload=payload, disable_reasoning=True
        )
        proposal = MatchProposal.model_validate(raw)
        latency = max(0, int((monotonic() - started) * 1000))
        async with session_scope() as session:
            candidate = await locked_candidate(session, identifier)
            current_payload, evidence_types = await matching_input(session, candidate)
            await store_result(
                session, run_id, proposal.model_dump(mode="json"), usage, latency_ms=latency
            )
            if (
                candidate.status != "pending"
                or payload_hash(current_payload) != digest
                or not await sources_allow_ai(session, candidate)
            ):
                return None
            return await save_proposal(
                session, candidate, run_id, proposal, evidence_types, shadow_only=shadow_only
            )
    except Exception as error:
        if isinstance(error, AIResponseFormatError):
            usage = error.usage
        await fail_run(run_id, error, usage=usage)
        raise
