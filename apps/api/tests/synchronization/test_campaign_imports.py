import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from api.integrations.providers.anilist import MEDIA_VERSION_QUERY, AniListClient
from api.integrations.providers.capture import capture_responses, origins
from api.integrations.providers.errors import ProviderError
from api.worker import anilist_refresh, bangumi_sync, campaign_imports
from api.worker.tasks import campaigns as campaign_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,factory,method,external",
    [
        ("vndb", "VNDBClient", "fetch_import_batch", "v1"),
        ("anilist", "AniListClient", "fetch_media", "1"),
        ("mal", "MALClient", "fetch_anime", "1"),
        ("bangumi", "BangumiClient", None, "1"),
    ],
)
async def test_campaign_fetch_delegates_policy_and_closes_transport(
    provider,
    factory,
    method,
    external,
    monkeypatch,
):
    client = Mock()
    monkeypatch.setattr(campaign_imports, factory, Mock(return_value=client))
    if method is None:
        fetch = AsyncMock(side_effect=ProviderError("provider unavailable"))
        monkeypatch.setattr(bangumi_sync, "fetch_batch", fetch)
    else:
        getattr(client, method).side_effect = ProviderError("provider unavailable")
    with pytest.raises(ProviderError):
        await campaign_imports.fetch_source(
            provider, external, forbidden=True, progress=AsyncMock()
        )
    client.forbid_storage.assert_called_once_with(forbidden=True)
    client.close.assert_called_once()


@pytest.mark.asyncio
async def test_quarter_refresh_fetches_the_subject_and_episode_collection(monkeypatch):
    client = Mock()
    client.fetch_subject.return_value = {"id": 1}
    client.fetch_subject_episodes.return_value = {"data": [{"id": 2}], "total": 1}
    monkeypatch.setattr(campaign_imports, "BangumiClient", Mock(return_value=client))
    result = await campaign_imports.load_source(
        "bangumi", "1", forbidden=False, progress=AsyncMock(), include_related=False
    )
    assert result == bangumi_sync.AiringBatch({"id": 1}, [{"id": 2}], True)
    client.fetch_subject_characters.assert_not_called()
    client.fetch_subject_persons.assert_not_called()
    client.close.assert_called_once()


@pytest.mark.parametrize("version_changed", [False, True])
def test_anilist_refresh_reuses_committed_pages_after_a_rate_limit(monkeypatch, version_changed):
    store = {}
    cache = Mock()
    cache.get.side_effect = store.get
    cache.set.side_effect = lambda key, value, **_: store.__setitem__(key, value.encode())
    cache.delete.side_effect = store.pop
    manager = Mock()
    manager.__enter__ = Mock(return_value=cache)
    manager.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(anilist_refresh.Redis, "from_url", Mock(return_value=manager))
    monkeypatch.setattr(
        anilist_refresh, "settings", SimpleNamespace(redis_cache_url="redis://test")
    )
    responses = []
    pages = []
    current_version = 1
    throttled = True

    def respond(request):
        body = json.loads(request.content)
        media = {"id": 21, "updatedAt": current_version}
        if body["query"] == MEDIA_VERSION_QUERY:
            pages.append("version")
        else:
            page = body["variables"].get("page", 1)
            pages.append(page)
            if page == 3 and throttled:
                return httpx.Response(429, headers={"Retry-After": "120"})
            media["airingSchedule"] = {
                "nodes": [{"id": current_version * 10 + page}],
                "pageInfo": {"hasNextPage": page < 3},
            }
        return httpx.Response(200, json={"data": {"Media": media}})

    def save(response):
        responses.append(response.id)
        return True

    item = uuid4()
    with capture_responses(save):
        first = AniListClient(transport=httpx.MockTransport(respond))
        with pytest.raises(ProviderError) as caught:
            anilist_refresh.fetch_media(first, 21, work_item=item)
        first.close()
        assert caught.value.retry_after == 120
        assert len(store) == 1
        checkpoint = json.loads(next(iter(store.values())))
        assert checkpoint["page"] == 2
        assert [entry[0] for entry in checkpoint["sources"]] == [str(x) for x in responses]

        throttled = False
        if version_changed:
            current_version += 1
        resumed = AniListClient(transport=httpx.MockTransport(respond))
        media = anilist_refresh.fetch_media(resumed, 21, work_item=item)
        resumed.close()
    assert pages == [1, 2, 3, "version", *([1, 2] if version_changed else []), 3]
    assert [node["id"] for node in media["airingSchedule"]["nodes"]] == [
        current_version * 10 + index for index in range(1, 4)
    ]
    expected = responses[-3:] if version_changed else [*responses[:2], responses[-1]]
    assert [source.fetch_id for source in origins(media)] == expected
    anilist_refresh.clear(item)
    assert not store


def test_campaign_task_schedules_the_next_durable_step_with_request_identity(monkeypatch):
    outcome = campaign_tasks.StepResult({"campaign_id": "campaign", "status": "fetching"}, 17)
    execute = AsyncMock(return_value=outcome)
    monkeypatch.setattr(campaign_tasks, "execute", execute)
    publisher = Mock()
    monkeypatch.setattr(campaign_tasks.run_sync_campaign_task, "apply_async", publisher)
    execution = campaign_tasks.run_sync_campaign_task.apply(
        args=["campaign"], kwargs={"max_items": 3}
    )
    assert execution.get() == outcome.result
    execute.assert_awaited_once_with("campaign", max_items=3, owner=f"celery:{execution.id}")
    publisher.assert_called_once_with(args=["campaign"], kwargs={"max_items": 3}, countdown=17)


def test_continuation_publish_failure_is_recorded_and_retried(monkeypatch):
    from celery.exceptions import Retry

    outcome = campaign_tasks.StepResult({"campaign_id": "campaign", "status": "fetching"}, 1)
    execute = AsyncMock(return_value=outcome)
    failed = AsyncMock()
    publisher = Mock(side_effect=RuntimeError("broker unavailable"))
    monkeypatch.setattr(campaign_tasks, "execute", execute)
    monkeypatch.setattr(campaign_tasks, "record_publish_failure", failed)
    monkeypatch.setattr(campaign_tasks.run_sync_campaign_task, "apply_async", publisher)
    with pytest.raises(Retry):
        campaign_tasks.run_sync_campaign_task.apply(args=["campaign"], throw=True)
    assert execute.await_count == 1
    failed.assert_awaited_once()
