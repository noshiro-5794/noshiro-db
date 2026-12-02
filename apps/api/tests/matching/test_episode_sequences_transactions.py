from datetime import UTC, date, datetime, timedelta
from itertools import pairwise

import pytest

from api.contexts.identity.resolution import resolve
from api.contexts.index.resolution import merge
from api.contexts.ingestion.relations import relation
from api.contexts.matching.episode_sequences import apply_sequence_match, discover_sequences
from api.contexts.matching.episode_spans import apply_span_match, discover_spans
from api.db import fetch
from api.worker.anilist_import import import_media
from api.worker.bangumi_episodes import import_episodes
from api.worker.mal_import import import_anime
from api.worker.subject_import import import_subject


@pytest.mark.asyncio
async def test_three_to_two_episode_partitions_record_provenance_and_ranges(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    days = [date(2020, 1, 3) + timedelta(weeks=i) for i in range(6)]
    anilist = []
    bangumi = []

    for index in range(2):
        schedule = [
            {
                "episode": number,
                "airingAt": int(datetime(day.year, day.month, day.day, 12, tzinfo=UTC).timestamp()),
            }
            for number, day in enumerate(days[index * 3 : index * 3 + 3], 1)
        ]
        anilist.append(
            await import_media(
                session,
                {
                    "id": 71 + index,
                    "countryOfOrigin": "JP",
                    "title": {"native": f"Sample Series Part {index + 1}"},
                    "episodes": 3,
                    "airingSchedule": {"nodes": schedule},
                },
            )
        )
    for index in range(3):
        identifier = 81 + index
        entity_id = await import_subject(
            session,
            {
                "id": identifier,
                "type": 2,
                "name": f"Sample Series Part {index + 1}",
                "total_episodes": 2,
            },
        )
        bangumi.append(entity_id)
        episodes = [
            {"id": 100 + number, "sort": number, "type": 0, "airdate": day.isoformat()}
            for number, day in enumerate(days[index * 2 : index * 2 + 2], index * 2 + 1)
        ]
        await import_episodes(session, entity_id, str(identifier), episodes, complete=True)

    for path in (anilist, bangumi):
        for left, right in pairwise(path):
            observations = await fetch(
                session,
                """
                SELECT c.observation_id FROM entity_representation e
                JOIN provider_current_observation c ON c.provider_record_id=e.provider_record_id
                WHERE e.entity_id=:id AND c.schema_name='index.work'
                """,
                {"id": left},
            )
            await relation(
                session,
                left,
                right,
                observations[0].observation_id,
                relation_type="sequel",
                json_pointer="/relations",
                raw_relation="sequel",
            )
    counts, matches = await discover_sequences(session)
    assert counts == {"anilist": 2, "bangumi": 3}
    assert len(matches) == 1
    match = matches[0]
    assert await apply_sequence_match(session, match) == "grouped"
    assert await apply_sequence_match(session, match) == "already_grouped"
    assert [
        await resolve(session, entity_id) for entity_id in anilist + bangumi
    ] == anilist + bangumi

    ranges = await fetch(
        session,
        """
        SELECT from_entity_id,to_entity_id,qualifiers->'episode_coverage' AS coverage
        FROM entity_relation WHERE from_entity_id=ANY(:works) AND relation_type='same-season'
        """,
        {"works": anilist + bangumi},
    )
    assert len(ranges) == 8
    coverage = {(row.from_entity_id, row.to_entity_id): row.coverage for row in ranges}
    assert coverage[anilist[0], bangumi[1]]["source"] == [3, 3]
    assert coverage[anilist[0], bangumi[1]]["target"] == [1, 1]
    assert coverage[bangumi[1], anilist[1]]["source"] == [2, 2]
    assert coverage[bangumi[1], anilist[1]]["target"] == [1, 1]
    proofs = await fetch(
        session, "SELECT value FROM match_evidence WHERE evidence_type='episode_partition'", {}
    )
    assert len(proofs) == 4
    assert all(len(row.value["bangumi"]["parts"]) == 3 for row in proofs)

    await import_episodes(session, bangumi[0], "81", [], complete=False)
    assert await apply_sequence_match(session, match) == "source_evidence_changed"
    assert not (await discover_sequences(session))[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["valid", "incomplete_collection", "disagreeing_counts", "shared_boundary"]
)
async def test_three_dated_parts_use_complete_numbered_coverage(
    bangumi_session, register_provider, scenario
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    title = "Moonlight Cocktail"
    periods = [(3, "春編"), (7, "夏編"), (12, "冬編")]
    parts = []
    mal_payloads = []
    for index, (month, suffix) in enumerate(periods):
        name = f"{title} {suffix}"
        ani = await import_media(
            session,
            {
                "id": 141 + index,
                "title": {"native": name},
                "startDate": {"year": 2023, "month": month, "day": 1},
                "endDate": {"year": 2023, "month": month, "day": 2},
                "format": "TV_SHORT",
                "episodes": 5,
            },
        )
        payload = {
            "id": 151 + index,
            "title": name,
            "alternative_titles": {"ja": name},
            "start_date": date(2023, month, 1).isoformat(),
            "end_date": date(2023, month, 2).isoformat(),
            "media_type": "tv",
            "num_episodes": 4 if scenario == "disagreeing_counts" and index == 1 else 5,
        }
        mal = await import_anime(session, payload)
        await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same part")
        mal_payloads.append(payload)
        parts.append(ani)

    whole = await import_subject(
        session,
        {"id": 161, "type": 2, "name": title, "eps": 15, "date": "2023-03-01"},
    )
    days = [f"2023-{month}-{day}" for month, _ in periods for day in (1, 1, 1, 2, 2)]
    if scenario == "shared_boundary":
        days[5] = days[4]
    await import_episodes(
        session,
        whole,
        "161",
        [
            {"id": 200 + number, "sort": number, "type": 0, "airdate": day}
            for number, day in enumerate(days, 1)
        ],
        complete=scenario != "incomplete_collection",
    )
    matches = await discover_spans(session)
    if scenario != "valid":
        assert not matches
        return

    (match,) = matches
    assert match.whole == whole
    assert [part.anilist for part in match.parts] == parts
    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now()+interval '1 day' WHERE phase='match'"
        " RETURNING id",
        {},
    )
    assert await apply_span_match(session, match) == "grouped"
    assert await apply_span_match(session, match) == "already_grouped"
    assert [await resolve(session, item) for item in [*parts, whole]] == [*parts, whole]
    coverage = await fetch(
        session,
        """
        SELECT to_entity_id,qualifiers->'episode_coverage' AS scope FROM entity_relation
        WHERE from_entity_id=:whole AND relation_type='same-season'
        """,
        {"whole": whole},
    )
    ranges = {row.to_entity_id: (row.scope["source"], row.scope["target"]) for row in coverage}
    assert [ranges[item] for item in parts] == [
        ([1, 5], [1, 5]),
        ([6, 10], [1, 5]),
        ([11, 15], [1, 5]),
    ]
    assert (
        await fetch(
            session,
            """
            SELECT count(*) AS due FROM catalogue_change WHERE entity_id=ANY(:ids)
              AND phase='match' AND available_at<=now()
            """,
            {"ids": [*parts, whole]},
        )
    )[0].due == 4

    await import_anime(session, {**mal_payloads[1], "num_episodes": 6})
    assert await apply_span_match(session, match) == "source_evidence_changed"
    assert not await discover_spans(session)
