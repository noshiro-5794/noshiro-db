"""Validate, store, and publish versioned display proposals."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import cluster_ids, resolve
from api.db import fetch

from .bundle import build_bundle
from .synopsis_language import (
    JAPANESE_KANA,
    SYNOPSIS_LANGUAGE_SQL,
    passes_japanese_script_check,
)
from .work_fields import MAX_FIELDS, FieldChoice, save_choices

MAX_DESCRIPTION_CHARS = 2000
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
CJK = ("zh", "ja", "ko")
COPIED_PASSAGE_LENGTH = 80


@dataclass(slots=True)
class DisplayProposal:
    title_name_id: int
    description_text: str = ""
    description_source_ids: list[int] = field(default_factory=list)
    cover_asset_id: str | None = None
    is_machine_generated: bool = False
    confidence: float | None = None
    fields: list[FieldChoice] = field(default_factory=list)


def _description_values(bundle: dict[str, Any], ids: list[int]) -> str:
    return " ".join(item["text"] for item in bundle["descriptions"] if item["id"] in ids)


def _description_numbers(text: str, names: dict[int, Any]) -> set[str]:
    content = unicodedata.normalize("NFKC", text).casefold()
    for name in names.values():
        if not (name.get("is_original") or name.get("is_official")):
            continue
        title = unicodedata.normalize("NFKC", name["text"]).casefold().strip()
        if NUMBER.search(title) and any(character.isalpha() for character in title):
            content = re.sub(rf"(?<![a-z0-9]){re.escape(title)}(?![a-z0-9])", " ", content)
    return set(NUMBER.findall(content))


def _comparison_text(value: str) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKC", value).casefold()
        if character.isalnum()
    )


def copies_source_synopsis(text: str, sources: list[str]) -> bool:
    content = _comparison_text(text)
    for source in sources:
        original = _comparison_text(source)
        if len(original) >= 25 and original in content:
            return True
        if len(content) >= COPIED_PASSAGE_LENGTH and any(
            content[index : index + COPIED_PASSAGE_LENGTH] in original
            for index in range(len(content) - COPIED_PASSAGE_LENGTH + 1)
        ):
            return True
    return False


def validate(bundle: dict[str, Any], proposal: DisplayProposal, *, language: str = "") -> list[str]:
    """Return the reasons this proposal may not be published; empty means valid."""
    errors: list[str] = []
    names = {item["id"]: item for item in bundle["names"]}
    if proposal.title_name_id not in names:
        errors.append("title_name_id is not one of the bundle names")

    description_ids = {item["id"] for item in bundle["descriptions"]}
    if proposal.description_text:
        if not proposal.description_source_ids:
            errors.append("a description must cite source descriptions")
        unknown = [
            value for value in proposal.description_source_ids if value not in description_ids
        ]
        if unknown:
            errors.append(f"description cites unknown rows: {unknown}")
        if len(proposal.description_text) > MAX_DESCRIPTION_CHARS:
            errors.append("description is too long")
        cited = NUMBER.findall(
            unicodedata.normalize(
                "NFKC", _description_values(bundle, proposal.description_source_ids)
            )
        )
        missing = sorted(_description_numbers(proposal.description_text, names) - set(cited))
        if missing:
            errors.append(f"description states numbers no fact supports: {missing}")
        if proposal.is_machine_generated and copies_source_synopsis(
            proposal.description_text, [item["text"] for item in bundle["descriptions"]]
        ):
            errors.append("description reproduces a source synopsis")

    if len(proposal.fields) > MAX_FIELDS:
        errors.append("too many display fields")
    fields = {item["id"]: item for item in bundle.get("fields", [])}
    seen_keys = set()
    for choice in proposal.fields:
        source = fields.get(choice.evidence_id)
        if source is None or not choice.label.strip():
            errors.append("display field needs an eligible source and a label")
        elif source["key"] in seen_keys:
            errors.append(f"display field selected more than once: {source['key']}")
        else:
            seen_keys.add(source["key"])

    covers = {item["asset_id"] for item in bundle["media"]}
    if proposal.cover_asset_id is not None and proposal.cover_asset_id not in covers:
        errors.append("cover_asset_id is not one of the bundle covers")

    if language and proposal.description_text:
        first = language.split("-")[0].lower()
        wrong_japanese_script = proposal.is_machine_generated and not passes_japanese_script_check(
            language, proposal.description_text
        )
        missing_cjk = first in CJK and not re.search(
            r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]",
            unicodedata.normalize("NFKC", proposal.description_text),
        )
        if wrong_japanese_script or missing_cjk:
            errors.append("description does not look like the requested language")
    return errors


async def submit(
    session: AsyncSession,
    *,
    bundle: dict[str, Any],
    proposal: DisplayProposal,
    input_hash: str,
    model: str,
    prompt_version: str,
    agent_step_id: UUID | None = None,
) -> tuple[int, str]:
    """Store a validated draft, preserving an already-published revision."""
    entity = bundle["entity"]["id"]
    language = bundle["language"]
    errors = validate(bundle, proposal, language=language)
    if errors:
        raise ValueError(" ".join(errors))
    title = next(item for item in bundle["names"] if item["id"] == proposal.title_name_id)
    citations = (
        list(dict.fromkeys(proposal.description_source_ids)) if proposal.description_text else []
    )
    values = asdict(proposal)
    values["fields"] = [choice.model_dump() for choice in proposal.fields]
    values["description_source_ids"] = citations
    content = json.dumps([model, prompt_version, values], ensure_ascii=False, sort_keys=True)
    proposal_hash = sha256(content.encode("utf-8")).hexdigest()
    rows = await fetch(
        session,
        """
        INSERT INTO entity_metadata_revision (
            entity_id, language, title_name_id, title_text, description_text,
            is_machine_generated, cover_asset_id, bundle_version, input_hash, model,
            prompt_version, confidence, agent_step_id, proposal_hash
        ) VALUES (
            CAST(:entity AS uuid), :language, :title_name_id, :title_text, :description_text,
            :machine, CAST(:cover AS uuid), :bundle_version, :input_hash, :model,
            :prompt_version, :confidence, :step_id, :proposal_hash
        )
        ON CONFLICT (entity_id, language, input_hash, proposal_hash) DO NOTHING
        RETURNING id, state
        """,
        {
            "entity": entity,
            "language": language,
            "title_name_id": proposal.title_name_id,
            "title_text": title["text"],
            "description_text": proposal.description_text,
            "machine": proposal.is_machine_generated,
            "cover": proposal.cover_asset_id,
            "bundle_version": bundle["bundle_version"],
            "input_hash": input_hash,
            "model": model,
            "prompt_version": prompt_version,
            "confidence": proposal.confidence,
            "step_id": agent_step_id,
            "proposal_hash": proposal_hash,
        },
    )
    if not rows:
        existing = (
            await fetch(
                session,
                """
                SELECT id, state FROM entity_metadata_revision
                WHERE entity_id=CAST(:entity AS uuid) AND language=:language
                  AND input_hash=:input_hash AND proposal_hash=:proposal_hash
                """,
                {
                    "entity": entity,
                    "language": language,
                    "input_hash": input_hash,
                    "proposal_hash": proposal_hash,
                },
            )
        )[0]
        return int(existing.id), str(existing.state)
    row = rows[0]
    if citations:
        texts = {item["id"]: item["text"] for item in bundle["descriptions"]}
        await fetch(
            session,
            """
            INSERT INTO entity_metadata_citation
                (revision_id, position, description_id, evidence_hash)
            SELECT :id, citation.position, citation.description_id, citation.evidence_hash
            FROM unnest(CAST(:citations AS bigint[]), CAST(:hashes AS text[]))
                 WITH ORDINALITY AS citation(description_id, evidence_hash, position)
            RETURNING position
            """,
            {
                "id": row.id,
                "citations": citations,
                "hashes": [sha256(texts[value].encode("utf-8")).hexdigest() for value in citations],
            },
        )
    await save_choices(
        session, row.id, proposal.fields, {item["id"]: item for item in bundle.get("fields", [])}
    )
    return int(row.id), str(row.state)


async def activate(
    session: AsyncSession,
    *,
    entity_id: UUID,
    language: str,
    revision_id: int,
    reviewed_by: int | None = None,
) -> int | None:
    """Approve an evidence-current draft and switch the publication pointer atomically."""
    # Draft inserts already hold foreign-key locks on the work.
    await fetch(
        session,
        "SELECT id FROM entity WHERE id = :entity FOR NO KEY UPDATE",
        {"entity": entity_id},
    )
    draft = await fetch(
        session,
        f"""
        SELECT id, is_machine_generated, input_hash, bundle_version FROM entity_metadata_revision
        WHERE entity_id = :entity AND language = :language AND id = :revision
          AND state = 'draft'
          AND (NOT is_machine_generated OR {SYNOPSIS_LANGUAGE_SQL.format(prefix="")})
        FOR UPDATE
        """,
        {
            "entity": entity_id,
            "language": language,
            "revision": revision_id,
            "kana_pattern": JAPANESE_KANA,
        },
    )
    if not draft or await resolve(session, entity_id) != entity_id:
        return None
    members = await cluster_ids(session, entity_id)
    current = await build_bundle(
        session,
        root=entity_id,
        cluster_ids=sorted(map(str, members)),
        language=language,
        for_ai=draft[0].is_machine_generated,
        version=draft[0].bundle_version,
    )
    if current["input_hash"] != draft[0].input_hash:
        return None
    return await publish_revision(
        session,
        entity_id=entity_id,
        language=language,
        revision_id=int(draft[0].id),
        reviewed_by=reviewed_by,
    )


async def publish_revision(
    session: AsyncSession,
    *,
    entity_id: UUID,
    language: str,
    revision_id: int,
    reviewed_by: int | None = None,
) -> int:
    """Switch the pointer after its caller holds the entity lock and validates the draft."""
    await fetch(
        session,
        """
        UPDATE entity_metadata_revision
        SET state = 'approved', reviewed_at = now(), reviewed_by = :reviewer, updated_at = now()
        WHERE id = :id
        RETURNING id
        """,
        {"id": revision_id, "reviewer": reviewed_by},
    )
    await fetch(
        session,
        """
        INSERT INTO entity_metadata_publication (entity_id, language, revision_id)
        VALUES (:entity, :language, :id)
        ON CONFLICT (entity_id, language) DO UPDATE
        SET revision_id = EXCLUDED.revision_id, published_at = EXCLUDED.published_at
        RETURNING revision_id
        """,
        {"entity": entity_id, "language": language, "id": revision_id},
    )
    return revision_id
