from contextlib import asynccontextmanager

import httpx
import pytest

from api.contexts.index import resolution
from api.contexts.ingestion import records
from api.contexts.presentation import published
from api.db import fetch
from api.integrations.providers.bangumi import BangumiClient
from api.integrations.providers.errors import ProviderRecordRedirected
from api.worker import subject_import, subject_redirects, subject_refresh

OLD = {"id": 11, "type": 2, "name": "Original subject", "eps": 12}
TARGET = {**OLD, "id": 22, "name": "Canonical subject"}


@pytest.fixture
async def reader(bangumi_session):
    (user,) = await fetch(
        bangumi_session,
        'INSERT INTO "user" (password,is_superuser,first_name,last_name,is_staff,is_active,'
        "date_joined,email,is_email_verified,created_at) "
        "VALUES ('',false,'','',false,true,now(),'redirect-reader@example.test',true,now()) "
        "RETURNING id",
        {},
    )
    return user.id


async def save(session, user, entity):
    await fetch(
        session,
        "INSERT INTO user_library_entry (user_id,entity_id,status,comment,is_public,created_at,"
        "updated_at) VALUES (:user,:entity,'doing','',true,now(),now()) RETURNING id",
        {"user": user, "entity": entity},
    )


@pytest.mark.asyncio
async def test_rotating_refresh_preserves_the_old_work_and_records_the_redirect(
    bangumi_session, reader
):
    session = bangumi_session
    original = await subject_import.import_subject(session, OLD)
    await save(session, reader, original)
    (before,) = await fetch(
        session, "SELECT latest_revision_id FROM provider_record WHERE external_id='11'", {}
    )
    await fetch(
        session,
        "UPDATE provider SET storage_policy='allowed' WHERE slug='bangumi' RETURNING id",
        {},
    )

    @asynccontextmanager
    async def scope():
        yield session

    def transport(request):
        if request.url.path == "/v0/subjects/11":
            return httpx.Response(302, headers={"location": "/v0/subjects/22"})
        assert request.url.path == "/v0/subjects/22"
        return httpx.Response(200, json=TARGET)

    client = BangumiClient(transport=httpx.MockTransport(transport))
    try:
        result = await subject_refresh.refresh(session, client, limit=1, scope=scope)
    finally:
        client.close()

    assert result["redirected"] == 1
    target = await resolution.resolve(session, original)
    assert target != original
    (proof,) = await fetch(
        session,
        """
        SELECT source.latest_revision_id,source.status,target.external_id,r.status_code,
               raw.endpoint,event.method
        FROM provider_record_redirect r JOIN provider_record source ON source.id=r.source_record_id
        JOIN provider_record target ON target.id=r.target_record_id
        JOIN ingest.source_fetch raw ON raw.id=r.fetch_id
        JOIN entity_merge_event event ON event.id=r.merge_event_id
        """,
        {},
    )
    assert tuple(proof) == (
        before.latest_revision_id,
        "redirected",
        "22",
        302,
        "/v0/subjects/11",
        "source_redirect",
    )
    assert await subject_import.provide_subject(session, 11) == target
    with pytest.raises(records.RecordConflict, match="canonical redirect"):
        await subject_import.import_subject(session, OLD)
    assert (
        await subject_redirects.apply(session, ProviderRecordRedirected(11, 22, status_code=302))
        == target
    )
    (saved,) = await fetch(session, "SELECT entity_id,user_id FROM user_library_entry", {})
    assert tuple(saved) == (original, reader)
    assert not await published.has_catalogue_match(session, target)


@pytest.mark.asyncio
async def test_redirect_preserves_separate_library_entries_when_both_are_in_use(
    bangumi_session, reader
):
    session = bangumi_session
    original = await subject_import.import_subject(session, OLD)
    target = await subject_import.import_subject(session, TARGET)
    await save(session, reader, original)
    await save(session, reader, target)

    assert (
        await subject_redirects.apply(session, ProviderRecordRedirected(11, 22, status_code=302))
        is None
    )
    assert not await fetch(session, "SELECT source_record_id FROM provider_record_redirect", {})
    assert await resolution.resolve(session, original) == original
    (source,) = await fetch(
        session, "SELECT status FROM provider_record WHERE external_id='11'", {}
    )
    assert source.status == "active"
