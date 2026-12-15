"""Evidence and draft commands shared by the metadata harness and its tools."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.identity.resolution import cluster_ids, is_active, is_public, resolve
from api.contexts.knowledge import agent_runs
from api.contexts.knowledge.agent_runs import WriteGuard
from api.contexts.matching.catalogue_candidates import (
    ANIME_SOURCES,
    GAME_SOURCES,
    pending_counterparts,
)
from api.db import fetch
from api.shared.ai import AIError, AIResponseFormatError
from api.shared.inference import create_run, fail_run, payload_hash, store_result
from api.worker.session import session_scope

from .agent import propose_with_model
from .bundle import build_bundle
from .display import DisplayProposal, activate, submit, validate
from .synopsis_language import JAPANESE_KANA, SYNOPSIS_LANGUAGE_SQL
from .synopsis_publication import ARCHIVED_BUNDLE, recover_title, revalidate
from .work_fields import MAX_FIELDS, FieldChoice

PROMPT_VERSION = "metadata-v10"
MAX_VALIDATION_FAILURES = 2
type AutomaticGenerationState = Literal["ready", "awaiting_identity", "no_eligible_identity"]


class MetadataDraft(BaseModel):
    entity_id: UUID
    language: str = Field(max_length=35)
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    title_name_id: int = Field(gt=0)
    description: str = Field(default="", max_length=2000)
    description_source_ids: list[int] = Field(default_factory=list, max_length=3)
    cover_asset_id: UUID | None = None
    fields: list[FieldChoice] = Field(default_factory=list, max_length=MAX_FIELDS)


class EvidenceChanged(ValueError):
    """A catalogue work changed before its new revision could be published."""


class MetadataInProgress(RuntimeError):
    """Another runner is generating the same metadata revision."""


class MetadataRejected(ValueError):
    """The provider returned a proposal that failed publication checks."""


def retryable_provider_error(error: Exception) -> bool:
    return isinstance(error, AIError) and (
        error.retryable or error.status_code in {401, 402, 403, 429}
    )


async def ready_for_automatic_generation(session: AsyncSession, entity_id: UUID) -> bool:
    """Use settled identity groups with evidence from multiple eligible sources."""
    return await automatic_generation_state(session, entity_id) == "ready"


async def automatic_generation_state(
    session: AsyncSession, entity_id: UUID
) -> AutomaticGenerationState:
    root = await resolve(session, entity_id)
    if root is None or not await is_active(session, root):
        return "no_eligible_identity"
    members = await cluster_ids(session, root)
    if len(members) < 2 or not await is_public(session, members):
        return "no_eligible_identity"
    rows = await fetch(
        session,
        """
        SELECT w.work_type,count(DISTINCT p.id) AS source_count
        FROM work w JOIN entity_representation e ON e.entity_id=ANY(:members)
        JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        JOIN provider p ON p.id=n.provider_id
        WHERE w.entity_id=:root AND w.work_type IN ('anime','galgame','game') AND e.is_active
          AND p.is_enabled AND p.ai_usage_policy='allowed' AND p.redistribution_policy<>'forbidden'
          AND (
            (w.work_type='anime' AND (p.slug,n.slug) IN (
              ('anilist','anime'),('mal','anime'),('bangumi','subject')))
            OR (w.work_type IN ('galgame','game') AND (p.slug,n.slug) IN (
              ('vndb','vn'),('bangumi','subject')))
          )
        GROUP BY w.work_type HAVING count(DISTINCT p.id)>=2
        """,
        {"members": list(members), "root": root},
    )
    if not rows:
        return "no_eligible_identity"
    (identity,) = rows
    sources = ANIME_SOURCES if identity.work_type == "anime" else GAME_SOURCES
    if identity.source_count == len(sources):
        return "ready"
    if await pending_counterparts(session, members, identity.work_type):
        return "awaiting_identity"
    return "ready"


async def evidence(session: AsyncSession, *, entity_id: UUID, language: str) -> dict[str, Any]:
    root = await resolve(session, entity_id)
    if root is None or not await is_active(session, root):
        raise LookupError("Active public work not found.")
    members = await cluster_ids(session, root)
    if not await is_public(session, members):
        raise LookupError("Active public work not found.")
    return await build_bundle(
        session,
        root=root,
        cluster_ids=sorted(map(str, members)),
        language=language,
        for_ai=True,
    )


async def submit_draft(session: AsyncSession, value: MetadataDraft) -> dict[str, Any]:
    current = await evidence(session, entity_id=value.entity_id, language=value.language)
    if current["input_hash"] != value.input_hash:
        raise ValueError("Work evidence has changed. Read it again before submitting a draft.")
    bundle = current["bundle"]
    proposal = DisplayProposal(
        title_name_id=value.title_name_id,
        description_text=value.description,
        description_source_ids=value.description_source_ids,
        cover_asset_id=str(value.cover_asset_id) if value.cover_asset_id else None,
        is_machine_generated=True,
        fields=value.fields,
    )
    identifier, state = await submit(
        session,
        bundle=bundle,
        proposal=proposal,
        input_hash=value.input_hash,
        model="",
        prompt_version="metadata-mcp-v2",
    )
    return {"id": identifier, "state": state}


async def generate(
    *,
    entity_id: UUID,
    language: str,
    run_id: UUID,
    before_write: WriteGuard,
    publish: bool = False,
    allow_inference: bool = True,
    reuse_archived_synopsis: bool = False,
) -> Literal[
    "drafts",
    "skipped",
    "abstained",
    "retry_validation",
    "rejected",
    "published",
    "published_metadata",
    "waiting_for_provider",
]:
    """Generate one work draft and keep model audit separate from publication."""
    async with session_scope() as session:
        current = await evidence(session, entity_id=entity_id, language=language)
        bundle = current["bundle"]
        entity_id = UUID(bundle["entity"]["id"])
        if not bundle["names"]:
            return "abstained"
        fingerprint = current["input_hash"]
        synopsis_required = publish and bool(bundle["descriptions"])
        context = {
            "entity_id": bundle["entity"]["id"],
            "language": language,
            "input_hash": fingerprint,
        }
        digest = payload_hash(context)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"metadata:{digest}"},
        )
        previous = await fetch(
            session,
            f"""
            SELECT id,state,description_text<>'' AS has_synopsis FROM entity_metadata_revision
            WHERE entity_id=CAST(:id AS uuid) AND language=:language AND input_hash=:hash
              AND is_machine_generated AND state IN ('draft','approved')
              AND (NOT :synopsis_required OR description_text<>'')
              AND {SYNOPSIS_LANGUAGE_SQL.format(prefix="")}
            ORDER BY (state='approved') DESC,id DESC LIMIT 1
            """,
            {
                "id": entity_id,
                "language": language,
                "hash": fingerprint,
                "synopsis_required": synopsis_required,
                "kana_pattern": JAPANESE_KANA,
            },
        )
        if previous:
            if publish and previous[0].state == "draft":
                await before_write(session)
                identifier = await activate(
                    session, entity_id=entity_id, language=language, revision_id=previous[0].id
                )
                if identifier is not None:
                    return "published" if previous[0].has_synopsis else "published_metadata"
                raise EvidenceChanged("Work evidence changed before draft publication.")
            return "skipped"
        if publish and reuse_archived_synopsis:
            recovered = await recover_title(
                session,
                entity_id=entity_id,
                language=language,
                input_hash=fingerprint,
                before_write=before_write,
            )
            if recovered == "published":
                return "published"
            if recovered == "evidence_changed":
                raise EvidenceChanged("Publication changed while recovering a synopsis title.")
            archived = await fetch(
                session,
                """
                SELECT id FROM entity_metadata_revision
                WHERE entity_id=:id AND language=:language AND bundle_version=:version
                  AND is_machine_generated AND state='draft' AND description_text<>''
                ORDER BY created_at DESC,id DESC LIMIT 1
                """,
                {"id": entity_id, "language": language, "version": ARCHIVED_BUNDLE},
            )
            if (
                archived
                and await revalidate(
                    session,
                    entity_id=entity_id,
                    language=language,
                    revision_id=archived[0].id,
                    apply=False,
                )
                == "eligible"
            ):
                await before_write(session)
                outcome = await revalidate(
                    session,
                    entity_id=entity_id,
                    language=language,
                    revision_id=archived[0].id,
                    apply=True,
                )
                if outcome == "published":
                    return "published"
                if outcome == "already_published":
                    return "skipped"
                raise EvidenceChanged("Source evidence changed before archived draft publication.")
        active = await fetch(
            session,
            """
            SELECT 1 FROM ai_run WHERE input_hash=:hash AND use_case='metadata_draft'
              AND status='running' AND created_at>clock_timestamp()-interval '15 minutes'
            LIMIT 1
            """,
            {"hash": digest},
        )
        if active:
            raise MetadataInProgress("Metadata generation is already running for this input.")
        # Older runs recorded synopsis validation errors as ValueError.
        failures = await fetch(
            session,
            """
            SELECT id FROM ai_run
            WHERE input_hash=:hash AND use_case='metadata_draft' AND status='failed'
              AND prompt_version=:prompt_version AND model=:model
              AND (error LIKE 'MetadataRejected:%'
                OR error LIKE 'AIResponseFormatError:%'
                OR error LIKE 'ValueError: description %'
                OR error='ValueError: No synopsis was generated from the available evidence.')
            LIMIT :limit
            """,
            {
                "hash": digest,
                "prompt_version": PROMPT_VERSION,
                "model": settings.ai_model,
                "limit": MAX_VALIDATION_FAILURES,
            },
        )
        if len(failures) >= MAX_VALIDATION_FAILURES:
            return "rejected"
        if not allow_inference:
            return "waiting_for_provider"
        step_id = await agent_runs.create_step(
            session, run_id=run_id, skill="metadata_draft", payload=context
        )
        inference = await create_run(
            session,
            payload=context,
            use_case="metadata_draft",
            prompt_version=PROMPT_VERSION,
            metadata={**context, "validation_retry": bool(failures)},
            agent_step_id=step_id,
        )
    usage: dict[str, Any] = {}
    try:
        proposal, usage = await propose_with_model(bundle, repair=bool(failures))
        if synopsis_required and not proposal.description_text:
            raise MetadataRejected("No synopsis was generated from the available evidence.")
        if errors := validate(bundle, proposal, language=language):
            raise MetadataRejected(" ".join(errors))
    except Exception as error:
        if isinstance(error, AIResponseFormatError):
            usage = error.usage
        await fail_run(inference, error, usage=usage)
        async with session_scope() as session:
            await agent_runs.finish_step(session, step_id, None, error=str(error))
        if publish and retryable_provider_error(error):
            raise
        if isinstance(error, (MetadataRejected, AIResponseFormatError)):
            if len(failures) + 1 >= MAX_VALIDATION_FAILURES:
                return "rejected"
            if publish:
                return "retry_validation"
        return "abstained"

    try:
        async with session_scope() as session:
            await before_write(session)
            checked = await evidence(session, entity_id=entity_id, language=language)
            if checked["input_hash"] != fingerprint:
                raise EvidenceChanged("Work evidence changed during inference.")
            draft_id, state = await submit(
                session,
                bundle=checked["bundle"],
                proposal=proposal,
                input_hash=fingerprint,
                model=settings.ai_model,
                prompt_version=PROMPT_VERSION,
                agent_step_id=step_id,
            )
            if publish and state == "draft":
                identifier = await activate(
                    session, entity_id=entity_id, language=language, revision_id=draft_id
                )
                if identifier is None:
                    raise EvidenceChanged("Work evidence changed before publication.")
                state = "approved"
            result = {"draft_id": draft_id, "state": state}
            await store_result(session, inference, result, usage)
            await agent_runs.finish_step(session, step_id, result)
        if publish and state == "approved":
            return "published" if proposal.description_text else "published_metadata"
        return "drafts"
    except Exception as error:
        await fail_run(inference, error, usage=usage)
        async with session_scope() as session:
            await agent_runs.finish_step(session, step_id, None, error=str(error))
        raise
