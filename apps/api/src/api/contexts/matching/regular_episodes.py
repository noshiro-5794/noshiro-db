"""Corroborate an anime identity when Bangumi's count includes specials."""

import json
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.matching.episode_sequences import COLLECTIONS, episode_dates
from api.db import fetch

SOURCES = """
WITH coverage AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset(CAST(:coverage AS jsonb)) AS row(
        work_id uuid,work_observation uuid,episode_observation uuid,
        regular_count integer,declared_count integer,collection_count integer,
        first_day date,last_day date
    )
), titles AS MATERIALIZED (
    SELECT DISTINCT b.entity_id,b.root,b.observation_id,b.folded_title,c.episode_observation,
           c.regular_count,c.first_day,c.last_day
    FROM coverage c JOIN catalogue_original_names b
      ON b.provider='bangumi' AND b.work_type='anime'
        AND b.entity_id=c.work_id AND b.observation_id=c.work_observation
    JOIN provider_observation o ON o.id=b.observation_id
    JOIN mapping_run m ON m.id=o.mapping_run_id
    JOIN provider_revision r ON r.id=m.revision_id
    WHERE char_length(b.folded_title)>=6 AND r.payload->>'platform'='TV'
      AND r.payload->>'date'=c.first_day::text
      AND r.payload->>'eps'=c.declared_count::text
      AND r.payload->>'total_episodes'=c.collection_count::text
), releases AS MATERIALIZED (
    SELECT DISTINCT n.provider,n.entity_id,n.root,n.observation_id,n.folded_title,
           a.premiered_on,a.ended_on,a.episode_count,r.payload
    FROM catalogue_original_names n JOIN anime_profile a ON a.work_id=n.entity_id
    JOIN provider_observation o ON o.id=n.observation_id
    JOIN mapping_run m ON m.id=o.mapping_run_id
    JOIN provider_revision r ON r.id=m.revision_id
    WHERE n.work_type='anime' AND n.provider IN ('mal','anilist')
      AND a.format IN ('TV','TV_SHORT') AND a.ended_on>=a.premiered_on
      AND EXISTS (SELECT 1 FROM titles b WHERE b.folded_title=n.folded_title
        AND a.premiered_on BETWEEN b.first_day AND b.first_day+1)
      AND CASE n.provider WHEN 'mal' THEN
        r.payload->>'num_episodes'=a.episode_count::text
        AND r.payload->>'start_date'=a.premiered_on::text
        AND r.payload->>'end_date'=a.ended_on::text
      ELSE
        r.payload->>'episodes'=a.episode_count::text
        AND r.payload->'startDate' @> jsonb_build_object(
          'year',extract(year FROM a.premiered_on),'month',extract(month FROM a.premiered_on),
          'day',extract(day FROM a.premiered_on))
        AND r.payload->'endDate' @> jsonb_build_object(
          'year',extract(year FROM a.ended_on),'month',extract(month FROM a.ended_on),
          'day',extract(day FROM a.ended_on))
      END
)
SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       a.entity_id AS anilist_id,a.root AS anilist_root,a.observation_id AS anilist_observation,
       m.entity_id AS mal_id,m.observation_id AS mal_observation,b.folded_title AS attested_title,
       b.episode_observation,b.regular_count,b.first_day-a.premiered_on AS date_offset
FROM titles b
JOIN releases a ON a.provider='anilist' AND a.folded_title=b.folded_title
  AND a.episode_count=b.regular_count AND a.root<>b.root
  AND a.premiered_on BETWEEN b.first_day AND b.first_day+1
  AND a.ended_on=b.last_day+(a.premiered_on-b.first_day)
JOIN releases m ON m.provider='mal' AND m.root=a.root AND m.folded_title=a.folded_title
  AND (m.premiered_on,m.ended_on,m.episode_count)=(a.premiered_on,a.ended_on,a.episode_count)
WHERE (
    a.premiered_on=b.first_day OR (
        m.payload#>>'{broadcast,start_time}' ~ '^0[0-5]:[0-5][0-9]$'
        AND lower(m.payload#>>'{broadcast,day_of_the_week}') IN (
            lower(to_char(a.premiered_on,'FMDay')),lower(to_char(a.ended_on,'FMDay'))
        )
    )
)
AND NOT EXISTS (
    SELECT 1 FROM catalogue_original_names rival JOIN anime_profile a2 ON a2.work_id=rival.entity_id
    WHERE rival.work_type='anime' AND rival.folded_title=b.folded_title
      AND rival.entity_id NOT IN (b.entity_id,a.entity_id,m.entity_id)
      AND a2.premiered_on BETWEEN b.first_day AND b.first_day+1
)
"""


async def coverage_parameters(session: AsyncSession) -> str:
    rows = await fetch(
        session,
        COLLECTIONS
        + """
        AND p.slug='bangumi' AND o.normalized_data->'complete'=to_jsonb(true)
        AND jsonb_typeof(revision.payload->'items')='array'
        AND revision.payload->'items' @> jsonb_build_array(jsonb_build_object('type',1))
        """,
        {},
    )
    today = datetime.now(UTC).date()
    releases = []
    for row in rows:
        types = [item.get("type") for item in row.episodes if isinstance(item, dict)]
        if len(types) != len(row.episodes) or any(type(value) is not int for value in types):
            continue
        ids = {
            item["id"] for item in row.episodes if type(item.get("id")) is int and item["id"] > 0
        }
        if len(ids) != len(types):
            continue
        regular_count = types.count(0)
        if not 1 < regular_count < row.episode_count <= regular_count + types.count(1):
            continue
        dates = episode_dates(row, today=today, allow_same_day=True, expected_count=regular_count)
        if dates:
            releases.append(
                {
                    "work_id": str(row.entity_id),
                    "work_observation": str(row.work_observation),
                    "episode_observation": str(row.episode_observation),
                    "regular_count": regular_count,
                    "declared_count": row.episode_count,
                    "collection_count": len(types),
                    "first_day": dates[0].isoformat(),
                    "last_day": dates[-1].isoformat(),
                }
            )
    return json.dumps(releases)
