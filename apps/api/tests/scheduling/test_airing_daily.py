from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock

import pytest

from api.contexts.synchronization import campaigns
from api.db import fetch
from api.integrations.providers.errors import ProviderError
from api.worker import airing_daily, campaign_imports
from api.worker.bangumi_sync import EpisodeBatch
from api.worker.tasks import campaigns as campaign_tasks


@pytest.mark.asyncio
async def test_quarter_refresh_limits_each_provider_independently(
    integration_session, register_provider, monkeypatch
):
    session = integration_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    targets = [
        airing_daily.AiringTarget("anilist", "42", "work"),
        airing_daily.AiringTarget("anilist", "43", "work"),
        airing_daily.AiringTarget("mal", "42", "work"),
    ]
    monkeypatch.setattr(airing_daily, "board_targets", AsyncMock(return_value=(targets, "2026Q4")))
    previous = await campaigns.create_campaign(
        session,
        provider="mal",
        campaign_type="incremental",
        ai_mode="off",
        idempotency_key="quarter-refresh:2026Q3:2026-09-30",
    )
    today = date(2026, 11, 29)
    due = await airing_daily.schedule_refresh(session, today=today, batch_size=8)
    assert set(due) == {"anilist", "mal"}
    assert (await campaigns.get_campaign(session, previous)).status == "cancelled"
    assert await airing_daily.schedule_refresh(session, today=today, batch_size=8) == {}
    items = await fetch(
        session,
        "SELECT cursor FROM sync_work_item WHERE campaign_id=:id ORDER BY cursor",
        {"id": due["anilist"]},
    )
    assert [item.cursor for item in items] == ["42", "43"]
    await session.commit()

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    async def fetch_source(provider, external_id, **options):
        assert options["include_related"] is False
        if provider == "anilist":
            raise ProviderError("Rate limited", status_code=429, retry_after=900)
        return {"id": int(external_id), "title": "Example"}

    importer = AsyncMock(side_effect=fetch_source)
    monkeypatch.setattr(campaign_tasks, "session_scope", scope)
    monkeypatch.setattr(campaign_tasks.campaign_ai, "session_scope", scope)
    monkeypatch.setattr(campaign_imports, "fetch_source", importer)
    delayed = await campaign_tasks.execute(str(due["anilist"]), max_items=None, owner="ani")
    assert delayed.result["status"] == "fetching"
    assert delayed.countdown == 900
    duplicate = await campaign_tasks.execute(str(due["anilist"]), max_items=None, owner="duplicate")
    assert duplicate.countdown is None
    importer.assert_awaited_once()
    attempts = await fetch(
        session,
        "SELECT status,attempt FROM sync_work_item WHERE campaign_id=:id",
        {"id": due["anilist"]},
    )
    assert [tuple(item) for item in attempts] == [("queued", 0), ("queued", 0)]

    mal = await campaign_tasks.execute(str(due["mal"]), max_items=None, owner="mal")
    assert mal.result["status"] == "completed"
    assert mal.result["processed_items"] == 1

    await fetch(
        session,
        "UPDATE sync_campaign SET next_run_at=now()-interval '6 minutes' WHERE id=:id RETURNING id",
        {"id": due["anilist"]},
    )
    assert await airing_daily.schedule_refresh(session, today=today, batch_size=8) == {
        "anilist": due["anilist"]
    }

    limited_id = importer.await_args_list[0].args[1]

    async def recovered(_provider, external_id, **_options):
        return {"id": int(external_id), "title": {"native": "Example"}}

    importer.side_effect = recovered
    continued = await campaign_tasks.execute(str(due["anilist"]), max_items=None, owner="resume")
    assert continued.result["status"] == "completed"
    assert continued.result["processed_items"] == 2
    assert importer.await_args_list[-1].args[1] == limited_id


@pytest.mark.asyncio
async def test_bangumi_quarter_refresh_checkpoints_work_before_retrying_episodes(
    bangumi_session, monkeypatch
):
    session = bangumi_session
    targets = [airing_daily.AiringTarget("bangumi", "42", "work")]
    monkeypatch.setattr(airing_daily, "board_targets", AsyncMock(return_value=(targets, "2026Q4")))
    due = await airing_daily.schedule_refresh(session, today=date(2026, 11, 29), batch_size=8)
    identifier = due["bangumi"]
    await session.commit()

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    importer = AsyncMock(
        side_effect=[
            {"id": 42, "type": 2, "name": "Updated work"},
            ProviderError("Episodes timed out", error_code="transport_error"),
            EpisodeBatch([{"id": 43, "name": "New episode"}], True),
        ]
    )
    monkeypatch.setattr(campaign_tasks, "session_scope", scope)
    monkeypatch.setattr(campaign_tasks.campaign_ai, "session_scope", scope)
    monkeypatch.setattr(campaign_imports, "fetch_bangumi_refresh", importer)
    stopped = await campaign_tasks.execute(str(identifier), max_items=None, owner="first")
    assert stopped.result["status"] == "fetching"
    (item,) = await fetch(
        session, "SELECT * FROM sync_work_item WHERE campaign_id=:id", {"id": identifier}
    )
    assert (item.shard, item.status, item.attempt) == (1, "queued", 1)
    assert await fetch(session, "SELECT id FROM entity_name WHERE text='Updated work'", {})
    assert not await fetch(session, "SELECT id FROM entity_name WHERE text='New episode'", {})

    await fetch(
        session,
        "UPDATE sync_campaign SET next_run_at=now(),status='failed' WHERE id=:id RETURNING id",
        {"id": identifier},
    )
    await fetch(
        session,
        "UPDATE sync_work_item SET status='failed' WHERE id=:id RETURNING id",
        {"id": item.id},
    )
    continued = await campaign_tasks.execute(str(identifier), max_items=None, owner="resume")
    assert continued.result["status"] == "completed"
    assert continued.result["processed_items"] == 1
    assert [call.kwargs["episodes"] for call in importer.await_args_list] == [False, True, True]
    assert await fetch(session, "SELECT id FROM entity_name WHERE text='New episode'", {})
