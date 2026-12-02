"""Publish archived model synopses after revalidating their current citations."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import cluster_ids, is_active, is_public, resolve
from api.db import fetch

from . import published
from .bundle import build_bundle, bundle_fingerprint
from .display import DisplayProposal, publish_revision, submit, validate
from .provenance import DESCRIPTION_CHARS
from .rules import propose
from .work_fields import FieldChoice

ARCHIVED_BUNDLE = "licensed-private-preview-v1"


async def recover_title(
    session: AsyncSession,
    *,
    entity_id: UUID,
    language: str,
    input_hash: str,
    before_write: Callable[[AsyncSession], Awaitable[None]],
) -> Literal["published", "evidence_changed"] | None:
    """Keep an existing synopsis whose title reference is no longer publishable."""
    scope = {"id": entity_id, "language": language}
    rows = await fetch(
        session,
        f"""
        SELECT profile.*,
            (SELECT count(*) FROM entity_metadata_citation c WHERE c.revision_id=profile.id)
              AS citation_count
        FROM entity_metadata_publication p
        JOIN entity_metadata_revision profile ON profile.id=p.revision_id
        JOIN entity_name name ON name.id=profile.title_name_id
        WHERE p.entity_id=:id AND p.language=:language AND profile.state='approved'
          AND profile.is_machine_generated AND profile.reviewed_by IS NULL
          AND profile.description_text<>'' AND NOT ({published.CURRENT_TITLE})
        """,
        scope,
    )
    if not rows:
        return None
    current = rows[0]
    await before_write(session)
    await fetch(session, "SELECT id FROM entity WHERE id=:id FOR NO KEY UPDATE", scope)
    pointer = await fetch(
        session,
        "SELECT revision_id FROM entity_metadata_publication "
        "WHERE entity_id=:id AND language=:language",
        scope,
    )
    if not pointer or pointer[0].revision_id != current.id:
        return "evidence_changed"
    members = await cluster_ids(session, entity_id)
    if await resolve(session, entity_id) != entity_id or not await is_public(session, members):
        return "evidence_changed"
    fresh = await build_bundle(
        session,
        root=entity_id,
        cluster_ids=sorted(map(str, members)),
        language=language,
        for_ai=True,
    )
    if fresh["input_hash"] != input_hash:
        return "evidence_changed"
    citations = await fetch(
        session,
        f"""
        SELECT archived.entity_id,current_description.id,current_description.language,
               left(current_description.text,{DESCRIPTION_CHARS}) AS text,
               current_description.is_official
        {published.CITATION_SOURCES.format(machine="true")}
        WHERE citation.revision_id=:id ORDER BY citation.position
        """,
        {"id": current.id},
    )
    if (
        not citations
        or len(citations) != current.citation_count
        or any(row.id is None or row.entity_id not in members for row in citations)
    ):
        return None
    bundle = fresh["bundle"]
    descriptions = {item["id"]: item for item in bundle["descriptions"]}
    for row in citations:
        descriptions.setdefault(
            row.id,
            {
                "id": row.id,
                "text": row.text,
                "language": row.language,
                "is_official": row.is_official,
            },
        )
    bundle["descriptions"] = list(descriptions.values())
    fields = await fetch(
        session,
        """
        SELECT fact_id::text||':'||observation_id::text||':'||item_index::text AS evidence_id,label
        FROM entity_metadata_field_choice WHERE revision_id=:id ORDER BY position
        """,
        {"id": current.id},
    )
    names = [item for item in bundle["names"] if item["text"] == current.title_text]
    title = names[0]["id"] if names else propose(bundle).title_name_id
    eligible_fields = {item["id"] for item in bundle.get("fields", [])}
    eligible_covers = {item["asset_id"] for item in bundle["media"]}
    cover = str(current.cover_asset_id)
    proposal = DisplayProposal(
        title_name_id=title,
        description_text=current.description_text,
        description_source_ids=[row.id for row in citations],
        cover_asset_id=cover if cover in eligible_covers else None,
        fields=[
            FieldChoice(evidence_id=row.evidence_id, label=row.label)
            for row in fields
            if row.evidence_id in eligible_fields
        ],
        is_machine_generated=True,
    )
    if validate(bundle, proposal, language=language):
        return None
    draft, state = await submit(
        session,
        bundle=bundle,
        proposal=proposal,
        input_hash=bundle_fingerprint(bundle),
        model=current.model,
        prompt_version=current.prompt_version,
        agent_step_id=current.agent_step_id,
    )
    if state == "draft" and await publish_revision(
        session, entity_id=entity_id, language=language, revision_id=draft
    ):
        return "published"
    return "evidence_changed"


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
