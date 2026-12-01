"""Publish archived model synopses after revalidating their current citations."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import cluster_ids, is_active, is_public, resolve
from api.db import fetch

from . import published
from .display import DisplayProposal, publish_revision, validate
from .provenance import DESCRIPTION_CHARS

ARCHIVED_BUNDLE = "licensed-private-preview-v1"


async def pending(session: AsyncSession, *, limit: int) -> list[Any]:
    return await fetch(
        session,
        """
        WITH RECURSIVE saved(id,depth) AS (
            SELECT DISTINCT entity_id,0 FROM user_library_entry WHERE entity_id IS NOT NULL
            UNION
            SELECT m.target_entity_id,saved.depth+1 FROM saved
            JOIN entity_identity_membership m ON m.source_entity_id=saved.id AND m.is_active
            WHERE saved.depth<32
        ), drafts AS (
            SELECT DISTINCT ON (d.entity_id,d.language) d.id,d.entity_id,d.language
            FROM entity_metadata_revision d
            JOIN entity e ON e.id=d.entity_id AND e.lifecycle='active' AND e.visibility='public'
            JOIN work w ON w.entity_id=d.entity_id AND w.work_type IN ('anime','galgame')
            LEFT JOIN entity_metadata_publication p
              ON p.entity_id=d.entity_id AND p.language=d.language
            LEFT JOIN entity_metadata_revision active ON active.id=p.revision_id
            WHERE d.bundle_version=:bundle AND d.state='draft' AND d.is_machine_generated
              AND d.description_text<>'' AND e.audience<>'adult'
              AND NOT coalesce(active.is_machine_generated,false)
              AND active.reviewed_by IS NULL
              AND NOT EXISTS (SELECT 1 FROM entity_identity_membership m
                               WHERE m.source_entity_id=d.entity_id AND m.is_active)
            ORDER BY d.entity_id,d.language,d.created_at DESC,d.id DESC
        )
        SELECT * FROM drafts
        ORDER BY entity_id IN (SELECT id FROM saved) DESC,entity_id,language
        LIMIT :limit
        """,
        {"bundle": ARCHIVED_BUNDLE, "limit": limit},
    )


async def revalidate(
    session: AsyncSession, *, entity_id: UUID, language: str, revision_id: int, apply: bool
) -> str:
    if apply:
        await fetch(session, "SELECT id FROM entity WHERE id=:root FOR UPDATE", {"root": entity_id})
    members = await cluster_ids(session, entity_id)
    if (
        len(members) < 2
        or await resolve(session, entity_id) != entity_id
        or not await is_active(session, entity_id)
        or not await is_public(session, members)
    ):
        return "identity_changed"
    ids = sorted(map(str, members))
    profile = await published.profile(session, entity_id=entity_id, members=ids, language=language)
    if profile is not None and (
        profile.reviewed_by is not None
        or (
            profile.is_machine_generated
            and await published.description(session, members=ids, current=profile) is not None
        )
    ):
        return "already_published"
    rows = await fetch(
        session,
        f"""
        SELECT profile.* FROM entity_metadata_revision profile
        JOIN entity_name AS name ON name.id=profile.title_name_id
        WHERE profile.id=:revision AND profile.entity_id=:root AND profile.language=:language
          AND profile.bundle_version=:bundle AND profile.state='draft'
          AND profile.is_machine_generated
          AND profile.description_text<>'' AND name.text=profile.title_text
          AND name.entity_id=ANY(CAST(:members AS uuid[]))
          AND {published.CURRENT_TITLE}
          AND NOT EXISTS (SELECT 1 FROM entity e WHERE e.id=ANY(CAST(:members AS uuid[]))
                          AND e.audience='adult')
        """,
        {
            "revision": revision_id,
            "root": entity_id,
            "language": language,
            "bundle": ARCHIVED_BUNDLE,
            "members": ids,
        },
    )
    if not rows:
        return "title_changed"
    draft = rows[0]
    if await published.description(session, members=ids, current=draft) is None:
        return "citations_changed"
    citations = await fetch(
        session,
        """
        SELECT d.id,left(d.text,:length) AS text
        FROM entity_metadata_citation c JOIN entity_description d ON d.id=c.description_id
        WHERE c.revision_id=:revision ORDER BY c.position
        """,
        {"revision": revision_id, "length": DESCRIPTION_CHARS},
    )
    proposal = DisplayProposal(
        title_name_id=draft.title_name_id,
        description_text=draft.description_text,
        description_source_ids=[row.id for row in citations],
        is_machine_generated=True,
    )
    if validate(
        {
            "names": [{"id": draft.title_name_id}],
            "descriptions": [{"id": row.id, "text": row.text} for row in citations],
            "media": [],
        },
        proposal,
        language=language,
    ):
        return "validation_failed"
    if not apply:
        return "eligible"
    await publish_revision(session, entity_id=entity_id, language=language, revision_id=revision_id)
    return "published"
