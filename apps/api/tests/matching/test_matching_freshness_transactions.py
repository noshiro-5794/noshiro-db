from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.contexts.matching import batch, service
from api.contexts.matching.catalogue_candidates import pending_counterparts
from api.db import fetch
from api.shared import inference
from api.worker.anilist_import import import_media
from api.worker.candidates import ProviderCandidateService
from api.worker.mal_import import import_anime
from api.worker.subject_import import import_subject
from scripts import evaluate_matching_holdout as holdout
from scripts.audit_matching_policy import SourceLabels


@pytest.mark.asyncio
async def test_holdout_dry_run_and_resume_preserve_identity(
    bangumi_session, register_provider, monkeypatch
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    source = await import_media(session, {"id": 691, "title": {"native": "Example Pilot"}})
    target = await import_subject(session, {"id": 692, "type": 2, "name": "Example Pilot"})
    result = await ProviderCandidateService(session).generate_candidates(
        source_entity_ids=(source,)
    )
    identifier = result["created_ids"][0]
    (candidate,) = await fetch(
        session, "SELECT * FROM match_candidate WHERE id=CAST(:id AS uuid)", {"id": identifier}
    )
    payload, _ = await service.matching_input(session, candidate)
    manifest = holdout.Manifest(
        format="catalogue-holdout-v2",
        fingerprint="f" * 64,
        candidate_policy=candidate.policy_version,
        model="test-model",
        prompt_version=holdout.PROMPT_VERSION,
        minimum_score="0.995",
        cases=[
            {
                "candidate_id": identifier,
                "expected": "same",
                "cohort": "candidate_threshold",
                "input_hash": inference.payload_hash(payload),
            }
        ],
    )
    labels = SourceLabels([SimpleNamespace(lhs=source, rhs=target)], [])

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(holdout, "session_scope", scope)
    monkeypatch.setattr(inference, "session_scope", scope)
    monkeypatch.setattr(holdout, "settings", SimpleNamespace(ai_base_url="test", ai_api_key="test"))
    provider = AsyncMock(return_value=True)
    monkeypatch.setattr(holdout, "provider_available", provider)

    async def model(**request):
        assert request["payload"] == payload
        return {"decision": "bind", "confidence": "0.999", "reason": "Same work"}, {
            "prompt_tokens": 10
        }

    completion = AsyncMock(side_effect=model)
    monkeypatch.setattr(holdout, "complete_json", completion)
    case = manifest.cases[0]
    assert await holdout.assess(manifest, case, labels, allow_model=False) == ("ready", None)
    provider.assert_not_awaited()
    completion.assert_not_awaited()
    status, proposal = await holdout.assess(manifest, case, labels, allow_model=True)
    assert status == "scored" and proposal is not None and proposal.decision == "bind"
    assert await holdout.assess(manifest, case, labels, allow_model=True) == ("reused", proposal)
    assert not await fetch(session, "SELECT id FROM ai_proposal", {})
    assert not await fetch(session, "SELECT id FROM candidate_decision", {})
    await fetch(
        session,
        "UPDATE match_candidate SET runner_up_margin=0.25 WHERE id=:id RETURNING id",
        {"id": case.candidate_id},
    )
    assert await holdout.assess(manifest, case, labels, allow_model=True) == ("input_changed", None)
    completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_refreshed_evidence_replaces_shadow_proposal_and_reuses_identical_input(
    bangumi_session, register_provider, monkeypatch
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    source = await import_media(
        session,
        {
            "id": 700,
            "title": {"native": "Sample work"},
            "startDate": {"year": 2020, "month": 1, "day": 2},
            "episodes": 12,
        },
    )
    subject = {"id": 701, "type": 2, "name": "Sample work", "date": "2020-01-02"}
    target = await import_subject(session, {**subject, "total_episodes": 12})
    candidates = ProviderCandidateService(session)

    async def refresh(*, count):
        left = {"names": ["Sample work"], "release_year": 2020, "episode_count": 12}
        right = {"names": ["Sample work"], "release_year": 2020, "episode_count": count}
        comparison, conflicts = candidates._compare(source=left, target=right)
        return await candidates._create_candidate(
            source_entity_id=str(source),
            target_entity_id=str(target),
            policy_version="title-similarity-v2",
            source_text="Sample work",
            target_text="Sample work",
            similarity=0.95,
            margin=0.1,
            provider_pair="anilist:bangumi",
            source_attributes=left,
            target_attributes=right,
            comparison=comparison,
            conflicts=conflicts,
            refresh_existing=True,
        )

    identifier = await refresh(count=12)
    assert identifier

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    async def complete(**kwargs):
        assert await service.evaluate(identifier) is None
        people = (kwargs["payload"]["left_work"], kwargs["payload"]["right_work"])
        assert {work["release_date"] for work in people} == {"2020-01-02"}
        return {"decision": "bind", "confidence": "0.999", "reason": "Same work"}, {
            "prompt_tokens": 10,
            "completion_tokens": 5,
        }

    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(service, "session_scope", scope)
    monkeypatch.setattr(service, "complete_json", model)
    monkeypatch.setattr(service, "provider_available", AsyncMock(return_value=True))

    first = await service.evaluate(identifier)
    assert first and await service.evaluate(identifier) == first
    assert (await pending_counterparts(session, {source}, "anime"))[0].evaluated
    assert await refresh(count=12) is None
    assert await service.evaluate(identifier) == first
    assert model.await_count == 1

    assert (await batch.apply_proposals(session))["would_bind"] == 1
    await import_subject(session, {**subject, "total_episodes": 24})
    preview = await batch.apply_proposals(session)
    assert preview["would_bind"] == 0
    assert preview["rows"][0]["reasons"] == ["stale_evidence"]
    application = await batch.apply_proposals(session, apply=True)
    assert application["stale_evidence"] == 1
    assert application["accepted"] == application["abstained"] == 0
    assert not await fetch(session, "SELECT id FROM candidate_decision", {})
    assert await refresh(count=24) is None
    assert not (await pending_counterparts(session, {source}, "anime"))[0].evaluated
    second = await service.evaluate(identifier)
    assert second and second != first
    assert model.await_count == 2
    assert model.await_args.kwargs["payload"]["comparison"]["episode_count_delta"] == 12
    assert await service.evaluate(identifier) == second
    rows = await fetch(
        session,
        """
        SELECT p.status,r.input_hash,r.input_tokens FROM ai_proposal p
        JOIN ai_run r ON r.id=p.run_id
        WHERE p.match_candidate_id=CAST(:id AS uuid) ORDER BY p.created_at
        """,
        {"id": identifier},
    )
    assert [row.status for row in rows] == ["abstained", "pending"]
    assert len({row.input_hash for row in rows}) == 2
    assert [row.input_tokens for row in rows] == [10, 10]


@pytest.mark.asyncio
async def test_candidate_lookup_uses_current_names_and_checks_each_provider_pair(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    title = "Orchid Pilot Project"
    old_title = "Forgotten Mirror"
    source = await import_media(session, {"id": 710, "title": {"native": old_title}})
    await import_media(session, {"id": 710, "title": {"native": title}})
    await import_subject(session, {"id": 711, "type": 2, "name": old_title})
    await import_subject(session, {"id": 712, "type": 2, "name": title})
    await import_subject(session, {"id": 712, "type": 2, "name": "Lunar Festival"})
    bangumi = await import_subject(session, {"id": 713, "type": 2, "name": title})
    mal = await import_anime(session, {"id": 714, "title": title})

    service = ProviderCandidateService(session)
    scope = {"source_entity_ids": (source,)}
    first = await service.generate_candidates(**scope)
    assert [row["target_entity"] for row in first["pairs"]] == [str(bangumi)]
    assert first["candidates_created"] == 1

    repeat = await service.generate_candidates(**scope)
    assert repeat["skipped_processed"] == 1

    other = await service.generate_candidates(
        **scope, target_provider="mal", target_namespace="anime"
    )
    assert other["skipped_processed"] == 0
    assert [row["target_entity"] for row in other["pairs"]] == [str(mal)]
    assert other["candidates_created"] == 1
