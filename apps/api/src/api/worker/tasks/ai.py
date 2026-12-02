"""Model matching tasks with bounded dispatch and classified provider retries."""

from __future__ import annotations

import os
from typing import Any, NoReturn

from celery import shared_task
from celery.exceptions import Ignore

from api.config import settings
from api.contexts.knowledge.service import classify_entity
from api.contexts.matching.prompt import PROMPT_VERSION
from api.contexts.matching.service import evaluate
from api.db import fetch
from api.shared.ai import AIError
from api.shared.ai_availability import provider_available
from api.shared.dispatch import publish
from api.worker.runtime import run
from api.worker.session import session_scope

EVALUATE_TASK = "apps.ai.tasks.evaluate_match_candidate_task"


async def dispatch_pending(limit: int | None = None) -> dict[str, Any]:
    if not settings.ai_base_url or not settings.ai_api_key or not await provider_available():
        return {"dispatched": 0, "reason": "ai_provider_unavailable"}
    batch = max(1, int(limit or os.environ.get("AI_MATCH_EVAL_BATCH_SIZE", "300")))
    async with session_scope() as session:
        rows = await fetch(
            session,
            """
            WITH RECURSIVE walk AS (
                SELECT source_entity_id AS member,target_entity_id AS root,1 AS depth
                FROM entity_identity_membership WHERE is_active
                UNION ALL
                SELECT w.member,m.target_entity_id,w.depth+1
                FROM walk w JOIN entity_identity_membership m
                  ON m.source_entity_id=w.root AND m.is_active
                WHERE w.depth<32
            ), roots AS MATERIALIZED (
                SELECT DISTINCT ON (member) member,root FROM walk ORDER BY member,depth DESC
            ), saved AS MATERIALIZED (
                SELECT DISTINCT coalesce(roots.root,entry.entity_id) AS root
                FROM user_library_entry entry LEFT JOIN roots ON roots.member=entry.entity_id
            ), allowed AS MATERIALIZED (
                SELECT e.entity_id
                FROM entity_representation e
                JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
                JOIN provider_namespace n ON n.id=r.namespace_id
                JOIN provider p ON p.id=n.provider_id
                WHERE e.is_active
                  AND (SELECT count(*) FROM provider WHERE ai_usage_policy='allowed')>=2
                GROUP BY e.entity_id HAVING bool_and(p.ai_usage_policy='allowed')
            ), recent_attempts AS MATERIALIZED (
                SELECT input_metadata->>'candidate_id' AS id,created_at FROM ai_run
                WHERE use_case='entity_matching' AND prompt_version=:prompt AND model=:model
                  AND ((status='failed' AND created_at>now()-interval '1 hour')
                    OR (status='running' AND created_at>now()-interval '15 minutes'))
            ), pending AS MATERIALIZED (
                SELECT c.id,c.score,c.runner_up_margin,c.created_at,c.hard_conflicts,
                       coalesce(l.root,c.left_entity_id) AS lhs,
                       coalesce(r.root,c.right_entity_id) AS rhs,
                       EXISTS (
                           SELECT 1 FROM ai_proposal p JOIN ai_run r ON r.id=p.run_id
                           WHERE p.match_candidate_id=c.id AND p.status='pending'
                             AND p.created_at>=c.updated_at AND r.status='succeeded'
                             AND r.prompt_version=:prompt AND r.model=:model
                       ) OR EXISTS (
                           SELECT 1 FROM recent_attempts f
                           WHERE f.id=c.id::text AND f.created_at>=c.updated_at
                       ) AS handled
                FROM match_candidate c LEFT JOIN roots l ON l.member=c.left_entity_id
                LEFT JOIN roots r ON r.member=c.right_entity_id
                JOIN allowed source ON source.entity_id=c.left_entity_id
                JOIN allowed target ON target.entity_id=c.right_entity_id
                WHERE c.status='pending'
            ), pairs AS (
                SELECT *,least(lhs,rhs) AS a,greatest(lhs,rhs) AS b FROM pending WHERE lhs<>rhs
            ), best AS (
                SELECT DISTINCT ON (a,b) a,b,id,score,runner_up_margin,created_at
                FROM pairs candidate
                WHERE hard_conflicts='[]'::jsonb
                  AND NOT EXISTS (SELECT 1 FROM pairs p
                                  WHERE p.a=candidate.a AND p.b=candidate.b AND p.handled)
                ORDER BY a,b,score DESC,runner_up_margin DESC,created_at,id
            )
            SELECT id FROM best
            ORDER BY EXISTS (SELECT 1 FROM saved WHERE root IN (best.a,best.b)) DESC,
                score DESC,runner_up_margin DESC,created_at,id LIMIT :limit
        """,
            {"limit": batch, "prompt": PROMPT_VERSION, "model": settings.ai_model},
        )
        candidate_ids = [str(row.id) for row in rows]
    sent = [
        value
        for value in candidate_ids
        if publish(EVALUATE_TASK, {"candidate_id": value}, queue="ai")
    ]
    return {"dispatched": len(sent), "candidate_ids": sent}


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.ai.tasks.evaluate_match_candidate_task",
    queue="ai",
    bind=True,
    max_retries=3,
    soft_time_limit=180,
    time_limit=210,
)
def evaluate_match_candidate_task(self: Any, candidate_id: str) -> str | None:
    try:
        result: str | None = run(evaluate(candidate_id))
        return result
    except AIError as error:
        retry_provider(self, error)


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.ai.tasks.evaluate_pending_candidates_task",
    queue="ai",
    soft_time_limit=900,
    time_limit=960,
)
def evaluate_pending_candidates_task(limit: int | None = None) -> dict[str, Any]:
    result: dict[str, Any] = run(dispatch_pending(limit))
    return result


def retry_provider(task: Any, error: AIError, *, max_retries: int = 3) -> NoReturn:
    if not error.retryable:
        raise Ignore() from error
    raise task.retry(
        exc=error, countdown=min(300, 30 * 2**task.request.retries), max_retries=max_retries
    ) from error


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.ai.tasks.classify_entity_task",
    queue="ai",
    bind=True,
    max_retries=3,
    soft_time_limit=180,
    time_limit=210,
)
def classify_entity_task(self: Any, entity_id: str) -> str:
    try:
        result: str = run(classify_entity(entity_id))
        return result
    except AIError as error:
        retry_provider(self, error)
