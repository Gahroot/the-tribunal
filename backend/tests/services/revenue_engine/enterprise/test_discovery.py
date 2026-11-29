"""Account discovery: dedupe, exclusion, evidence and workspace isolation (real DB)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.db.session import AsyncSessionLocal
from app.models.enterprise_acquisition import EnterpriseAccount, EnterpriseEvidence
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.revenue_engine.enterprise.discovery import (
    AccountCandidate,
    EvidenceInput,
    attach_iapd,
    classify_segment,
    discover_from_sec,
    import_accounts,
    upsert_account,
)
from app.services.revenue_engine.enterprise.sec_client import SecClient, _RateLimiter
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from tests.services.revenue_engine.enterprise.sec_fixtures import (
    FORM_D_XML,
    FTS_FORM_D,
    IAPD_FIRMS,
)

CFG = EnterpriseAcquisitionSettings()
PILOT_ROWS = [
    {
        "rank": 2,
        "id": "derby-lane-partners",
        "name": "Derby Lane Partners",
        "website": "https://derbylanepartners.com",
        "cik": ["0002075948"],
        "crd": 334739,
        "segment": "Private credit manager (asset-based lending)",
        "likely_operational_pain": "Manual borrowing-base reporting. [hypothesis]",
        "value_range": {"engagement_usd_low": 50000, "engagement_usd_high": 90000},
        "excluded_reason": None,
        "evidence": [
            {
                "claim": "Filed Form D for Fund I",
                "source_url": "https://www.sec.gov/x",
                "retrieved_at": "2026-11-27",
                "confidence": "high",
                "kind": "verified_fact",
            },
            {
                "claim": "Small team likely runs reporting in Excel",
                "retrieved_at": "2026-11-27",
                "confidence": "low",
                "kind": "hypothesis",
            },
        ],
    },
    {"rank": 9, "name": "Excluded Co", "website": "excluded.example", "excluded_reason": "NDA"},
]


async def _count(model: type, ws: uuid.UUID) -> int:
    async with AsyncSessionLocal() as db:
        return int(
            (
                await db.execute(
                    select(func.count()).select_from(model).where(model.workspace_id == ws)
                )  # type: ignore[attr-defined]
            ).scalar_one()
        )


def test_classify_segment() -> None:
    assert classify_segment("CRE bridge lender") == "cre"
    assert classify_segment("Direct lending fund") == "private_credit"
    assert classify_segment("Acme Buyout Fund") == "private_equity"
    assert classify_segment("Acme") == "other"


@pytest.mark.integration
async def test_import_dedupes_and_is_idempotent(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, _b = two_workspaces
    async with AsyncSessionLocal() as db:
        first = await import_accounts(db, a, PILOT_ROWS, CFG)
    assert [r.created for r in first] == [True, True]
    acct = first[0].account
    assert acct.domain == "derbylanepartners.com" and acct.cik == "0002075948"
    assert acct.crd == "334739" and acct.segment == "private_credit"
    assert first[1].account.status == "excluded" and first[1].account.is_restricted
    async with AsyncSessionLocal() as db:
        again = await import_accounts(db, a, PILOT_ROWS, CFG)
    assert [r.created for r in again] == [False, False]
    assert again[0].evidence_added == 0
    assert await _count(EnterpriseAccount, a) == 2
    # 2 pilot evidence rows + the operational-pain hypothesis
    assert await _count(EnterpriseEvidence, a) == 3
    async with AsyncSessionLocal() as db:
        kinds = (
            (
                await db.execute(
                    select(EnterpriseEvidence.kind).where(EnterpriseEvidence.workspace_id == a)
                )
            )
            .scalars()
            .all()
        )
        events = (
            (
                await db.execute(
                    select(RevenueEngineEvent.event_type).where(
                        RevenueEngineEvent.workspace_id == a
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted(kinds) == ["hypothesis", "hypothesis", "verified_fact"]
    assert events.count("ea_discovered") == 2


@pytest.mark.integration
async def test_dedupe_by_each_identifier(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _b = two_workspaces
    async with AsyncSessionLocal() as db:
        base = await upsert_account(
            db, a, AccountCandidate(name="Caro Investors LLC", source="t", ciks=["2081500"]), CFG
        )
        by_cik = await upsert_account(
            db,
            a,
            AccountCandidate(
                name="Caro Real Estate Debt Fund I, L.P.",
                source="t",
                ciks=["2081500"],
                website_url="https://www.caroinvestors.com",
            ),
            CFG,
        )
        by_domain = await upsert_account(
            db, a, AccountCandidate(name="Something", source="t", domain="caroinvestors.com"), CFG
        )
        by_crd_new = await upsert_account(
            db, a, AccountCandidate(name="Caro Investors", source="t", crd="332085"), CFG
        )
        by_family = await upsert_account(
            db, a, AccountCandidate(name="Caro Investors Parallel Fund II, LP", source="t"), CFG
        )
        await db.commit()
    assert base.created
    assert (by_cik.created, by_cik.matched_by) == (False, "cik")
    assert by_cik.account.domain == "caroinvestors.com"
    assert (by_domain.created, by_domain.matched_by) == (False, "domain")
    assert (by_crd_new.created, by_crd_new.matched_by) == (False, "family_key")
    assert by_crd_new.account.crd == "332085"
    assert (by_family.created, by_family.matched_by) == (False, "family_key")
    assert await _count(EnterpriseAccount, a) == 1


@pytest.mark.integration
async def test_identifier_conflict_not_copied(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _b = two_workspaces
    async with AsyncSessionLocal() as db:
        one = await upsert_account(
            db, a, AccountCandidate(name="Alpha", source="t", domain="alpha.com"), CFG
        )
        two = await upsert_account(
            db, a, AccountCandidate(name="Beta", source="t", ciks=["1111"]), CFG
        )
        # Beta's CIK matches first -> merge into Beta; alpha.com is owned by Alpha so not copied.
        merged = await upsert_account(
            db, a, AccountCandidate(name="Gamma", source="t", ciks=["1111"], domain="beta.com"), CFG
        )
        await db.commit()
    assert merged.account.id == two.account.id
    assert merged.account.domain == "beta.com"
    assert one.account.domain == "alpha.com"


@pytest.mark.integration
async def test_settings_exclusions(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _b = two_workspaces
    cfg = EnterpriseAcquisitionSettings(
        current_client_domains=["client.com"],
        restricted_domains=["restricted.com"],
        suppressed_domains=["suppressed.com"],
    )
    async with AsyncSessionLocal() as db:
        client = await upsert_account(
            db, a, AccountCandidate(name="C", source="t", domain="ops.client.com"), cfg
        )  # noqa: E501
        restricted = await upsert_account(
            db, a, AccountCandidate(name="R", source="t", domain="restricted.com"), cfg
        )  # noqa: E501
        suppressed = await upsert_account(
            db, a, AccountCandidate(name="S", source="t", domain="suppressed.com"), cfg
        )  # noqa: E501
        ok = await upsert_account(
            db, a, AccountCandidate(name="OK", source="t", domain="ok.com"), cfg
        )
        await db.commit()
    assert client.account.is_current_client and client.account.status == "excluded"
    assert restricted.account.is_restricted and restricted.account.excluded
    assert suppressed.account.is_suppressed and suppressed.account.excluded
    assert "current client" in (client.account.exclusion_reason or "")
    assert not ok.account.excluded and ok.account.status == "discovered"


@pytest.mark.integration
async def test_cross_workspace_isolation(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_workspaces
    cand = lambda: AccountCandidate(  # noqa: E731
        name="Shared Capital",
        source="t",
        domain="shared.com",
        ciks=["42"],
        evidence=[EvidenceInput(claim="fact", source_url="https://x")],
    )
    async with AsyncSessionLocal() as db:
        ra = await upsert_account(db, a, cand(), CFG)
        rb = await upsert_account(db, b, cand(), CFG)
        await db.commit()
    assert ra.created and rb.created and ra.account.id != rb.account.id
    assert await _count(EnterpriseAccount, a) == 1 == await _count(EnterpriseAccount, b)
    assert await _count(EnterpriseEvidence, b) == 1


@pytest.mark.integration
async def test_discover_from_sec_mocked(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _b = two_workspaces

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "efts.sec.gov":
            return httpx.Response(200, json=FTS_FORM_D)
        if request.url.host == "api.adviserinfo.sec.gov":
            return httpx.Response(200, json=IAPD_FIRMS)
        if request.url.path.endswith("primary_doc.xml"):
            if "2022625" in request.url.path:
                return httpx.Response(200, content=FORM_D_XML)
            return httpx.Response(404)
        return httpx.Response(500)

    sec = SecClient(
        transport=httpx.MockTransport(handler), limiter=_RateLimiter(0), backoff_seconds=0
    )
    async with sec, AsyncSessionLocal() as db:
        results = await discover_from_sec(db, a, CFG, sec, queries=['"private credit"', "credit"])
        # second query returns the same hits -> deduped by CIK, no new accounts
        assert len(results) == 2
        nuveen, pine = results[0].account, results[1].account
        assert nuveen.segment == "private_credit"
        assert nuveen.profile["form_d"]["total_amount_sold"] == 210_000_000
        assert "0001936783" in pine.profile["ciks"]
        again = await discover_from_sec(db, a, CFG, sec, queries=["credit"])
        assert [r.created for r in again] == [False, False]
        # IAPD: no family match for Nuveen -> nothing merged
        assert await attach_iapd(db, a, CFG, sec, nuveen) is None
    assert await _count(EnterpriseAccount, a) == 2
    async with AsyncSessionLocal() as db:
        claims = (
            (
                await db.execute(
                    select(EnterpriseEvidence.claim).where(
                        EnterpriseEvidence.account_id == nuveen.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert any("Kenneth Kencel" in c for c in claims)
    assert any("not a software budget" in c for c in claims)


def test_real_pilot_file_shape_maps() -> None:
    path = Path.home() / ".ezcoder/goals/acquire-clients/pilot/pilot_accounts.json"
    if not path.exists():
        pytest.skip("pilot file not present")
    from app.services.revenue_engine.enterprise.discovery import candidate_from_import

    rows = json.loads(path.read_text())
    cands = [candidate_from_import(r) for r in rows]
    assert all(c.name for c in cands)
    assert all(
        e.kind in {"verified_fact", "industry_assumption", "hypothesis"}
        for c in cands
        for e in c.evidence
    )
