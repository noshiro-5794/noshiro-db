"""The AniList client against a mock transport.

The interesting part is not HTTP status: GraphQL answers 200 with an ``errors`` array, so
the retry decisions live in the body.
"""

from __future__ import annotations

import httpx
import pytest

from api.integrations.providers.anilist import AniListClient
from api.integrations.providers.errors import ProviderError


def anilist(handler, slept: list[float] | None = None) -> AniListClient:
    return AniListClient(
        transport=httpx.MockTransport(handler),
        sleep=(slept.append if slept is not None else (lambda _s: None)),
    )


def test_media_is_returned_from_the_data_envelope() -> None:
    client = anilist(lambda request: httpx.Response(200, json={"data": {"Media": {"id": 1}}}))
    assert client.fetch_media(1)["id"] == 1


def test_a_null_media_is_a_terminal_not_found() -> None:
    client = anilist(lambda request: httpx.Response(200, json={"data": {"Media": None}}))
    with pytest.raises(ProviderError) as caught:
        client.fetch_media(1)
    assert caught.value.is_not_found
    assert not caught.value.retryable


def test_rate_limited_is_retried_and_can_succeed() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "data": None,
                    "errors": [{"message": "slow down", "extensions": {"code": "RATE_LIMITED"}}],
                },
            )
        return httpx.Response(200, json={"data": {"Media": {"id": 7}}})

    slept: list[float] = []
    assert anilist(handler, slept).fetch_media(7)["id"] == 7
    assert slept == [5.0]


@pytest.mark.parametrize("http_status", [200, 429])
def test_rate_limit_hint_is_returned_without_an_early_retry(http_status) -> None:
    requests = []
    slept = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            http_status,
            headers={"Retry-After": "120"},
            json={"data": None, "errors": [{"message": "Too many requests", "status": 429}]},
        )

    with pytest.raises(ProviderError) as caught:
        anilist(handler, slept).fetch_media(1)
    assert caught.value.status_code == 429
    assert caught.value.retry_after == 120
    assert len(requests) == 1
    assert not slept


def test_a_maintenance_message_is_not_retried() -> None:
    client = anilist(
        lambda request: httpx.Response(
            200,
            json={"data": None, "errors": [{"message": "Service temporarily disabled"}]},
        )
    )
    with pytest.raises(ProviderError) as caught:
        client.fetch_media(1)
    assert caught.value.status_code == 403
    assert caught.value.retry_after == 900
    assert caught.value.error_code == "provider_maintenance"


def test_an_unknown_graphql_error_is_terminal() -> None:
    client = anilist(
        lambda request: httpx.Response(
            200, json={"data": None, "errors": [{"message": "bad query"}]}
        )
    )
    with pytest.raises(ProviderError, match="bad query"):
        client.fetch_media(1)


def test_a_missing_data_envelope_is_rejected() -> None:
    client = anilist(lambda request: httpx.Response(200, json={"errors": []}))
    with pytest.raises(ProviderError, match="invalid GraphQL response"):
        client.fetch_media(1)


def test_http_500_is_retried_a_bounded_number_of_times() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="down")

    with pytest.raises(ProviderError):
        anilist(handler).fetch_media(1)
    assert calls["n"] == 3


def test_a_forbidden_storage_policy_blocks_the_request() -> None:
    client = anilist(lambda request: httpx.Response(200, json={"data": {}}))
    client.forbid_storage()
    with pytest.raises(ProviderError, match="forbids"):
        client.fetch_media(1)


def test_media_fetch_collects_all_character_staff_and_airing_pages():
    import json

    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            media = {
                "id": 1,
                **{
                    key: {"pageInfo": {"hasNextPage": True}, field: [{"id": 1}]}
                    for key, field in (
                        ("characters", "edges"),
                        ("staff", "edges"),
                        ("airingSchedule", "nodes"),
                    )
                },
            }
        else:
            key = next(
                key
                for key in ("characters", "staff", "airingSchedule")
                if f"{key}(" in body["query"]
            )
            field = "nodes" if key == "airingSchedule" else "edges"
            media = {"id": 1, key: {"pageInfo": {"hasNextPage": False}, field: [{"id": 2}]}}
        return httpx.Response(200, json={"data": {"Media": media}})

    client = anilist(handler)
    try:
        media = client.fetch_media(1)
    finally:
        client.close()
    assert len(requests) == 4
    for key, field in (("characters", "edges"), ("staff", "edges"), ("airingSchedule", "nodes")):
        assert media[key][field] == [{"id": 1}, {"id": 2}]
        assert media[key]["pageInfo"] == {"hasNextPage": False}
    assert [body["variables"] for body in requests[1:]] == [
        {"id": 1, "page": 2, "perPage": 25},
        {"id": 1, "page": 2, "perPage": 25},
        {"id": 1, "page": 2, "perPage": 50},
    ]


def test_empty_nonterminal_character_page_fails_instead_of_looping():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "Media": {
                        "id": 1,
                        "characters": {
                            "pageInfo": {"hasNextPage": True},
                            "edges": [{"id": 1}] if len(calls) == 1 else [],
                        },
                    }
                }
            },
        )

    client = anilist(handler)
    try:
        with pytest.raises(ProviderError, match="empty nonterminal"):
            client.fetch_media(1)
    finally:
        client.close()
    assert len(calls) == 2


def test_quarter_fetch_combines_pages_without_losing_shorter_connections():
    import json

    bodies = []
    pages = (
        {"characters": (1, True), "staff": (1, True), "airingSchedule": (1, True)},
        {"characters": (2, False), "staff": (2, True), "airingSchedule": (2, False)},
        {"staff": (3, False)},
    )

    def handler(request):
        page = pages[len(bodies)]
        body = json.loads(request.content)
        bodies.append(body)
        media = {"id": 1}
        for key, (number, has_next) in page.items():
            assert f"{key}(" in body["query"]
            items_key = "nodes" if key == "airingSchedule" else "edges"
            media[key] = {"pageInfo": {"hasNextPage": has_next}, items_key: [{"id": number}]}
        return httpx.Response(200, json={"data": {"Media": media}})

    client = anilist(handler)
    try:
        media = client.fetch_media(1, combine_connections=True)
    finally:
        client.close()
    assert [body["variables"] for body in bodies] == [
        {"id": 1},
        {"id": 1, "page": 2},
        {"id": 1, "page": 3},
    ]
    assert "characters(" not in bodies[-1]["query"]
    assert "airingSchedule(" not in bodies[-1]["query"]
    assert [edge["id"] for edge in media["characters"]["edges"]] == [1, 2]
    assert [edge["id"] for edge in media["staff"]["edges"]] == [1, 2, 3]
    assert [node["id"] for node in media["airingSchedule"]["nodes"]] == [1, 2]


def test_quarter_fetch_reuses_only_current_people_and_refreshes_airing_pages():
    import json

    requests = []

    def page(identifiers, more, field="edges"):
        return {field: [{"id": value} for value in identifiers], "pageInfo": {"hasNextPage": more}}

    saved = {
        "id": 1,
        "updatedAt": 42,
        "characters": page([1, 2], False),
        "staff": page([3, 4], False),
        "airingSchedule": page([7, 8], False, field="nodes"),
    }

    def handler(request):
        query = json.loads(request.content)["query"]
        requests.append(query)
        media = {"id": 1, "updatedAt": 42}
        if len(requests) == 1:
            media.update(
                description="Fresh metadata",
                characters=page([1], True),
                staff=page([5], True),
                airingSchedule=page([7], True, field="nodes"),
            )
        else:
            assert "characters(" not in query
            assert "staff(" in query and "airingSchedule(" in query
            media.update(staff=page([6], False), airingSchedule=page([9], False, field="nodes"))
        return httpx.Response(200, json={"data": {"Media": media}})

    client = anilist(handler)
    try:
        actual = client.fetch_media(1, combine_connections=True, prior=saved)
    finally:
        client.close()
    assert len(requests) == 2
    assert actual["characters"] == saved["characters"]
    assert actual["staff"] == page([5, 6], False)
    assert actual["airingSchedule"] == page([7, 9], False, field="nodes")
    assert actual["description"] == "Fresh metadata"


@pytest.mark.parametrize("mode", ["airing", "season"])
def test_season_pages_use_bounded_pagination_and_validate_page(mode):
    import json

    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"Page": {"media": []}}})

    client = anilist(handler)
    try:
        if mode == "airing":
            result = client.fetch_airing_page(cursor="2", page_size=500)
        else:
            result = client.fetch_season_page(
                season="fall", season_year=2026, cursor="2", page_size=500
            )
        assert result == {"media": []}
        assert sent[0]["variables"]["page"] == 2
        assert sent[0]["variables"]["perPage"] == 50
        if mode == "season":
            assert sent[0]["variables"]["season"] == "FALL"
            assert sent[0]["variables"]["seasonYear"] == 2026
    finally:
        client.close()
    invalid = anilist(lambda request: httpx.Response(200, json={"data": {"Page": None}}))
    try:
        with pytest.raises(ProviderError, match="invalid"):
            invalid.fetch_airing_page()
    finally:
        invalid.close()
