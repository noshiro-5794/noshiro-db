"""Match differently divided anime runs using current episode collections."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any
from unicodedata import normalize
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.index import resolution
from api.contexts.matching.episode_coverage import apply_overlap
from api.contexts.matching.partitions import EpisodeOverlap, SeasonPart, align_partitions
from api.db import fetch

SUFFIX = re.compile(
    r"(?:\s+(?:season|part|cour)\s+\d+|\s+\d+(?:st|nd|rd|th)\s+season|"
    r"\s*第\s*\d+\s*[期部季]|\s*[前後]編)+$"
)
AIRING_ZONES = {
    "JP": ZoneInfo("Asia/Tokyo"),
    "CN": ZoneInfo("Asia/Shanghai"),
    "TW": ZoneInfo("Asia/Taipei"),
    "KR": ZoneInfo("Asia/Seoul"),
}

COLLECTIONS = """
SELECT p.slug AS provider, e.entity_id, detail.observation_id AS work_observation,
       current.observation_id AS episode_observation, profile.episode_count,
       CASE p.slug WHEN 'anilist' THEN revision.payload->'schedule'
                   ELSE revision.payload->'items' END AS episodes,
       coalesce(work_revision.payload->>'countryOfOrigin',
                revision.payload#>>'{media,countryOfOrigin}') AS country,
       titles.values AS titles
FROM provider_current_observation current
JOIN provider_record collection ON collection.id=current.provider_record_id
  AND collection.status='active'
JOIN provider_namespace collection_ns ON collection_ns.id=collection.namespace_id
JOIN provider p ON p.id=collection_ns.provider_id AND p.is_enabled
JOIN provider_namespace work_ns ON work_ns.provider_id=p.id
JOIN provider_record work_record ON work_record.namespace_id=work_ns.id
  AND work_record.external_id=collection.external_id AND work_record.status='active'
JOIN entity_representation e ON e.provider_record_id=work_record.id AND e.is_active
JOIN entity entity ON entity.id=e.entity_id AND entity.lifecycle='active'
  AND entity.visibility='public' AND entity.audience<>'adult'
JOIN anime_profile profile ON profile.work_id=e.entity_id AND profile.episode_count>0
JOIN provider_current_observation detail ON detail.provider_record_id=work_record.id
  AND detail.schema_name='index.work'
LEFT JOIN provider_observation work_data ON work_data.id=detail.observation_id AND p.slug='anilist'
LEFT JOIN mapping_run work_mapping ON work_mapping.id=work_data.mapping_run_id
LEFT JOIN provider_revision work_revision ON work_revision.id=work_mapping.revision_id
JOIN provider_observation o ON o.id=current.observation_id
JOIN mapping_run m ON m.id=o.mapping_run_id
JOIN provider_revision revision ON revision.id=m.revision_id
JOIN LATERAL (
  SELECT array_agg(DISTINCT name.text) AS values
  FROM entity_name name WHERE name.entity_id=e.entity_id AND name.provider_record_id=work_record.id
    AND name.observation_id=detail.observation_id AND NOT name.is_machine_generated
    AND (name.is_original OR name.kind='original' OR (name.is_official AND name.language<>''))
) titles ON titles.values IS NOT NULL
WHERE (p.slug,collection_ns.slug,work_ns.slug,current.mapper,current.schema_name) IN (
 ('anilist','calendar','anime','anilist.airing','index.schedule'),
 ('bangumi','subject-episodes','subject','bangumi.subject-episodes','index.work.episodes'))
"""

SEQUELS = """
SELECT p.slug AS provider,r.from_entity_id,r.to_entity_id,r.relation_type,e.observation_id
FROM entity_relation r JOIN entity_relation_evidence e ON e.relation_id=r.id
JOIN provider_current_observation c ON c.observation_id=e.observation_id
JOIN provider_record rec ON rec.id=c.provider_record_id AND rec.status='active'
JOIN provider_namespace n ON n.id=rec.namespace_id
JOIN provider p ON p.id=n.provider_id AND p.is_enabled
WHERE r.relation_type IN ('sequel','prequel') AND p.slug IN ('anilist','bangumi')
  AND r.from_entity_id=ANY(:ids) AND r.to_entity_id=ANY(:ids)
"""


@dataclass(frozen=True, slots=True)
class EpisodeCollection:
    part: SeasonPart
    work_observation: UUID
    episode_observation: UUID
    titles: frozenset[str]


@dataclass(frozen=True, slots=True)
class EpisodeRun:
    parts: tuple[EpisodeCollection, ...]
    sequels: tuple[UUID, ...]
    titles: frozenset[str]

    def observations(self) -> set[UUID]:
        return {
            *self.sequels,
            *(item.work_observation for item in self.parts),
            *(item.episode_observation for item in self.parts),
        }

    def evidence(self) -> dict[str, Any]:
        return {
            "parts": [
                {
                    "entity_id": str(item.part.entity_id),
                    "work_observation": str(item.work_observation),
                    "episode_observation": str(item.episode_observation),
                }
                for item in self.parts
            ],
            "sequel_observations": list(map(str, self.sequels)),
        }


@dataclass(frozen=True, slots=True)
class PartitionMatch:
    anilist: EpisodeRun
    bangumi: EpisodeRun
    overlaps: tuple[EpisodeOverlap, ...]


def title_key(title: str) -> str:
    value = " ".join(normalize("NFKC", title).casefold().split())
    return SUFFIX.sub("", value).rstrip(" -:\u2013\u2014")


def episode_dates(
    row: Any, *, today: date, allow_same_day: bool = False, expected_count: int | None = None
) -> tuple[date, ...]:
    if not isinstance(row.episodes, list):
        return ()
    timezone = AIRING_ZONES.get(row.country)
    slots: dict[int, date] = {}
    for item in row.episodes:
        if not isinstance(item, dict):
            return ()
        try:
            if row.provider == "anilist":
                number = item.get("episode")
                timestamp = item.get("airingAt")
                if type(number) is not int or type(timestamp) is not int or timezone is None:
                    return ()
                day = datetime.fromtimestamp(timestamp, tz=timezone).date()
            else:
                if type(item.get("type")) is not int or item["type"] != 0:
                    continue
                raw_number = str(item.get("sort"))
                if not re.fullmatch(r"[0-9]+(?:\.0+)?", raw_number):
                    return ()
                number = int(raw_number.split(".", 1)[0])
                raw_date = item["airdate"]
                if not isinstance(raw_date, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}", raw_date
                ):
                    return ()
                day = date(*map(int, raw_date.split("-")))
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            return ()
        if number <= 0 or number in slots or day >= today:
            return ()
        slots[number] = day
    if len(slots) != (row.episode_count if expected_count is None else expected_count) or not slots:
        return ()
    numbers = sorted(slots)
    if (row.provider == "anilist" and numbers[0] != 1) or numbers[-1] - numbers[0] + 1 != len(
        slots
    ):
        return ()
    dates = tuple(slots[number] for number in numbers)
    return dates if all(a < b or (allow_same_day and a == b) for a, b in pairwise(dates)) else ()


async def discover_sequences(
    session: AsyncSession,
) -> tuple[Counter[str], list[PartitionMatch]]:
    today = datetime.now(UTC).date()
    collections: dict[tuple[str, UUID], set[EpisodeCollection]] = defaultdict(set)
    for row in await fetch(session, COLLECTIONS, {}):
        titles = frozenset(key for title in row.titles if len(key := title_key(title)) >= 3)
        if titles and (dates := episode_dates(row, today=today)):
            collections[row.provider, row.entity_id].add(
                EpisodeCollection(
                    SeasonPart(row.entity_id, dates),
                    row.work_observation,
                    row.episode_observation,
                    titles,
                )
            )
    parts = {key: next(iter(options)) for key, options in collections.items() if len(options) == 1}
    outgoing: dict[tuple[str, UUID], dict[tuple[str, UUID], set[UUID]]] = defaultdict(
        lambda: defaultdict(set)
    )
    incoming: dict[tuple[str, UUID], set[tuple[str, UUID]]] = defaultdict(set)
    if parts:
        for edge in await fetch(session, SEQUELS, {"ids": list({key[1] for key in parts})}):
            a, b = edge.from_entity_id, edge.to_entity_id
            if edge.relation_type == "prequel":
                a, b = b, a
            left, right = (edge.provider, a), (edge.provider, b)
            if left in parts and right in parts:
                outgoing[left][right].add(edge.observation_id)
                incoming[right].add(left)

    windows: dict[tuple[date, ...], dict[str, list[EpisodeRun]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for origin, first in parts.items():
        current = origin
        path = [first]
        days = first.part.episode_dates
        titles = first.titles
        observations: list[UUID] = []
        while True:
            windows[days][origin[0]].append(EpisodeRun(tuple(path), tuple(observations), titles))
            successors = outgoing[current]
            if len(successors) != 1:
                break
            following, evidence = next(iter(successors.items()))
            part = parts[following]
            titles &= part.titles
            if (
                not titles
                or len(incoming[following]) != 1
                or days[-1] >= part.part.episode_dates[0]
            ):
                break
            path.append(part)
            observations.extend(sorted(evidence))
            days += part.part.episode_dates
            current = following

    matches = []
    for sources in windows.values():
        anilist_runs = sources.get("anilist", [])
        bangumi_runs = sources.get("bangumi", [])
        for anilist in anilist_runs:
            counterparts = [run for run in bangumi_runs if run.titles & anilist.titles]
            if len(counterparts) != 1:
                continue
            bangumi = counterparts[0]
            if sum(bool(run.titles & bangumi.titles) for run in anilist_runs) != 1:
                continue
            a_parts = [item.part for item in anilist.parts]
            b_parts = [item.part for item in bangumi.parts]
            a_lengths = {item.entity_id: len(item.episode_dates) for item in a_parts}
            b_lengths = {item.entity_id: len(item.episode_dates) for item in b_parts}
            overlaps = tuple(
                item
                for item in align_partitions(a_parts, b_parts)
                if not (
                    item.left_first == item.right_first == 1
                    and item.left_last == a_lengths[item.left_entity_id]
                    and item.right_last == b_lengths[item.right_entity_id]
                )
            )
            if overlaps:
                matches.append(PartitionMatch(anilist, bangumi, overlaps))
    return Counter(key[0] for key in parts), matches


async def apply_sequence_match(session: AsyncSession, match: PartitionMatch) -> str:
    return await apply_episode_partition(
        session,
        sides=[
            tuple(item.part.entity_id for item in run.parts)
            for run in (match.anilist, match.bangumi)
        ],
        overlaps=match.overlaps,
        observations=match.anilist.observations() | match.bangumi.observations(),
        evidence={"anilist": match.anilist.evidence(), "bangumi": match.bangumi.evidence()},
    )


async def apply_episode_partition(
    session: AsyncSession,
    *,
    sides: list[tuple[UUID, ...]],
    overlaps: tuple[EpisodeOverlap, ...],
    observations: set[UUID],
    evidence: dict[str, Any],
    corroborated: tuple[tuple[UUID, UUID], ...] = (),
) -> str:
    ids = {member for side in sides for member in side}
    ids.update(member for pair in corroborated for member in pair)
    roots = {item: await resolution.resolve(session, item) for item in sorted(ids)}
    await fetch(
        session,
        "SELECT id FROM entity WHERE id=ANY(:ids) ORDER BY id FOR UPDATE",
        {"ids": list(ids | set(roots.values()))},
    )
    if roots != {item: await resolution.resolve(session, item) for item in roots}:
        return "membership_changed"
    if any(roots[primary] != roots[other] for primary, other in corroborated):
        return "membership_changed"
    for side in sides:
        if len({roots[item] for item in side}) != len(side):
            return "existing_identity_conflict"
    if any(roots[item.left_entity_id] == roots[item.right_entity_id] for item in overlaps):
        return "existing_identity_conflict"
    current = await fetch(
        session,
        """
        SELECT current.observation_id
        FROM provider_current_observation current
        JOIN provider_record record ON record.id=current.provider_record_id
          AND record.status='active'
        WHERE current.observation_id=ANY(:observations)
        ORDER BY current.observation_id FOR SHARE OF current,record
        """,
        {"observations": list(observations)},
    )
    if {row.observation_id for row in current} != observations:
        return "source_evidence_changed"

    grouped = 0
    try:
        async with session.begin_nested():
            for item in overlaps:
                existing = await fetch(
                    session,
                    """
                    SELECT qualifiers->'episode_coverage' AS coverage FROM entity_relation
                    WHERE from_entity_id=:left AND to_entity_id=:right
                      AND relation_type='same-season' AND qualifiers ? 'episode_coverage'
                    """,
                    {"left": roots[item.left_entity_id], "right": roots[item.right_entity_id]},
                )
                if existing:
                    scope = existing[0].coverage
                    if (
                        scope.get("source_entity_id") == str(item.left_entity_id)
                        and scope.get("target_entity_id") == str(item.right_entity_id)
                        and scope.get("source") == [item.left_first, item.left_last]
                        and scope.get("target") == [item.right_first, item.right_last]
                    ):
                        continue
                    raise resolution.ResolutionError("Previously recorded episode range differs.")
                if not await apply_overlap(session, item, evidence=evidence):
                    raise resolution.ResolutionError("Existing decisions conflict with this range.")
                grouped += 1
    except resolution.ResolutionError:
        return "decision_conflict"
    if grouped:
        await fetch(
            session,
            """
            UPDATE catalogue_change SET available_at=now(),updated_at=now()
            WHERE entity_id=ANY(:entities) AND phase='match' AND available_at>now()
              AND (lease_until IS NULL OR lease_until<=now()) RETURNING id
            """,
            {"entities": list(ids | set(roots.values()))},
        )
    return "grouped" if grouped else "already_grouped"


async def reconcile_sequences(session: AsyncSession) -> Counter[str]:
    _, matches = await discover_sequences(session)
    outcomes: Counter[str] = Counter()
    for match in matches:
        outcomes[await apply_sequence_match(session, match)] += 1
    return outcomes
