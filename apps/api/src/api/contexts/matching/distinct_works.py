"""Check explicit current relationships that rule out a shared work identity."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.db import fetch

DISTINCT_RELATIONS = (
    "sequel",
    "prequel",
    "alternate-version",
    "original-version",
    "alternative-version",
    "remake",
    "side-story",
    "parent-story",
    "summary",
    "full-story",
    "fandisc",
    "same-season",
)


async def anime_coverage_conflict(session: AsyncSession, *, left: UUID, right: UUID) -> bool:
    """Hold a whole-work match when known episode counts or release years disagree."""
    rows = await fetch(
        session,
        "SELECT episode_count,premiered_on FROM anime_profile WHERE work_id=ANY(:ids)",
        {"ids": [left, right]},
    )
    if len(rows) != 2:
        return False
    first, second = rows
    return bool(
        (
            first.episode_count
            and second.episode_count
            and first.episode_count != second.episode_count
        )
        or (
            first.premiered_on
            and second.premiered_on
            and abs(first.premiered_on.year - second.premiered_on.year) > 1
        )
    )


async def explicitly_distinct(session: AsyncSession, *, left: set[UUID], right: set[UUID]) -> bool:
    rows = await fetch(
        session,
        """
        SELECT 1
        FROM entity_relation relation
        WHERE relation.relation_type=ANY(CAST(:relations AS text[]))
          AND ((relation.from_entity_id=ANY(:left) AND relation.to_entity_id=ANY(:right))
            OR (relation.from_entity_id=ANY(:right) AND relation.to_entity_id=ANY(:left)))
          AND (relation.relation_type='same-season' OR EXISTS (
               SELECT 1 FROM entity_relation_evidence evidence
               JOIN provider_current_observation current
                 ON current.observation_id=evidence.observation_id
               JOIN provider_record record ON record.id=current.provider_record_id
               WHERE evidence.relation_id=relation.id AND record.status='active'
          ))
        LIMIT 1
        """,
        {"relations": list(DISTINCT_RELATIONS), "left": list(left), "right": list(right)},
    )
    return bool(rows)
