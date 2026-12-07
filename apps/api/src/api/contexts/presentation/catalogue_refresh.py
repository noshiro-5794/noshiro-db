"""Publish a source-backed display profile for works with resolved identities."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import SOURCE_REDIRECT_METHOD, cluster_ids, is_public, resolve
from api.db import fetch

from . import published
from .bundle import build_bundle
from .display import DisplayProposal, activate, submit
from .synopsis_language import JAPANESE_KANA, SYNOPSIS_LANGUAGE_SQL

LANGUAGES = ("zh-Hans", "ja", "en")
type WorkFamily = Literal["anime", "visual-novel"]


async def selected_works(
    session: AsyncSession, *, saved_only: bool, work_family: WorkFamily | None = None
) -> list[UUID]:
    rows = await fetch(
        session,
        """
        WITH RECURSIVE saved(original, entity_id, depth) AS (
            SELECT DISTINCT entity_id, entity_id, 0 FROM user_library_entry
            WHERE entity_id IS NOT NULL
            UNION ALL
            SELECT saved.original, member.target_entity_id, saved.depth+1
            FROM saved JOIN entity_identity_membership member
              ON member.source_entity_id=saved.entity_id AND member.is_active
            WHERE saved.depth<32
        ), saved_roots AS (
            SELECT DISTINCT ON (original) entity_id FROM saved ORDER BY original,depth DESC
        ), visual_novels(entity_id,depth) AS (
            SELECT rep.entity_id,0 FROM entity_representation rep
            JOIN provider_record record
              ON record.id=rep.provider_record_id AND record.status='active'
            JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='vn'
            JOIN provider p ON p.id=ns.provider_id AND p.slug='vndb' AND p.is_enabled
            JOIN provider_current_observation current ON current.provider_record_id=record.id
              AND current.schema_name='index.work'
            WHERE rep.is_active AND CAST(:family AS text) IS DISTINCT FROM 'anime'
            UNION ALL
            SELECT membership.target_entity_id,visual_novels.depth+1
            FROM visual_novels JOIN entity_identity_membership membership
              ON membership.source_entity_id=visual_novels.entity_id AND membership.is_active
            WHERE visual_novels.depth<32
        )
        SELECT entity.id
        FROM entity JOIN work ON work.entity_id=entity.id
        WHERE entity.lifecycle='active' AND entity.visibility='public' AND entity.audience<>'adult'
          AND CASE work.work_type
            WHEN 'anime' THEN CAST(:family AS text) IS DISTINCT FROM 'visual-novel'
            WHEN 'galgame' THEN CAST(:family AS text) IS DISTINCT FROM 'anime'
            WHEN 'game' THEN entity.id IN (SELECT entity_id FROM visual_novels)
            ELSE false END
          AND EXISTS (SELECT 1 FROM entity_identity_membership member
                      JOIN entity_merge_event event ON event.id=member.merge_event_id
                      WHERE member.target_entity_id=entity.id AND member.is_active
                        AND event.method<>:redirect)
          AND NOT EXISTS (SELECT 1 FROM entity_identity_membership member
                          WHERE member.source_entity_id=entity.id AND member.is_active)
          AND (NOT :saved_only OR entity.id IN (SELECT entity_id FROM saved_roots))
        ORDER BY (entity.id IN (SELECT entity_id FROM saved_roots)) DESC, entity.id
        """,
        {"saved_only": saved_only, "family": work_family, "redirect": SOURCE_REDIRECT_METHOD},
    )
    return [row.id for row in rows]


async def published_synopsis_locales(session: AsyncSession) -> set[tuple[UUID, str]]:
    """Find machine synopses backed by current title and synopsis evidence."""
    covered = await fetch(
        session,
        f"""
        SELECT publication.entity_id,publication.language
        FROM entity_metadata_publication publication
        JOIN entity_metadata_revision profile ON profile.id=publication.revision_id
        JOIN entity_name name ON name.id=profile.title_name_id
        WHERE profile.is_machine_generated AND profile.state='approved'
          AND profile.description_text<>'' AND name.text=profile.title_text
          AND {SYNOPSIS_LANGUAGE_SQL.format(prefix="profile.")}
          AND {published.CURRENT_TITLE}
          AND EXISTS (SELECT 1 FROM entity_metadata_citation WHERE revision_id=profile.id)
          AND NOT EXISTS (
            SELECT 1
            {published.CITATION_SOURCES.format(machine="true")}
            WHERE citation.revision_id=profile.id AND current_description.text IS NULL
          )
        """,
        {"kana_pattern": JAPANESE_KANA},
    )
    return {(row.entity_id, row.language) for row in covered}


async def existing_synopsis_locales(
    session: AsyncSession,
    *,
    entity_id: UUID,
    members: list[str],
    created_since: datetime | None = None,
) -> set[str]:
    """Find current AI synopses that already cover an outstanding refresh."""
    covered = set()
    for language in LANGUAGES:
        current = await published.profile(
            session, entity_id=entity_id, members=members, language=language
        )
        if (
            current
            and current.language == language
            and current.is_machine_generated
            and (created_since is None or current.created_at >= created_since)
            and await published.description(session, members=members, current=current)
        ):
            covered.add(language)
    return covered


async def refresh_work(session: AsyncSession, entity_id: UUID) -> int:
    members = await cluster_ids(session, entity_id)
    if (
        len(members) < 2
        or not await is_public(session, members)
        or not await published.has_catalogue_match(session, entity_id)
    ):
        return 0
    if await resolve(session, entity_id) != entity_id:
        return 0
    ids = sorted(map(str, members))
    count = 0
    for language in LANGUAGES:
        if await published.profile(session, entity_id=entity_id, members=ids, language=language):
            continue
        data = await build_bundle(session, root=entity_id, cluster_ids=ids, language=language)
        bundle = data["bundle"]
        if bundle["entity"]["audience"] == "adult":
            return 0
        names = [name for name in bundle["names"] if name["is_original"] or name["is_official"]]
        if not names:
            continue
        title = min(
            names,
            key=lambda name: (
                name["language"].lower() != language.lower(),
                not name["is_original"],
                not name["is_official"],
                name["id"],
            ),
        )
        revision, state = await submit(
            session,
            bundle=bundle,
            proposal=DisplayProposal(title_name_id=title["id"], is_machine_generated=False),
            input_hash=data["input_hash"],
            model="",
            prompt_version="source-metadata-v1",
        )
        if (
            state == "draft"
            and await activate(
                session, entity_id=entity_id, language=language, revision_id=revision
            )
            is not None
        ):
            count += 1
    return count
