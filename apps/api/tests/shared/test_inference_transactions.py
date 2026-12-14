from uuid import uuid4

import pytest

from api.db import fetch
from api.shared import inference


@pytest.mark.asyncio
@pytest.mark.parametrize("use_case", ["metadata_draft", "entity_matching"])
async def test_replaced_inference_only_closes_expired_matching_attempts(
    integration_session, use_case
):
    session = integration_session
    payload = {"entity": str(uuid4())}

    async def attempt(*, prompt="test", model="model", task=use_case):
        return await inference.create_run(
            session, payload=payload, use_case=task, prompt_version=prompt, model=model, metadata={}
        )

    expired = await attempt()
    different_prompt = await attempt(prompt="another")
    different_model = await attempt(model="other")
    different_task = await attempt(task="field_normalization")
    await fetch(
        session,
        "UPDATE ai_run SET created_at=now()-interval '20 minutes' WHERE id=ANY(:ids) RETURNING id",
        {"ids": [expired, different_prompt, different_model, different_task]},
    )
    current = await attempt()
    assert await inference.close_replaced_catalogue_runs(session) == 0
    retry = await attempt()
    await inference.store_result(session, retry, {"done": True}, {"input_tokens": 12})
    assert await inference.close_replaced_catalogue_runs(session) == 1
    assert await inference.close_replaced_catalogue_runs(session) == 0
    status = dict(await fetch(session, "SELECT id,status FROM ai_run", {}))
    assert status[expired] == "failed"
    assert status[retry] == "succeeded"
    assert all(
        status[i] == "running" for i in (current, different_model, different_prompt, different_task)
    )
