from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.contexts.index.resolution import merge
from api.contexts.ingestion.metadata import add_names
from api.contexts.knowledge.agent_runs import create_run
from api.contexts.presentation import metadata_harness
from api.contexts.presentation.bundle import build_bundle
from api.contexts.presentation.catalogue_refresh import (
    existing_synopsis_locales,
    published_synopsis_locales,
)
from api.contexts.presentation.detail import entity_detail
from api.contexts.presentation.display import DisplayProposal, activate, submit
from api.contexts.presentation.published import description as published_description
from api.contexts.presentation.synopsis_publication import ARCHIVED_BUNDLE
from api.contexts.presentation.work_fields import FieldChoice
from api.db import fetch
from api.shared import inference
from api.shared.ai import AIError, AIResponseFormatError
from api.worker.anilist_import import import_media
from api.worker.mal_import import import_anime
from api.worker.subject_import import import_subject


@pytest.mark.asyncio
async def test_legacy_chinese_synopsis_cannot_count_as_japanese_publication(
    bangumi_session, monkeypatch
):
    session = bangumi_session
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    work = await import_subject(
        session, {"id": 996, "type": 2, "name": "Sample Work", "summary": "Travellers meet."}
    )
    current = await metadata_harness.evidence(session, entity_id=work, language="ja")
    bundle = current["bundle"]
    revision, _ = await submit(
        session,
        bundle=bundle,
        proposal=DisplayProposal(
            title_name_id=bundle["names"][0]["id"],
            description_text="その旅は二人を引き合わせる。",
            description_source_ids=[bundle["descriptions"][0]["id"]],
            is_machine_generated=True,
        ),
        input_hash=current["input_hash"],
        model="test",
        prompt_version="metadata-v8",
    )
    assert await activate(session, entity_id=work, language="ja", revision_id=revision)
    assert (work, "ja") in await published_synopsis_locales(session)
    (legacy,) = await fetch(
        session,
        "UPDATE entity_metadata_revision SET description_text='两位朋友在旅行途中相遇。' "
        "WHERE id=:id RETURNING *",
        {"id": revision},
    )
    assert await published_description(session, members=[str(work)], current=legacy) is None
    assert (work, "ja") not in await published_synopsis_locales(session)

    @asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(metadata_harness, "session_scope", scope)
    assert (
        await metadata_harness.generate(
            entity_id=work,
            language="ja",
            run_id=uuid4(),
            before_write=AsyncMock(),
            publish=True,
            allow_inference=False,
        )
        == "waiting_for_provider"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_description", [False, True])
async def test_recover_synopsis_whose_title_came_from_a_related_observation(
    bangumi_session, register_provider, monkeypatch, refresh_description
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    original = "Ocean Voyagers"
    related_title = "Voyagers on the Ocean"
    subject = {"id": 14, "type": 2, "name": original, "summary": "A captain sails the sea."}
    root = await import_subject(session, subject)
    anilist = await import_media(session, {"id": 15, "title": {"native": original}})
    related = await import_media(session, {"id": 16, "title": {"native": "Another Work"}})
    await merge(session, source_id=anilist, target_id=root, method="rule", reason="Same work")
    (record,) = await fetch(
        session,
        "SELECT provider_record_id FROM entity_representation WHERE entity_id=:id AND is_active",
        {"id": anilist},
    )
    (other,) = await fetch(
        session,
        """
        SELECT c.observation_id FROM entity_representation r
        JOIN provider_current_observation c ON c.provider_record_id=r.provider_record_id
        WHERE r.entity_id=:id AND r.is_active AND c.schema_name='index.work'
        """,
        {"id": related},
    )
    await add_names(
        session,
        entity_id=anilist,
        provider_record_id=record.provider_record_id,
        observation_id=other.observation_id,
        entries=[(related_title, "en", "alias")],
    )
    legacy = await build_bundle(
        session,
        root=root,
        cluster_ids=[str(root), str(anilist)],
        language="en",
        for_ai=True,
        version="v6",
    )
    names = {n["text"]: n["id"] for n in legacy["bundle"]["names"]}
    synopsis = "A voyage beckons across the open water."
    legacy_id, _ = await submit(
        session,
        bundle=legacy["bundle"],
        proposal=DisplayProposal(
            title_name_id=names[related_title],
            description_text=synopsis,
            description_source_ids=[legacy["bundle"]["descriptions"][0]["id"]],
            is_machine_generated=True,
        ),
        input_hash=legacy["input_hash"],
        model="test",
        prompt_version="metadata-v3",
    )
    assert await activate(session, entity_id=root, language="en", revision_id=legacy_id)
    assert (root, "en") not in await published_synopsis_locales(session)
    if refresh_description:
        await import_subject(session, {**subject, "name_cn": "Ocean Voyage"})
    current = await metadata_harness.evidence(session, entity_id=root, language="en")
    assert related_title not in {n["text"] for n in current["bundle"]["names"]}
    if refresh_description:
        former_citation = legacy["bundle"]["descriptions"][0]["id"]
        assert former_citation not in {row["id"] for row in current["bundle"]["descriptions"]}

    @asynccontextmanager
    async def session_scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(metadata_harness, "session_scope", session_scope)
    model = AsyncMock()
    monkeypatch.setattr(metadata_harness, "propose_with_model", model)
    run = await create_run(
        session,
        title="Saved synopsis repair",
        scope="test",
        key=str(uuid4()),
        metadata={},
        kind="admin_enrich",
    )
    assert (
        await metadata_harness.generate(
            entity_id=root,
            language="en",
            run_id=run,
            before_write=AsyncMock(),
            publish=True,
            allow_inference=False,
            reuse_archived_synopsis=True,
        )
        == "published"
    )
    model.assert_not_awaited()
    assert (root, "en") in await published_synopsis_locales(session)
    (profile,) = await fetch(
        session,
        """
        SELECT r.id,r.title_text,r.description_text,r.prompt_version
        FROM entity_metadata_publication p JOIN entity_metadata_revision r ON r.id=p.revision_id
        WHERE p.entity_id=:id AND p.language='en'
        """,
        {"id": root},
    )
    assert profile.id != legacy_id
    assert (profile.title_text, profile.description_text, profile.prompt_version) == (
        original,
        synopsis,
        "metadata-v3",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("evidence_changed", [False, True])
async def test_offline_publication_reuses_only_current_drafts(
    bangumi_session, register_provider, monkeypatch, archived, evidence_changed
):
    session = bangumi_session
    await register_provider("mal", "MyAnimeList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    subject = {"id": 920, "type": 2, "name": "Work", "summary": "A pilot sails the open sea."}
    root = await import_subject(session, subject)
    other = await import_anime(session, {"id": 921, "title": "Work"})
    await merge(session, source_id=other, target_id=root, method="rule", reason="Same anime")
    current = await metadata_harness.evidence(session, entity_id=root, language="en")
    bundle = current["bundle"]
    draft = await metadata_harness.submit_draft(
        session,
        metadata_harness.MetadataDraft(
            entity_id=root,
            language="en",
            input_hash=current["input_hash"],
            title_name_id=bundle["names"][0]["id"],
            description="A voyage beckons across the ocean.",
            description_source_ids=[bundle["descriptions"][0]["id"]],
        ),
    )
    if archived:
        await fetch(
            session,
            """
            UPDATE entity_metadata_revision SET bundle_version=:version,input_hash=:hash
            WHERE id=:id RETURNING id
            """,
            {"version": ARCHIVED_BUNDLE, "hash": "1" * 64, "id": draft["id"]},
        )
        await import_subject(session, {**subject, "rating": {"score": 8.5}})
    if evidence_changed:
        await import_subject(session, {**subject, "summary": "A track athlete runs a marathon."})
    run_id = await create_run(
        session, title="Offline metadata", scope="test", key=str(uuid4()), metadata={}
    )

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    guard = AsyncMock()
    model = AsyncMock()
    monkeypatch.setattr(metadata_harness, "session_scope", scope)
    monkeypatch.setattr(metadata_harness, "propose_with_model", model)
    result = await metadata_harness.generate(
        entity_id=root,
        language="en",
        run_id=run_id,
        before_write=guard,
        publish=True,
        allow_inference=False,
        reuse_archived_synopsis=True,
    )
    model.assert_not_awaited()
    assert not await fetch(session, "SELECT id FROM ai_run WHERE use_case='metadata_draft'", {})
    publication = await fetch(
        session,
        "SELECT revision_id FROM entity_metadata_publication WHERE entity_id=:id",
        {"id": root},
    )
    if evidence_changed:
        assert result == "waiting_for_provider"
        assert not publication
        guard.assert_not_awaited()
    else:
        assert result == "published"
        assert publication[0].revision_id == draft["id"]
        guard.assert_awaited_once_with(session)


@pytest.mark.asyncio
async def test_unchanged_source_content_keeps_published_synopsis_after_refresh(bangumi_session):
    session = bangumi_session
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    payload = {
        "id": 924,
        "type": 2,
        "name": "An Expedition",
        "summary": "A pilot sails the open sea.",
    }
    root = await import_subject(session, payload)
    current = await metadata_harness.evidence(session, entity_id=root, language="en")
    bundle = current["bundle"]
    draft = await metadata_harness.submit_draft(
        session,
        metadata_harness.MetadataDraft(
            entity_id=root,
            language="en",
            input_hash=current["input_hash"],
            title_name_id=bundle["names"][0]["id"],
            description="A voyage beckons across the ocean.",
            description_source_ids=[bundle["descriptions"][0]["id"]],
        ),
    )
    assert await activate(session, entity_id=root, language="en", revision_id=draft["id"])

    await import_subject(session, {**payload, "rating": {"score": 8.5}})
    updated = await metadata_harness.evidence(session, entity_id=root, language="en")
    assert updated["bundle"]["names"][0]["id"] != bundle["names"][0]["id"]
    document = await entity_detail(session, root=root, cluster_ids=[str(root)], language="en")
    assert document["descriptions"][0]["is_machine_generated"]
    assert (root, "en") in await published_synopsis_locales(session)
    now = datetime.now(UTC)
    assert await existing_synopsis_locales(
        session, entity_id=root, members=[str(root)], created_since=now - timedelta(days=1)
    ) == {"en"}
    assert not await existing_synopsis_locales(
        session, entity_id=root, members=[str(root)], created_since=now + timedelta(days=1)
    )

    await import_subject(session, {**payload, "summary": "A track athlete runs a marathon."})
    document = await entity_detail(session, root=root, cluster_ids=[str(root)], language="en")
    assert not any(row["is_machine_generated"] for row in document["descriptions"])
    assert (root, "en") not in await published_synopsis_locales(session)
    assert not await existing_synopsis_locales(session, entity_id=root, members=[str(root)])


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [None, "—\u3000\uff1f", "\n\uff2e\uff0f\uff21\t"])
async def test_metadata_without_permitted_synopsis_is_published(
    bangumi_session, register_provider, monkeypatch, placeholder
):
    session = bangumi_session
    await register_provider("mal", "MyAnimeList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    synopsis = "Source synopsis retained for the internal archive."
    mal = await import_anime(
        session, {"id": 927, "title": "Example", "num_episodes": 12, "synopsis": synopsis}
    )
    subject = {"id": 928, "type": 2, "name": "Example"}
    if placeholder:
        subject["summary"] = placeholder
    root = await import_subject(session, subject)
    await merge(session, source_id=mal, target_id=root, method="rule", reason="Same anime")
    run_id = await create_run(
        session, title="Metadata", scope="test", key=str(uuid4()), metadata={}
    )

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    async def proposal(bundle, *, repair):
        assert not bundle["descriptions"]
        field = next(item for item in bundle["fields"] if item["key"] == "episodes")
        return DisplayProposal(
            title_name_id=bundle["names"][0]["id"],
            is_machine_generated=True,
            fields=[FieldChoice(evidence_id=field["id"], label="Episode total")],
        ), {}

    model = AsyncMock(side_effect=proposal)
    monkeypatch.setattr(metadata_harness, "session_scope", scope)
    monkeypatch.setattr(metadata_harness, "propose_with_model", model)
    args = {
        "entity_id": root,
        "language": "en",
        "run_id": run_id,
        "before_write": AsyncMock(),
        "publish": True,
    }
    assert await metadata_harness.generate(**args) == "published_metadata"
    assert await metadata_harness.generate(**args) == "skipped"
    model.assert_awaited_once()
    assert await fetch(
        session, "SELECT id FROM entity_description WHERE text=:text", {"text": synopsis}
    )
    document = await entity_detail(
        session, root=root, cluster_ids=[str(root), str(mal)], language="en"
    )
    assert not document["descriptions"]
    assert document["collection_available"]
    assert any(item["label"] == "Episode total" for item in document["display_fields"])


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_repeated_rejected_metadata_waits_for_new_evidence(
    bangumi_session, monkeypatch, malformed
):
    session = bangumi_session
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    subject = {"id": 900, "type": 2, "name": "Example", "summary": "A pilot goes to sea."}
    entity_id = await import_subject(session, subject)
    run_id = await create_run(
        session,
        title="Test catalogue",
        scope="test",
        key=str(uuid4()),
        metadata={},
        kind="admin_enrich",
    )

    @asynccontextmanager
    async def session_scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(metadata_harness, "session_scope", session_scope)
    monkeypatch.setattr(inference, "session_scope", session_scope)

    async def proposal(bundle, *, repair):
        with pytest.raises(metadata_harness.MetadataInProgress):
            await metadata_harness.generate(**args)
        if malformed:
            raise AIResponseFormatError({"input_tokens": 120, "output_tokens": 28})
        return DisplayProposal(
            title_name_id=bundle["names"][0]["id"],
            description_text="The protagonist sails aboard 999 ships.",
            description_source_ids=[bundle["descriptions"][0]["id"]],
            is_machine_generated=True,
        ), {"input_tokens": 120, "output_tokens": 28}

    model = AsyncMock(side_effect=proposal)
    monkeypatch.setattr(metadata_harness, "propose_with_model", model)
    args = {
        "entity_id": entity_id,
        "language": "en",
        "run_id": run_id,
        "before_write": AsyncMock(),
        "publish": True,
    }
    model.side_effect = AIError("Test timeout", retryable=True)
    with pytest.raises(AIError, match="Test timeout"):
        await metadata_harness.generate(**args)
    model.side_effect = proposal
    assert await metadata_harness.generate(**args) == "retry_validation"
    assert await metadata_harness.generate(**args) == "rejected"
    assert await metadata_harness.generate(**args) == "rejected"
    assert model.await_count == 3
    assert [call.kwargs["repair"] for call in model.await_args_list] == [False, False, True]
    assert not await fetch(session, "SELECT revision_id FROM entity_metadata_publication", {})
    failures = await fetch(
        session,
        """
        SELECT input_tokens,output_tokens,input_metadata->'validation_retry' FROM ai_run
        WHERE use_case='metadata_draft' AND status='failed'
          AND (error LIKE 'MetadataRejected:%' OR error LIKE 'AIResponseFormatError:%')
        ORDER BY created_at,id
        """,
        {},
    )
    assert [tuple(row) for row in failures] == [(120, 28, False), (120, 28, True)]

    await import_subject(session, {**subject, "summary": "A pilot and her crew go to sea."})
    assert await metadata_harness.generate(**args) == "retry_validation"
    assert model.await_count == 4
    assert model.await_args.kwargs["repair"] is False


@pytest.mark.asyncio
async def test_backfill_waits_only_for_viable_distinct_counterparts(
    bangumi_session, register_provider
):
    from api.contexts.index.resolution import merge
    from api.contexts.matching.catalogue_candidates import pending_counterparts
    from api.worker.anilist_import import import_media
    from api.worker.mal_import import import_anime

    session = bangumi_session
    await register_provider("mal", "MyAnimeList")
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    root = await import_subject(session, {"id": 201, "type": 2, "name": "Example"})
    member = await import_anime(session, {"id": 202, "title": "Example"})
    await merge(session, source_id=member, target_id=root, method="rule", reason="same anime")
    overlap = await import_anime(session, {"id": 203, "title": "Another MAL work"})
    outside = await import_media(session, {"id": 204, "title": {"native": "別作品"}})

    async def candidate(left, right, score):
        rows = await fetch(
            session,
            """
            INSERT INTO match_candidate
              (id,left_entity_id,right_entity_id,score,runner_up_margin,policy_version,status,
               hard_conflicts,created_at,updated_at)
            VALUES (gen_random_uuid(),:left,:right,:score,0.1,'title-similarity-v2','pending',
                    '[]'::jsonb,now(),now()) RETURNING id
            """,
            {"left": left, "right": right, "score": score},
        )
        return rows[0].id

    await candidate(root, member, 1)
    await candidate(root, overlap, 0.99)
    weak = await candidate(member, outside, 0.7)
    assert await metadata_harness.ready_for_automatic_generation(session, root)

    plausible = await candidate(root, outside, 0.95)
    assert not await metadata_harness.ready_for_automatic_generation(session, root)
    await fetch(
        session, "UPDATE match_candidate SET score=0.9 WHERE id=:id RETURNING id", {"id": weak}
    )
    remaining = await pending_counterparts(session, {root, member}, "anime")
    assert [row.id for row in remaining] == [plausible]

    await fetch(
        session,
        """
        INSERT INTO entity_relation
          (from_entity_id,to_entity_id,relation_type,qualifiers,created_at,updated_at)
        VALUES (:left,:right,'same-season','{}',now(),now()) RETURNING id
        """,
        {"left": member, "right": outside},
    )
    assert await metadata_harness.ready_for_automatic_generation(session, root)


@pytest.mark.asyncio
async def test_model_draft_is_work_scoped_and_reads_through_publication(bangumi_session):
    session = bangumi_session
    entity_id = await import_subject(
        session, {"id": 1, "type": 2, "name": "Work", "summary": "Original description."}
    )
    await fetch(
        session,
        "UPDATE provider SET ai_usage_policy='allowed' WHERE slug='bangumi' RETURNING id",
        {},
    )
    input = await metadata_harness.evidence(session, entity_id=entity_id, language="en")
    bundle = input["bundle"]
    assert {"credits", "relations", "episodes"}.isdisjoint(bundle)
    draft = metadata_harness.MetadataDraft(
        entity_id=entity_id,
        language="en",
        input_hash=input["input_hash"],
        title_name_id=bundle["names"][0]["id"],
        description="Published synopsis.",
        description_source_ids=[bundle["descriptions"][0]["id"]],
    )
    saved = await metadata_harness.submit_draft(session, draft)
    assert saved["state"] == "draft"
    assert await metadata_harness.submit_draft(session, draft) == saved
    alternative = draft.model_copy(update={"description": "Updated synopsis."})
    next_revision = await metadata_harness.submit_draft(session, alternative)
    assert next_revision["id"] != saved["id"]
    assert (
        await activate(session, entity_id=entity_id, language="en", revision_id=saved["id"])
        == saved["id"]
    )

    async def descriptions():
        document = await entity_detail(
            session, root=entity_id, cluster_ids=[str(entity_id)], language="en"
        )
        return [row["text"] for row in document["descriptions"]]

    assert await descriptions() == ["Published synopsis.", "Original description."]
    assert await activate(session, entity_id=entity_id, language="en", revision_id=0) is None
    assert (await descriptions())[0] == "Published synopsis."

    assert (await descriptions())[0] == "Published synopsis."
    assert (
        await activate(session, entity_id=entity_id, language="en", revision_id=next_revision["id"])
        == (next_revision["id"])
    )
    assert (await descriptions())[0] == "Updated synopsis."
    await fetch(
        session,
        "UPDATE entity_description SET text='New source wording.' WHERE id=:id RETURNING id",
        {"id": draft.description_source_ids[0]},
    )
    assert await descriptions() == ["New source wording."]

    await fetch(
        session,
        "UPDATE provider SET ai_usage_policy='forbidden' WHERE slug='bangumi' RETURNING id",
        {},
    )
    assert await descriptions() == ["New source wording."]
    with pytest.raises(ValueError, match="evidence has changed"):
        await metadata_harness.submit_draft(session, draft)


@pytest.mark.asyncio
async def test_extended_fields_select_source_evidence_without_rewriting_credits(
    bangumi_session, register_provider
):
    from api.contexts.index.resolution import merge
    from api.contexts.presentation.work_fields import FieldChoice
    from api.worker.mal_import import import_anime

    session = bangumi_session
    await register_provider("mal", "MyAnimeList")
    native = "葬送のフリーレン 第2期"
    credit = "北川朋哉(29-30,38)\uff1b黄金乡篇部分\uff1a北川朋哉(38)"
    root = await import_subject(
        session,
        {
            "id": 515759,
            "type": 2,
            "name": native,
            "name_cn": "葬送的芙莉莲 第二季",
            "summary": "继续踏上旅程。",
            "infobox": [
                {"key": "分镜", "value": credit},
                {"key": "评分", "value": "9.1"},
                {"key": "备注", "value": "不明"},
            ],
        },
    )
    other = await import_anime(
        session,
        {
            "id": 59978,
            "title": "Frieren Season 2",
            "media_type": "tv",
            "broadcast": {"day_of_the_week": "friday", "start_time": "23:00"},
            "genres": [{"id": 10, "name": "Fantasy"}],
        },
    )
    await merge(session, source_id=other, target_id=root, method="rule", reason="same season")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    evidence = await metadata_harness.evidence(session, entity_id=root, language="zh-Hans")
    bundle = evidence["bundle"]
    candidates = {item["key"]: item for item in bundle["fields"]}
    assert candidates["infobox:storyboard"]["values"] == [credit]
    assert candidates["broadcast-time"]["provider"] == "mal"
    assert not any(item["label"] in {"评分", "备注"} for item in candidates.values())
    draft = metadata_harness.MetadataDraft(
        entity_id=root,
        language="zh-Hans",
        input_hash=evidence["input_hash"],
        title_name_id=next(row["id"] for row in bundle["names"] if row["language"] == "zh-Hans"),
        description="**芙莉莲**与同伴再度启程。\n\n他们仍在路上。",
        description_source_ids=[bundle["descriptions"][0]["id"]],
        fields=[
            FieldChoice(evidence_id=candidates["infobox:storyboard"]["id"], label="分镜"),
            FieldChoice(evidence_id=candidates["broadcast-time"]["id"], label="播出时间"),
        ],
    )
    saved = await metadata_harness.submit_draft(session, draft)
    assert await activate(session, entity_id=root, language="zh-Hans", revision_id=saved["id"])
    result = await entity_detail(
        session, root=root, cluster_ids=[str(root), str(other)], language="zh-CN"
    )
    assert result["original_title"]["text"] == native
    assert result["collection_available"] is True
    assert result["original_title"]["language"] == "ja"
    assert result["descriptions"][0]["text"] == draft.description
    assert result["display_fields"][0]["values"] == [credit]
    assert result["display_fields"][1]["values"] == ["23:00"]


@pytest.mark.asyncio
async def test_source_profiles_enable_collection_only_after_merge(bangumi_session):
    from api.contexts.index.resolution import merge
    from api.contexts.presentation.catalogue_refresh import refresh_work
    from api.contexts.presentation.published import collection_available

    session = bangumi_session
    root = await import_subject(session, {"id": 1, "type": 2, "name": "公開作品"})
    other = await import_subject(session, {"id": 2, "type": 2, "name": "公開作品"})
    assert await refresh_work(session, root) == 0
    assert not await collection_available(session, entity_id=root, members=[str(root)])
    await merge(session, source_id=other, target_id=root, method="rule", reason="duplicate")
    members = [str(root), str(other)]
    assert not await collection_available(session, entity_id=root, members=members)
    assert await refresh_work(session, root) == 3
    assert await collection_available(session, entity_id=root, members=members)
    assert await refresh_work(session, root) == 0


@pytest.mark.asyncio
async def test_synopsis_evidence_requires_more_than_system_or_episode_details(integration_session):
    from api.contexts.presentation.provenance import SYNOPSIS_EVIDENCE

    rows = await fetch(
        integration_session,
        f"""
        SELECT description.id FROM unnest(CAST(:samples AS text[]))
        WITH ORDINALITY description(text,id) CROSS JOIN (SELECT 'bangumi' AS slug) provider
        WHERE {SYNOPSIS_EVIDENCE} ORDER BY description.id
    """,
        {
            "samples": [
                "OS\uff1aWindows98/XP",
                "【動作環境】\r\n OS : Windows 98\r\n CPU : Pentium\r\n メモリ: 64 MB\r\n ※DirectX",
                "The second season of <i>Example</i>.<br>\n<i>Note: Includes Episodes 14-26.</i>",
                "OS: Windows 98\nA detective investigates the vanished station.",
                "The second season of <i>Example</i>. The detective returns.",
                "A traveller searches for a missing map.",
            ]
        },
    )
    assert [row.id for row in rows] == [4, 5, 6]
