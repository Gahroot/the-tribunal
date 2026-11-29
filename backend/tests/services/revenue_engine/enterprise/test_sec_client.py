"""SEC EDGAR / IAPD client — all HTTP mocked with httpx.MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.revenue_engine.enterprise.sec_client import (
    SEC_USER_AGENT,
    SecClient,
    SecError,
    _RateLimiter,
    parse_form_d,
)
from tests.services.revenue_engine.enterprise.sec_fixtures import (
    FORM_D_XML,
    FTS_FORM_D,
    IAPD_FIRMS,
)


def _client(handler: object) -> SecClient:
    return SecClient(
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        limiter=_RateLimiter(0),
        backoff_seconds=0,
    )


async def test_search_form_d_sends_user_agent_and_parses() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=FTS_FORM_D)

    async with _client(handler) as sec:
        hits = await sec.search_form_d(
            '"private credit"', start_date="2024-01-01", end_date="2024-12-31"
        )
    assert (
        seen[0].headers["user-agent"]
        == SEC_USER_AGENT
        == ("Black Mountain nolan@blackmountain.solutions")
    )
    assert seen[0].url.host == "efts.sec.gov"
    assert seen[0].url.params["forms"] == "D"
    assert seen[0].url.params["dateRange"] == "custom"
    assert [h.cik for h in hits] == ["0002022625", "0001936785"]
    assert hits[0].name == "Nuveen Churchill Private Credit Fund"
    assert hits[1].related_ciks == ["0001936783"]
    assert hits[1].filing_url.endswith("/1936785/000193678523000001/")


async def test_iapd_search_parses_crd_and_address() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.adviserinfo.sec.gov"
        return httpx.Response(200, json=IAPD_FIRMS)

    async with _client(handler) as sec:
        firms = await sec.search_advisers("Derby Lane")
    assert firms[0].crd == "334739"
    assert firms[0].address["city"] == "NEW YORK"
    assert firms[0].relying_adviser_count == 1
    assert firms[0].source_url == "https://adviserinfo.sec.gov/firm/summary/334739"


async def test_form_d_fetch_and_parse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/Archives/edgar/data/2022625/000202262524000001/primary_doc.xml"
        return httpx.Response(200, content=FORM_D_XML)

    async with _client(handler) as sec:
        data = await sec.form_d("0002022625", "0002022625-24-000001")
    assert data["issuer_name"] == "Nuveen Churchill Private Credit Fund"
    assert data["total_amount_sold"] == 210_000_000
    assert data["total_offering_amount"] is None  # "Indefinite"
    assert data["related_persons"][0]["name"] == "Kenneth Kencel"
    assert "Director" in data["related_persons"][0]["relationships"]
    assert data["source_url"].startswith("https://www.sec.gov/Archives/")


def test_form_d_refuses_entities() -> None:
    evil = (
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
        b"<edgarSubmission>&a;</edgarSubmission>"
    )
    with pytest.raises(SecError):
        parse_form_d(evil)
    with pytest.raises(SecError):
        parse_form_d(b"<not xml")


async def test_submissions_retries_on_429_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429)
        assert request.url.path == "/submissions/CIK0001404912.json"
        return httpx.Response(200, content=json.dumps({"name": "KKR & Co. Inc."}).encode())

    async with _client(handler) as sec:
        data = await sec.submissions("1404912")
    assert data["name"] == "KKR & Co. Inc." and calls["n"] == 3


async def test_errors_surface_as_sec_error() -> None:
    async with _client(lambda r: httpx.Response(404)) as sec:
        with pytest.raises(SecError):
            await sec.submissions("1404912")
    async with _client(lambda r: httpx.Response(503)) as sec:
        with pytest.raises(SecError):
            await sec.submissions("1404912")
    async with _client(lambda r: httpx.Response(200, content=b"nope")) as sec:
        with pytest.raises(SecError):
            await sec.search_form_d("x")
    async with _client(lambda r: httpx.Response(200)) as sec:
        with pytest.raises(SecError):
            await sec.submissions("abc")


async def test_rate_limiter_spaces_requests() -> None:
    import time

    limiter = _RateLimiter(0.05)
    start = time.monotonic()
    for _ in range(3):
        await limiter.wait()
    assert time.monotonic() - start >= 0.09
