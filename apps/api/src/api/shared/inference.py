"""Persistent inference audit shared by model-driven workflows."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.db import fetch
from api.worker.session import session_scope


def optional_number(value: Any, *, integer: bool = False) -> Decimal | int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        return int(number) if integer else number
    except (ValueError, InvalidOperation, OverflowError):
        return None


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _usage_values(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "input": optional_number(
            usage.get("input_tokens", usage.get("prompt_tokens")), integer=True
        ),
        "tokens": optional_number(
            usage.get("output_tokens", usage.get("completion_tokens")), integer=True
        ),
        "cost": optional_number(usage.get("cost")),
    }


async def start_run(
    *,
    payload: dict[str, Any],
    use_case: str,
    prompt_version: str,
    metadata: dict[str, Any],
    agent_step_id: UUID | None = None,
    model: str | None = None,
) -> UUID:
    async with session_scope() as session:
        return await create_run(
            session,
            payload=payload,
            use_case=use_case,
            prompt_version=prompt_version,
            metadata=metadata,
            agent_step_id=agent_step_id,
            model=model,
        )


async def create_run(
    session: AsyncSession,
    *,
    payload: dict[str, Any],
    use_case: str,
    prompt_version: str,
    metadata: dict[str, Any],
    agent_step_id: UUID | None = None,
    model: str | None = None,
) -> UUID:
    rows = await fetch(
        session,
        """
        INSERT INTO ai_run (id, use_case, provider, model, prompt_version, input_hash,
          input_metadata, status, error, created_at, started_at, agent_step_id)
        VALUES (gen_random_uuid(), :use_case, 'openai_compatible', :model, :prompt,
          :hash, CAST(:metadata AS jsonb), 'running', '', clock_timestamp(), clock_timestamp(),
          :step) RETURNING id
        """,
        {
            "use_case": use_case,
            "model": model or settings.ai_model,
            "prompt": prompt_version,
            "hash": payload_hash(payload),
            "metadata": json.dumps(metadata),
            "step": agent_step_id,
        },
    )
    return UUID(str(rows[0].id))


async def fail_run(run_id: UUID, error: Exception, *, usage: dict[str, Any] | None = None) -> None:
    # Failure audit must survive rollback of candidate and proposal writes.
    async with session_scope() as session:
        await fetch(
            session,
            """
            UPDATE ai_run SET status = 'failed', error = :error, finished_at = now(),
              input_tokens=COALESCE(:input,input_tokens),
              output_tokens=COALESCE(:tokens,output_tokens),cost=COALESCE(:cost,cost)
            WHERE id = :id RETURNING id
        """,
            {
                "id": run_id,
                "error": f"{type(error).__name__}: {error}"[:4000],
                **_usage_values(usage or {}),
            },
        )


async def finish_run(
    run_id: UUID, output: dict[str, Any], usage: dict[str, Any], *, latency_ms: int | None = None
) -> None:
    async with session_scope() as session:
        await store_result(session, run_id, output, usage, latency_ms=latency_ms)


async def store_result(
    session: AsyncSession,
    run_id: UUID,
    output: dict[str, Any],
    usage: dict[str, Any],
    *,
    latency_ms: int | None = None,
    model: str | None = None,
) -> None:
    await fetch(
        session,
        """
        UPDATE ai_run SET status='succeeded',error='',output=CAST(:output AS jsonb),
          input_tokens=:input,output_tokens=:tokens,cost=:cost,latency_ms=:latency,model=COALESCE(:model,model),
          finished_at=now() WHERE id=:id RETURNING id
        """,
        {
            "id": run_id,
            "output": json.dumps(output),
            **_usage_values(usage),
            "latency": latency_ms,
            "model": model,
        },
    )


async def close_replaced_catalogue_runs(session: AsyncSession) -> int:
    """Close expired attempts only after a matching retry has completed successfully."""
    rows = await fetch(
        session,
        """
        WITH expired AS (
          UPDATE ai_run old SET status='failed',error=:reason,finished_at=now()
          WHERE old.status='running' AND old.use_case IN ('entity_matching','metadata_draft')
            AND old.created_at < now()-interval '15 minutes'
            AND EXISTS (
              SELECT 1 FROM ai_run retry
              WHERE retry.input_hash=old.input_hash AND retry.status='succeeded'
                AND retry.use_case=old.use_case AND retry.model=old.model
                AND retry.prompt_version=old.prompt_version AND retry.provider=old.provider
                AND retry.created_at>old.created_at
            )
          RETURNING old.id,old.agent_step_id
        ), closed_steps AS (
          UPDATE agent_step step SET status='failed',error=:reason,finished_at=now()
          WHERE step.id IN (SELECT agent_step_id FROM expired) AND step.status='running'
            AND NOT EXISTS (
              SELECT 1 FROM ai_run other WHERE other.agent_step_id=step.id
                AND other.status IN ('running','succeeded')
                AND other.id NOT IN (SELECT id FROM expired)
            )
          RETURNING step.id
        )
        SELECT id FROM expired
        """,
        {"reason": "Inference lease expired. A later attempt completed with the same input."},
    )
    return len(rows)
