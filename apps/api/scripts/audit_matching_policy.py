"""Compare saved model decisions with current, independently sourced identity evidence."""

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.identity.vndb import CURRENT_REFERENCES
from api.contexts.matching.distinct_works import DISTINCT_RELATIONS, anime_coverage_conflict
from api.contexts.matching.evaluation import WORK_FAMILIES, WorkFamily
from api.contexts.matching.evaluation import work_family as candidate_family
from api.contexts.matching.prompt import PROMPT_VERSION
from api.contexts.matching.service import current_work_attributes, matching_input
from api.db import fetch
from api.shared.inference import payload_hash
from api.worker.candidates import POLICY_VERSION, ProviderCandidateService
from api.worker.session import session_scope
from scripts.holdout_discovery import SourcePair, replay

VNDB_MATCHES = (
    """
    WITH current_refs AS ("""
    + CURRENT_REFERENCES
    + """),
    references_by_work AS (
        SELECT DISTINCT ref.entity_id AS lhs,ref.vndb_id
        FROM current_refs ref JOIN work w ON w.entity_id=ref.entity_id
        WHERE w.work_type IN ('galgame','game') AND ref.vndb_id ~ '^v[1-9][0-9]*$'
    ), numbered AS (
        SELECT lhs,vndb_id,count(*) OVER (PARTITION BY lhs) AS ids_per_work,
               count(*) OVER (PARTITION BY vndb_id) AS works_per_id
        FROM references_by_work
    )
    SELECT DISTINCT refs.lhs,e.entity_id AS rhs
    FROM numbered refs
    JOIN provider src ON src.slug='vndb'
    JOIN provider_namespace n ON n.provider_id=src.id AND n.slug='vn'
    JOIN provider_record r ON r.namespace_id=n.id AND r.external_id=refs.vndb_id
      AND r.status='active'
    JOIN entity_representation e ON e.provider_record_id=r.id AND e.is_active
    JOIN work w ON w.entity_id=e.entity_id AND w.work_type='galgame'
    WHERE refs.ids_per_work=1 AND refs.works_per_id=1
    """
)

SAME_WORK = (
    """
WITH signature_matches AS (
    SELECT DISTINCT c.left_entity_id AS lhs,c.right_entity_id AS rhs
    FROM match_candidate c JOIN candidate_decision d ON d.candidate_id=c.id
    JOIN match_evidence e ON e.candidate_id=c.id AND e.evidence_type='source_signature'
    JOIN provider_current_observation l ON l.observation_id=(e.value->>'left_observation')::uuid
    JOIN provider_current_observation r ON r.observation_id=(e.value->>'right_observation')::uuid
    JOIN provider_record pl ON pl.id=l.provider_record_id AND pl.status='active'
    JOIN provider_record pr ON pr.id=r.provider_record_id AND pr.status='active'
    WHERE d.decided_by='source_signature' AND d.outcome='bind'
      AND (NOT e.value ? 'corroborating_observation' OR EXISTS (
          SELECT 1 FROM provider_current_observation o
          JOIN provider_record record ON record.id=o.provider_record_id AND record.status='active'
          WHERE o.observation_id=(e.value->>'corroborating_observation')::uuid
      )) AND EXISTS (
        SELECT 1 FROM entity_identity_membership member
        WHERE member.merge_event_id=(d.decision_data->>'merge_event_id')::uuid AND member.is_active
    )
), official_mal AS (
    SELECT DISTINCT e.entity_id AS lhs,f.value#>>'{}' AS mal_id
    FROM predicate p JOIN fact f ON f.predicate_id=p.id AND f.status<>'rejected'
    JOIN fact_evidence ev ON ev.fact_id=f.id
    JOIN provider_current_observation o ON o.observation_id=ev.observation_id
    JOIN provider_record r ON r.id=o.provider_record_id AND r.status='active'
    JOIN entity_representation e ON e.provider_record_id=r.id AND e.entity_id=f.entity_id
      AND e.is_active
    JOIN provider_namespace n ON n.id=r.namespace_id AND n.slug='anime'
    JOIN provider provider ON provider.id=n.provider_id AND provider.slug='anilist'
    WHERE p.slug='anilist-id-mal' AND f.value#>>'{}' ~ '^[0-9]+$'
), unique_mal AS (
    SELECT lhs,mal_id FROM (
        SELECT lhs,mal_id,count(*) OVER (PARTITION BY lhs) AS ids_per_work,
               count(*) OVER (PARTITION BY mal_id) AS works_per_id
        FROM official_mal
    ) refs WHERE ids_per_work=1 AND works_per_id=1
), official_matches AS (
    SELECT DISTINCT match.lhs,e.entity_id AS rhs
    FROM unique_mal match
    JOIN provider provider ON provider.slug='mal'
    JOIN provider_namespace n ON n.provider_id=provider.id AND n.slug='anime'
    JOIN provider_record r ON r.namespace_id=n.id AND r.external_id=match.mal_id
      AND r.status='active'
    JOIN entity_representation e ON e.provider_record_id=r.id AND e.is_active
    JOIN anime_profile a ON a.work_id=match.lhs AND a.episode_count>0
    JOIN anime_profile b ON b.work_id=e.entity_id AND b.episode_count=a.episode_count
      AND b.premiered_on=a.premiered_on
)
SELECT lhs,rhs FROM signature_matches
UNION
SELECT lhs,rhs FROM official_matches
UNION
"""
    + "("
    + VNDB_MATCHES
    + ")"
)

DISTINCT_WORK = """
SELECT DISTINCT relation.from_entity_id AS lhs,relation.to_entity_id AS rhs
FROM entity_relation relation
JOIN entity_relation_evidence proof ON proof.relation_id=relation.id
JOIN provider_current_observation current ON current.observation_id=proof.observation_id
JOIN provider_record record ON record.id=current.provider_record_id AND record.status='active'
WHERE relation.relation_type=ANY(CAST(:relations AS text[]))
  AND relation.relation_type<>'same-season'
UNION
SELECT (relation.qualifiers#>>'{episode_coverage,source_entity_id}')::uuid,
       (relation.qualifiers#>>'{episode_coverage,target_entity_id}')::uuid
FROM entity_relation relation
WHERE relation.relation_type='same-season' AND relation.qualifiers ? 'episode_coverage'
"""

PREDICTIONS = """
SELECT c.left_entity_id AS lhs,c.right_entity_id AS rhs,c.policy_version,r.prompt_version,r.model,
       p.payload->>'decision' AS decision,
       (p.confidence>=:confidence AND c.score>=:score AND c.runner_up_margin>=:margin
         AND c.hard_conflicts='[]'::jsonb AND c.id IN (SELECT candidate_id FROM enough_evidence)
       ) AS passes_numeric_gate
FROM ai_proposal p JOIN ai_run r ON r.id=p.run_id
JOIN match_candidate c ON c.id=p.match_candidate_id
WHERE p.proposal_type='entity_matching' AND r.use_case='entity_matching'
  AND r.status='succeeded' AND (CAST(:prompt AS text) IS NULL OR r.prompt_version=:prompt)
ORDER BY p.created_at DESC,p.id DESC
"""

EVALUATION_EVIDENCE = """
  c.policy_version=:version AND c.hard_conflicts='[]'::jsonb
  AND (CAST(:work_types AS text[]) IS NULL OR (
    EXISTS (SELECT 1 FROM work w WHERE w.entity_id=c.left_entity_id
            AND w.work_type=ANY(CAST(:work_types AS text[])))
    AND EXISTS (SELECT 1 FROM work w WHERE w.entity_id=c.right_entity_id
                AND w.work_type=ANY(CAST(:work_types AS text[])))
  ))
  AND EXISTS (
    SELECT 1 FROM match_evidence e WHERE e.candidate_id=c.id
    AND (e.observation_id IS NULL OR EXISTS (
      SELECT 1 FROM provider_current_observation current
      JOIN provider_record record ON record.id=current.provider_record_id
      WHERE current.observation_id=e.observation_id AND record.status='active'
    ))
    GROUP BY e.candidate_id
    HAVING count(DISTINCT e.evidence_type)>=:evidence_types
  )
  AND EXISTS (
    SELECT 1
    FROM entity_representation e JOIN provider_record r ON r.id=e.provider_record_id
      AND r.status='active'
    JOIN provider_namespace n ON n.id=r.namespace_id
    JOIN provider p ON p.id=n.provider_id
    WHERE e.entity_id IN (c.left_entity_id,c.right_entity_id) AND e.is_active
    HAVING count(DISTINCT e.entity_id)=2 AND bool_and(p.is_enabled AND p.ai_usage_policy='allowed')
  )
"""

EVALUATION_CANDIDATES = f"""
SELECT c.*,lhs.work_type AS left_type,rhs.work_type AS right_type FROM match_candidate c
JOIN work lhs ON lhs.entity_id=c.left_entity_id JOIN work rhs ON rhs.entity_id=c.right_entity_id
WHERE c.score>=:score AND c.runner_up_margin>=:margin AND {EVALUATION_EVIDENCE}
AND NOT EXISTS (
    SELECT 1 FROM anime_profile a,anime_profile b
    WHERE a.work_id=c.left_entity_id AND b.work_id=c.right_entity_id
      AND ((a.episode_count>0 AND b.episode_count>0 AND a.episode_count<>b.episode_count)
        OR abs(extract(year FROM a.premiered_on)-extract(year FROM b.premiered_on))>1)
)
ORDER BY c.score DESC,c.runner_up_margin DESC,c.id
"""

RELATED_CHALLENGES = f"""
WITH related AS MATERIALIZED (
    SELECT c.* FROM match_candidate c
    JOIN unnest(CAST(:left_ids AS uuid[]),CAST(:right_ids AS uuid[])) AS pairs(lhs,rhs)
      ON c.left_entity_id=pairs.lhs AND c.right_entity_id=pairs.rhs
    WHERE c.score>=0.5 AND (c.score<:score OR c.runner_up_margin<:margin)
      AND c.policy_version=:version AND c.hard_conflicts='[]'::jsonb
)
SELECT c.*,lhs.work_type AS left_type,rhs.work_type AS right_type
FROM related c
JOIN work lhs ON lhs.entity_id=c.left_entity_id JOIN work rhs ON rhs.entity_id=c.right_entity_id
WHERE {EVALUATION_EVIDENCE}
ORDER BY c.score DESC,c.runner_up_margin DESC,c.id
"""

EVALUATED_PAIRS = """
SELECT c.left_entity_id,c.right_entity_id
FROM ai_proposal p JOIN ai_run r ON r.id=p.run_id AND r.status='succeeded'
JOIN match_candidate c ON c.id=p.match_candidate_id
WHERE r.use_case='entity_matching'
UNION
SELECT c.left_entity_id,c.right_entity_id
FROM ai_run r JOIN match_candidate c ON c.id=CASE
  WHEN pg_input_is_valid(r.input_metadata->>'candidate_id', 'uuid')
  THEN (r.input_metadata->>'candidate_id')::uuid END
WHERE r.use_case IN ('entity_matching','entity_matching_evaluation') AND r.status='succeeded'
UNION
SELECT (input_metadata->>'source_entity_id')::uuid,(input_metadata->>'target_entity_id')::uuid
FROM ai_run
WHERE use_case='entity_matching_evaluation' AND status='succeeded'
  AND input_metadata ? 'source_replay'
  AND pg_input_is_valid(input_metadata->>'source_entity_id','uuid')
  AND pg_input_is_valid(input_metadata->>'target_entity_id','uuid')
"""


class SourceLabels:
    """Group only identities that are linked by the audit's source proofs."""

    def __init__(self, same: list[Any], distinct: list[Any]) -> None:
        self.parents: dict[UUID, UUID] = {}
        for edge in same:
            a, b = sorted((self.root(edge.lhs), self.root(edge.rhs)))
            if a != b:
                self.parents[b] = a
        self.distinct: set[tuple[UUID, UUID]] = set()
        self.conflicts: set[UUID] = set()
        for edge in distinct:
            if edge.lhs is None or edge.rhs is None:
                continue
            a, b = self.pair(edge.lhs, edge.rhs)
            if a == b:
                self.conflicts.add(a)
            else:
                self.distinct.add((a, b))

    def root(self, entity: UUID) -> UUID:
        while entity in self.parents:
            parent = self.parents[entity]
            if parent in self.parents:
                self.parents[entity] = self.parents[parent]
            entity = parent
        return entity

    def pair(self, lhs: UUID, rhs: UUID) -> tuple[UUID, UUID]:
        a, b = self.root(lhs), self.root(rhs)
        return (a, b) if a < b else (b, a)

    def label(self, pair: tuple[UUID, UUID]) -> str:
        a, b = pair
        if a in self.conflicts or b in self.conflicts:
            return "conflicting_label"
        if a == b:
            return "same"
        if pair in self.distinct:
            return "distinct"
        return "unlabelled"

    def distinct_source_pairs(self) -> list[tuple[UUID, UUID]]:
        """Expand current distinct-work proofs through independently linked source entries."""
        members: dict[UUID, list[UUID]] = defaultdict(list)
        for entity in self.parents:
            members[self.root(entity)].append(entity)
        pairs = []
        for lhs, rhs in sorted(self.distinct):
            if self.label((lhs, rhs)) != "distinct":
                continue
            for left in [lhs, *members[lhs]]:
                for right in [rhs, *members[rhs]]:
                    pairs.append((min(left, right), max(left, right)))
        return pairs


def summary(counts: Counter[str]) -> dict[str, Any]:
    labelled_binds = counts["bind_same"] + counts["bind_distinct"]
    same_total = counts["bind_same"] + counts["withhold_same"]
    return {
        **counts,
        "precision_on_labelled_binds": (
            round(counts["bind_same"] / labelled_binds, 6) if labelled_binds else None
        ),
        "recall_on_labelled_same_works": (
            round(counts["bind_same"] / same_total, 6) if same_total else None
        ),
    }


def select_holdout(
    candidates: list[Any],
    labels: SourceLabels,
    *,
    max_per_label: int,
    previously_evaluated: set[tuple[UUID, UUID]] | None = None,
) -> tuple[Counter[str], list[tuple[str, Any]]]:
    """Freeze one example per independently known identity pair."""
    counts: Counter[str] = Counter()
    seen: set[tuple[UUID, UUID]] = set()
    ranked: dict[str, list[tuple[str, Any]]] = {"same": [], "distinct": []}
    for row in candidates:
        pair = labels.pair(row.left_entity_id, row.right_entity_id)
        if pair in seen:
            continue
        seen.add(pair)
        if previously_evaluated is not None and pair in previously_evaluated:
            counts["previously_evaluated"] += 1
            continue
        label = labels.label(pair)
        counts[label] += 1
        if label in ranked:
            rank = payload_hash({"sample": "catalogue-holdout-v1", "pair": list(map(str, pair))})
            ranked[label].append((rank, row))
    return counts, [
        (label, row)
        for label, rows in ranked.items()
        for _, row in sorted(rows, key=lambda entry: entry[0])[:max_per_label]
    ]


def select_related_challenges(
    candidates: list[Any],
    labels: SourceLabels,
    *,
    previously_evaluated: set[tuple[UUID, UUID]],
    limit: int,
) -> tuple[int, list[Any]]:
    """Retain the strongest unseen example of each independently distinct pair."""
    selected: dict[tuple[UUID, UUID], Any] = {}
    for row in candidates:
        pair = labels.pair(row.left_entity_id, row.right_entity_id)
        if pair not in previously_evaluated and labels.label(pair) == "distinct":
            selected.setdefault(pair, row)
    return len(selected), list(selected.values())[:limit]


async def screen_current_conflicts(
    session: AsyncSession,
    candidates: list[Any],
    labels: SourceLabels,
    previously_evaluated: set[tuple[UUID, UUID]],
) -> tuple[set[UUID], dict[str, dict[str, Any]]]:
    labelled = []
    for candidate in candidates:
        if not candidate_family(candidate.left_type, candidate.right_type):
            continue
        pair = labels.pair(candidate.left_entity_id, candidate.right_entity_id)
        if pair not in previously_evaluated and labels.label(pair) in {"same", "distinct"}:
            labelled.append(candidate)
    identifiers = list(
        dict.fromkeys(
            str(identifier)
            for candidate in labelled
            for identifier in (candidate.left_entity_id, candidate.right_entity_id)
        )
    )
    attributes = {}
    for start in range(0, len(identifiers), 500):
        attributes.update(await current_work_attributes(session, identifiers[start : start + 500]))
    blocked = set()
    for candidate in labelled:
        _, conflicts = ProviderCandidateService._compare(
            source=attributes[str(candidate.left_entity_id)],
            target=attributes[str(candidate.right_entity_id)],
        )
        if conflicts:
            blocked.add(candidate.id)
    return blocked, attributes


async def prepare_holdout(
    *,
    max_per_label: int,
    work_family: WorkFamily | None = None,
    source_pairs: tuple[SourcePair, ...] = (),
) -> dict[str, Any]:
    """Select deterministic cases and freeze the exact inference input fingerprints."""
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='90s'"))
        (policy,) = await fetch(
            session,
            """
            SELECT minimum_score,minimum_model_confidence,minimum_margin,
                   minimum_evidence_types,required_evaluation_precision
            FROM ai_policy WHERE use_case='entity_matching'
            """,
            {},
        )
        same = await fetch(session, SAME_WORK, {})
        distinct = await fetch(session, DISTINCT_WORK, {"relations": list(DISTINCT_RELATIONS)})
        parameters = {
            "version": POLICY_VERSION,
            "score": policy.minimum_score,
            "margin": policy.minimum_margin,
            "evidence_types": policy.minimum_evidence_types,
            "work_types": {
                "anime": ["anime"],
                "visual-novel": ["galgame", "game"],
            }.get(work_family)
            if work_family is not None
            else None,
        }
        candidates = await fetch(session, EVALUATION_CANDIDATES, parameters)
        labels = SourceLabels(same, distinct)
        evaluated = {
            labels.pair(row.left_entity_id, row.right_entity_id)
            for row in await fetch(session, EVALUATED_PAIRS, {})
        }
        related = [
            pair for pair in labels.distinct_source_pairs() if labels.pair(*pair) not in evaluated
        ]
        challenges = await fetch(
            session,
            RELATED_CHALLENGES,
            {
                **parameters,
                "left_ids": [pair[0] for pair in related],
                "right_ids": [pair[1] for pair in related],
            },
        )
        blocked, attributes = await screen_current_conflicts(
            session, candidates + challenges, labels, evaluated
        )
        samples = []
        inventory: Counter[str] = Counter()
        selection = []
        challenge_count = 0
        challenge_sample = []
        for family in WORK_FAMILIES if work_family is None else (work_family,):
            counts, selected = select_holdout(
                [
                    row
                    for row in candidates
                    if candidate_family(row.left_type, row.right_type) == family
                    and row.id not in blocked
                ],
                labels,
                max_per_label=max_per_label,
                previously_evaluated=evaluated,
            )
            total, related_sample = select_related_challenges(
                [
                    row
                    for row in challenges
                    if candidate_family(row.left_type, row.right_type) == family
                    and row.id not in blocked
                ],
                labels,
                previously_evaluated=evaluated,
                limit=max_per_label,
            )
            inventory.update(counts)
            selection.extend(selected)
            challenge_count += total
            challenge_sample.extend(related_sample)
            samples.extend(("candidate_threshold", label, row, family) for label, row in selected)
            samples.extend(("related_distinct", "distinct", row, family) for row in related_sample)
        cases = []
        for cohort, label, candidate, family in samples:
            payload, _ = await matching_input(session, candidate, attributes=attributes)
            cases.append(
                {
                    "candidate_id": str(candidate.id),
                    "cohort": cohort,
                    "expected": label,
                    "work_family": family,
                    "input_hash": payload_hash(payload),
                }
            )
        # A source-ID bind can pre-empt candidate creation. Re-rank unseen entries
        # without persisting a candidate or accepting labels from the caller.
        used = evaluated | {
            labels.pair(c.left_entity_id, c.right_entity_id) for _, _, c, _ in samples
        }
        counts_by_family = Counter(
            (family, label)
            for cohort, label, _, family in samples
            if cohort == "candidate_threshold"
        )
        for pair in source_pairs:
            key = labels.pair(pair.source, pair.target)
            expected = labels.label(key)
            if key in used or expected not in {"same", "distinct"}:
                continue
            if all(
                counts_by_family[f, expected] >= max_per_label
                for f in WORK_FAMILIES
                if work_family is None or work_family == f
            ):
                continue
            ranked = await replay(session, pair)
            if ranked is None:
                continue
            entry, payload, evidence_types = ranked
            kind = candidate_family(entry.left_type, entry.right_type)
            if (
                kind is None
                or (work_family and kind != work_family)
                or counts_by_family[kind, expected] >= max_per_label
            ):
                continue
            if (
                entry.score < policy.minimum_score
                or entry.runner_up_margin < policy.minimum_margin
                or evidence_types < policy.minimum_evidence_types
                or payload["hard_conflicts"]
                or await anime_coverage_conflict(session, left=pair.source, right=pair.target)
            ):
                continue
            used.add(key)
            counts_by_family[kind, expected] += 1
            cases.append(
                {
                    "candidate_id": str(pair.id),
                    "source_pair": pair.model_dump(mode="json"),
                    "cohort": "candidate_threshold",
                    "expected": expected,
                    "work_family": kind,
                    "input_hash": payload_hash(payload),
                }
            )
    manifest = {
        "format": "catalogue-holdout-v2",
        "candidate_policy": POLICY_VERSION,
        "prompt_version": PROMPT_VERSION,
        "model": settings.ai_model,
        "work_family": work_family,
        "minimum_score": str(policy.minimum_score),
        "minimum_model_confidence": str(policy.minimum_model_confidence),
        "minimum_margin": str(policy.minimum_margin),
        "minimum_evidence_types": policy.minimum_evidence_types,
        "required_precision": str(policy.required_evaluation_precision),
        "candidate_rows": len(candidates),
        "current_conflict_rows": {
            "candidate_threshold": sum(row.id in blocked for row in candidates),
            "related_distinct": sum(row.id in blocked for row in challenges),
        },
        "inventory": dict(inventory),
        "source_replays": sum("source_pair" in item for item in cases),
        "selected": dict(
            Counter(item["expected"] for item in cases if item["cohort"] == "candidate_threshold")
        ),
        "related_distinct": {"eligible_pairs": challenge_count, "selected": len(challenge_sample)},
        "cases": cases,
    }
    manifest["fingerprint"] = payload_hash(manifest)
    return manifest


async def audit(prompt: str | None) -> dict[str, Any]:
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='90s'"))
        rows = await fetch(
            session,
            """
            SELECT minimum_score,minimum_model_confidence,minimum_margin,
                   minimum_evidence_types,required_evaluation_precision
            FROM ai_policy WHERE use_case='entity_matching'
            """,
            {},
        )
        policy = rows[0]
        same = await fetch(session, SAME_WORK, {})
        distinct = await fetch(session, DISTINCT_WORK, {"relations": list(DISTINCT_RELATIONS)})
        predictions = await fetch(
            session,
            """
            WITH enough_evidence AS MATERIALIZED (
                SELECT candidate_id FROM match_evidence GROUP BY candidate_id
                HAVING count(DISTINCT evidence_type)>=:evidence_types
            )
            """
            + PREDICTIONS,
            {
                "score": policy.minimum_score,
                "confidence": policy.minimum_model_confidence,
                "margin": policy.minimum_margin,
                "evidence_types": policy.minimum_evidence_types,
                "prompt": prompt,
            },
        )
    labels = SourceLabels(same, distinct)
    cohorts: dict[tuple[str, ...], tuple[Counter[str], Counter[str]]] = defaultdict(
        lambda: (Counter(), Counter())
    )
    seen = set()
    for row in predictions:
        cohort = (row.policy_version, row.prompt_version, row.model)
        pair = labels.pair(row.lhs, row.rhs)
        key = (cohort, pair)
        if key in seen:
            continue
        seen.add(key)
        label = labels.label(pair)
        raw, gated = cohorts[cohort]
        bind = row.decision == "bind"
        raw[f"{'bind' if bind else 'withhold'}_{label}"] += 1
        gated[f"{'bind' if bind and row.passes_numeric_gate else 'withhold'}_{label}"] += 1
    return {
        "sample": "current_source_labels_joined_to_saved_proposals",
        "same_source_pairs": len(same),
        "distinct_source_pairs": len(distinct),
        "conflicting_label_groups": len(labels.conflicts),
        "required_precision": str(Decimal(policy.required_evaluation_precision)),
        "cohorts": [
            {
                "candidate_policy": key[0],
                "prompt": key[1],
                "model": key[2],
                "model_vote": summary(raw),
                "numeric_gate": summary(gated),
            }
            for key, (raw, gated) in sorted(cohorts.items())
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", help="Analyze only saved proposals from this prompt.")
    parser.add_argument("--prepare-holdout", type=Path, metavar="FILE")
    parser.add_argument(
        "--source-pairs",
        type=Path,
        help="JSON list of unlabelled source and target UUIDs to re-rank.",
    )
    parser.add_argument("--max-per-label", type=int, default=256)
    parser.add_argument("--work-family", choices=("anime", "visual-novel"))
    args = parser.parse_args()
    if args.max_per_label < 1:
        parser.error("--max-per-label must be positive")
    if args.work_family and not args.prepare_holdout:
        parser.error("--work-family requires --prepare-holdout")
    if args.prepare_holdout:
        manifest = asyncio.run(
            prepare_holdout(
                max_per_label=args.max_per_label,
                work_family=args.work_family,
                source_pairs=tuple(
                    SourcePair.model_validate(item)
                    for item in json.loads(args.source_pairs.read_text())
                )
                if args.source_pairs
                else (),
            )
        )
        with args.prepare_holdout.open("x", encoding="utf-8") as output:
            json.dump(manifest, output, ensure_ascii=False, indent=2)
            output.write("\n")
        report = {key: value for key, value in manifest.items() if key != "cases"}
    else:
        report = asyncio.run(audit(args.prompt))
    print(json.dumps(report, ensure_ascii=False))
