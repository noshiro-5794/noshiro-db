import json
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.contexts.identity.relations import canonical_relation_type
from api.contexts.index.resolution import merge, resolve
from api.contexts.ingestion.relations import relation
from api.contexts.matching import batch, service
from api.contexts.matching.catalogue_candidates import pending_counterparts
from api.contexts.matching.distinct_works import explicitly_distinct
from api.contexts.matching.evaluation import PROTOCOL, policy_fingerprint
from api.contexts.synchronization import catalogue_changes
from api.db import fetch
from api.shared import inference
from api.worker.anilist_import import import_media
from api.worker.candidates import ProviderCandidateService
from api.worker.mal_import import import_anime
from api.worker.subject_import import import_subject
from api.worker.tasks import catalogue_changes as catalogue_tasks
from scripts import evaluate_matching_holdout as holdout
from scripts.audit_matching_policy import EVALUATED_PAIRS, SourceLabels
from scripts.holdout_discovery import SourcePair, replay


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_relation", ["ALTERNATIVE", "PARENT", "SUMMARY", "FULL_STORY", "fan", "orig"]
)
async def test_current_typed_relationship_excludes_identity_counterpart(
    bangumi_session, register_provider, source_relation
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    source = await import_media(session, {"id": 761, "title": {"native": "Shared Title"}})
    target = await import_subject(session, {"id": 762, "type": 2, "name": "Shared Title"})
    result = await ProviderCandidateService(session).generate_candidates(
        source_entity_ids=(source,)
    )
    assert result["created_ids"]
    assert await pending_counterparts(session, {source}, "anime")

    (row,) = await fetch(
        session,
        """
        SELECT current.observation_id FROM entity_representation rep
        JOIN provider_current_observation current USING(provider_record_id)
        WHERE rep.entity_id=:id AND current.schema_name='index.work'
        """,
        {"id": source},
    )
    await relation(
        session,
        source,
        target,
        row.observation_id,
        relation_type=canonical_relation_type(source_relation),
        json_pointer="/relations",
        raw_relation=source_relation,
    )
    assert await explicitly_distinct(session, left={target}, right={source})
    assert not await pending_counterparts(session, {source}, "anime")
    await fetch(
        session,
        "DELETE FROM provider_current_observation WHERE observation_id=:obs"
        " RETURNING observation_id",
        {"obs": row.observation_id},
    )
    assert not await explicitly_distinct(session, left={target}, right={source})
    assert await pending_counterparts(session, {source}, "anime")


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
    payload, evidence_types = await service.matching_input(session, candidate)
    pair = SourcePair(source=source, target=target)
    ranked = await replay(session, pair)
    assert ranked and ranked[1:] == (payload, evidence_types)
    assert ranked[0].id == SourcePair(source=target, target=source).id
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
    replay_case = case.model_copy(update={"source_pair": pair, "candidate_id": pair.id})
    assert await holdout.assess(manifest, replay_case, labels, allow_model=False) == ("ready", None)
    assert len(await fetch(session, "SELECT id FROM match_candidate", {})) == 1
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
    (updated,) = await fetch(
        session,
        'UPDATE match_candidate SET hard_conflicts=\'[{"type":"release_year_conflict"}]\'::jsonb'
        " WHERE id=:id RETURNING *",
        {"id": case.candidate_id},
    )
    blocked_payload, _ = await service.matching_input(session, updated)
    blocked_case = case.model_copy(update={"input_hash": inference.payload_hash(blocked_payload)})
    assert await holdout.assess(manifest, blocked_case, labels, allow_model=True) == (
        "current_conflict",
        None,
    )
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
@pytest.mark.parametrize(
    "variant",
    ["bind", "abstain", "changed", "shadow", "coverage_conflict", "first_review", "disabled"],
)
async def test_backfill_resumes_with_current_cached_inference_after_policy_approval(
    bangumi_session, register_provider, monkeypatch, variant
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    await register_provider("mal", "MyAnimeList")
    await fetch(session, "UPDATE provider SET ai_usage_policy='allowed' RETURNING id", {})
    title = "The Orchard Observatory"
    source = await import_media(
        session,
        {
            "id": 731,
            "title": {"native": title},
            "startDate": {"year": 2020, "month": 3, "day": 5},
            "episodes": 10,
        },
    )
    mal = await import_anime(session, {"id": 732, "title": title})
    await merge(session, source_id=mal, target_id=source, method="rule", reason="Known identity")
    subject = {"id": 733, "type": 2, "name": title, "date": "2020-03-05"}
    outside = await import_subject(
        session, {**subject, "total_episodes": 20 if variant == "coverage_conflict" else 10}
    )
    result = await ProviderCandidateService(session).generate_candidates(
        source_entity_ids=(source,)
    )
    identifier = result["created_ids"][0]
    (candidate,) = await fetch(
        session, "SELECT * FROM match_candidate WHERE id=CAST(:id AS uuid)", {"id": identifier}
    )
    policy = await service.policy_for(session, candidate.policy_version)

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(service, "session_scope", scope)
    monkeypatch.setattr(catalogue_tasks, "session_scope", scope)
    monkeypatch.setattr(service, "provider_available", AsyncMock(return_value=True))
    monkeypatch.setattr(catalogue_tasks, "provider_available", AsyncMock(return_value=False))
    model = AsyncMock(
        return_value=(
            {
                "decision": "abstain" if variant == "abstain" else "bind",
                "confidence": "1",
                "reason": "Fixture model decision",
            },
            {},
        )
    )
    monkeypatch.setattr(service, "complete_json", model)
    if variant in {"first_review", "disabled"}:
        if variant == "disabled":
            await fetch(session, "UPDATE ai_policy SET is_enabled=false RETURNING id", {})
        monkeypatch.setattr(
            catalogue_tasks, "settings", SimpleNamespace(ai_base_url="test", ai_api_key="test")
        )
        monkeypatch.setattr(catalogue_tasks, "provider_available", AsyncMock(return_value=True))
        assert await catalogue_changes.defer_metadata_backfill(session, source, uuid4())
        for _ in range(2):
            change = await catalogue_changes.claim(
                session, phase="match", trigger="metadata_backfill"
            )
            assert change is not None
            await catalogue_tasks.process(change)
            rows = await fetch(
                session,
                "UPDATE catalogue_change SET available_at=now() "
                "WHERE id=:id AND phase='match' RETURNING id",
                {"id": change.id},
            )
            assert rows
        assert model.await_count == int(variant == "first_review")
        assert not await fetch(session, "SELECT id FROM candidate_decision", {})
        assert await resolve(session, source) != await resolve(session, outside)
        return
    proposal_id = await service.evaluate(identifier, shadow_only=True)
    assert proposal_id
    if variant == "changed":
        await import_subject(session, {**subject, "total_episodes": 20})
    if variant != "shadow":
        (policy,) = await fetch(
            session,
            """
            UPDATE ai_policy SET shadow_mode=false,minimum_score=0.99,minimum_margin=0
            WHERE id=:policy RETURNING *
            """,
            {"policy": policy.id},
        )
        await fetch(
            session,
            """
            INSERT INTO ai_evaluation_run(id,use_case,policy_version,dataset_version,sample_count,
                precision,recall,metrics,passed,created_at)
            VALUES (gen_random_uuid(),:use_case,:version,'fixture',100,1,1,
                    CAST(:metrics AS jsonb),true,now())
            RETURNING id
            """,
            {
                "use_case": service.USE_CASE,
                "version": candidate.policy_version,
                "metrics": json.dumps(
                    {
                        "protocol": PROTOCOL,
                        "scope": "catalogue",
                        "policy_fingerprint": policy_fingerprint(policy),
                    }
                ),
            },
        )
    assert await catalogue_changes.defer_metadata_backfill(session, source, uuid4())
    change = await catalogue_changes.claim(session, phase="match", trigger="metadata_backfill")
    assert change is not None
    await catalogue_tasks.process(change)
    (state,) = await fetch(
        session,
        """
        SELECT c.status AS candidate_status,p.status AS proposal_status,q.phase
        FROM match_candidate c JOIN ai_proposal p ON p.match_candidate_id=c.id
        JOIN catalogue_change q ON q.id=:change
        WHERE c.id=CAST(:candidate AS uuid) AND p.id=CAST(:proposal AS uuid)
        """,
        {"candidate": identifier, "proposal": proposal_id, "change": change.id},
    )
    if variant == "bind":
        assert tuple(state) == ("accepted", "accepted", "display")
        assert await resolve(session, source) == await resolve(session, outside)
    else:
        # A verified policy can publish the already settled pair without adding
        # a third provider with conflicting coverage or an abstaining vote.
        phase = "match" if variant == "shadow" else "display"
        assert tuple(state) == ("pending", "pending", phase)
        assert not await fetch(session, "SELECT id FROM candidate_decision", {})
        assert await resolve(session, source) != await resolve(session, outside)
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_recorded_holdout_only_qualifies_the_current_policy(integration_session, monkeypatch):
    session = integration_session
    policy = await service.policy_for(session, "title-similarity-v2")
    (policy,) = await fetch(
        session,
        "UPDATE ai_policy SET shadow_mode=false WHERE id=:id RETURNING *",
        {"id": policy.id},
    )
    manifest = holdout.Manifest(
        format="catalogue-holdout-v2",
        fingerprint="a" * 64,
        candidate_policy=policy.policy_version,
        model=service.settings.ai_model,
        prompt_version=holdout.PROMPT_VERSION,
        minimum_score=policy.minimum_score,
        minimum_margin=policy.minimum_margin,
        minimum_evidence_types=policy.minimum_evidence_types,
        required_precision=policy.required_evaluation_precision,
        cases=[
            holdout.Case(
                candidate_id=uuid4(),
                input_hash="b" * 64,
                cohort="candidate_threshold",
                expected=expected,
                work_family=family,
            )
            for expected in ("same", "distinct")
            for family in ("anime", "visual-novel")
        ],
    )
    stats = Counter({"bind_same": 1, "withhold_distinct": 1})
    result = {
        "status": {"reused": len(manifest.cases)},
        "cohorts": {"candidate_threshold": {"numeric_gate": holdout.summary(stats)}},
        "release_gate": holdout.summary(stats + stats),
        "family_release_gates": {"anime": stats, "visual-novel": stats},
    }

    @asynccontextmanager
    async def scope():
        async with session.begin_nested():
            yield session

    monkeypatch.setattr(holdout, "session_scope", scope)
    assert holdout.qualification(
        manifest, {**result, "family_release_gates": {"anime": stats}}, policy
    ) == ["visual-novel:insufficient_qualified_cases"]
    failed = Counter({"bind_same": 1, "bind_distinct": 1})
    assert holdout.qualification(
        manifest,
        {**result, "family_release_gates": {"anime": stats, "visual-novel": failed}},
        policy,
    ) == ["visual-novel:precision_below_requirement"]
    assert not await service.automatic_policy_ready(session, policy, policy.policy_version)
    assert await holdout.record(manifest, result) == {
        "recorded": True,
        "passed": True,
        "reasons": [],
    }
    assert not (await holdout.record(manifest, result))["recorded"]
    assert await service.automatic_policy_ready(session, policy, policy.policy_version)
    assert manifest.confidence_floor == policy.minimum_score
    recalibrated = manifest.model_copy(update={"minimum_model_confidence": policy.minimum_margin})
    assert holdout.qualification(recalibrated, result, policy) == ["configuration_changed"]
    assert policy_fingerprint(policy) != policy_fingerprint(
        SimpleNamespace(
            **{**dict(policy._mapping), "minimum_model_confidence": policy.minimum_margin}
        )
    )
    (changed,) = await fetch(
        session,
        "UPDATE ai_policy SET minimum_margin=0.1 WHERE id=:id RETURNING *",
        {"id": policy.id},
    )
    assert not await service.automatic_policy_ready(session, changed, changed.policy_version)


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


@pytest.mark.asyncio
async def test_source_replay_reserves_pair_without_creating_candidate(integration_session):
    session = integration_session
    source, target = uuid4(), uuid4()
    for target_id in (str(target), "invalid"):
        run = await inference.create_run(
            session,
            payload={"target": target_id},
            use_case="entity_matching_evaluation",
            prompt_version="test",
            metadata={
                "source_replay": "fixture",
                "source_entity_id": str(source),
                "target_entity_id": target_id,
            },
        )
        await inference.store_result(session, run, {"decision": "abstain"}, {})
    pairs = await fetch(session, EVALUATED_PAIRS, {})
    assert [(r.left_entity_id, r.right_entity_id) for r in pairs if r.left_entity_id == source] == [
        (source, target)
    ]
