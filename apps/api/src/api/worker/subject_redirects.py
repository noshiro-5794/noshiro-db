"""Apply provider-attested Bangumi subject redirects to existing work identities."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.identity.resolution import SOURCE_REDIRECT_METHOD, cluster_ids, resolve
from api.contexts.identity.work_families import are_bindable
from api.contexts.index import resolution
from api.contexts.matching.distinct_works import explicitly_distinct
from api.contexts.synchronization.catalogue_changes import identity_changed
from api.db import fetch
from api.integrations.providers.capture import origins
from api.integrations.providers.errors import ProviderRecordRedirected
from api.worker.subject_import import import_subject

SUBJECTS = """
SELECT record.id,record.external_id,record.status,rep.entity_id,work.work_type,
       current.observation_id,prior.target_record_id
FROM provider_record record
JOIN provider_namespace ns ON ns.id=record.namespace_id AND ns.slug='subject'
JOIN provider p ON p.id=ns.provider_id AND p.slug='bangumi' AND p.is_enabled
  AND p.storage_policy<>'forbidden'
LEFT JOIN entity_representation rep ON rep.provider_record_id=record.id AND rep.is_active
LEFT JOIN work ON work.entity_id=rep.entity_id
LEFT JOIN provider_current_observation current ON current.provider_record_id=record.id
  AND current.schema_name='index.work'
LEFT JOIN provider_record_redirect prior ON prior.source_record_id=record.id
WHERE record.external_id=ANY(CAST(:ids AS text[]))
ORDER BY record.id
"""


async def apply(session: AsyncSession, redirect: ProviderRecordRedirected) -> UUID | None:
    """Keep source history and redirect old entity IDs once the target is established."""
    source_id, target_id = str(redirect.original_id), str(redirect.target_id)
    if source_id == target_id or redirect.status_code not in {301, 302, 303, 307, 308}:
        return None
    parameters = {"ids": [source_id, target_id]}
    rows = await fetch(session, SUBJECTS, parameters)
    targets = [row for row in rows if row.external_id == target_id]
    if not any(row.observation_id for row in targets):
        if (
            redirect.target_payload is None
            or redirect.target_payload.get("id") != redirect.target_id
        ):
            return None
        if not rows and not await fetch(
            session,
            "SELECT 1 FROM provider WHERE slug='bangumi' AND is_enabled "
            "AND storage_policy<>'forbidden'",
            {},
        ):
            return None
        await import_subject(session, redirect.target_payload)

    rows = await fetch(session, SUBJECTS + " FOR UPDATE OF record", parameters)
    if len({row.external_id for row in rows}) != len(rows):
        return None
    records = {row.external_id: row for row in rows}
    target = records.get(target_id)
    if not target or target.status != "active" or not target.entity_id or not target.observation_id:
        return None
    root = await resolve(session, target.entity_id)
    if root is None:
        return None
    source = records.get(source_id)
    if source is None:
        return root
    if source.status == "redirected":
        return root if source.target_record_id == target.id else None
    if source.status not in {"active", "missing"}:
        return None
    if source.entity_id and not are_bindable([source.work_type], [target.work_type]):
        return None

    old_root = None
    if source.entity_id is not None:
        old_root = await resolve(session, source.entity_id)
        if old_root is None:
            return None
        if old_root != root:
            await fetch(
                session,
                "SELECT id FROM entity WHERE id=ANY(:ids) ORDER BY id FOR UPDATE",
                {"ids": [old_root, root]},
            )
            if old_root != await resolve(session, source.entity_id) or root != await resolve(
                session, target.entity_id
            ):
                return None
            old_members = await cluster_ids(session, old_root)
            independent = await fetch(
                session,
                """
                SELECT 1 FROM entity_representation rep
                JOIN provider_record record ON record.id=rep.provider_record_id
                WHERE rep.entity_id=ANY(:members) AND rep.is_active AND record.status='active'
                  AND record.id<>:old LIMIT 1
                """,
                {"members": list(old_members), "old": source.id},
            )
            if independent or await explicitly_distinct(
                session, left=old_members, right=await cluster_ids(session, root)
            ):
                return None
    sources = origins(redirect.target_payload)
    try:
        async with session.begin_nested():
            await fetch(
                session,
                "UPDATE provider_record SET status='redirected',updated_at=clock_timestamp() "
                "WHERE id=:id RETURNING id",
                {"id": source.id},
            )
            event = None
            if old_root is not None and old_root != root:
                event = await resolution.merge(
                    session,
                    source_id=old_root,
                    target_id=root,
                    method=SOURCE_REDIRECT_METHOD,
                    reason=f"Bangumi redirects subject {source_id} to {target_id}.",
                )
            elif old_root is not None:
                await resolution.rebuild_entity(session, root)
                await identity_changed(session, [root], event_id=source.id)
            await fetch(
                session,
                """
                INSERT INTO provider_record_redirect
                    (source_record_id,target_record_id,status_code,fetch_id,merge_event_id)
                VALUES (:source,:target,:status,:fetch,:event) RETURNING source_record_id
                """,
                {
                    "source": source.id,
                    "target": target.id,
                    "status": redirect.status_code,
                    "fetch": sources[0].fetch_id if sources else None,
                    "event": event,
                },
            )
    except resolution.ResolutionError:
        return None
    return root
