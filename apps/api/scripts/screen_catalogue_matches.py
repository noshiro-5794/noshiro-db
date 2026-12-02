"""Screen unresolved work pairs against current evidence in bounded batches."""

import argparse
import asyncio
import json
import unicodedata
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Any

from sqlalchemy import text

from api.config import settings
from api.contexts.matching.domain import MatchProposal
from api.db import fetch
from api.shared.ai import AIError, complete_json
from api.shared.ai_availability import provider_available
from api.shared.inference import fail_run, finish_run, start_run
from api.worker.candidates import ProviderCandidateService
from api.worker.session import session_scope

USE_CASE = "entity_matching"
PROMPT_VERSION = "entity-match-signal-shadow-v3"
SYSTEM = (
    "Judge whether two catalogue records describe the same whole work. The input contains only "
    "catalogue comparison signals, and missing values are unknown. A title agreement requires "
    "independent release timing, episode coverage, or media format corroboration. Different "
    "season or episode coverage may indicate a partial overlap, which is a group decision. "
    "Return only JSON with decision (bind, group, reject, or abstain), confidence from 0 to 1, "
    "and reason. Abstain when remakes, ports, split seasons, or sparse evidence could explain "
    "an apparent match. Treat similarity as a ranking signal."
)

PAIRS = """
WITH RECURSIVE walk(member,root,depth) AS (
    SELECT source_entity_id,target_entity_id,1
    FROM entity_identity_membership WHERE is_active
    UNION ALL
    SELECT walk.member,m.target_entity_id,walk.depth+1
    FROM walk JOIN entity_identity_membership m ON m.source_entity_id=walk.root
    WHERE m.is_active AND walk.depth<32
), roots AS MATERIALIZED (
    SELECT DISTINCT ON (member) member,root FROM walk ORDER BY member,depth DESC
), saved AS MATERIALIZED (
    SELECT DISTINCT coalesce(r.root,l.entity_id) AS id
    FROM user_library_entry l LEFT JOIN roots r ON r.member=l.entity_id
), waiting AS MATERIALIZED (
    SELECT DISTINCT coalesce(r.root,c.entity_id) AS id
    FROM catalogue_change c LEFT JOIN roots r ON r.member=c.entity_id
    WHERE c.trigger='metadata_backfill' AND c.phase='match'
), sources AS MATERIALIZED (
    SELECT DISTINCT coalesce(r.root,e.entity_id) AS id,p.slug
    FROM entity_representation e
    JOIN provider_record pr ON pr.id=e.provider_record_id AND pr.status='active'
    JOIN provider_namespace n ON n.id=pr.namespace_id
    JOIN provider p ON p.id=n.provider_id
    LEFT JOIN roots r ON r.member=e.entity_id
    WHERE e.is_active AND p.slug IN ('anilist','bangumi','mal','vndb')
), coverage AS MATERIALIZED (
    SELECT id,bool_or(slug='anilist') AS anilist,bool_or(slug='mal') AS mal,
           bool_or(slug='bangumi') AS bangumi,array_agg(slug) AS providers
    FROM sources GROUP BY id
), pending AS MATERIALIZED (
    SELECT c.id,c.left_entity_id,c.right_entity_id,c.score,c.runner_up_margin,
           coalesce(l.root,c.left_entity_id) AS lhs,coalesce(r.root,c.right_entity_id) AS rhs
    FROM match_candidate c
    LEFT JOIN roots l ON l.member=c.left_entity_id
    LEFT JOIN roots r ON r.member=c.right_entity_id
    WHERE c.status='pending' AND c.hard_conflicts='[]'::jsonb
), eligible AS (
    SELECT p.*,least(lhs,rhs) AS a,greatest(lhs,rhs) AS b,
           l.id IN (SELECT id FROM saved) OR r.id IN (SELECT id FROM saved) AS saved,
           ((l.anilist AND l.mal AND NOT l.bangumi AND r.bangumi) OR
            (r.anilist AND r.mal AND NOT r.bangumi AND l.bangumi)) AS extends_bangumi
    FROM pending p JOIN coverage l ON l.id=p.lhs JOIN coverage r ON r.id=p.rhs
    JOIN work lw ON lw.entity_id=l.id JOIN work rw ON rw.entity_id=r.id
    WHERE p.lhs<>p.rhs AND NOT (l.providers && r.providers)
      AND (NOT :backfill_only OR (p.score>=0.8 AND
           (p.lhs IN (SELECT id FROM waiting) OR p.rhs IN (SELECT id FROM waiting))))
      AND ((lw.work_type='anime' AND rw.work_type='anime')
        OR (lw.work_type IN ('galgame','game') AND rw.work_type IN ('galgame','game')))
), selected AS (
    SELECT DISTINCT ON (a,b) * FROM eligible
    WHERE NOT :bangumi_only OR extends_bangumi
    ORDER BY a,b,score DESC,runner_up_margin DESC,id
)
SELECT id,left_entity_id,right_entity_id,score,runner_up_margin,extends_bangumi,saved
FROM selected ORDER BY saved DESC,extends_bangumi DESC,score DESC,id
"""


def title_key(title: str) -> str:
    return "".join(
        letter for letter in unicodedata.normalize("NFKC", title).casefold() if letter.isalnum()
    )


def day_gap(left: str | None, right: str | None) -> int | None:
    if not left or not right:
        return None
    try:
        return abs((date.fromisoformat(left) - date.fromisoformat(right)).days)
    except ValueError:
        return None


def agreement(left: Any, right: Any) -> bool | None:
    return left == right if left and right else None


def signals(row: Any, attributes: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    left = attributes[str(row.left_entity_id)]
    right = attributes[str(row.right_entity_id)]
    left_names = {title_key(title) for title in left["names"]}
    right_names = {title_key(title) for title in right["names"]}
    shared = bool((left_names & right_names) - {""})
    if not left_names or not right_names or (not shared and row.score < Decimal("0.8")):
        return None
    days = day_gap(left["release_date"], right["release_date"])
    episodes = agreement(left["episode_count"], right["episode_count"])
    media = agreement(left["platform"], right["platform"])
    if not (days is not None or episodes is not None or media is not None):
        return None
    return {
        "candidate_similarity": round(float(row.score), 3),
        "runner_up_gap": round(float(row.runner_up_margin), 3),
        "exact_normalized_title_overlap": shared,
        "release_day_gap": min(days, 3650) if days is not None else None,
        "episode_counts_match": episodes,
        "platform_or_format_matches": media,
    }


def fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


async def prior_runs(session: Any, ids: list[str]) -> set[tuple[str, str]]:
    rows = await fetch(
        session,
        """
        SELECT input_metadata->>'candidate_id' AS candidate_id,input_hash FROM ai_run
        WHERE use_case=:use_case AND prompt_version=ANY(:versions)
          AND input_metadata->>'candidate_id'=ANY(:ids)
          AND (status='succeeded' OR created_at>now()-interval '1 hour')
        """,
        {
            "use_case": USE_CASE,
            "versions": ["entity-match-signal-shadow-v2", PROMPT_VERSION],
            "ids": ids,
        },
    )
    return {(row.candidate_id, row.input_hash) for row in rows}


async def assess(candidate_id: str, payload: dict[str, Any]) -> str:
    run = await start_run(
        payload=payload,
        use_case=USE_CASE,
        prompt_version=PROMPT_VERSION,
        metadata={"candidate_id": candidate_id, "shadow": True, "derived_signals": True},
    )
    try:
        result, usage = await complete_json(system=SYSTEM, payload=payload, disable_reasoning=True)
        proposal = MatchProposal.model_validate(result)
        await finish_run(run, proposal.model_dump(mode="json"), usage)
        return proposal.decision
    except (AIError, ValueError) as error:
        await fail_run(run, error)
        if isinstance(error, AIError) and error.status_code in {401, 402, 403, 429}:
            return "provider_limited"
        return "model_failed"


async def screen(*, bangumi_only: bool, max_model_calls: int = 0) -> None:
    if max_model_calls and (
        not settings.ai_base_url or not settings.ai_api_key or not await provider_available()
    ):
        print(json.dumps({"status": "model_unavailable"}), flush=True)
        return
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='90s'"))
        rows = await fetch(session, PAIRS, {"bangumi_only": bangumi_only, "backfill_only": False})
    print(
        json.dumps(
            {"status": "screening", "candidates": len(rows), "max_model_calls": max_model_calls}
        ),
        flush=True,
    )
    counters: Counter[str] = Counter()
    consecutive_failures = 0
    for start in range(0, len(rows), 400):
        batch = rows[start : start + 400]
        sources = list(
            dict.fromkeys(
                str(entity) for row in batch for entity in (row.left_entity_id, row.right_entity_id)
            )
        )
        async with session_scope() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL statement_timeout='25s'"))
            attributes = await ProviderCandidateService(session)._attributes_for_entities(
                sources, include_links=False
            )
            previous = (
                await prior_runs(session, [str(row.id) for row in batch])
                if counters["model_calls"] < max_model_calls
                else set()
            )
        proposals = []
        for row in batch:
            features = signals(row, attributes)
            counters["checked"] += 1
            counters["ready" if features is not None else "limited_evidence"] += 1
            if row.extends_bangumi:
                counters["bangumi_checked"] += 1
                counters["bangumi_ready"] += int(features is not None)
            if features is not None and counters["model_calls"] < max_model_calls:
                if (str(row.id), fingerprint(features)) in previous:
                    counters["model_reused"] += 1
                else:
                    proposals.append((str(row.id), features))
        remaining = max_model_calls - counters["model_calls"]
        if remaining > 0:
            proposals = proposals[:remaining]
            for offset in range(0, len(proposals), 4):
                group = proposals[offset : offset + 4]
                decisions = await asyncio.gather(*(assess(*item) for item in group))
                counters["model_calls"] += len(decisions)
                counters.update(decisions)
                for decision in decisions:
                    consecutive_failures = (
                        consecutive_failures + 1 if decision == "model_failed" else 0
                    )
                if "provider_limited" in decisions or consecutive_failures >= 5:
                    print(json.dumps({"status": "model_paused", **counters}), flush=True)
                    return
        if counters["checked"] % 4000 == 0:
            print(json.dumps({"status": "screening", **counters}), flush=True)
    print(json.dumps({"status": "complete", **counters}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bangumi-only", action="store_true")
    parser.add_argument("--max-model-calls", type=int, default=0)
    args = parser.parse_args()
    if args.max_model_calls < 0:
        parser.error("--max-model-calls must be non-negative")
    asyncio.run(screen(bangumi_only=args.bangumi_only, max_model_calls=args.max_model_calls))


if __name__ == "__main__":
    main()
