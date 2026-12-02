from asyncio import Event
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.db import fetch
from api.shared.ai import AIError
from api.worker.subject_import import import_subject
from scripts import generate_catalogue_synopses as backfill


@pytest.mark.asyncio
async def test_backfill_retains_a_work_that_needs_an_identity_decision(
    bangumi_session, monkeypatch
):
    session = bangumi_session
    work_id = await import_subject(session, {"id": 923, "type": 2, "name": "Pending Work"})
    key = str(uuid4())

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(backfill, "session_scope", scope)
    monkeypatch.setattr(backfill, "selected_works", AsyncMock(return_value=[work_id]))
    monkeypatch.setattr(backfill, "ready_for_automatic_generation", AsyncMock(return_value=False))
    model = AsyncMock()
    monkeypatch.setattr(backfill, "generate", model)
    assert not await backfill.process(limit=1, saved_only=False, run_key=key)
    assert not await backfill.process(limit=1, saved_only=False, run_key=key)
    model.assert_not_awaited()
    rows = await fetch(
        session,
        """
        SELECT q.phase,q.entity_id,r.checkpoint
        FROM catalogue_change q JOIN agent_run r ON r.id::text=q.event_key
        WHERE r.idempotency_key=:key AND q.trigger='metadata_backfill'
        """,
        {"key": key},
    )
    assert len(rows) == 1 and rows[0].entity_id == work_id and rows[0].phase == "match"
    assert rows[0].checkpoint == {"cursor": 1, "counts": {"awaiting_identity": 1}}


@pytest.mark.asyncio
async def test_parallel_locales_keep_completed_counts_on_provider_failure(
    integration_session, monkeypatch
):
    session = integration_session
    work_id = uuid4()
    key = str(uuid4())

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    started = set()
    all_started = Event()

    async def generate(**kwargs):
        started.add(kwargs["language"])
        if len(started) == 3:
            all_started.set()
        await all_started.wait()
        if kwargs["language"] == "ja":
            raise AIError("Temporary rate limit", status_code=429, retryable=True)
        return "published"

    monkeypatch.setattr(backfill, "session_scope", scope)
    monkeypatch.setattr(backfill, "selected_works", AsyncMock(return_value=[work_id]))
    monkeypatch.setattr(backfill, "ready_for_automatic_generation", AsyncMock(return_value=True))
    monkeypatch.setattr(backfill, "provider_available", AsyncMock(return_value=True))
    monkeypatch.setattr(backfill, "generate", generate)

    with pytest.raises(AIError, match="Temporary rate limit"):
        await backfill.process(limit=1, saved_only=False, run_key=key, parallel_locales=True)
    rows = await fetch(
        session,
        "SELECT status,checkpoint FROM agent_run WHERE idempotency_key=:key",
        {"key": key},
    )
    assert started == set(backfill.LANGUAGES)
    assert rows[0].status == "waiting"
    assert rows[0].checkpoint == {"cursor": 0, "counts": {"published": 2}}


@pytest.mark.asyncio
async def test_backfill_enqueues_an_invalid_locale_before_advancing_cursor(
    bangumi_session, monkeypatch
):
    session = bangumi_session
    work = await import_subject(session, {"id": 925, "type": 2, "name": "Sample Work"})
    key = str(uuid4())

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(backfill, "session_scope", scope)
    monkeypatch.setattr(backfill, "selected_works", AsyncMock(return_value=[work]))
    monkeypatch.setattr(backfill, "ready_for_automatic_generation", AsyncMock(return_value=True))
    monkeypatch.setattr(backfill, "provider_available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        backfill, "generate", AsyncMock(side_effect=["published", "retry_validation", "published"])
    )

    assert not await backfill.process(limit=1, saved_only=False, run_key=key)
    rows = await fetch(
        session,
        """
        SELECT q.phase,q.entity_id,r.checkpoint FROM catalogue_change q
        JOIN agent_run r ON r.id::text=q.event_key
        WHERE q.trigger='metadata_backfill' AND r.idempotency_key=:key
        """,
        {"key": key},
    )
    assert len(rows) == 1 and rows[0].entity_id == work and rows[0].phase == "display"
    assert rows[0].checkpoint == {
        "cursor": 1,
        "counts": {"works": 1, "published": 2, "retry_validation": 1},
    }


@pytest.mark.asyncio
async def test_synopsis_backfill_resumes_the_original_work_order(integration_session, monkeypatch):
    session = integration_session
    work_ids = [uuid4() for _ in range(3)]
    run_key = str(uuid4())

    @asynccontextmanager
    async def session_scope():
        async with session.begin_nested():
            yield session

    selected = AsyncMock(return_value=work_ids)
    generated = AsyncMock(return_value="published")
    monkeypatch.setattr(backfill, "session_scope", session_scope)
    monkeypatch.setattr(backfill, "selected_works", selected)
    monkeypatch.setattr(backfill, "ready_for_automatic_generation", AsyncMock(return_value=True))
    monkeypatch.setattr(backfill, "provider_available", AsyncMock(return_value=True))
    monkeypatch.setattr(backfill, "generate", generated)

    async def state():
        rows = await fetch(
            session,
            "SELECT id,status,checkpoint FROM agent_run WHERE idempotency_key=:key",
            {"key": run_key},
        )
        return rows[0]

    await backfill.process(limit=1, saved_only=False, run_key=run_key)
    first = await state()
    assert first.status == "waiting"
    assert first.checkpoint == {"cursor": 1, "counts": {"works": 1, "published": 3}}

    generated.side_effect = RuntimeError("Provider became unavailable")
    with pytest.raises(RuntimeError, match="Provider became unavailable"):
        await backfill.process(limit=2, saved_only=False, run_key=run_key)
    assert (await state()).status == "failed"
    assert (await state()).checkpoint == first.checkpoint

    generated.reset_mock()
    generated.side_effect = AIError("Model rate limit", status_code=429, retryable=True)

    async def recover_provider(delay: int) -> None:
        assert delay == backfill.PROVIDER_RETRY_SECONDS
        waiting = await state()
        assert waiting.status == "waiting"
        assert waiting.checkpoint == first.checkpoint
        generated.side_effect = None

    pause = AsyncMock(side_effect=recover_provider)
    monkeypatch.setattr(backfill, "sleep", pause)
    selected.return_value = list(reversed(work_ids))
    monkeypatch.setattr(
        backfill, "settings", SimpleNamespace(ai_base_url="test", ai_api_key="test")
    )
    try:
        await backfill.run(limit=1, saved_only=False, run_key=run_key, until_complete=True)
    finally:
        await backfill.engine.dispose()
    result = await state()
    assert result.id == first.id
    assert result.status == "succeeded"
    assert result.checkpoint == {"cursor": 3, "counts": {"works": 3, "published": 9}}
    assert [call.kwargs["entity_id"] for call in generated.await_args_list] == [
        work_ids[1],
        work_ids[1],
        work_ids[1],
        work_ids[1],
        work_ids[2],
        work_ids[2],
        work_ids[2],
    ]
    pause.assert_awaited_once()
    selected.assert_awaited_once()

    generated.reset_mock()
    await backfill.process(limit=2, saved_only=False, run_key=run_key)
    generated.assert_not_awaited()
