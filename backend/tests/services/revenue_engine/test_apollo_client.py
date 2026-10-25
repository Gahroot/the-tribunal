"""ApolloClient request/response handling against a mocked transport."""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.revenue_engine.apollo_client import (
    ApolloAuthError,
    ApolloClient,
    ApolloNotConfiguredError,
    ApolloRateLimitError,
    clean_search_filters,
)


def _client(handler) -> ApolloClient:  # type: ignore[no-untyped-def]
    return ApolloClient(
        "secret-key", http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


@pytest.mark.asyncio
async def test_search_people_sends_key_header_and_filters() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "people": [{"id": "p1", "first_name": "Ann"}],
                "pagination": {"page": 2, "per_page": 50, "total_entries": 120, "total_pages": 3},
            },
        )

    client = _client(handler)
    page = await client.search_people(
        {"person_titles": ["Fund Manager"], "bogus": 1, "q_keywords": ""}, page=2, per_page=50
    )
    assert seen["path"] == "/api/v1/mixed_people/api_search"
    assert seen["key"] == "secret-key"
    assert seen["body"] == {"person_titles": ["Fund Manager"], "page": 2, "per_page": 50}
    assert page.total_pages == 3 and not page.exhausted
    assert "secret-key" not in repr(client)


@pytest.mark.asyncio
async def test_bulk_enrich_parses_matches_and_credits() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/people/bulk_match"
        assert request.url.params["reveal_personal_emails"] == "false"
        details = json.loads(request.content)["details"]
        return httpx.Response(
            200,
            json={
                "matches": [{"id": d["id"], "email": "a@b.com"} for d in details],
                "credits_consumed": len(details),
            },
        )

    result = await _client(handler).bulk_enrich_people([{"id": "1"}, {"id": "2"}])
    assert [m["id"] for m in result.matches] == ["1", "2"]
    assert result.credits_consumed == 2
    with pytest.raises(ValueError):
        await _client(handler).bulk_enrich_people([{"id": str(i)} for i in range(11)])


@pytest.mark.asyncio
async def test_errors_are_typed() -> None:
    def limited(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "7"}, json={"error": "slow down"})

    def denied(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": "api access requires a paid plan"})

    with pytest.raises(ApolloRateLimitError) as rl:
        await _client(limited).search_people({})
    assert rl.value.retry_after == 7.0
    with pytest.raises(ApolloAuthError, match="paid plan"):
        await _client(denied).usage_stats()
    with pytest.raises(ApolloNotConfiguredError):
        ApolloClient("  ")


def test_clean_search_filters_drops_unknown_and_empty() -> None:
    assert clean_search_filters({"person_titles": [], "q_keywords": "cio", "x": 1}) == {
        "q_keywords": "cio"
    }
