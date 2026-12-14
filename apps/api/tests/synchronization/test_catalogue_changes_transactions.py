from asyncio import Event, wait_for
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, call
from uuid import uuid4, uuid5

import pytest

from api.contexts.index.resolution import merge, resolve
from api.contexts.matching import catalogue_reconciliation
from api.contexts.presentation import metadata_harness
from api.contexts.presentation.catalogue_refresh import selected_works
from api.contexts.presentation.display import activate
from api.contexts.synchronization import catalogue_changes
from api.contexts.synchronization.domain import LeaseLost
from api.db import fetch
from api.integrations.providers.errors import ProviderError, ProviderRecordRedirected
from api.worker.anilist_import import import_media
from api.worker.bangumi_episodes import import_episodes
from api.worker.mal_import import import_anime
from api.worker.subject_import import import_subject
from api.worker.tasks import catalogue_changes as catalogue_tasks
from api.worker.vndb_projection import project_work


@pytest.mark.asyncio
async def test_expired_catalogue_lease_cannot_acknowledge_retried_work(integration_session):
    session = integration_session
    entity_id = uuid4()
    await fetch(
        session,
        """
        INSERT INTO entity(id,kind,lifecycle,visibility,audience,spoiler_level,
                           created_at,updated_at)
        VALUES (:id,'work','active','public','general',0,now(),now()) RETURNING id
        """,
        {"id": entity_id},
    )
    await catalogue_changes.new_work(session, entity_id)
    await catalogue_changes.new_work(session, entity_id)

    assert await catalogue_changes.claim(session, phase="refresh") is None
    original = await catalogue_changes.claim(session, phase="match")
    assert original is not None and original.entity_id == entity_id
    assert await catalogue_changes.claim(session) is None
    await fetch(
        session,
        "UPDATE catalogue_change SET lease_until=now()-interval '1 second' "
        "WHERE id=:id RETURNING id",
        {"id": original.id},
    )

    retry = await catalogue_changes.claim(session)
    assert retry is not None and retry.id == original.id
    assert retry.lease_token != original.lease_token
    with pytest.raises(LeaseLost):
        await catalogue_changes.finish_phase(session, original, following="complete")
    await catalogue_changes.finish_phase(session, retry, following="display")

    assert await catalogue_changes.claim(session, phase="match") is None
    metadata = await catalogue_changes.claim(session, phase="display")
    assert metadata is not None and metadata.id == original.id and metadata.phase == "display"


@pytest.mark.asyncio
async def test_match_queue_reserves_incremental_work_then_serves_oldest_due(bangumi_session):
    session = bangumi_session
    work = await import_subject(session, {"id": 148, "type": 2, "name": "Queue fairness"})
    await catalogue_changes.new_work(session, work)
    assert await catalogue_changes.defer_metadata_backfill(session, work, uuid4())
    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now()-interval '1 day' "
        "WHERE trigger='metadata_backfill' RETURNING id",
        {},
    )
    await fetch(
        session,
        "INSERT INTO catalogue_change(entity_id,trigger,event_key,phase) "
        "VALUES (:id,'quarter_exit','2026Q3','match') RETURNING id",
        {"id": work},
    )
    first = await catalogue_changes.claim(session, phase="match", prefer_incremental_match=True)
    assert first and first.trigger == "quarter_exit"
    second = await catalogue_changes.claim(session, phase="match")
    assert second and second.trigger == "metadata_backfill"
    third = await catalogue_changes.claim(session, phase="match")
    assert third and third.trigger == "new_work"


@pytest.mark.asyncio
async def test_display_queue_reserves_a_slot_for_recent_identity_changes(bangumi_session):
    session = bangumi_session
    work = await import_subject(session, {"id": 147, "type": 2, "name": "Recent Work"})
    assert await catalogue_changes.defer_metadata_backfill(session, work, uuid4(), ready=True)
    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now()-interval '1 day' "
        "WHERE trigger='metadata_backfill' RETURNING id",
        {},
    )
    await catalogue_changes.identity_changed(session, [work], event_id=uuid4())

    recent = await catalogue_changes.claim(session, phase="display", prefer_fresh_display=True)
    assert recent is not None and recent.trigger == "identity_change"
    older = await catalogue_changes.claim(session, phase="display")
    assert older is not None and older.trigger == "metadata_backfill"


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after,delay", [(45, 45), (7200, 7200), (None, 300)])
async def test_quarter_exit_refresh_continues_on_redirect_and_rate_limit(
    bangumi_session, register_provider, monkeypatch, retry_after, delay
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    root = await import_subject(session, {"id": 131, "type": 2, "name": "Example"})
    mal = await import_anime(session, {"id": 132, "title": "Example"})
    ani = await import_media(session, {"id": 133, "title": {"native": "Example"}})
    await merge(session, source_id=mal, target_id=root, method="rule", reason="Same anime")
    await merge(session, source_id=ani, target_id=root, method="rule", reason="Same anime")
    await fetch(
        session,
        "INSERT INTO catalogue_change(entity_id,trigger,event_key,phase,attempts) "
        "VALUES (:id,'quarter_exit','2026Q3','refresh',32) RETURNING id",
        {"id": root},
    )

    @asynccontextmanager
    async def scope():
        yield session

    rate_limited = True
    checkpoints = []

    async def source(provider, external_id, **kwargs):
        assert kwargs["include_related"] is False
        if provider == "anilist":
            checkpoints.append(kwargs["work_item"])
        if provider == "anilist" and rate_limited:
            raise ProviderError("Rate limited", status_code=429, retry_after=retry_after)
        if provider == "bangumi":
            raise ProviderRecordRedirected(131, 135, status_code=302)
        return {"id": int(external_id)}

    project = AsyncMock()
    monkeypatch.setattr(catalogue_tasks, "session_scope", scope)
    loader = AsyncMock(side_effect=source)
    monkeypatch.setattr(catalogue_tasks.campaign_imports, "fetch_source", loader)
    monkeypatch.setattr(catalogue_tasks.campaign_imports, "project_source", project)
    change = await catalogue_changes.claim(session, phase="refresh")
    assert change is not None
    await catalogue_tasks.refresh(change, {root, mal, ani})
    project.assert_awaited_once_with(session, "mal", "132", {"id": 132})
    q = (
        await fetch(
            session,
            "SELECT phase,note,EXTRACT(epoch FROM available_at-now())::int,refresh_progress "
            "FROM catalogue_change WHERE id=:id",
            {"id": change.id},
        )
    )[0]
    assert tuple(q) == (
        "refresh",
        "Retrying anilist:133 (429)",
        delay,
        {"mal:132": "", "bangumi:131": "bangumi:131 (redirect to 135)"},
    )

    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now() WHERE id=:id RETURNING id",
        {"id": change.id},
    )
    rate_limited = False
    next_attempt = await catalogue_changes.claim(session, phase="refresh")
    assert next_attempt is not None
    await catalogue_tasks.refresh(next_attempt, {root, mal, ani})
    q = (
        await fetch(
            session,
            "SELECT phase,note,refresh_progress FROM catalogue_change WHERE id=:id",
            {"id": change.id},
        )
    )[0]
    assert tuple(q) == ("match", "bangumi:131 (redirect to 135)", {})
    assert checkpoints == [uuid5(change.id, "anilist:133")] * 2
    assert loader.await_args_list[-1].args == ("anilist", "133")
    assert loader.await_count == 4
    assert project.await_args_list == [
        call(session, "mal", "132", {"id": 132}),
        call(session, "anilist", "133", {"id": 133}),
    ]


@pytest.mark.asyncio
async def test_current_source_signature_wakes_waiting_visual_novel(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("vndb", "VNDB")
    name = f"A Visual Novel About {uuid4()}"
    released = "2024-02-19"
    bangumi = await import_subject(
        session, {"id": 72742, "type": 4, "name": name, "date": released}
    )
    vndb = await project_work(
        session,
        "v72742",
        {
            "id": "v72742",
            "title": name,
            "olang": "en",
            "released": released,
            "titles": [{"title": name, "lang": "en", "official": True}],
        },
    )
    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now()+interval '1 hour' "
        "WHERE entity_id=:id RETURNING id",
        {"id": bangumi},
    )
    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    pair = next(row for row in pairs if {row.left_id, row.right_id} == {bangumi, vndb.entity_id})
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    assert await catalogue_reconciliation.apply_match(session, pair) == "already_bound"
    event = await fetch(
        session,
        "SELECT available_at<=now() AS due FROM catalogue_change "
        "WHERE entity_id=:id AND trigger='new_work'",
        {"id": bangumi},
    )
    assert event[0].due
    changes = await fetch(
        session,
        """
        SELECT q.phase,q.entity_id FROM catalogue_change q
        JOIN entity_identity_membership membership
          ON q.event_key=membership.merge_event_id::text
        WHERE q.trigger='identity_change' AND membership.is_active
          AND q.entity_id=membership.target_entity_id
          AND membership.source_entity_id=ANY(:works)
        """,
        {"works": [bangumi, vndb.entity_id]},
    )
    assert len(changes) == 1
    assert changes[0].phase == "display"


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", [None, "developer", "date", "duplicate", "edition"])
async def test_visual_novel_release_signature_requires_current_corroboration(
    bangumi_session, register_provider, difference
):
    session = bangumi_session
    await register_provider("vndb", "VNDB")
    name = f"星空の旅 {uuid4().hex}"
    released = "2024-04-12"
    bangumi = await import_subject(
        session,
        {
            "id": 72841,
            "type": 4,
            "name": f"{name}\uff1a序章",
            "date": released,
            "infobox": [{"key": "开发", "value": [{"v": "Hoshi Studio"}]}],
        },
    )
    if difference == "duplicate":
        await import_subject(
            session, {"id": 72842, "type": 4, "name": f"{name}、序章", "date": released}
        )
    vndb = await project_work(
        session,
        "v72841",
        {
            "id": "v72841",
            "title": "Journey through the stars",
            "olang": "ja",
            "released": "2024-04-13" if difference == "date" else released,
            "titles": [
                {
                    "title": f"{name} 序章" + ("+" if difference == "edition" else ""),
                    "lang": "ja",
                    "official": True,
                }
            ],
            "developers": [
                {
                    "id": "p72841",
                    "name": "Other Studio" if difference == "developer" else "HOSHI Studio",
                }
            ],
        },
    )
    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    matching = [row for row in pairs if vndb.entity_id in (row.left_id, row.right_id)]
    if difference is not None:
        assert not matching
        return

    assert len(matching) == 1
    pair = matching[0]
    assert {pair.left_id, pair.right_id} == {bangumi, vndb.entity_id}
    assert pair.visual_novel_release["developer"] == "hoshi studio"
    assert pair.visual_novel_release["release_date"] == released
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    evidence = await fetch(
        session,
        """
        SELECT evidence.value->'visual_novel_release' AS release
        FROM match_evidence evidence
        JOIN match_candidate candidate ON candidate.id=evidence.candidate_id
        WHERE candidate.left_entity_id=:left AND candidate.right_entity_id=:right
          AND candidate.policy_version=:policy
        """,
        {
            "left": pair.left_id,
            "right": pair.right_id,
            "policy": catalogue_reconciliation.VISUAL_NOVEL_RELEASE_POLICY,
        },
    )
    assert evidence[0].release == pair.visual_novel_release


@pytest.mark.asyncio
async def test_backfill_includes_game_roots_with_a_current_vndb_record(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("vndb", "VNDB")
    game = await import_subject(session, {"id": 148, "type": 4, "name": "A Story"})
    vn = await project_work(session, "v148", {"id": "v148", "title": "A Story", "olang": "en"})
    await merge(session, source_id=vn.entity_id, target_id=game, method="rule", reason="Same work")
    ordinary = await import_subject(session, {"id": 149, "type": 4, "name": "A Board Game"})
    duplicate = await import_subject(session, {"id": 150, "type": 4, "name": "A Board Game"})
    await merge(session, source_id=duplicate, target_id=ordinary, method="rule", reason="Same work")

    for family in (None, "visual-novel"):
        works = await selected_works(session, saved_only=False, work_family=family)
        assert game in works
        assert ordinary not in works
        assert vn.entity_id not in works
    assert game not in await selected_works(session, saved_only=False, work_family="anime")


@pytest.mark.asyncio
async def test_incremental_display_waits_for_cross_source_identity(
    bangumi_session, register_provider, monkeypatch
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    title = f"Example {uuid4()}"
    bangumi = await import_subject(
        session, {"id": 145, "type": 2, "name": title, "summary": "Source description."}
    )

    @asynccontextmanager
    async def scope():
        yield session

    started = set()
    all_started = Event()

    async def generate_locale(**kwargs):
        started.add(kwargs["language"])
        if len(started) == 3:
            all_started.set()
        await wait_for(all_started.wait(), timeout=5)
        return "published"

    generate = AsyncMock(side_effect=generate_locale)
    monkeypatch.setattr(catalogue_tasks, "session_scope", scope)
    monkeypatch.setattr(catalogue_tasks, "generate", generate)
    monkeypatch.setattr(catalogue_tasks.settings, "ai_base_url", "https://example.net")
    monkeypatch.setattr(catalogue_tasks.settings, "ai_api_key", "test-key")
    monkeypatch.setattr(catalogue_tasks, "provider_available", AsyncMock(return_value=True))

    new = await catalogue_changes.claim(session, phase="match", trigger="new_work")
    assert new is not None and new.entity_id == bangumi
    await catalogue_changes.finish_phase(session, new, following="display")
    assert await catalogue_tasks.cycle(1, phase="display", trigger="new_work") == {
        "processed": 1,
        "failed": 0,
    }
    generate.assert_not_awaited()
    row = await fetch(
        session, "SELECT phase,note FROM catalogue_change WHERE id=:id", {"id": new.id}
    )
    assert tuple(row[0]) == ("complete", "No eligible cross-source identity")

    anilist = await import_media(session, {"id": 146, "title": {"native": title}})
    await merge(session, source_id=anilist, target_id=bangumi, method="rule", reason="Same work")
    assert await catalogue_tasks.cycle(1, phase="display", trigger="identity_change") == {
        "processed": 1,
        "failed": 0,
    }
    assert {call.kwargs["language"] for call in generate.await_args_list} == {"zh-Hans", "ja", "en"}
    assert all(call.kwargs["entity_id"] == bangumi for call in generate.await_args_list)

    data = await metadata_harness.evidence(session, entity_id=bangumi, language="en")
    bundle = data["bundle"]
    draft = await metadata_harness.submit_draft(
        session,
        metadata_harness.MetadataDraft(
            entity_id=bangumi,
            language="en",
            input_hash=data["input_hash"],
            title_name_id=bundle["names"][0]["id"],
            description="A different summary of the work.",
            description_source_ids=[bundle["descriptions"][0]["id"]],
        ),
    )
    assert await activate(session, entity_id=bangumi, language="en", revision_id=draft["id"])
    assert await catalogue_changes.defer_metadata_backfill(session, bangumi, uuid4(), ready=True)
    generate.reset_mock()
    assert await catalogue_tasks.cycle(1, phase="display", trigger="metadata_backfill") == {
        "processed": 1,
        "failed": 0,
    }
    assert [call.kwargs["language"] for call in generate.await_args_list] == ["zh-Hans", "ja"]


@pytest.mark.asyncio
async def test_rejected_display_revisits_metadata_without_restarting_identity(
    bangumi_session, register_provider, monkeypatch
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    root = await import_subject(
        session, {"id": 182, "type": 2, "name": "Example", "summary": "A sailing journey."}
    )
    anilist = await import_media(session, {"id": 183, "title": {"native": "Example"}})
    await merge(session, source_id=anilist, target_id=root, method="rule", reason="Same work")
    assert await catalogue_changes.defer_metadata_backfill(session, root, uuid4(), ready=True)

    @asynccontextmanager
    async def scope():
        yield session

    model = AsyncMock(return_value="rejected")
    monkeypatch.setattr(catalogue_tasks, "generate", model)
    monkeypatch.setattr(catalogue_tasks, "session_scope", scope)
    change = await catalogue_changes.claim(session, phase="display", trigger="metadata_backfill")
    assert change is not None
    await catalogue_tasks.process(change)
    (row,) = await fetch(
        session,
        "SELECT phase,note,extract(epoch FROM available_at-now())::int AS delay "
        "FROM catalogue_change WHERE id=:id",
        {"id": change.id},
    )
    assert row.phase == "display"
    assert row.note == "Awaiting updated metadata evidence or model configuration"
    assert row.delay == 86400
    assert (
        await catalogue_changes.claim(session, phase="display", trigger="metadata_backfill") is None
    )

    await fetch(
        session,
        "UPDATE catalogue_change SET available_at=now() WHERE id=:id RETURNING id",
        {"id": change.id},
    )
    model.return_value = "published"
    retry = await catalogue_changes.claim(session, phase="display", trigger="metadata_backfill")
    assert retry is not None and retry.id == change.id
    await catalogue_tasks.process(retry)
    assert await catalogue_changes.claim(session, trigger="metadata_backfill") is None
    (completed,) = await fetch(
        session, "SELECT phase,note FROM catalogue_change WHERE id=:id", {"id": change.id}
    )
    assert tuple(completed) == ("complete", "")


@pytest.mark.asyncio
async def test_complete_source_identity_skips_redundant_counterpart_scan(
    bangumi_session, register_provider, monkeypatch
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    title = "Sample Anime"
    root = await import_subject(session, {"id": 157, "type": 2, "name": title})
    anilist = await import_media(session, {"id": 158, "title": {"native": title}})
    mal = await import_anime(session, {"id": 159, "title": title})
    await merge(session, source_id=anilist, target_id=root, method="rule", reason="Same work")
    pending = AsyncMock(return_value=[object()])
    monkeypatch.setattr(metadata_harness, "pending_counterparts", pending)
    assert await metadata_harness.automatic_generation_state(session, root) == "awaiting_identity"
    pending.assert_awaited_once()

    await merge(session, source_id=mal, target_id=root, method="rule", reason="Same work")
    pending.reset_mock()
    assert await metadata_harness.automatic_generation_state(session, root) == "ready"
    pending.assert_not_awaited()

    await fetch(
        session,
        "UPDATE provider SET ai_usage_policy='unknown' WHERE slug='mal' RETURNING id",
        {},
    )
    assert await metadata_harness.automatic_generation_state(session, root) == "awaiting_identity"
    pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_signature_folds_title_width_and_requires_attested_day(
    bangumi_session, register_provider
):
    await register_provider("anilist", "AniList")
    session = bangumi_session
    shared = {"type": 2, "total_episodes": 12, "date": "2020-10-01"}
    exact = await import_subject(
        session, {**shared, "id": 61, "name": "Example \uff21\uff11\uff12"}
    )
    partial = await import_subject(session, {**shared, "id": 62, "name": "Partial date"})
    media = {"episodes": 12, "format": "TV"}
    exact_source = await import_media(
        session,
        {
            **media,
            "id": 91,
            "title": {"native": "Example A12"},
            "startDate": {"year": 2020, "month": 10, "day": 1},
        },
    )
    partial_source = await import_media(
        session,
        {
            **media,
            "id": 92,
            "title": {"native": "Partial date"},
            "startDate": {"year": 2020, "month": 10},
        },
    )
    projected = await fetch(
        session,
        "SELECT premiered_on::text AS day FROM anime_profile WHERE work_id=:id",
        {"id": partial_source},
    )
    assert projected[0].day == "2020-10-01"
    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    identities = [{row.left_id, row.right_id} for row in pairs]
    assert {exact, exact_source} in identities
    assert {partial, partial_source} not in identities


@pytest.mark.asyncio
async def test_source_signature_filters_overlapping_clusters_before_ranking(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    a = await import_media(
        session,
        {
            "id": 331,
            "title": {"native": "First Source Title"},
            "startDate": {"year": 2020, "month": 10, "day": 2},
            "episodes": 12,
        },
    )

    async def mal(identifier, title):
        return await import_anime(
            session,
            {
                "id": identifier,
                "title": title,
                "alternative_titles": {"ja": title},
                "start_date": "2020-10-02",
                "num_episodes": 12,
            },
        )

    async def bangumi(identifier, title):
        return await import_subject(
            session,
            {
                "id": identifier,
                "type": 2,
                "name": title,
                "date": "2020-10-02",
                "total_episodes": 12,
            },
        )

    b = await mal(332, "Second Source Title")
    rejected = await bangumi(333, "First Source Title")
    c = await mal(334, "Separate Catalogue Entry")
    verified = await bangumi(335, "Second Source Title")
    await merge(session, source_id=b, target_id=a, method="rule", reason="Verified identity")
    await merge(session, source_id=c, target_id=rejected, method="rule", reason="Verified identity")

    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    assert [{row.left_id, row.right_id} for row in pairs] == [{b, verified}]
    assert await catalogue_reconciliation.apply_match(session, pairs[0]) == "bound"


@pytest.mark.asyncio
async def test_official_site_corroborates_punctuation_variants_only_for_unique_works(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("anilist", "AniList")

    async def bangumi(identifier, title, site):
        return await import_subject(
            session,
            {
                "id": identifier,
                "type": 2,
                "name": title,
                "date": "2020-10-02",
                "total_episodes": 12,
                "infobox": [{"key": "官方网站", "value": site}],
            },
        )

    async def anilist(identifier, title, site, *, count=12):
        return await import_media(
            session,
            {
                "id": identifier,
                "title": {"native": title},
                "startDate": {"year": 2020, "month": 10, "day": 2},
                "episodes": count,
                "externalLinks": [{"site": "Official Site", "url": site}],
            },
        )

    custom_title = "天華百剣 \uff5eめいじ館へようこそ\uff01\uff5e"
    first = await bangumi(310, custom_title, "work.example/Title/")
    match = await anilist(311, "天華百剣 ~めいじ館へようこそ!~", "https://www.WORK.example/Title")
    await bangumi(312, "Anime\uff5cFirst Season", "https://series.example/")
    await bangumi(313, "Original Movie", "https://series.example/")
    shared_site = await anilist(314, "Anime: First Season", "https://series.example/")
    await bangumi(315, "Anime\uff5cAnother Season", "https://anime.example/season/")
    wrong_episodes = await anilist(
        316, "Anime: Another Season", "https://anime.example/season/", count=6
    )

    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    by_works = {frozenset((row.left_id, row.right_id)): row for row in pairs}
    pair = by_works[frozenset((first, match))]
    assert pair.official_site == "work.example/Title"
    assert all(not workset.intersection({shared_site, wrong_episodes}) for workset in by_works)

    attempt = await session.begin_nested()
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    proof = await fetch(
        session,
        """
        SELECT e.value FROM match_candidate c JOIN match_evidence e ON e.candidate_id=c.id
        WHERE c.policy_version=:policy AND e.evidence_type='source_signature'
        """,
        {"policy": catalogue_reconciliation.SITE_POLICY},
    )
    assert proof[0].value["official_site"] == "work.example/Title"
    await attempt.rollback()
    await bangumi(310, custom_title, "https://changed.example/")
    assert await catalogue_reconciliation.apply_match(session, pair) == "conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("exact", [False, True])
@pytest.mark.parametrize("has_extra_episodes", [False, True])
async def test_existing_identity_requires_a_current_third_source(
    bangumi_session, register_provider, exact, has_extra_episodes
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    original = "Detective Adventures 3"
    ani = await import_media(
        session,
        {
            "id": 321,
            "title": {"native": original if exact else "Detective Adventures (3)"},
            "startDate": {"year": 2020, "month": 10, "day": 2},
            "episodes": 13,
        },
    )
    item = {
        "id": 322,
        "title": original,
        "alternative_titles": {"ja": original if exact else "Detective Adventures: 3"},
        "start_date": "2020-10-02",
        "num_episodes": 13,
    }
    mal = await import_anime(session, item)
    bgm = await import_subject(
        session,
        {
            "id": 323,
            "type": 2,
            "name": original,
            "date": "2020-10-02",
            "eps": 13,
            "total_episodes": 16 if has_extra_episodes else 13,
        },
    )
    if has_extra_episodes:
        before = await session.begin_nested()
        pending = await catalogue_reconciliation.discover(session, saved_only=False)
        assert all(bgm not in {row.left_id, row.right_id} for row in pending)
        await before.rollback()
    await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    assert len(pairs) == 1
    pair = pairs[0]
    assert {pair.left_id, pair.right_id} == {bgm, ani}
    assert pair.corroborating_entity == mal

    attempt = await session.begin_nested()
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    proof = await fetch(
        session,
        """
        SELECT e.value FROM match_candidate c JOIN match_evidence e ON e.candidate_id=c.id
        WHERE c.policy_version=:policy AND e.evidence_type='source_signature'
        """,
        {"policy": catalogue_reconciliation.CONSENSUS_POLICY},
    )
    assert proof[0].value["corroborating_observation"] == str(pair.corroborating_observation)
    await attempt.rollback()

    await import_anime(session, {**item, "start_date": "2020-10-03"})
    assert await catalogue_reconciliation.apply_match(session, pair) == "conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_time", "day", "episodes", "competing_work", "matches"),
    [
        ("00:30", "friday", 13, False, True),
        ("22:30", "friday", 13, False, False),
        ("00:30", "saturday", 13, False, False),
        ("00:30", "friday", 26, False, False),
        ("00:30", "friday", 13, True, False),
    ],
)
async def test_overnight_premiere_requires_three_sources_and_broadcast_evidence(
    bangumi_session, register_provider, start_time, day, episodes, competing_work, matches
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    title = "Moonlight Detectives"
    ani = await import_media(
        session,
        {
            "id": 331,
            "title": {"native": title},
            "startDate": {"year": 2020, "month": 10, "day": 2},
            "format": "TV",
            "episodes": 13,
        },
    )
    item = {
        "id": 332,
        "title": title,
        "alternative_titles": {"ja": title},
        "start_date": "2020-10-02",
        "num_episodes": 13,
        "media_type": "tv",
        "broadcast": {"start_time": start_time, "day_of_the_week": day},
    }
    mal = await import_anime(session, item)
    await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    subject = {
        "id": 333,
        "type": 2,
        "name": title,
        "date": "2020-10-01",
        "platform": "TV",
        "total_episodes": episodes,
    }
    bangumi = await import_subject(session, subject)
    if competing_work:
        await import_subject(session, {**subject, "id": 334, "total_episodes": 1})

    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    if not matches:
        assert not pairs
        return

    (pair,) = pairs
    assert {pair.left_id, pair.right_id} == {bangumi, ani}
    assert pair.overnight_broadcast and pair.corroborating_entity == mal
    async with session.begin_nested() as attempt:
        assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
        (proof,) = await fetch(
            session,
            """
            SELECT e.value FROM match_candidate c JOIN match_evidence e ON e.candidate_id=c.id
            WHERE c.policy_version=:policy AND e.evidence_type='source_signature'
            """,
            {"policy": catalogue_reconciliation.BROADCAST_DATE_POLICY},
        )
        assert proof.value["bangumi_date_offset_days"] == -1
        await attempt.rollback()
    await import_anime(session, {**item, "broadcast": {**item["broadcast"], "start_time": "22:30"}})
    assert await catalogue_reconciliation.apply_match(session, pair) == "conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "expected_key"),
    [
        ("shared_alias", "moonlightdetectives"),
        ("one_alias_missing", None),
        ("movie_label", "月光探偵団秘密編"),
        ("different_chapter", None),
        ("competing_title", None),
        ("non_movie_label", None),
        ("partial_anilist_date", None),
    ],
)
async def test_current_full_title_evidence_uses_all_three_sources(
    bangumi_session, register_provider, variant, expected_key
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    japanese = "月光探偵団 秘密編"
    alias = "Moonlight Detectives"
    bangumi_title = (
        alias if variant in {"shared_alias", "one_alias_missing"} else "劇場版" + japanese
    )
    if variant == "different_chapter":
        japanese += " 第2章"
        bangumi_title += " 第3章"
    movie = variant != "non_movie_label"
    date_parts = {"year": 2020, "month": 10, "day": 2}
    if variant == "partial_anilist_date":
        date_parts.pop("day")
    profile = {
        "id": 341,
        "title": {"native": japanese},
        "startDate": date_parts,
        "format": "MOVIE" if movie else "TV",
        "episodes": 1,
        "synonyms": [alias],
    }
    ani = await import_media(session, profile)
    if variant == "partial_anilist_date":
        await fetch(
            session,
            "UPDATE anime_profile SET premiered_on='2020-10-02'"
            " WHERE work_id=:id RETURNING work_id",
            {"id": ani},
        )
    mal = await import_anime(
        session,
        {
            "id": 342,
            "title": "Localized Title",
            "alternative_titles": {
                "ja": japanese,
                "synonyms": [] if variant == "one_alias_missing" else [alias],
            },
            "start_date": "2020-10-02",
            "num_episodes": 1,
            "media_type": "movie" if movie else "tv",
        },
    )
    await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    item = {
        "id": 343,
        "type": 2,
        "name": bangumi_title,
        "date": "2020-10-02",
        "total_episodes": 1,
        "platform": "剧场版" if movie else "TV",
    }
    bgm = await import_subject(session, item)
    if variant == "competing_title":
        await import_subject(session, {**item, "id": 344, "total_episodes": 2})
    matches = await catalogue_reconciliation.discover(session, saved_only=False)
    if expected_key is None:
        assert not matches
        return
    (pair,) = matches
    assert {pair.left_id, pair.right_id} == {ani, bgm}
    assert pair.attested_title == expected_key
    assert pair.corroborating_entity == mal
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    (proof,) = await fetch(
        session,
        """
        SELECT e.value FROM match_candidate c JOIN match_evidence e ON e.candidate_id=c.id
        WHERE c.policy_version=:policy AND e.evidence_type='source_signature'
        """,
        {"policy": catalogue_reconciliation.ATTESTED_TITLE_POLICY},
    )
    assert proof.value["attested_title"] == expected_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["complete", "partial", "extra_regular", "daytime", "different_end", "competitor"]
)
async def test_bangumi_specials_require_current_corroborated_regular_episodes(
    bangumi_session, register_provider, variant
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    title = "Midnight Detective Club"
    ending = 10 if variant == "different_end" else 9
    ani = await import_media(
        session,
        {
            "id": 351,
            "title": {"native": title},
            "startDate": {"year": 2020, "month": 10, "day": 2},
            "endDate": {"year": 2020, "month": 10, "day": ending},
            "format": "TV",
            "episodes": 2,
        },
    )
    mal = await import_anime(
        session,
        {
            "id": 352,
            "title": title,
            "alternative_titles": {"ja": title},
            "start_date": "2020-10-02",
            "end_date": f"2020-10-{ending:02d}",
            "num_episodes": 2,
            "media_type": "tv",
            "broadcast": {
                "start_time": "22:00" if variant == "daytime" else "00:30",
                "day_of_the_week": "friday",
            },
        },
    )
    await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    item = {
        "id": 353,
        "type": 2,
        "name": title,
        "date": "2020-10-01",
        "eps": 3,
        "total_episodes": 3,
        "platform": "TV",
    }
    bgm = await import_subject(session, item)
    episodes = [
        {"id": 1, "sort": 1, "type": 0, "airdate": "2020-10-01"},
        {"id": 2, "sort": 2, "type": 0, "airdate": "2020-10-08"},
        {"id": 3, "sort": 3, "type": int(variant != "extra_regular"), "airdate": "2020-12-08"},
    ]
    await import_episodes(session, bgm, "353", episodes, complete=variant != "partial")
    if variant == "competitor":
        await import_subject(session, {**item, "id": 354})

    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    if variant != "complete":
        assert not pairs
        return

    (pair,) = pairs
    assert {pair.left_id, pair.right_id} == {bgm, ani}
    assert pair.regular_count == 2 and pair.date_offset == -1
    async with session.begin_nested() as preview:
        assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
        (proof,) = await fetch(
            session,
            "SELECT e.value FROM match_candidate c JOIN match_evidence e ON e.candidate_id=c.id"
            " WHERE c.policy_version=:policy",
            {"policy": catalogue_reconciliation.REGULAR_EPISODE_POLICY},
        )
        assert proof.value["episode_observation"] == str(pair.episode_observation)
        assert proof.value["regular_episode_count"] == 2
        await preview.rollback()

    await import_episodes(session, bgm, "353", episodes[:2], complete=False)
    assert await catalogue_reconciliation.apply_match(session, pair) == "conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "matches"),
    [
        ("same_finale", True),
        ("shifted_finale", True),
        ("different_finale", False),
        ("incorrect_reference", False),
        ("competitor", False),
        ("ongoing", False),
    ],
)
async def test_release_window_uses_exact_dates_and_the_official_identity(
    bangumi_session, register_provider, variant, matches
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    mal = await import_anime(
        session,
        {
            "id": 361,
            "title": "Midnight Mystery",
            "alternative_titles": {"ja": "Midnight Mystery!"},
            "start_date": "2020-10-01",
            "end_date": "2020-10-22",
            "num_episodes": 4,
            "media_type": "tv",
            "status": "finished_airing",
        },
    )
    last_day = {"shifted_finale": 23, "different_finale": 24}.get(variant, 22)
    ani = await import_media(
        session,
        {
            "id": 362,
            "idMal": 360 if variant == "incorrect_reference" else 361,
            "title": {"native": "Midnight Mystery"},
            "startDate": {"year": 2020, "month": 10, "day": 2},
            "endDate": {"year": 2020, "month": 10, "day": last_day},
            "format": "TV",
            "episodes": 4,
            "status": "RELEASING" if variant == "ongoing" else "FINISHED",
        },
    )
    if await resolve(session, mal) != await resolve(session, ani):
        await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    item = {
        "id": 363,
        "type": 2,
        "name": "Midnight Mystery\uff01",
        "date": "2020-10-01",
        "platform": "TV",
        "eps": 4,
        "total_episodes": 5,
    }
    bgm = await import_subject(session, item)
    if variant == "competitor":
        await import_subject(session, {**item, "id": 364, "date": "2020-10-02", "eps": 8})
    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    if not matches:
        assert not pairs
        return
    (pair,) = pairs
    assert {pair.left_id, pair.right_id} == {ani, bgm}
    dates = {
        "bangumi_start": "2020-10-01",
        "anilist_start": "2020-10-02",
        "anilist_end": f"2020-10-{last_day:02d}",
        "mal_start": "2020-10-01",
        "mal_end": "2020-10-22",
    }
    assert pair.release_window == dates
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    (evidence,) = await fetch(
        session,
        "SELECT e.value FROM match_evidence e JOIN match_candidate c ON c.id=e.candidate_id "
        "WHERE c.policy_version=:policy",
        {"policy": catalogue_reconciliation.RELEASE_WINDOW_POLICY},
    )
    assert evidence.value["release_window"] == dates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "linked",
        "incorrect_reference",
        "partial_date",
        "format",
        "competitor",
        "movie_label",
        "movie_part",
        "tv_movie_label",
        "official_variant",
        "one_official_variant",
        "staff",
        "staff_one_contributor",
        "staff_director_mismatch",
        "staff_competitor",
    ],
)
async def test_linked_anime_release_accepts_a_title_attested_by_either_linked_provider(
    bangumi_session, register_provider, variant
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    film = variant in {"movie_label", "movie_part"}
    label = film or variant == "tv_movie_label"
    official = variant in {"official_variant", "one_official_variant"}
    uses_staff = variant.startswith("staff")
    original = "星降る観測所 前編" if label else "星降る観測所"
    episode_count = 1 if film else 12
    b_title = "劇場版 " + original if label else original + "\uff01"
    if uses_staff:
        b_title = "星降る\uff5e観測所"
    if variant == "movie_part":
        b_title = b_title.replace("前編", "後編")
    director = "田中太郎"
    composer = director if variant == "staff_one_contributor" else "鈴木花子"
    staff = [
        {"role": "Director", "node": {"id": 901, "name": {"native": director}}},
        {"role": "Music", "node": {"id": 902, "name": {"native": composer}}},
    ]
    mal = await import_anime(
        session,
        {
            "id": 371,
            "title": "The Observatory",
            "alternative_titles": {
                "ja": "星空を望む観測所" if official else original,
                "en": original if official else "",
            },
            "start_date": "2020-07-01",
            "num_episodes": episode_count,
            "media_type": "movie" if film else "tv",
        },
    )
    ani = await import_media(
        session,
        {
            "id": 372,
            "idMal": 370 if variant == "incorrect_reference" else 371,
            "title": {
                "native": "星降る高原の観測所",
                "english": original if variant == "official_variant" else "",
            },
            "startDate": {
                "year": 2020,
                "month": 7,
                "day": None if variant == "partial_date" else 1,
            },
            "format": "MOVIE" if film else "TV",
            "episodes": episode_count,
            "staff": {"edges": staff if uses_staff else []},
        },
    )
    if await resolve(session, mal) != await resolve(session, ani):
        await merge(session, source_id=mal, target_id=ani, method="rule", reason="Same work")
    item = {
        "id": 373,
        "type": 2,
        "name": b_title,
        "date": "2020-07-01",
        "platform": "OVA" if variant == "format" else "MOVIE" if film else "TV",
        "eps": episode_count,
        "total_episodes": episode_count + 2,
        "infobox": [
            {
                "key": "导演",
                "value": "田辺太郎" if variant == "staff_director_mismatch" else director,
            },
            {"key": "音乐", "value": [{"v": composer}]},
        ]
        if uses_staff
        else [],
    }
    bgm = await import_subject(session, item)
    if variant in {"competitor", "staff_competitor"}:
        await import_subject(session, {**item, "id": 374})
    if variant == "official_variant":
        await import_subject(session, {**item, "id": 374, "name": "別の作品", "name_cn": original})

    pairs = await catalogue_reconciliation.discover(session, saved_only=False)
    if variant not in {"linked", "movie_label", "official_variant", "staff"}:
        assert not pairs
        return

    (pair,) = pairs
    assert {pair.left_id, pair.right_id} == {ani, bgm}
    proof = {
        "title_key": original.replace(" ", ""),
        "title_providers": ["bangumi", "anilist", "mal"]
        if variant == "official_variant"
        else ["bangumi", "mal"],
        "premiere": "2020-07-01",
        "episode_count": episode_count,
        "format": "MOVIE" if film else "TV",
        "mal_id": "371",
    }
    if variant != "linked":
        proof["title_form"] = variant
    if uses_staff:
        proof["staff"] = [
            {"role": "director", "name": director},
            {"role": "music", "name": composer},
        ]
    assert pair.linked_release == proof
    assert await catalogue_reconciliation.apply_match(session, pair) == "bound"
    (evidence,) = await fetch(
        session,
        "SELECT e.value FROM match_evidence e JOIN match_candidate c ON c.id=e.candidate_id "
        "WHERE c.policy_version=:policy",
        {
            "policy": catalogue_reconciliation.STAFF_RELEASE_POLICY
            if uses_staff
            else catalogue_reconciliation.LINKED_RELEASE_POLICY
        },
    )
    assert evidence.value["linked_release"] == proof
    assert evidence.value["corroborating_observation"] == str(pair.corroborating_observation)
