"""Pending identity candidates that can still change a catalogue work."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.identity.resolution import MAX_REDIRECT_DEPTH
from api.contexts.matching.distinct_works import DISTINCT_RELATIONS
from api.contexts.matching.prompt import PROMPT_VERSION
from api.db import fetch

ANIME_SOURCES = {"anilist": "anime", "mal": "anime", "bangumi": "subject"}
GAME_SOURCES = {"bangumi": "subject", "vndb": "vn"}


async def pending_counterparts(
    session: AsyncSession, members: set[UUID], work_type: str
) -> list[Any]:
    """Return the strongest viable pending comparison per outside identity."""
    supported = ANIME_SOURCES if work_type == "anime" else GAME_SOURCES
    families = ("anime",) if work_type == "anime" else ("galgame", "game")
    return await fetch(
        session,
        """
        WITH RECURSIVE sources(slug, namespace) AS (
          SELECT * FROM unnest(CAST(:slugs AS text[]), CAST(:namespaces AS text[]))
        ), pending AS MATERIALIZED (
          SELECT c.id,c.policy_version,c.score,c.runner_up_margin,c.updated_at,
                 CASE WHEN c.left_entity_id=ANY(:members) THEN c.right_entity_id
                      ELSE c.left_entity_id END AS outside
          FROM match_candidate c
          WHERE c.status='pending' AND c.hard_conflicts='[]'::jsonb AND c.score>=0.8
            AND (c.left_entity_id=ANY(:members) OR c.right_entity_id=ANY(:members))
            AND NOT (c.left_entity_id=ANY(:members) AND c.right_entity_id=ANY(:members))
        ), redirects(member, root, depth) AS (
          SELECT DISTINCT outside, outside, 0 FROM pending
          UNION ALL
          SELECT r.member, m.target_entity_id, r.depth+1
          FROM redirects r JOIN entity_identity_membership m ON m.source_entity_id=r.root
          WHERE m.is_active AND r.depth<:max_depth
        ), roots AS MATERIALIZED (
          SELECT DISTINCT ON (member) member,root FROM redirects ORDER BY member,depth DESC
        ), groups(root, member) AS (
          SELECT DISTINCT root,root FROM roots WHERE NOT root=ANY(:members)
          UNION
          SELECT g.root,m.source_entity_id FROM groups g CROSS JOIN LATERAL (
            SELECT m.source_entity_id FROM entity_identity_membership m
            WHERE m.target_entity_id=g.member AND m.is_active OFFSET 0
          ) m
        ), relevant(member) AS (
          SELECT unnest(CAST(:members AS uuid[])) UNION SELECT member FROM groups
        ), records AS MATERIALIZED (
          SELECT item.member AS entity_id,record.slug
          FROM relevant item CROSS JOIN LATERAL (
            SELECT p.slug FROM entity_representation e JOIN provider_record r
              ON r.id=e.provider_record_id AND r.status='active'
            JOIN provider_namespace n ON n.id=r.namespace_id
            JOIN provider p ON p.id=n.provider_id AND p.is_enabled
            JOIN sources s ON s.slug=p.slug AND s.namespace=n.slug
            WHERE e.entity_id=item.member AND e.is_active OFFSET 0
          ) record
        ), eligible AS (
          SELECT g.root FROM groups g JOIN records r ON r.entity_id=g.member
          CROSS JOIN LATERAL (
            SELECT 1 FROM work w JOIN entity e ON e.id=w.entity_id AND e.lifecycle='active'
            WHERE w.entity_id=g.root AND w.work_type=ANY(CAST(:families AS text[])) OFFSET 0
          ) work
          GROUP BY g.root
          HAVING NOT bool_or(r.slug IN (SELECT slug FROM records WHERE entity_id=ANY(:members)))
        ), distinct_members AS MATERIALIZED (
          SELECT CASE WHEN rel.from_entity_id=ANY(:members) THEN rel.to_entity_id
                      ELSE rel.from_entity_id END AS member
          FROM entity_relation rel
          WHERE rel.relation_type=ANY(CAST(:relations AS text[]))
            AND (rel.from_entity_id=ANY(:members) OR rel.to_entity_id=ANY(:members))
            AND (rel.relation_type='same-season' OR EXISTS (
              SELECT 1 FROM entity_relation_evidence ev
              JOIN provider_current_observation current ON current.observation_id=ev.observation_id
              JOIN provider_record record ON record.id=current.provider_record_id
              WHERE ev.relation_id=rel.id AND record.status='active'
            ))
        ), best AS (
          SELECT DISTINCT ON (r.root) c.id,c.policy_version,c.score,c.runner_up_margin,c.updated_at
          FROM pending c JOIN roots r ON r.member=c.outside JOIN eligible e ON e.root=r.root
          WHERE NOT EXISTS (
            SELECT 1 FROM groups g JOIN distinct_members d ON d.member=g.member WHERE g.root=r.root
          )
          ORDER BY r.root,c.score DESC,c.runner_up_margin DESC,c.id
        )
        SELECT best.id,best.policy_version,best.score,best.runner_up_margin, EXISTS (
          SELECT 1 FROM ai_proposal p JOIN ai_run r ON r.id=p.run_id
          WHERE p.match_candidate_id=best.id AND r.status='succeeded'
            AND p.status='pending' AND p.created_at>=best.updated_at
            AND r.prompt_version=:prompt AND r.model=:model
        ) AS evaluated
        FROM best ORDER BY best.score DESC,best.runner_up_margin DESC,best.id
        """,
        {
            "members": list(members),
            "slugs": list(supported),
            "namespaces": list(supported.values()),
            "families": list(families),
            "relations": list(DISTINCT_RELATIONS),
            "max_depth": MAX_REDIRECT_DEPTH,
            "prompt": PROMPT_VERSION,
            "model": settings.ai_model,
        },
    )
