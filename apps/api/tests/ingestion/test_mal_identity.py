"""The redirect walk the identity reconciliation depends on."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.contexts.matching import distinct_works
from api.worker import mal_identity
from api.worker.mal_identity import Discovery, resolve_with


def test_a_chain_resolves_to_its_root() -> None:
    assert resolve_with({"a": "b", "b": "c"}, "a") == "c"


def test_a_dangling_source_resolves_to_itself() -> None:
    assert resolve_with({}, "a") == "a"


def test_a_cycle_returns_the_original_instead_of_looping() -> None:
    assert resolve_with({"a": "b", "b": "a"}, "a") == "a"


def test_the_summary_reports_only_the_discovery_counters() -> None:
    summary = Discovery(
        mal_entities=3, examined=3, anilist_matches=2, skipped_redirected=1
    ).summary()
    assert summary == {
        "mal_entities": 3,
        "examined": 3,
        "anilist_matches": 2,
        "skipped_redirected": 1,
    }


@pytest.mark.asyncio
async def test_anilist_link_cannot_bind_one_special_to_two_episode_release(monkeypatch):
    source, target = uuid4(), uuid4()
    date_of_first_special = date(2023, 3, 4)
    monkeypatch.setattr(mal_identity, "_work_types", AsyncMock(return_value={"anime"}))
    monkeypatch.setattr(
        distinct_works,
        "fetch",
        AsyncMock(
            return_value=[
                SimpleNamespace(episode_count=1, premiered_on=date_of_first_special),
                SimpleNamespace(episode_count=2, premiered_on=date_of_first_special),
            ]
        ),
    )
    assert await mal_identity._outcome(None, source, target) == mal_identity.ABSTAIN
