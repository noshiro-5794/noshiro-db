"""Read the work's published metadata against current evidence."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import SOURCE_REDIRECT_METHOD
from api.db import fetch

from .provenance import DESCRIPTION_CHARS, SYNOPSIS_EVIDENCE
from .synopsis_language import passes_japanese_script_check

# The original rows remain attached to the revision for audit. An equivalent
# current observation from the same source can still substantiate publication.
CURRENT_TITLE = """
    EXISTS (
        SELECT 1 FROM entity_name current_name
        LEFT JOIN provider_record current_record
          ON current_record.id=current_name.provider_record_id
        LEFT JOIN provider_namespace ns ON ns.id=current_record.namespace_id
        LEFT JOIN provider source ON source.id=ns.provider_id
        WHERE current_name.entity_id=name.entity_id
          AND current_name.provider_record_id IS NOT DISTINCT FROM name.provider_record_id
          AND current_name.language=name.language AND current_name.text=profile.title_text
          AND current_name.is_machine_generated=name.is_machine_generated
          AND ((current_name.id=name.id AND name.observation_id IS NULL
                AND name.provider_record_id IS NULL AND NOT profile.is_machine_generated)
            OR (current_record.status='active' AND source.is_enabled
              AND source.redistribution_policy<>'forbidden'
              AND (NOT profile.is_machine_generated OR source.ai_usage_policy='allowed')
              AND EXISTS (
                  SELECT 1 FROM provider_current_observation pointer
                  WHERE pointer.observation_id=current_name.observation_id
                    AND pointer.provider_record_id=current_record.id
              )))
    )
"""

CITATION_SOURCES = f"""
    FROM entity_metadata_citation citation
    JOIN entity_description archived ON archived.id=citation.description_id
    LEFT JOIN LATERAL (
        SELECT description.id,description.text,description.language,description.is_official
        FROM entity_description description
        LEFT JOIN provider_record record ON record.id=description.provider_record_id
        LEFT JOIN provider_namespace ns ON ns.id=record.namespace_id
        LEFT JOIN provider ON provider.id=ns.provider_id
        WHERE description.entity_id=archived.entity_id
          AND {SYNOPSIS_EVIDENCE}
          AND description.provider_record_id IS NOT DISTINCT FROM archived.provider_record_id
          AND description.language=archived.language
          AND description.is_machine_generated=archived.is_machine_generated
          AND description.safety NOT IN ('explicit','suggestive') AND description.spoiler_level<=0
          AND encode(sha256(convert_to(left(description.text,{DESCRIPTION_CHARS}),'UTF8')),'hex')
            =citation.evidence_hash
          AND ((description.id=archived.id AND archived.observation_id IS NULL
                AND archived.provider_record_id IS NULL AND NOT {{machine}})
            OR (record.status='active' AND provider.is_enabled
              AND provider.redistribution_policy<>'forbidden'
              AND (NOT {{machine}} OR provider.ai_usage_policy='allowed')
              AND EXISTS (
                  SELECT 1 FROM provider_current_observation pointer
                  WHERE pointer.observation_id=description.observation_id
                    AND pointer.provider_record_id=record.id
              )))
        ORDER BY (description.id=archived.id) DESC,description.id DESC LIMIT 1
    ) current_description ON true
"""


async def profile(
    session: AsyncSession, *, entity_id: UUID, members: list[str], language: str | None
) -> Any | None:
    locale = (language or "").lower().split(";", 1)[0].strip()
    primary = locale.split("-", 1)[0]
    preferred = (
        "zh-hant"
        if locale in {"zh-tw", "zh-hk", "zh-mo", "zh-hant"}
        else "zh-hans"
        if primary == "zh"
        else primary
    )
    rows = await fetch(
        session,
        f"""
        SELECT profile.* FROM entity_metadata_publication AS publication
        JOIN entity_metadata_revision AS profile ON profile.id = publication.revision_id
        JOIN entity AS entity ON entity.id = profile.entity_id AND entity.kind = 'work'
        JOIN entity_name AS name ON name.id = profile.title_name_id
        WHERE publication.entity_id = :entity
          AND (:any_language OR lower(publication.language) IN (:locale, :preferred, :primary))
          AND profile.state = 'approved'
          AND name.entity_id = ANY(CAST(:members AS uuid[]))
          AND name.text = profile.title_text
          AND {CURRENT_TITLE}
        ORDER BY (lower(publication.language) = :locale) DESC,
                 (lower(publication.language) = :preferred) DESC, publication.language
        LIMIT 1
        """,
        {
            "entity": entity_id,
            "members": members,
            "locale": locale,
            "preferred": preferred,
            "primary": primary,
            "any_language": language is None,
        },
    )
    return rows[0] if rows else None


async def has_catalogue_match(session: AsyncSession, entity_id: UUID) -> bool:
    return bool(
        await fetch(
            session,
            """
            SELECT 1 FROM entity_identity_membership member
            JOIN entity_merge_event event ON event.id=member.merge_event_id
            WHERE member.target_entity_id=:id AND member.is_active AND event.method<>:redirect
            LIMIT 1
            """,
            {"id": entity_id, "redirect": SOURCE_REDIRECT_METHOD},
        )
    )


async def collection_available(
    session: AsyncSession, *, entity_id: UUID, members: list[str], publication: Any = None
) -> bool:
    if len(members) < 2 or not await has_catalogue_match(session, entity_id):
        return False
    if publication is None:
        publication = await profile(session, entity_id=entity_id, members=members, language=None)
    return publication is not None


async def description(
    session: AsyncSession, *, members: list[str], current: Any
) -> dict[str, Any] | None:
    if not current.description_text:
        return None
    if current.is_machine_generated and not passes_japanese_script_check(
        current.language, current.description_text
    ):
        return None
    rows = await fetch(
        session,
        f"""
        SELECT archived.entity_id,current_description.text
        {CITATION_SOURCES.format(machine=":machine")}
        WHERE citation.revision_id=:revision
        """,
        {
            "revision": current.id,
            "machine": current.is_machine_generated,
        },
    )
    cluster = set(members)
    if not rows or any(row.text is None or str(row.entity_id) not in cluster for row in rows):
        return None
    if not current.is_machine_generated and not any(
        row.text.startswith(current.description_text) for row in rows
    ):
        return None
    return {
        "text": current.description_text,
        "language": current.language,
        "is_official": False,
        "is_machine_generated": current.is_machine_generated,
        "is_reviewed": current.reviewed_at is not None,
        "spoiler_level": 0,
        "safety": "safe",
        "provenance": None,
    }
