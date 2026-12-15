from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import ValidationError

from api.contexts.matching import service
from api.contexts.matching.domain import (
    MatchProposal,
    bind_allowed,
    corroborated_release,
    structured_sides,
)
from api.shared.ai import AIError
from scripts import audit_matching_policy
from scripts import evaluate_matching_holdout as holdout
from scripts.audit_matching_policy import SourceLabels, select_holdout, select_related_challenges


async def empty_attributes(_session, identifiers):
    return {identifier: {} for identifier in identifiers}


def test_holdout_selects_independently_labeled_pairs_once():
    a, b, c, d, e, f, g = [UUID(int=value) for value in range(1, 8)]
    labels = SourceLabels(
        [
            SimpleNamespace(lhs=a, rhs=b),
            SimpleNamespace(lhs=b, rhs=c),
            SimpleNamespace(lhs=e, rhs=f),
        ],
        [SimpleNamespace(lhs=c, rhs=d), SimpleNamespace(lhs=e, rhs=f)],
    )
    candidates = [
        SimpleNamespace(left_entity_id=lhs, right_entity_id=rhs)
        for lhs, rhs in [(a, b), (b, c), (a, d), (b, d), (e, f), (f, g), (d, g)]
    ]
    inventory, cases = select_holdout(candidates, labels, max_per_label=4)
    assert inventory == {"same": 1, "distinct": 1, "conflicting_label": 2, "unlabelled": 1}
    assert cases == [("same", candidates[0]), ("distinct", candidates[2])]
    assert select_holdout(candidates, labels, max_per_label=4) == (inventory, cases)
    unseen, cases = select_holdout(
        candidates, labels, max_per_label=4, previously_evaluated={labels.pair(b, c)}
    )
    assert unseen["previously_evaluated"] == 1
    assert "same" not in unseen
    assert cases == [("distinct", candidates[2])]


def test_related_challenges_expand_source_members_and_keep_the_best_unseen_pair():
    a, b, c, d, e = [UUID(int=value) for value in range(1, 6)]
    labels = SourceLabels(
        [SimpleNamespace(lhs=a, rhs=b)],
        [SimpleNamespace(lhs=b, rhs=c), SimpleNamespace(lhs=b, rhs=d)],
    )
    assert labels.distinct_source_pairs() == [(a, c), (b, c), (a, d), (b, d)]
    candidates = [
        SimpleNamespace(left_entity_id=lhs, right_entity_id=rhs)
        for lhs, rhs in [(b, c), (a, c), (a, d), (b, e), (a, b)]
    ]
    inventory, selected = select_related_challenges(
        candidates, labels, previously_evaluated={labels.pair(a, d)}, limit=5
    )
    assert inventory == 1
    assert selected == [candidates[0]]


@pytest.mark.asyncio
async def test_holdout_excludes_currently_conflicting_pair_before_deduplication(monkeypatch):
    a, b, c = (UUID(int=i) for i in range(1, 4))
    same = [SimpleNamespace(lhs=a, rhs=b), SimpleNamespace(lhs=b, rhs=c)]
    labels = SourceLabels(same, [])
    candidate = SimpleNamespace(
        id=UUID(int=6), left_entity_id=a, right_entity_id=b, left_type="anime", right_type="anime"
    )
    replacement = SimpleNamespace(
        id=UUID(int=7), left_entity_id=b, right_entity_id=c, left_type="anime", right_type="anime"
    )
    rows = [candidate, replacement]
    attributes = {
        str(a): {"release_year": 2020},
        str(b): {"release_year": 2026},
        str(c): {"release_year": 2026},
    }
    load = AsyncMock(return_value=attributes)
    monkeypatch.setattr(audit_matching_policy, "current_work_attributes", load)
    blocked, _ = await audit_matching_policy.screen_current_conflicts(None, rows, labels, set())
    assert blocked == {candidate.id}
    assert select_holdout(
        [row for row in rows if row.id not in blocked], labels, max_per_label=1
    ) == (
        {"same": 1},
        [("same", replacement)],
    )
    load.assert_awaited_once_with(None, [str(a), str(b), str(c)])


@pytest.mark.parametrize("confidence", [True, False, "NaN", "Infinity", -0.1, 1.1, None])
def test_invalid_confidence_is_rejected(confidence):
    with pytest.raises(ValidationError):
        MatchProposal.model_validate(
            {"decision": "bind", "confidence": confidence, "reason": "same"}
        )


@pytest.mark.parametrize("decision,reason", [("merge", "same"), ("bind", "  "), ("bind", 123)])
def test_invalid_decision_or_reason_is_rejected(decision, reason):
    with pytest.raises(ValidationError):
        MatchProposal(decision=decision, confidence=1, reason=reason)


def test_evidence_is_oriented_using_provider_entity_ids():
    result = structured_sides(
        "left",
        [
            {
                "evidence_type": "work_attributes",
                "value": {
                    "source_entity_id": "right",
                    "target_entity_id": "left",
                    "source": {"names": ["Source"]},
                    "target": {"names": ["Target"]},
                    "comparison": {"release_year_delta": 0},
                },
            }
        ],
    )
    assert result["left"] == {"names": ["Target"]}
    assert result["right"] == {"names": ["Source"]}


def binding_inputs():
    return dict(
        proposal=MatchProposal(decision="bind", confidence="0.9999", reason="same work"),
        candidate=SimpleNamespace(
            score=Decimal("0.9999"), runner_up_margin=Decimal("0.1"), hard_conflicts=[]
        ),
        policy=SimpleNamespace(
            minimum_score=Decimal("0.995"),
            minimum_model_confidence=Decimal("0.995"),
            minimum_margin=Decimal("0.05"),
            minimum_evidence_types=2,
        ),
        evidence_types=2,
        left_kind="work",
        right_kind="work",
        left_types={"anime"},
        right_types={"anime"},
        library_conflict=False,
    )


def test_model_confidence_and_candidate_similarity_are_independent():
    inputs = binding_inputs()
    inputs["proposal"] = MatchProposal(decision="bind", confidence="0.97", reason="same work")
    assert not bind_allowed(**inputs)
    inputs["policy"].minimum_model_confidence = Decimal("0.97")
    assert bind_allowed(**inputs)
    inputs["candidate"].score = Decimal("0.97")
    assert not bind_allowed(**inputs)


def test_binding_requires_every_independent_gate():
    assert bind_allowed(**binding_inputs())
    for key, value in (
        ("evidence_types", 1),
        ("left_types", set()),
        ("right_types", {"galgame"}),
        ("library_conflict", True),
        ("right_kind", "character"),
    ):
        inputs = binding_inputs()
        inputs[key] = value
        assert not bind_allowed(**inputs)
    inputs = binding_inputs()
    inputs["candidate"].hard_conflicts = [{"type": "release_year_conflict"}]
    assert not bind_allowed(**inputs)


@pytest.mark.asyncio
async def test_shadow_policy_preserves_candidate_and_pending_proposal(monkeypatch):
    query = AsyncMock()
    decide = AsyncMock()
    monkeypatch.setattr(service, "fetch", query)
    monkeypatch.setattr(service.resolution, "decide", decide)
    await service.apply_policy(
        object(),
        SimpleNamespace(status="pending", policy_version="title-similarity-v2"),
        SimpleNamespace(is_enabled=True, shadow_mode=True),
        MatchProposal(decision="bind", confidence=1, reason="same"),
        "proposal",
        2,
    )
    decide.assert_not_awaited()
    assert "Shadow proposal only" in query.await_args.args[2]["reason"]


@pytest.mark.asyncio
async def test_backfill_shadow_review_cannot_apply_its_proposal(monkeypatch):
    policy = AsyncMock()
    apply = AsyncMock()
    query = AsyncMock(return_value=[SimpleNamespace(id=UUID(int=9))])
    monkeypatch.setattr(service, "policy_for", policy)
    monkeypatch.setattr(service, "apply_policy", apply)
    monkeypatch.setattr(service, "fetch", query)

    result = await service.save_proposal(
        object(),
        SimpleNamespace(id=UUID(int=1), policy_version="title-similarity-v2"),
        UUID(int=2),
        MatchProposal(decision="bind", confidence=1, reason="Same work"),
        3,
        shadow_only=True,
    )
    assert result == str(UUID(int=9))
    policy.assert_not_awaited()
    apply.assert_not_awaited()
    assert query.await_args.args[2]["reason"] == "Shadow review of catalogue backfill."


@pytest.mark.asyncio
async def test_failed_model_run_is_recorded_after_claim_is_committed(monkeypatch):
    events = []

    @asynccontextmanager
    async def scope():
        yield object()
        events.append("claim committed")

    candidate = SimpleNamespace(
        id=UUID(int=1),
        left_entity_id=UUID(int=2),
        right_entity_id=UUID(int=3),
        score=Decimal("0.9"),
        runner_up_margin=Decimal("0.1"),
        hard_conflicts=[],
        policy_version="title-similarity-v2",
        status="pending",
    )
    monkeypatch.setattr(service, "session_scope", scope)
    monkeypatch.setattr(service, "current_work_attributes", empty_attributes)
    monkeypatch.setattr(
        service,
        "fetch",
        AsyncMock(side_effect=[[candidate], [SimpleNamespace(permitted=True)], [], []]),
    )
    monkeypatch.setattr(service, "policy_for", AsyncMock(return_value=object()))
    monkeypatch.setattr(service, "create_run", AsyncMock(return_value=UUID(int=4)))
    monkeypatch.setattr(service, "provider_available", AsyncMock(return_value=True))

    async def complete(**kwargs):
        assert events == ["claim committed"]
        raise AIError("unpaid", status_code=402)

    async def failed(run_id, error, *, usage):
        assert events == ["claim committed"]
        assert run_id == UUID(int=4)
        assert error.status_code == 402
        assert not usage
        events.append("failure recorded")

    monkeypatch.setattr(service, "complete_json", complete)
    monkeypatch.setattr(service, "fail_run", failed)
    with pytest.raises(AIError):
        await service.evaluate(str(candidate.id))
    assert events == ["claim committed", "failure recorded"]


@pytest.mark.asyncio
async def test_pending_recovery_dispatches_only_successfully_published_ids(monkeypatch):
    from api.worker.tasks import ai as ai_tasks

    @asynccontextmanager
    async def scope():
        yield object()

    monkeypatch.setattr(ai_tasks, "session_scope", scope)
    monkeypatch.setattr(ai_tasks.settings, "ai_base_url", "https://provider.test")
    monkeypatch.setattr(ai_tasks.settings, "ai_api_key", "key")
    monkeypatch.setattr(ai_tasks, "provider_available", AsyncMock(return_value=True))
    query = AsyncMock(
        return_value=[SimpleNamespace(id=UUID(int=1)), SimpleNamespace(id=UUID(int=2))]
    )
    monkeypatch.setattr(ai_tasks, "fetch", query)
    calls = []

    def publish(task, kwargs, *, queue):
        calls.append((task, kwargs, queue))
        return "sent" if kwargs["candidate_id"] == str(UUID(int=1)) else None

    monkeypatch.setattr(ai_tasks, "publish", publish)
    result = await ai_tasks.dispatch_pending(10)
    assert result == {"dispatched": 1, "candidate_ids": [str(UUID(int=1))]}
    assert len(calls) == 2
    assert query.await_args.args[2]["limit"] == 10
    assert "NOT EXISTS" in query.await_args.args[1]


@pytest.mark.asyncio
async def test_pending_recovery_respects_provider_cooldown(monkeypatch):
    from api.worker.tasks import ai as ai_tasks

    monkeypatch.setattr(ai_tasks.settings, "ai_base_url", "https://provider.test")
    monkeypatch.setattr(ai_tasks.settings, "ai_api_key", "key")
    monkeypatch.setattr(ai_tasks, "provider_available", AsyncMock(return_value=False))
    query = AsyncMock()
    monkeypatch.setattr(ai_tasks, "fetch", query)
    assert await ai_tasks.dispatch_pending(10) == {
        "dispatched": 0,
        "reason": "ai_provider_unavailable",
    }
    query.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_delivery_reuses_successful_proposal_without_model_call(monkeypatch):
    @asynccontextmanager
    async def scope():
        yield object()

    candidate_id = UUID(int=1)
    proposal_id = UUID(int=2)
    model = AsyncMock()
    apply = AsyncMock()
    monkeypatch.setattr(service, "session_scope", scope)
    monkeypatch.setattr(service, "current_work_attributes", empty_attributes)
    monkeypatch.setattr(
        service,
        "fetch",
        AsyncMock(
            side_effect=[
                [
                    SimpleNamespace(
                        id=candidate_id,
                        status="pending",
                        left_entity_id=UUID(int=3),
                        right_entity_id=UUID(int=4),
                        score=Decimal("0.9"),
                        runner_up_margin=Decimal("0.1"),
                        hard_conflicts=[],
                        policy_version="title-similarity-v2",
                    )
                ],
                [SimpleNamespace(permitted=True)],
                [],
                [
                    SimpleNamespace(
                        proposal_id=proposal_id,
                        output={"decision": "bind", "confidence": 1, "reason": "Same work"},
                    )
                ],
            ]
        ),
    )
    monkeypatch.setattr(service, "complete_json", model)
    monkeypatch.setattr(service, "policy_for", AsyncMock(return_value=object()))
    monkeypatch.setattr(service, "apply_policy", apply)
    assert await service.evaluate(str(candidate_id)) == str(proposal_id)
    apply.assert_awaited_once()
    model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence_changed", [False, True])
async def test_success_persists_usage_and_applies_only_current_evidence(
    monkeypatch, evidence_changed
):
    @asynccontextmanager
    async def scope():
        yield object()

    candidate = SimpleNamespace(
        id=UUID(int=1),
        left_entity_id=UUID(int=2),
        right_entity_id=UUID(int=3),
        score=Decimal("0.9"),
        runner_up_margin=Decimal("0.1"),
        hard_conflicts=[],
        policy_version="title-similarity-v2",
        status="pending",
    )
    current = SimpleNamespace(**vars(candidate))
    if evidence_changed:
        current.score = Decimal("0.8")
    query = AsyncMock(
        side_effect=[
            [candidate],
            [SimpleNamespace(permitted=True)],
            [],
            [],
            [current],
            [],
            [SimpleNamespace(permitted=True)],
            [SimpleNamespace(id=UUID(int=5))],
        ]
    )
    monkeypatch.setattr(service, "session_scope", scope)
    monkeypatch.setattr(service, "current_work_attributes", empty_attributes)
    monkeypatch.setattr(service, "fetch", query)
    monkeypatch.setattr(service, "policy_for", AsyncMock(return_value=object()))
    monkeypatch.setattr(service, "create_run", AsyncMock(return_value=UUID(int=4)))
    monkeypatch.setattr(service, "provider_available", AsyncMock(return_value=True))
    store = AsyncMock()
    monkeypatch.setattr(service, "store_result", store)
    monkeypatch.setattr(
        service,
        "complete_json",
        AsyncMock(
            return_value=(
                {"decision": "abstain", "confidence": "0.5", "reason": " insufficient evidence "},
                {"prompt_tokens": 10, "completion_tokens": 5},
            )
        ),
    )
    apply = AsyncMock()
    failed = AsyncMock()
    monkeypatch.setattr(service, "apply_policy", apply)
    monkeypatch.setattr(service, "fail_run", failed)
    assert await service.evaluate(str(candidate.id)) == (
        None if evidence_changed else str(UUID(int=5))
    )
    assert store.await_args.args[3] == {"prompt_tokens": 10, "completion_tokens": 5}
    if evidence_changed:
        apply.assert_not_awaited()
    else:
        apply.assert_awaited_once()
        assert apply.await_args.args[3].reason == "insufficient evidence"
    failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_confidence_probe_uses_only_cached_predictions(monkeypatch):
    manifest = holdout.Manifest(
        format="catalogue-holdout-v2",
        fingerprint="a" * 64,
        model="test",
        prompt_version="v1",
        candidate_policy="candidate-v1",
        minimum_score=Decimal("0.995"),
        cases=[],
    )
    evaluate = AsyncMock(return_value={})
    monkeypatch.setattr(holdout, "evaluate", evaluate)
    probe = Decimal("0.95")
    report = await holdout.run(manifest, 0, record_result=False, probe_confidence=probe)
    assert report == {"probe_confidence": "0.95", "frozen_confidence": "0.995"}
    replay, limit = evaluate.await_args.args
    assert replay.confidence_floor == probe and limit == 0
    assert replay.minimum_score == manifest.minimum_score == manifest.confidence_floor
    for calls, record in [(1, False), (0, True)]:
        with pytest.raises(ValueError, match="only replay"):
            await holdout.run(manifest, calls, record_result=record, probe_confidence=probe)
    evaluate.assert_awaited_once()


def test_release_evidence_preserves_seasons_and_rejects_partial_dates():
    base = {
        "names": ["Sample \uff12"],
        "release_date": "2024-01-01",
        "episode_count": 12,
        "platform": "WEB",
    }
    other = {**base, "names": ["sample 2"], "platform": "ONA", "release_date": "2024-01-02"}
    assert corroborated_release(base, other, "anime")
    for changes in (
        {"episode_count": 24},
        {"platform": "MOVIE"},
        {"names": ["Sample"]},
        {"release_date": "2024-01-03"},
        {"release_date": "2024"},
    ):
        assert not corroborated_release(base, {**other, **changes}, "anime")
    assert not corroborated_release(base, other, "game")
    assert corroborated_release(base, base, "galgame")
