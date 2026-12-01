"""Verify that differently partitioned releases cover the same source episodes."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.index import resolution
from api.contexts.matching.partitions import EpisodeOverlap, SeasonPart, align_partitions
from api.db import fetch

POLICY = "episode-partition-v1"

MAL_RELEASES = """
WITH representations AS MATERIALIZED (
  SELECT DISTINCT p.slug,r.external_id,e.entity_id,c.observation_id
  FROM entity_representation e JOIN provider_record r ON r.id=e.provider_record_id
  JOIN provider_namespace n ON n.id=r.namespace_id AND n.slug='anime'
  JOIN provider p ON p.id=n.provider_id AND p.slug IN ('mal','anilist') AND p.is_enabled
  JOIN provider_current_observation c ON c.provider_record_id=r.id AND c.schema_name='index.work'
  JOIN entity entity ON entity.id=e.entity_id AND entity.lifecycle='active'
    AND entity.visibility='public' AND entity.audience<>'adult'
  WHERE e.is_active AND r.status='active'
), whole AS MATERIALIZED (
  SELECT r.*,a.premiered_on,a.ended_on
  FROM representations r JOIN anime_profile a ON a.work_id=r.entity_id
  WHERE r.slug='mal' AND a.episode_count=2 AND a.premiered_on<a.ended_on AND a.ended_on<CURRENT_DATE
    AND r.external_id~'^[0-9]+$'
), references_mal AS MATERIALIZED (
  SELECT DISTINCT r.entity_id,r.observation_id,f.value#>>'{}' AS mal_id
  FROM representations r JOIN fact_evidence ev ON ev.observation_id=r.observation_id
  JOIN fact f ON f.id=ev.fact_id AND f.entity_id=r.entity_id AND f.status<>'rejected'
  JOIN predicate term ON term.id=f.predicate_id AND term.slug='anilist-id-mal'
  WHERE r.slug='anilist'
), anilist_single_episodes AS MATERIALIZED (
  SELECT r.entity_id,r.observation_id,detail.premiered_on
  FROM representations r JOIN anime_profile detail ON detail.work_id=r.entity_id
    AND detail.episode_count=1 AND detail.premiered_on=detail.ended_on
  JOIN provider_observation observation ON observation.id=r.observation_id
  JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
  JOIN provider_revision revision ON revision.id=mapping.revision_id
  CROSS JOIN LATERAL (
    SELECT jsonb_build_object(
      'year', extract(year FROM detail.premiered_on),
      'month', extract(month FROM detail.premiered_on),
      'day', extract(day FROM detail.premiered_on)
    ) AS day
  ) date_evidence
  WHERE r.slug='anilist'
    AND revision.payload->'startDate' @> date_evidence.day
    AND revision.payload->'endDate' @> date_evidence.day
), first_part AS MATERIALIZED (
  SELECT w.entity_id AS whole,r.entity_id AS first,w.observation_id AS whole_observation,
    r.observation_id AS first_observation,w.premiered_on,w.ended_on
  FROM whole w JOIN references_mal r ON r.mal_id=w.external_id
  JOIN anilist_single_episodes detail ON detail.entity_id=r.entity_id
    AND detail.observation_id=r.observation_id AND detail.premiered_on=w.premiered_on
  WHERE NOT EXISTS (SELECT 1 FROM references_mal other
                    WHERE other.mal_id=r.mal_id AND other.entity_id<>r.entity_id)
), matches AS (
  SELECT DISTINCT f.whole,f.first,following.entity_id AS second,
    f.whole_observation,f.first_observation,following.observation_id AS second_observation,
    f.premiered_on,f.ended_on
  FROM first_part f JOIN entity_relation rel ON
    ((rel.from_entity_id=f.first AND rel.relation_type='sequel')
      OR (rel.to_entity_id=f.first AND rel.relation_type='prequel'))
  JOIN anilist_single_episodes following ON following.entity_id=
    CASE WHEN rel.relation_type='sequel' THEN rel.to_entity_id ELSE rel.from_entity_id END
    AND following.premiered_on=f.ended_on
  WHERE EXISTS (SELECT 1 FROM entity_relation_evidence ev WHERE ev.relation_id=rel.id
    AND ev.observation_id IN (f.first_observation,following.observation_id))
  AND NOT EXISTS (SELECT 1 FROM references_mal other WHERE other.entity_id=following.entity_id
    AND other.mal_id<>(SELECT w.external_id FROM whole w WHERE w.entity_id=f.whole LIMIT 1))
)
SELECT * FROM matches m
WHERE NOT EXISTS (SELECT 1 FROM matches other WHERE other.whole=m.whole
                  AND (other.first,other.second)<>(m.first,m.second))
ORDER BY m.whole,m.first,m.second
"""


@dataclass(frozen=True, slots=True)
class DatedRelease:
    whole: UUID
    first: UUID
    second: UUID
    whole_observation: UUID
    first_observation: UUID
    second_observation: UUID
    premiered_on: date
    ended_on: date

    def overlaps(self) -> tuple[EpisodeOverlap, ...]:
        return align_partitions(
            [SeasonPart(self.whole, (self.premiered_on, self.ended_on))],
            [
                SeasonPart(self.first, (self.premiered_on,)),
                SeasonPart(self.second, (self.ended_on,)),
            ],
        )

    def evidence(self) -> dict[str, str]:
        return {
            "combined_observation": str(self.whole_observation),
            "first_observation": str(self.first_observation),
            "second_observation": str(self.second_observation),
            "first_release": self.premiered_on.isoformat(),
            "second_release": self.ended_on.isoformat(),
        }


async def discover_dated_releases(session: AsyncSession) -> list[DatedRelease]:
    rows = await fetch(session, MAL_RELEASES, {})
    return list(dict.fromkeys(DatedRelease(*row) for row in rows))


async def reconcile_dated_releases(session: AsyncSession) -> Counter[str]:
    outcomes: Counter[str] = Counter()
    for release in await discover_dated_releases(session):
        outcomes[await apply_dated_release(session, release)] += 1
    return outcomes


async def apply_overlap(
    session: AsyncSession, overlap: EpisodeOverlap, *, evidence: dict[str, Any]
) -> bool:
    left, right = overlap.left_entity_id, overlap.right_entity_id
    roots = await resolution.resolve(session, left), await resolution.resolve(session, right)
    if roots[0] == roots[1]:
        return False
    await fetch(
        session,
        "SELECT id FROM entity WHERE id=ANY(:ids) ORDER BY id FOR NO KEY UPDATE",
        {"ids": list(roots)},
    )
    if roots != (await resolution.resolve(session, left), await resolution.resolve(session, right)):
        return False
    a, b = sorted((left, right), key=str)
    existing = await fetch(
        session,
        "SELECT 1 FROM match_candidate WHERE left_entity_id=:left AND right_entity_id=:right"
        " AND status IN ('rejected','grouped') LIMIT 1",
        {"left": a, "right": b},
    )
    if existing:
        return False
    rows = await fetch(
        session,
        """
        INSERT INTO match_candidate
          (id,left_entity_id,right_entity_id,score,runner_up_margin,policy_version,status,
           hard_conflicts,created_at,updated_at)
        VALUES (gen_random_uuid(),:left,:right,1,1,:policy,'pending','[]'::jsonb,now(),now())
        ON CONFLICT (left_entity_id,right_entity_id,policy_version) DO NOTHING RETURNING id
        """,
        {"left": a, "right": b, "policy": POLICY},
    )
    if not rows:
        return False
    await fetch(
        session,
        """
        INSERT INTO match_evidence
          (candidate_id,evidence_type,value,weight,created_at,updated_at)
        VALUES (:id,'episode_partition',CAST(:value AS jsonb),1,now(),now()) RETURNING id
        """,
        {"id": rows[0].id, "value": json.dumps(evidence)},
    )
    await resolution.decide(
        session,
        candidate_id=rows[0].id,
        outcome="group",
        decided_by="episode_partition",
        reason="Current source evidence identifies corresponding episode ranges across releases.",
    )
    for source, target, first, last, other_first, other_last, source_member, target_member in (
        (
            *roots,
            overlap.left_first,
            overlap.left_last,
            overlap.right_first,
            overlap.right_last,
            left,
            right,
        ),
        (
            *reversed(roots),
            overlap.right_first,
            overlap.right_last,
            overlap.left_first,
            overlap.left_last,
            right,
            left,
        ),
    ):
        await fetch(
            session,
            """
            UPDATE entity_relation SET qualifiers=qualifiers||CAST(:scope AS jsonb),updated_at=now()
            WHERE from_entity_id=:source AND to_entity_id=:target AND relation_type='same-season'
            RETURNING id
            """,
            {
                "source": source,
                "target": target,
                "scope": json.dumps(
                    {
                        "episode_coverage": {
                            "source_entity_id": str(source_member),
                            "target_entity_id": str(target_member),
                            "source": [first, last],
                            "target": [other_first, other_last],
                            "policy": POLICY,
                        }
                    }
                ),
            },
        )
    return True


async def apply_dated_release(session: AsyncSession, item: DatedRelease) -> str:
    whole, first, second = [
        await resolution.resolve(session, work) for work in (item.whole, item.first, item.second)
    ]
    await fetch(
        session,
        "SELECT id FROM entity WHERE id=ANY(:ids) ORDER BY id FOR UPDATE",
        {"ids": list({whole, first, second, item.whole, item.first, item.second})},
    )
    if (whole, first, second) != tuple(
        [await resolution.resolve(session, work) for work in (item.whole, item.first, item.second)]
    ):
        return "membership_changed"
    if second in {whole, first}:
        return "shared_part_identity"
    if whole != first and await fetch(
        session,
        """
        SELECT 1 FROM entity_relation WHERE from_entity_id=:whole AND to_entity_id=ANY(:parts)
          AND relation_type='same-season' AND qualifiers->'episode_coverage' IS NOT NULL
        HAVING count(*)=2
        """,
        {"whole": whole, "parts": [first, second]},
    ):
        return "already_grouped"

    current = await fetch(
        session,
        """
        SELECT current.observation_id FROM provider_current_observation current
        JOIN provider_record record ON record.id=current.provider_record_id
        WHERE current.observation_id=ANY(:observations) AND record.status='active'
        ORDER BY current.observation_id
        FOR SHARE OF current,record
        """,
        {"observations": [item.whole_observation, item.first_observation, item.second_observation]},
    )
    profiles = await fetch(
        session,
        """
        SELECT work_id,episode_count,premiered_on,ended_on FROM anime_profile
        WHERE work_id=ANY(:works) ORDER BY work_id FOR SHARE
        """,
        {"works": [item.whole, item.first, item.second]},
    )
    expected = {
        item.whole: (2, item.premiered_on, item.ended_on),
        item.first: (1, item.premiered_on, item.premiered_on),
        item.second: (1, item.ended_on, item.ended_on),
    }
    if (
        len(current) != 3
        or {row.work_id: (row.episode_count, row.premiered_on, row.ended_on) for row in profiles}
        != expected
    ):
        return "source_evidence_changed"

    try:
        async with session.begin_nested():
            if whole == first:
                members = await resolution.cluster_ids(session, whole)
                extra_members = members - {item.whole, item.first}
                if extra_members and not await first_part_members(session, item, extra_members):
                    return "existing_cluster_needs_review"
                conflicts = await fetch(
                    session,
                    "SELECT 1 FROM user_library_entry WHERE entity_id=ANY(:members) LIMIT 1",
                    {"members": list(members)},
                )
                if conflicts:
                    return "saved_work_needs_review"
                legacy = await fetch(
                    session,
                    """
                    SELECT event.id FROM entity_identity_membership member
                    JOIN entity_merge_event event ON event.id=member.merge_event_id
                    JOIN candidate_decision decision
                      ON decision.decision_data->>'merge_event_id'=event.id::text
                    WHERE member.is_active AND decision.decided_by='official_mal_id'
                      AND ((member.source_entity_id=:whole AND member.target_entity_id=:first)
                       OR (:two_members AND member.source_entity_id=:first
                                         AND member.target_entity_id=:whole))
                    """,
                    {"whole": item.whole, "first": item.first, "two_members": not extra_members},
                )
                if len(legacy) != 1:
                    return "unverified_merge_history"
                await resolution.split(
                    session,
                    merge_event_id=legacy[0].id,
                    reason="The two dated installments correspond to separate works in AniList.",
                )
            for overlap in item.overlaps():
                if not await apply_overlap(session, overlap, evidence=item.evidence()):
                    raise resolution.ResolutionError(
                        "Episode coverage conflicts with an existing decision."
                    )
    except resolution.ResolutionError:
        return "decision_conflict"
    return "repaired" if whole == first else "grouped"


async def first_part_members(session: AsyncSession, item: DatedRelease, members: set[UUID]) -> bool:
    """Additional sources agree with the first part and will survive a leaf split."""
    if await fetch(
        session,
        "SELECT 1 FROM entity_identity_membership WHERE target_entity_id=:whole AND is_active",
        {"whole": item.whole},
    ):
        return False
    rows = await fetch(
        session,
        """
        SELECT a.work_id FROM anime_profile a
        WHERE a.work_id=ANY(:members) AND a.episode_count=1 AND a.premiered_on=:first
          AND (a.ended_on IS NULL OR a.ended_on=:first)
          AND EXISTS (
            SELECT 1 FROM entity_representation e
            JOIN provider_record r ON r.id=e.provider_record_id
            JOIN provider_current_observation current ON current.provider_record_id=r.id
            WHERE e.entity_id=a.work_id AND e.is_active AND r.status='active'
              AND current.schema_name='index.work'
          )
        ORDER BY a.work_id FOR SHARE OF a
        """,
        {"members": list(members), "first": item.premiered_on},
    )
    return {row.work_id for row in rows} == members
