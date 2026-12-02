"""Fetch campaign items before entering their projection/acknowledgement transaction."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.integrations.providers.anilist import AniListClient
from api.integrations.providers.bangumi import BangumiClient
from api.integrations.providers.errors import ProviderError
from api.integrations.providers.mal import MALClient
from api.integrations.providers.vndb import VNDBClient
from api.worker import anilist_import, anilist_refresh, bangumi_sync, mal_import, vndb_import
from api.worker.bangumi_episodes import import_episodes
from api.worker.source_fetches import SessionScope, archive_catalogue, archive_responses
from api.worker.subject_import import import_subject


async def fetch_source(
    provider: str,
    external_id: str,
    *,
    forbidden: bool,
    progress: Callable[[str, int | None], Awaitable[None]],
    scope: SessionScope | None = None,
    include_related: bool = True,
    work_item: UUID | None = None,
    reuse_people: bool = False,
) -> Any:
    if forbidden:
        return await load_source(
            provider,
            external_id,
            forbidden=True,
            progress=progress,
            include_related=include_related,
        )
    if not include_related:
        prior = None
        if reuse_people and scope is not None:
            async with scope() as session:
                prior = await anilist_refresh.prior_media(session, external_id)
        with archive_responses(scope):
            return await load_source(
                provider,
                external_id,
                forbidden=False,
                progress=progress,
                include_related=False,
                work_item=work_item,
                prior=prior,
            )
    async with archive_catalogue(provider, external_id, scope=scope):
        return await load_source(provider, external_id, forbidden=False, progress=progress)


async def load_source(
    provider: str,
    external_id: str,
    *,
    forbidden: bool,
    progress: Callable[[str, int | None], Awaitable[None]],
    http: httpx.Client | None = None,
    include_related: bool = True,
    work_item: UUID | None = None,
    prior: dict[str, Any] | None = None,
) -> Any:
    if provider == "bangumi":
        bangumi = BangumiClient(http=http)
        bangumi.forbid_storage(forbidden=forbidden)
        try:
            fetch = bangumi_sync.fetch_batch if include_related else bangumi_sync.fetch_airing_batch
            return await fetch(bangumi, int(external_id), progress=progress)
        finally:
            bangumi.close()
    if provider == "vndb":
        vndb = VNDBClient(http=http)
        vndb.forbid_storage(forbidden=forbidden)
        try:
            return await asyncio.to_thread(
                vndb.fetch_import_batch, external_id, include_related=include_related
            )
        finally:
            vndb.close()
    if provider == "anilist":
        anilist = AniListClient(http=http)
        anilist.forbid_storage(forbidden=forbidden)
        try:
            if not include_related:
                return await asyncio.to_thread(
                    anilist_refresh.fetch_media,
                    anilist,
                    int(external_id),
                    work_item=work_item,
                    prior=prior,
                )
            return await asyncio.to_thread(anilist.fetch_media, int(external_id))
        finally:
            anilist.close()
    if provider == "mal":
        mal = MALClient(http=http)
        mal.forbid_storage(forbidden=forbidden)
        try:
            return await asyncio.to_thread(mal.fetch_anime, int(external_id))
        finally:
            mal.close()
    raise ValueError(f"Unsupported campaign provider: {provider}")


async def fetch_bangumi_refresh(
    external_id: str,
    *,
    episodes: bool,
    forbidden: bool,
    progress: Callable[[str, int | None], Awaitable[None]],
    scope: SessionScope,
) -> dict[str, Any] | bangumi_sync.EpisodeBatch:
    client = BangumiClient()
    client.forbid_storage(forbidden=forbidden)
    try:
        with nullcontext() if forbidden else archive_responses(scope):
            if episodes:
                return await bangumi_sync.fetch_episodes(
                    client, int(external_id), progress=progress
                )
            return await asyncio.to_thread(client.fetch_subject, int(external_id))
    finally:
        client.close()


async def project_bangumi_refresh(
    session: AsyncSession,
    external_id: str,
    payload: dict[str, Any] | bangumi_sync.EpisodeBatch,
    *,
    work_id: Any,
) -> Any:
    if isinstance(payload, bangumi_sync.EpisodeBatch):
        if not payload.complete:
            raise ProviderError(
                "Bangumi returned an incomplete episode collection.",
                error_code="incomplete_collection",
            )
        await import_episodes(
            session, work_id, external_id, payload.items, complete=payload.complete
        )
        return work_id
    return await import_subject(session, payload)


async def project_source(
    session: AsyncSession, provider: str, external_id: str, payload: Any
) -> Any:
    if provider == "bangumi":
        if isinstance(payload, bangumi_sync.AiringBatch):
            return str(await bangumi_sync.project_airing(session, int(external_id), payload))
        result = await bangumi_sync.project_batch(session, int(external_id), payload)
        return result["subject_id"]
    if provider == "vndb":
        return await vndb_import.import_batch(session, external_id, payload)
    if provider == "anilist":
        return await anilist_import.import_media(session, payload)
    if provider == "mal":
        return await mal_import.import_anime(session, payload)
    raise ValueError(f"Unsupported campaign provider: {provider}")
