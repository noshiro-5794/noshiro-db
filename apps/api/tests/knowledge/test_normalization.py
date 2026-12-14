from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.contexts.knowledge import normalization
from api.shared.ai import AIResponseFormatError


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_json", [True, False])
async def test_invalid_model_action_keeps_raw_value_and_usage(monkeypatch, invalid_json):
    usage = {"input_tokens": 100, "output_tokens": 12}
    model = AsyncMock(
        return_value=({"action": "normalize", "confidence": 1, "reason": "tag"}, usage)
    )
    if invalid_json:
        model.side_effect = AIResponseFormatError(usage)
    run_id = uuid4()
    failed = AsyncMock()
    monkeypatch.setattr(normalization, "start_run", AsyncMock(return_value=run_id))
    monkeypatch.setattr(normalization, "fail_run", failed)
    monkeypatch.setattr(normalization, "complete_json", model)
    value = normalization.NormalizationInput(vocabulary="provider-tag", source_text="Mystery")
    result = await normalization.model_result(value, "mystery", "en", uuid4())
    actions = normalization.NormalizationResult.model_json_schema()["properties"]["action"]["enum"]
    for action in actions:
        assert f"- {action} " in model.await_args.kwargs["system"]
    assert (result.action, result.preferred_term, result.source) == (
        "preserve_raw",
        "Mystery",
        "raw",
    )
    assert failed.await_args.args[0] == run_id
    assert failed.await_args.kwargs["usage"] == usage
