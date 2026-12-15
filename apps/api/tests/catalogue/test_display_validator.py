from typing import Any
from unittest.mock import AsyncMock

import pytest

from api.contexts.presentation import agent
from api.contexts.presentation.display import DisplayProposal, validate
from api.contexts.presentation.rules import propose
from api.shared.ai import AIResponseFormatError


def bundle() -> dict[str, Any]:
    return {
        "bundle_version": "v1",
        "language": "",
        "entity": {"id": "e-1", "entity_type": "work", "audience": "general", "work_type": "anime"},
        "names": [
            {
                "id": 1,
                "text": "Original",
                "language": "ja",
                "script": "Jpan",
                "kind": "original",
                "is_official": True,
                "is_original": True,
            },
            {
                "id": 2,
                "text": "Alias",
                "language": "en",
                "script": "Latn",
                "kind": "alias",
                "is_official": False,
                "is_original": False,
            },
        ],
        "descriptions": [
            {"id": 10, "language": "ja", "text": "26話のアニメ。", "is_official": True},
        ],
        "fields": [],
        "credits": [],
        "relations": [],
        "media": [
            {"asset_id": "a-1", "url": "https://x/1.jpg", "purpose": "cover", "safety": "safe"}
        ],
    }


def test_rule_proposal_is_valid() -> None:
    data = bundle()
    assert validate(data, propose(data)) == []


@pytest.mark.asyncio
async def test_model_fields_resolve_to_their_original_evidence(monkeypatch) -> None:
    data = bundle()
    data["ai_evidence"] = True
    evidence_id = "00000000-0000-0000-0000-000000000001:00000000-0000-0000-0000-000000000002:-1"
    data["fields"] = [{"id": evidence_id, "key": "director", "values": ["A. Example"]}]
    complete = AsyncMock(
        return_value=(
            {"fields": [{"field_id": 1, "label": "Director"}, {"field_id": 3, "label": "Writer"}]},
            {},
        )
    )
    monkeypatch.setattr(agent, "complete_json", complete)

    result, _ = await agent.propose_with_model(data)

    assert complete.await_args.kwargs["payload"]["fields"][0]["id"] == 1
    assert [field.evidence_id for field in result.fields] == [evidence_id]
    assert data["fields"][0]["id"] == evidence_id


@pytest.mark.asyncio
async def test_model_metadata_repairs_field_choices_without_rewriting_synopsis(monkeypatch) -> None:
    data = bundle()
    data["ai_evidence"] = True
    observation = "00000000-0000-0000-0000-000000000002"
    evidence_ids = [f"00000000-0000-0000-0000-{index:012}:{observation}:-1" for index in range(3)]
    data["fields"] = [
        {"id": evidence_ids[0], "key": "director"},
        {"id": evidence_ids[1], "key": "director"},
        {"id": evidence_ids[2], "key": "music"},
    ]
    reply = {
        "title_name_id": 999,
        "cover_asset_id": "missing",
        "description": "A rewritten premise.",
        "description_source_ids": [10],
        "fields": [
            {"field_id": 1, "label": " Director "},
            {"field_id": 2, "label": "Another director"},
            {"field_id": 3, "label": "  "},
            {"field_id": 9, "label": "Unavailable"},
        ],
    }
    monkeypatch.setattr(agent, "complete_json", AsyncMock(return_value=(reply, {})))
    proposal, _ = await agent.propose_with_model(data)
    assert proposal.title_name_id == 1
    assert proposal.cover_asset_id is None
    assert [(field.evidence_id, field.label) for field in proposal.fields] == [
        (evidence_ids[0], "Director")
    ]
    assert proposal.description_text == reply["description"]
    assert validate(data, proposal) == []

    reply["description_source_ids"] = [404]
    proposal, _ = await agent.propose_with_model(data)
    assert validate(data, proposal) == ["description cites unknown rows: [404]"]


@pytest.mark.asyncio
async def test_bad_model_field_shape_keeps_token_usage(monkeypatch) -> None:
    data = bundle()
    data["ai_evidence"] = True
    usage = {"input_tokens": 200, "output_tokens": 40}
    monkeypatch.setattr(
        agent, "complete_json", AsyncMock(return_value=({"fields": [{"label": "Director"}]}, usage))
    )
    with pytest.raises(AIResponseFormatError) as raised:
        await agent.propose_with_model(data)
    assert raised.value.usage == usage


def test_unknown_title_is_rejected() -> None:
    errors = validate(bundle(), DisplayProposal(title_name_id=999))
    assert any("title_name_id" in error for error in errors)


def test_description_citing_unknown_row_is_rejected() -> None:
    errors = validate(
        bundle(),
        DisplayProposal(title_name_id=1, description_text="x", description_source_ids=[404]),
    )
    assert any("unknown rows" in error for error in errors)


def test_description_may_not_introduce_a_number() -> None:
    errors = validate(
        bundle(),
        DisplayProposal(
            title_name_id=1, description_text="A 99 episode series.", description_source_ids=[10]
        ),
    )
    assert any("no fact supports" in error for error in errors)


def test_known_title_and_width_changes_preserve_grounded_numbers() -> None:
    data = bundle()
    data["names"][0]["text"] = "Persona 5"
    proposal = DisplayProposal(
        title_name_id=1,
        description_text="Persona \uff15 spans \uff12\uff16 episodes.",
        description_source_ids=[10],
        is_machine_generated=True,
    )
    assert validate(data, proposal) == []

    proposal.description_text = "Persona 5 spans 5 episodes."
    assert validate(data, proposal) == ["description states numbers no fact supports: ['5']"]


def test_model_cannot_republish_source_synopsis_verbatim() -> None:
    data = bundle()
    source = "A young navigator seeks a missing relative on an unmapped island."
    data["descriptions"][0]["text"] = source
    proposal = DisplayProposal(
        title_name_id=1,
        description_text="**" + source + "**",
        description_source_ids=[10],
        is_machine_generated=True,
    )
    assert "description reproduces a source synopsis" in validate(data, proposal)


def test_unknown_cover_is_rejected() -> None:
    errors = validate(bundle(), DisplayProposal(title_name_id=1, cover_asset_id=None))
    assert errors == []
    errors = validate(
        bundle(),
        DisplayProposal(title_name_id=1, cover_asset_id="00000000-0000-0000-0000-000000000000"),
    )
    assert any("cover_asset_id" in error for error in errors)


@pytest.mark.parametrize(
    ("description", "valid"),
    [
        ("两位朋友在旅行途中相遇。", False),
        ("二人は旅の途中で出会う。", True),
        ("\uff83\uff7d\uff84\uff83\uff9e\uff7d。", True),
    ],
)
def test_ai_japanese_synopsis_requires_kana(description, valid):
    proposal = DisplayProposal(
        title_name_id=1,
        description_text=description,
        description_source_ids=[10],
        is_machine_generated=True,
    )
    assert (not validate(bundle(), proposal, language="ja-JP")) is valid


@pytest.mark.asyncio
async def test_repair_repeats_the_requested_locale_after_the_example(monkeypatch):
    data = {**bundle(), "language": "ja-JP", "ai_evidence": True}
    complete = AsyncMock(return_value=({}, {}))
    monkeypatch.setattr(agent, "complete_json", complete)
    await agent.propose_with_model(data, repair=True)
    prompt = complete.await_args.kwargs["system"]
    assert prompt.endswith(agent.LOCALE_INSTRUCTIONS["ja"])
    assert "ひらがな" in prompt
