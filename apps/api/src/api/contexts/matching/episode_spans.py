"""Group separately dated runs into a complete Bangumi episode collection."""

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise
from unicodedata import normalize
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.matching.catalogue_reconciliation import _ROOTS
from api.contexts.matching.episode_sequences import (
    COLLECTIONS,
    apply_episode_partition,
    episode_dates,
    title_key,
)
from api.contexts.matching.partitions import EpisodeOverlap
from api.db import fetch

SEASON_SUFFIX = re.compile(r"\s+(?:[春夏秋冬][編篇]|(?:spring|summer|autumn|fall|winter) arc)$")

PARTS = f"""
{_ROOTS}, releases AS MATERIALIZED (
    SELECT provider.slug,rep.entity_id,coalesce(canonical.root,rep.entity_id) AS root,
           current.observation_id,profile.episode_count,profile.premiered_on,profile.ended_on,
           CASE profile.format WHEN 'TV_SHORT' THEN 'TV' ELSE profile.format END AS format,
           titles.values AS titles
    FROM anime_profile profile
    JOIN entity e ON e.id=profile.work_id AND e.lifecycle='active'
      AND e.visibility='public' AND e.audience<>'adult'
    JOIN entity_representation rep ON rep.entity_id=profile.work_id AND rep.is_active
    JOIN provider_record record ON record.id=rep.provider_record_id AND record.status='active'
    JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='anime'
    JOIN provider ON provider.id=ns.provider_id AND provider.is_enabled
      AND provider.slug IN ('anilist','mal')
    JOIN provider_current_observation current ON current.provider_record_id=record.id
      AND current.schema_name='index.work'
    JOIN provider_observation observation ON observation.id=current.observation_id
    JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    JOIN provider_revision revision ON revision.id=mapping.revision_id
    LEFT JOIN canonical ON canonical.member=rep.entity_id
    JOIN LATERAL (
      SELECT array_agg(DISTINCT name.text) AS values FROM entity_name name
      WHERE name.entity_id=rep.entity_id AND name.observation_id=current.observation_id
        AND NOT name.is_machine_generated AND (name.is_original OR name.kind='original')
    ) titles ON titles.values IS NOT NULL
    WHERE profile.episode_count>0 AND profile.premiered_on<=profile.ended_on
      AND profile.premiered_on=ANY(CAST(:dates AS date[]))
      AND profile.ended_on=ANY(CAST(:dates AS date[]))
      AND profile.format IN ('TV','TV_SHORT','ONA','OVA')
      AND CASE provider.slug WHEN 'anilist' THEN
        revision.payload->>'episodes'=profile.episode_count::text
        AND revision.payload->'startDate' @> jsonb_build_object(
          'year',extract(year FROM profile.premiered_on),
          'month',extract(month FROM profile.premiered_on),
          'day',extract(day FROM profile.premiered_on))
        AND revision.payload->'endDate' @> jsonb_build_object(
          'year',extract(year FROM profile.ended_on),'month',extract(month FROM profile.ended_on),
          'day',extract(day FROM profile.ended_on))
      ELSE
        revision.payload->>'num_episodes'=profile.episode_count::text
        AND revision.payload->>'start_date'=profile.premiered_on::text
        AND revision.payload->>'end_date'=profile.ended_on::text
      END
)
SELECT a.entity_id AS anilist,m.entity_id AS mal,a.observation_id AS anilist_observation,
       m.observation_id AS mal_observation,a.episode_count,a.premiered_on,a.ended_on,
       a.titles AS anilist_titles,m.titles AS mal_titles
FROM releases a JOIN releases m USING(root,episode_count,premiered_on,ended_on,format)
WHERE a.slug='anilist' AND m.slug='mal'
"""


def normalized_title(value: str) -> str:
    return "".join(char for char in normalize("NFKC", value).casefold() if char.isalnum())


def part_titles(values: list[str]) -> set[tuple[str, str]]:
    result = set()
    for value in values:
        original = " ".join(normalize("NFKC", value).casefold().split())
        full = normalized_title(original)
        series = normalized_title(title_key(SEASON_SUFFIX.sub("", original)))
        if len(series) >= 6 and series != full:
            result.add((full, series))
    return result


@dataclass(frozen=True, slots=True)
class DatedPart:
    anilist: UUID
    mal: UUID
    anilist_observation: UUID
    mal_observation: UUID
    count: int
    first: date
    last: date


@dataclass(frozen=True, slots=True)
class SpanMatch:
    whole: UUID
    work_observation: UUID
    episode_observation: UUID
    parts: tuple[DatedPart, ...]
    overlaps: tuple[EpisodeOverlap, ...]


async def discover_spans(session: AsyncSession) -> list[SpanMatch]:
    today = datetime.now(UTC).date()
    collections = await fetch(
        session,
        COLLECTIONS + " AND p.slug='bangumi' AND o.normalized_data->'complete'=to_jsonb(true)",
        {},
    )
    dated = [
        (row, days)
        for row in collections
        if len(days := episode_dates(row, today=today, allow_same_day=True)) > 1
    ]
    if not dated:
        return []
    dates = sorted({day for _, days in dated for day in days})
    by_title: dict[str, set[DatedPart]] = defaultdict(set)
    for row in await fetch(session, PARTS, {"dates": dates}):
        part = DatedPart(
            row.anilist,
            row.mal,
            row.anilist_observation,
            row.mal_observation,
            row.episode_count,
            row.premiered_on,
            row.ended_on,
        )
        for _, series in part_titles(row.anilist_titles) & part_titles(row.mal_titles):
            by_title[series].add(part)

    matches = []
    for row, days in dated:
        titles = {normalized_title(title) for title in row.titles}
        parts = {part for title in titles for part in by_title.get(title, ())}
        ranges = []
        for part in parts:
            start = bisect_left(days, part.first)
            end = bisect_right(days, part.last)
            if end - start == part.count and (days[start], days[end - 1]) == (
                part.first,
                part.last,
            ):
                ranges.append((start, end, part))
        ranges.sort(key=lambda item: (item[0], item[1]))
        if len(ranges) < 2 or ranges[0][0] != 0 or ranges[-1][1] != len(days):
            continue
        if any(previous[1] != following[0] for previous, following in pairwise(ranges)):
            continue
        matches.append(
            SpanMatch(
                row.entity_id,
                row.work_observation,
                row.episode_observation,
                tuple(part for _, _, part in ranges),
                tuple(
                    EpisodeOverlap(part.anilist, row.entity_id, 1, part.count, start + 1, end)
                    for start, end, part in ranges
                ),
            )
        )
    occurrences = Counter(part.anilist for match in matches for part in match.parts)
    return [match for match in matches if all(occurrences[p.anilist] == 1 for p in match.parts)]


async def apply_span_match(session: AsyncSession, match: SpanMatch) -> str:
    return await apply_episode_partition(
        session,
        sides=[tuple(part.anilist for part in match.parts), (match.whole,)],
        overlaps=match.overlaps,
        observations={
            match.work_observation,
            match.episode_observation,
            *(part.anilist_observation for part in match.parts),
            *(part.mal_observation for part in match.parts),
        },
        corroborated=tuple((part.anilist, part.mal) for part in match.parts),
        evidence={
            "proof": "corroborated_release_spans",
            "bangumi": {
                "work_observation": str(match.work_observation),
                "episode_observation": str(match.episode_observation),
            },
            "parts": [
                {
                    "anilist_observation": str(part.anilist_observation),
                    "mal_observation": str(part.mal_observation),
                    "first": part.first.isoformat(),
                    "last": part.last.isoformat(),
                    "episodes": part.count,
                }
                for part in match.parts
            ],
        },
    )


async def reconcile_spans(session: AsyncSession) -> Counter[str]:
    outcomes: Counter[str] = Counter()
    for match in await discover_spans(session):
        outcomes[await apply_span_match(session, match)] += 1
    return outcomes
