from datetime import date, timedelta
from uuid import UUID

import pytest

from api.contexts.matching.partitions import SeasonPart, align_partitions


def seasons(lengths: tuple[int, ...], *, offset: int = 0) -> list[SeasonPart]:
    result = []
    start = 0
    for index, length in enumerate(lengths):
        result.append(
            SeasonPart(
                UUID(int=offset + index + 1),
                tuple(date(2020, 1, 1) + timedelta(weeks=i) for i in range(start, start + length)),
            )
        )
        start += length
    return result


@pytest.mark.parametrize(
    "left,right,expected",
    [
        ((24,), (12, 12), [(1, 12, 1, 12), (13, 24, 1, 12)]),
        ((8, 8, 8), (12, 12), [(1, 8, 1, 8), (1, 4, 9, 12), (5, 8, 1, 4), (1, 8, 5, 12)]),
    ],
)
def test_different_partition_boundaries(left, right, expected):
    result = align_partitions(seasons(left), seasons(right, offset=10))
    assert [(x.left_first, x.left_last, x.right_first, x.right_last) for x in result] == expected


def test_equal_totals_with_different_episode_dates_are_insufficient():
    other = seasons((2, 2), offset=10)
    other[-1] = SeasonPart(other[-1].entity_id, (*other[-1].episode_dates[:-1], date(2022, 1, 1)))
    assert not align_partitions(seasons((4,)), other)


def test_shared_same_day_airings_are_ambiguous():
    day = date(2020, 1, 1)
    one, two, three = (UUID(int=i) for i in range(1, 4))
    assert not align_partitions(
        [SeasonPart(one, (day, day))], [SeasonPart(two, (day,)), SeasonPart(three, (day,))]
    )
