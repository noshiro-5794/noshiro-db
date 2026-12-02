"""Refresh cached posters independently from seasonal source imports."""

import asyncio

from api.db import fetch
from api.worker.airing_daily import board_targets
from api.worker.calendar_images import CalendarImages
from api.worker.session import session_scope


async def refresh(limit: int) -> dict[str, int]:
    async with session_scope() as session:
        targets, _ = await board_targets(session)
        rows = await fetch(
            session,
            """
            SELECT asset.id,asset.url,asset.cached_url,p.slug AS provider
            FROM media_asset asset
            JOIN provider_record r ON r.id=asset.provider_record_id AND r.status='active'
            JOIN provider_namespace n ON n.id=r.namespace_id
            JOIN provider p ON p.id=n.provider_id AND p.storage_policy<>'forbidden'
            WHERE asset.media_type='image' AND p.redistribution_policy<>'forbidden'
              AND (asset.cache_checked_at IS NULL
                   OR asset.cache_checked_at < now()-interval '1 day')
              AND EXISTS (
                SELECT 1 FROM entity_media m JOIN provider_current_observation c
                  ON c.observation_id=m.observation_id AND c.provider_record_id=r.id
                WHERE m.asset_id=asset.id AND m.entity_id=ANY(CAST(:works AS uuid[]))
                  AND m.purpose IN ('poster','cover','thumbnail')
              )
            ORDER BY asset.cache_checked_at NULLS FIRST,asset.id LIMIT :limit
            """,
            {"works": list({target.work_id for target in targets}), "limit": max(1, limit)},
        )
    clients: dict[str, CalendarImages] = {}
    cached = 0
    try:
        for row in rows:
            if row.provider not in clients:
                clients[row.provider] = CalendarImages()
            result = await asyncio.to_thread(
                clients[row.provider].archive_cover,
                provider=row.provider,
                url=row.url,
                previous=row.cached_url,
            )
            async with session_scope() as session:
                await fetch(
                    session,
                    """
                    UPDATE media_asset SET cached_url=coalesce(:cached,cached_url),
                       cache_checked_at=now()
                    WHERE id=:id AND url=:url RETURNING id
                    """,
                    {"id": row.id, "url": row.url, "cached": result},
                )
            cached += int(result is not None)
    finally:
        for client in clients.values():
            client.close()
    return {"checked": len(rows), "cached": cached}
