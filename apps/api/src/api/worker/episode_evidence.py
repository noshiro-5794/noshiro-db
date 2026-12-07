"""Schedule bounded episode refreshes for unresolved anime comparisons."""

from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.synchronization import campaigns, work_items
from api.contexts.synchronization.domain import ACTIVE
from api.db import fetch

CAMPAIGN_PREFIX = "catalogue-partition-evidence:"
PROVIDERS = ("anilist", "bangumi")
DAILY_LIMIT = 12

MISSING_COLLECTIONS = """
WITH RECURSIVE waiting(entity_id) AS (
    SELECT entity_id FROM catalogue_change WHERE phase='match'
    UNION
    SELECT m.source_entity_id FROM waiting w
    JOIN entity_identity_membership m ON m.target_entity_id=w.entity_id AND m.is_active
), candidates AS MATERIALIZED (
    SELECT DISTINCT c.id,c.left_entity_id,c.right_entity_id,c.score
    FROM waiting w
    CROSS JOIN LATERAL (
        SELECT id,left_entity_id,right_entity_id,score FROM match_candidate
        WHERE status='pending' AND score>=0.8 AND hard_conflicts='[]'::jsonb
          AND (left_entity_id=w.entity_id OR right_entity_id=w.entity_id) OFFSET 0
    ) c
), comparisons AS (
    SELECT c.score,a.external_id AS anilist_id,b.external_id AS bangumi_id
    FROM candidates c
    CROSS JOIN LATERAL (
        SELECT rep.entity_id,record.external_id,profile.episode_count
        FROM entity_representation rep JOIN entity e ON e.id=rep.entity_id
        JOIN anime_profile profile ON profile.work_id=e.id
        JOIN provider_record record ON record.id=rep.provider_record_id AND record.status='active'
        JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='anime'
        JOIN provider p ON p.id=ns.provider_id AND p.slug='anilist' AND p.is_enabled
          AND p.storage_policy<>'forbidden'
        WHERE rep.entity_id IN (c.left_entity_id,c.right_entity_id) AND rep.is_active
          AND e.lifecycle='active' AND e.visibility='public' AND e.audience<>'adult'
          AND profile.episode_count>0 AND profile.ended_on<CURRENT_DATE
        OFFSET 0
    ) a
    CROSS JOIN LATERAL (
        SELECT record.external_id,revision.payload,profile.episode_count
        FROM entity_representation rep JOIN entity e ON e.id=rep.entity_id
        JOIN anime_profile profile ON profile.work_id=e.id
        JOIN provider_record record ON record.id=rep.provider_record_id AND record.status='active'
        JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='subject'
        JOIN provider p ON p.id=ns.provider_id AND p.slug='bangumi' AND p.is_enabled
          AND p.storage_policy<>'forbidden'
        JOIN provider_current_observation current ON current.provider_record_id=record.id
          AND current.schema_name='index.work'
        JOIN provider_observation observation ON observation.id=current.observation_id
        JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
        JOIN provider_revision revision ON revision.id=mapping.revision_id
        WHERE rep.entity_id IN (c.left_entity_id,c.right_entity_id) AND rep.is_active
          AND rep.entity_id<>a.entity_id
          AND e.lifecycle='active' AND e.visibility='public' AND e.audience<>'adult'
          AND profile.episode_count>0
        OFFSET 0
    ) b
    WHERE a.episode_count<>b.episode_count OR (
       b.payload->>'eps' ~ '^[1-9][0-9]*$' AND b.payload->>'total_episodes' ~ '^[1-9][0-9]*$'
       AND b.payload->>'eps'<>b.payload->>'total_episodes'
    )
), targets AS MATERIALIZED (
    SELECT CASE :provider WHEN 'anilist' THEN anilist_id ELSE bangumi_id END AS external_id,
        max(score) AS score FROM comparisons GROUP BY 1
)
SELECT t.external_id FROM targets t
WHERE NOT EXISTS (
    SELECT 1 FROM provider p JOIN provider_namespace ns ON ns.provider_id=p.id
    JOIN provider_record record ON record.namespace_id=ns.id AND record.status='active'
      AND record.external_id=t.external_id
    JOIN provider_current_observation current ON current.provider_record_id=record.id
    JOIN provider_observation o ON o.id=current.observation_id
    WHERE p.slug=:provider AND (ns.slug,current.mapper,current.schema_name) IN (
        ('calendar','anilist.airing','index.schedule'),
        ('subject-episodes','bangumi.subject-episodes','index.work.episodes'))
      AND o.normalized_data->'complete'='true'::jsonb
) AND NOT EXISTS (
    SELECT 1 FROM sync_campaign c JOIN sync_work_item item ON item.campaign_id=c.id
      AND item.cursor=t.external_id
    WHERE c.provider_slug=:provider AND c.idempotency_key LIKE :prefix
      AND c.created_at>=now()-interval '30 days' AND item.attempt>0
)
ORDER BY t.score DESC,t.external_id LIMIT :limit
"""


async def missing_collections(session: AsyncSession, provider: str) -> list[str]:
    await session.execute(text("SET LOCAL jit=off"))
    rows = await fetch(
        session,
        MISSING_COLLECTIONS,
        {
            "provider": provider,
            "prefix": CAMPAIGN_PREFIX + "%",
            "limit": DAILY_LIMIT,
        },
    )
    return [row.external_id for row in rows]


async def due_campaign(session: AsyncSession, provider: str, today: date) -> UUID | None:
    await fetch(
        session,
        "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
        {"key": f"{CAMPAIGN_PREFIX}{provider}"},
    )
    rows = await fetch(
        session,
        """
        SELECT c.id,c.idempotency_key,c.status,
            (c.lease_expires_at IS NULL OR c.lease_expires_at<=now())
            AND coalesce(c.next_run_at,c.updated_at)<=now()-interval '5 minutes' AS due
        FROM sync_campaign c JOIN provider p ON p.slug=c.provider_slug
        WHERE provider_slug=:provider AND idempotency_key LIKE :prefix
          AND p.is_enabled AND p.storage_policy<>'forbidden'
        ORDER BY c.created_at DESC,c.id DESC LIMIT 1
        """,
        {"provider": provider, "prefix": CAMPAIGN_PREFIX + "%"},
    )
    key = CAMPAIGN_PREFIX + today.isoformat()
    if rows:
        latest = rows[0]
        if latest.status in ACTIVE:
            return UUID(str(latest.id)) if latest.due else None
        if latest.idempotency_key == key or latest.status == "paused":
            return None
    targets = await missing_collections(session, provider)
    if not targets:
        return None
    campaign = await campaigns.create_campaign(
        session,
        provider=provider,
        campaign_type="incremental",
        ai_mode="off",
        idempotency_key=key,
        parameters={"airing_refresh": True, "fetch_batch_size": 4, "step_budget_seconds": 90},
    )
    if await campaigns.transition(session, campaign, "queued", "discovering"):
        await work_items.enqueue_page(session, campaign, 0, targets)
        await campaigns.transition(session, campaign, "discovering", "fetching")
    return campaign
