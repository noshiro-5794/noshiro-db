from datetime import date, timedelta
from uuid import uuid4

import pytest

from api.contexts.synchronization import campaigns, catalogue_changes
from api.db import fetch
from api.worker import episode_evidence
from api.worker.anilist_import import import_media
from api.worker.bangumi_episodes import import_episodes
from api.worker.subject_import import import_subject


@pytest.mark.asyncio
async def test_episode_refresh_resumes_and_rotates_pending_finished_comparisons(
    bangumi_session, register_provider
):
    session = bangumi_session
    await register_provider("anilist", "AniList")
    title = "Sample finished series"
    bangumi = await import_subject(
        session, {"id": 268, "type": 2, "name": title, "eps": 12, "total_episodes": 13}
    )
    ani = await import_media(
        session,
        {
            "id": 269,
            "title": {"native": title},
            "episodes": 12,
            "endDate": {"year": 2020, "month": 3, "day": 20},
        },
    )
    await catalogue_changes.defer_metadata_backfill(session, ani, uuid4())
    left, right = sorted((ani, bangumi))
    await fetch(
        session,
        """
        INSERT INTO match_candidate(id,left_entity_id,right_entity_id,policy_version,score,
          runner_up_margin,status,hard_conflicts,created_at,updated_at)
        VALUES(gen_random_uuid(),:left,:right,'title-similarity-v2',0.99,0.1,'pending','[]',now(),now())
        RETURNING id
        """,
        {"left": left, "right": right},
    )
    assert await episode_evidence.missing_collections(session, "bangumi") == ["268"]
    today = date.today()
    identifier = await episode_evidence.due_campaign(session, "bangumi", today)
    assert identifier is not None
    current = await campaigns.get_campaign(session, identifier)
    assert (current.status, current.total_items, current.ai_mode) == ("fetching", 1, "off")
    assert await episode_evidence.due_campaign(session, "bangumi", today) is None
    await fetch(
        session,
        "UPDATE sync_campaign SET updated_at=now()-interval '6 minutes' WHERE id=:id RETURNING id",
        {"id": identifier},
    )
    assert await episode_evidence.due_campaign(session, "bangumi", today) == identifier
    await fetch(
        session,
        "UPDATE sync_work_item SET attempt=1 WHERE campaign_id=:id RETURNING id",
        {"id": identifier},
    )
    assert await campaigns.transition(session, identifier, "fetching", "failed")
    assert (
        await episode_evidence.due_campaign(session, "bangumi", today + timedelta(days=1)) is None
    )
    await fetch(
        session,
        "UPDATE sync_campaign SET created_at=now()-interval '31 days' WHERE id=:id RETURNING id",
        {"id": identifier},
    )
    assert await episode_evidence.missing_collections(session, "bangumi") == ["268"]
    await import_episodes(
        session, bangumi, "268", [{"id": 332, "sort": 1, "type": 0}], complete=True
    )
    assert await episode_evidence.missing_collections(session, "bangumi") == []
