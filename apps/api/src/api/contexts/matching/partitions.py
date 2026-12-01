"""Map differently partitioned anime runs onto matching episode coverage."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from uuid import UUID


@dataclass(frozen=True, slots=True)
class SeasonPart:
    entity_id: UUID
    episode_dates: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class EpisodeOverlap:
    left_entity_id: UUID
    right_entity_id: UUID
    left_first: int
    left_last: int
    right_first: int
    right_last: int


def align_partitions(
    left: Sequence[SeasonPart], right: Sequence[SeasonPart]
) -> tuple[EpisodeOverlap, ...]:
    """Align complete chronological episode sequences with different boundaries.

    Callers establish the shared series identity and the provenance of the episode
    dates. A date shared by several episodes leaves the ordering ambiguous.
    """
    if not left or not right or (len(left) == len(right) == 1):
        return ()
    if any(not part.episode_dates for part in (*left, *right)):
        return ()
    a_dates = tuple(day for part in left for day in part.episode_dates)
    b_dates = tuple(day for part in right for day in part.episode_dates)
    if a_dates != b_dates or any(a >= b for a, b in pairwise(a_dates)):
        return ()
    if tuple(map(lambda part: len(part.episode_dates), left)) == tuple(
        map(lambda part: len(part.episode_dates), right)
    ):
        return ()

    results = []
    right_start = 0
    right_ranges = []
    for part in right:
        right_end = right_start + len(part.episode_dates)
        right_ranges.append((part, right_start, right_end))
        right_start = right_end
    left_start = 0
    for part in left:
        left_end = left_start + len(part.episode_dates)
        for other, right_start, right_end in right_ranges:
            start, end = max(left_start, right_start), min(left_end, right_end)
            if start < end and part.entity_id != other.entity_id:
                results.append(
                    EpisodeOverlap(
                        part.entity_id,
                        other.entity_id,
                        start - left_start + 1,
                        end - left_start,
                        start - right_start + 1,
                        end - right_start,
                    )
                )
        left_start = left_end
    return tuple(results)
