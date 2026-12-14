"""Run durable source refresh, identity, and metadata phases for catalogue changes."""

from asyncio import gather, to_thread
from math import ceil, isfinite
from typing import Any
from uuid import UUID, uuid5

from celery import shared_task
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.contexts.identity.resolution import cluster_ids, is_public, resolve
from api.contexts.knowledge.agent_runs import create_run
from api.contexts.matching.catalogue_candidates import (
    ANIME_SOURCES,
    GAME_SOURCES,
    pending_counterparts,
)
from api.contexts.matching.service import (
    automatic_policy_ready,
    enabled_policy,
    evaluate,
    matching_input,
)
from api.contexts.presentation.catalogue_refresh import LANGUAGES, existing_synopsis_locales
from api.contexts.presentation.metadata_harness import (
    MetadataInProgress,
    automatic_generation_state,
    evidence,
    generate,
    ready_for_automatic_generation,
    retryable_provider_error,
)
from api.contexts.synchronization import catalogue_changes as changes
from api.contexts.synchronization.domain import LeaseLost
from api.db import fetch
from api.integrations.providers.errors import ProviderError, ProviderRecordRedirected
from api.shared.ai_availability import provider_available
from api.worker import anilist_refresh, campaign_imports, subject_redirects
from api.worker.candidates import ProviderCandidateService
from api.worker.runtime import run
from api.worker.session import session_scope


async def sources_for(session: AsyncSession, members: set[UUID]) -> list[Any]:
    return await fetch(
        session,
        """
        SELECT DISTINCT e.entity_id,p.slug AS provider,n.slug AS namespace,r.external_id,
               p.storage_policy
        FROM entity_representation e
        JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        JOIN provider p ON p.id=n.provider_id AND p.is_enabled
        WHERE e.is_active AND e.entity_id=ANY(:members)
          AND ((p.slug IN ('mal','anilist') AND n.slug='anime')
            OR (p.slug='bangumi' AND n.slug='subject')
            OR (p.slug='vndb' AND n.slug='vn'))
        ORDER BY p.slug,r.external_id,e.entity_id
        """,
        {"members": list(members)},
    )


async def discover(session: AsyncSession, members: set[UUID], work_type: str) -> None:
    sources = await sources_for(session, members)
    supported = ANIME_SOURCES if work_type == "anime" else GAME_SOURCES
    families = ("anime",) if work_type == "anime" else ("galgame", "game")
    known = {item.provider for item in sources}
    service = ProviderCandidateService(session)
    for provider, namespace in supported.items():
        local = tuple({item.entity_id for item in sources if item.provider == provider})
        if not local:
            continue
        for target, target_namespace in supported.items():
            if target not in known:
                await service.generate_candidates(
                    source_provider=provider,
                    source_namespace=namespace,
                    target_provider=target,
                    target_namespace=target_namespace,
                    source_work_types=families,
                    target_work_types=families,
                    source_entity_ids=local,
                    skip_processed=False,
                )


async def refresh(change: changes.Change, members: set[UUID]) -> None:
    async with session_scope() as session:
        targets = await sources_for(session, members)
        completed = await changes.refresh_progress(session, change)

    async def report(_label: str, _total: int | None) -> None:
        async with session_scope() as session:
            await changes.own(session, change)

    skipped = []
    retry = []
    delay = 0
    backoff = min(3600, 60 * (2 ** min(change.attempts, 6)))
    for source in targets:
        label = f"{source.provider}:{source.external_id}"
        if label in completed:
            if note := completed[label]:
                skipped.append(note)
            continue
        if source.storage_policy == "forbidden":
            skipped.append(f"{label} (storage policy)")
            continue
        checkpoint = uuid5(change.id, label) if source.provider == "anilist" else None
        try:
            payload = await campaign_imports.fetch_source(
                source.provider,
                source.external_id,
                forbidden=False,
                progress=report,
                scope=session_scope,
                include_related=False,
                work_item=checkpoint,
            )
        except ProviderRecordRedirected as error:
            note = f"{label} (redirect to {error.target_id})"
            async with session_scope() as session:
                await changes.own(session, change)
                await subject_redirects.apply(session, error)
                await changes.finish_source_refresh(session, change, source=label, note=note)
            skipped.append(note)
            continue
        except ProviderError as error:
            if error.is_not_found:
                note = f"{label} (missing)"
                async with session_scope() as session:
                    await changes.finish_source_refresh(session, change, source=label, note=note)
                skipped.append(note)
            else:
                retry.append(f"{label} ({error.status_code or error.error_code})")
                hint = error.retry_after
                advertised = max(1, ceil(hint)) if hint is not None and isfinite(hint) else None
                if error.status_code == 429:
                    delay = max(delay, advertised if advertised is not None else 300)
                else:
                    delay = max(delay, backoff, advertised or 0)
            continue
        async with session_scope() as session:
            await changes.own(session, change)
            await campaign_imports.project_source(
                session, source.provider, source.external_id, payload
            )
            await changes.finish_source_refresh(session, change, source=label)
        if checkpoint is not None:
            await to_thread(anilist_refresh.clear, checkpoint)
    async with session_scope() as session:
        await changes.finish_phase(
            session,
            change,
            following="refresh" if retry else "match",
            note=("Retrying " + ", ".join(retry)) if retry else ", ".join(skipped),
            delay=delay if retry else 0,
        )


async def reviewable_backfill(session: AsyncSession, pending: list[Any], policy: Any) -> list[Any]:
    """Only spend a shadow request on comparable, current evidence."""
    reviewable = []
    for row in pending:
        if row.policy_version != policy.policy_version:
            continue
        candidates = await fetch(
            session,
            "SELECT * FROM match_candidate WHERE id=:id AND status='pending'",
            {"id": row.id},
        )
        if not candidates:
            continue
        payload, evidence_types = await matching_input(session, candidates[0])
        if payload["hard_conflicts"] or evidence_types < policy.minimum_evidence_types:
            continue
        if not payload["left_work"]["names"] or not payload["right_work"]["names"]:
            continue
        comparison = payload["comparison"]
        if (
            comparison["has_release_date_on_both_sides"]
            or comparison["episode_count_delta"] is not None
        ):
            reviewable.append(row)
    return reviewable


async def match(change: changes.Change, root: UUID, members: set[UUID], work_type: str) -> None:
    backfill = change.trigger == "metadata_backfill"
    async with session_scope() as session:
        await changes.own(session, change)
        if backfill and await ready_for_automatic_generation(session, root):
            await changes.finish_phase(session, change, following="display")
            return
        if not backfill:
            await discover(session, members, work_type)
        pending = await pending_counterparts(session, members, work_type)
        if not pending:
            if backfill:
                await defer_identity(session, change)
            else:
                await changes.finish_phase(session, change, following="display")
            return
        policy = await enabled_policy(session)
        if policy is None:
            await defer_identity(session, change)
            return
        automatic = await automatic_policy_ready(session, policy, policy.policy_version)
        if automatic:
            eligible = [
                row
                for row in pending
                if row.policy_version == policy.policy_version
                and row.score >= policy.minimum_score
                and row.runner_up_margin >= policy.minimum_margin
            ]
        elif backfill:
            eligible = await reviewable_backfill(session, pending, policy)
        else:
            eligible = [row for row in pending if row.policy_version == policy.policy_version]

    uncached = []
    for candidate in eligible:
        if not await evaluate(str(candidate.id), shadow_only=not automatic, allow_inference=False):
            uncached.append(candidate)
    if uncached and settings.ai_base_url and settings.ai_api_key and await provider_available():
        for candidate in uncached[: 1 if backfill else 3]:
            await evaluate(str(candidate.id), shadow_only=not automatic)
    async with session_scope() as session:
        current = await resolve(session, change.entity_id)
        settled = current is not None and (
            await ready_for_automatic_generation(session, current)
            if backfill
            else not await pending_counterparts(
                session, await cluster_ids(session, current), work_type
            )
        )
        if settled:
            await changes.finish_phase(session, change, following="display")
            return
        await defer_identity(session, change)


async def defer_identity(session: AsyncSession, change: changes.Change) -> None:
    await changes.finish_phase(
        session,
        change,
        following="match",
        note="Awaiting identity decisions",
        delay=min(86400, 3600 * (2 ** min(change.attempts, 5)))
        if change.trigger == "metadata_backfill"
        else min(21600, 3600 * (2 ** min(change.attempts, 3))),
    )


async def display(change: changes.Change, root: UUID) -> None:
    languages = list(LANGUAGES)
    async with session_scope() as session:
        await changes.own(session, change)
        readiness = await automatic_generation_state(session, root)
        if readiness == "no_eligible_identity" and change.trigger != "metadata_backfill":
            await changes.finish_phase(
                session, change, following="complete", note="No eligible cross-source identity"
            )
            return
        if readiness != "ready":
            await changes.finish_phase(
                session, change, following="match", note="Awaiting identity decisions"
            )
            return
        if change.trigger in {"metadata_backfill", "identity_change"}:
            covered = await existing_synopsis_locales(
                session,
                entity_id=root,
                members=sorted(map(str, await cluster_ids(session, root))),
                created_since=change.created_at if change.trigger == "identity_change" else None,
            )
            languages = [language for language in languages if language not in covered]
            if not languages:
                await changes.finish_phase(session, change, following="complete")
                return
        sample = await evidence(session, entity_id=root, language=languages[0])
        if not sample["bundle"]["names"]:
            await changes.finish_phase(
                session, change, following="complete", note="No eligible metadata evidence"
            )
            return
        run_id = await create_run(
            session,
            title="Refresh catalogue work metadata",
            scope="catalogue_change",
            key=str(change.id),
            metadata={"entity_id": str(root)},
            kind="admin_enrich",
        )
        await fetch(
            session,
            "UPDATE agent_run SET status='running',started_at=coalesce(started_at,now()),"
            " updated_at=now() WHERE id=:id RETURNING id",
            {"id": run_id},
        )

    async def guard(session: AsyncSession) -> None:
        await changes.own(session, change)
        if await resolve(session, change.entity_id) != root:
            raise LeaseLost("Catalogue work identity changed during inference.")
        if not await ready_for_automatic_generation(session, root):
            raise LeaseLost("Catalogue work identity reopened during inference.")

    allow_inference = (
        bool(settings.ai_base_url and settings.ai_api_key) and await provider_available()
    )
    outcomes = await gather(
        *(
            generate(
                entity_id=root,
                language=language,
                run_id=run_id,
                before_write=guard,
                publish=True,
                allow_inference=allow_inference,
                reuse_archived_synopsis=change.trigger == "metadata_backfill",
            )
            for language in languages
        ),
        return_exceptions=True,
    )
    waiting_provider = "waiting_for_provider" in outcomes
    for outcome in outcomes:
        if isinstance(outcome, BaseException) and not isinstance(outcome, MetadataInProgress):
            if isinstance(outcome, Exception) and retryable_provider_error(outcome):
                waiting_provider = True
            else:
                raise outcome
    if waiting_provider:
        note, delay = "Awaiting AI provider", 900
    elif any(outcome in ("abstained", "retry_validation") for outcome in outcomes):
        note = "Awaiting valid metadata"
        delay = min(21600, 1800 * (2 ** min(change.attempts, 4)))
    elif any(isinstance(outcome, MetadataInProgress) for outcome in outcomes):
        note, delay = "Metadata generation in progress", 60
    elif "rejected" in outcomes:
        note, delay = "Awaiting updated metadata evidence or model configuration", 86400
    else:
        note, delay = "", 0
    async with session_scope() as session:
        await changes.finish_phase(
            session,
            change,
            following="display" if delay else "complete",
            note=note,
            delay=delay,
        )
        await fetch(
            session,
            "UPDATE agent_run SET status=:status,finished_at=CASE WHEN :done THEN now() END,"
            " updated_at=now() WHERE id=:id RETURNING id",
            {
                "id": run_id,
                "status": "waiting" if delay else "succeeded",
                "done": not delay,
            },
        )


async def process(change: changes.Change) -> None:
    async with session_scope() as session:
        root = await resolve(session, change.entity_id)
        rows = await fetch(
            session,
            """
            SELECT w.work_type FROM work w JOIN entity e ON e.id=w.entity_id
            WHERE w.entity_id=:root AND e.lifecycle='active' AND e.audience<>'adult'
            """,
            {"root": root},
        )
        if root is None or not rows:
            await changes.finish_phase(session, change, following="complete", note="Out of scope")
            return
        work_type = rows[0].work_type
        members = await cluster_ids(session, root)
        if work_type not in {"anime", "galgame", "game"} or not await is_public(session, members):
            await changes.finish_phase(session, change, following="complete", note="Out of scope")
            return
    if change.phase == "refresh":
        await refresh(change, members)
    elif change.phase == "match":
        await match(change, root, members, work_type)
    elif change.phase == "display":
        await display(change, root)


async def cycle(
    limit: int, *, phase: changes.Phase | None = None, trigger: changes.Trigger | None = None
) -> dict[str, int]:
    result = {"processed": 0, "failed": 0}
    for index in range(limit):
        async with session_scope() as session:
            change = await changes.claim(
                session,
                phase=phase,
                trigger=trigger,
                prefer_fresh_display=index == 0 and phase == "display",
                prefer_incremental_match=index == 0 and phase == "match" and limit > 1,
            )
        if not change:
            break
        try:
            await process(change)
            result["processed"] += 1
        except Exception as error:
            result["failed"] += 1
            async with session_scope() as session:
                try:
                    await changes.finish_phase(
                        session,
                        change,
                        following=change.phase,
                        note=type(error).__name__,
                        delay=min(3600, 60 * (2 ** min(change.attempts, 6))),
                    )
                except LeaseLost:
                    continue
    return result


@shared_task(  # type: ignore[untyped-decorator]
    name="apps.ai.tasks.process_catalogue_changes_task",
    queue="ai",
    soft_time_limit=540,
    time_limit=600,
)
def process_catalogue_changes_task(
    limit: int = 6, phase: changes.Phase | None = None
) -> dict[str, int]:
    result: dict[str, int] = run(cycle(max(1, limit), phase=phase))
    return result
