"""Temporary pagination progress for an AniList quarterly work item."""

import json
import logging
from typing import Any
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import settings
from api.db import fetch
from api.integrations.providers.anilist import AniListClient, MediaProgress
from api.integrations.providers.capture import SourceObject, SourceOrigin, origins

CHECKPOINT_TTL = 900
logger = logging.getLogger(__name__)


def _key(work_item: UUID) -> str:
    return f"noshiro:anilist:quarter-refresh:{work_item}"


def _restore(value: bytes | None) -> MediaProgress | None:
    if value is None:
        return None
    try:
        stored = json.loads(value)
        media, page = stored["media"], stored["page"]
        if not isinstance(media, dict) or type(page) is not int or page < 1:
            return None
        sources = tuple(
            SourceOrigin(UUID(identifier), pointer) for identifier, pointer in stored["sources"]
        )
        if sources:
            media = SourceObject(media, sources[0], related=sources[1:])
        return MediaProgress(media, page)
    except (KeyError, TypeError, ValueError, UnicodeDecodeError):
        return None


def _serialize(progress: MediaProgress) -> str:
    return json.dumps(
        {
            "media": progress.media,
            "page": progress.page,
            "sources": [(str(item.fetch_id), item.pointer) for item in origins(progress.media)],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def prior_media(session: AsyncSession, external_id: str) -> dict[str, Any] | None:
    """Reuse a current full projection where a response archive is unavailable."""
    rows = await fetch(
        session,
        """
        SELECT revision.payload
        FROM provider p JOIN provider_namespace n ON n.provider_id=p.id AND n.slug='anime'
        JOIN provider_record r ON r.namespace_id=n.id AND r.status='active'
        JOIN provider_current_observation c ON c.provider_record_id=r.id
          AND c.mapper='anilist.media' AND c.schema_name='index.work'
        JOIN provider_observation o ON o.id=c.observation_id
        JOIN mapping_run m ON m.id=o.mapping_run_id AND m.mapper_version NOT LIKE '%-season'
        JOIN provider_revision revision ON revision.id=m.revision_id
          AND revision.id=r.latest_revision_id
        WHERE p.slug='anilist' AND p.is_enabled AND p.storage_policy='unknown'
          AND r.external_id=:external AND NOT EXISTS (
            SELECT 1 FROM ingest.revision_source source WHERE source.revision_id=revision.id
          )
        """,
        {"external": external_id},
    )
    return rows[0].payload if rows and isinstance(rows[0].payload, dict) else None


def fetch_media(
    client: AniListClient,
    anilist_id: int,
    *,
    work_item: UUID | None,
    prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if work_item is None or not settings.redis_cache_url:
        return client.fetch_media(anilist_id, combine_connections=True, prior=prior)
    key = _key(work_item)
    with Redis.from_url(
        settings.redis_cache_url, socket_timeout=2, socket_connect_timeout=2
    ) as cache:
        try:
            resume = _restore(cache.get(key))
        except RedisError:
            logger.warning(
                "AniList refresh checkpoint could not be read", extra={"item": work_item}
            )
            resume = None

        def checkpoint(progress: MediaProgress) -> None:
            version = progress.media.get("updatedAt")
            if type(version) is int and version > 0:
                try:
                    cache.set(key, _serialize(progress), ex=CHECKPOINT_TTL)
                except RedisError:
                    logger.warning(
                        "AniList refresh checkpoint could not be saved", extra={"item": work_item}
                    )

        return client.fetch_media(
            anilist_id,
            combine_connections=True,
            resume=resume,
            checkpoint=checkpoint,
            prior=prior,
        )


def clear(work_item: UUID) -> None:
    if not settings.redis_cache_url:
        return
    try:
        with Redis.from_url(
            settings.redis_cache_url, socket_timeout=2, socket_connect_timeout=2
        ) as cache:
            cache.delete(_key(work_item))
    except RedisError:
        logger.warning("AniList refresh checkpoint will expire", extra={"item": work_item})
