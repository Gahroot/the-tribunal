"""Apollo prospecting stage against the real DB with a fake Apollo client."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select

from app.core.encryption import hash_value
from app.db.session import AsyncSessionLocal
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.revenue_engine.config import RevenueEngineSettings
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset
from app.services.revenue_engine.prospecting import run_icp_prospecting
from app.services.revenue_engine.suppression import suppress_email
from tests.services.revenue_engine.fakes import FakeApolloClient, apollo_person


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


def _icp(workspace_id: uuid.UUID, **kw: object) -> IdealCustomerProfile:
    d = preset(INVESTMENT_FUND_MANAGERS_KEY)
    base: dict[str, object] = {
        "workspace_id": workspace_id,
        "name": d["name"],
        "apollo_filters": d["apollo_filters"],
        "scoring_weights": d["scoring_weights"],
        "min_fit_score": d["min_fit_score"],
        "daily_prospect_cap": 10,
    }
    base.update(kw)
    return IdealCustomerProfile(**base)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prospecting_dedupes_scores_caps_and_suppresses() -> None:
    async with AsyncSessionLocal() as db:
        ws = Workspace(id=uuid.uuid4(), name="RE", slug=f"re-{uuid.uuid4().hex[:8]}")
        db.add(ws)
        await db.flush()
        icp = _icp(ws.id, daily_prospect_cap=4)
        db.add(icp)
        # A web-scraped prospect already holds person 2's email -> merge, not dup.
        existing = LeadProspect(
            workspace_id=ws.id,
            identity_kind=ProspectIdentityKind.EMAIL,
            full_name="First2 Last2",
            email="first2@fund2.com",
            email_hash=hash_value("first2@fund2.com"),
            source_type="web_people",
            status=ProspectStatus.NEW,
        )
        db.add(existing)
        await suppress_email(db, ws.id, "first3@fund3.com", reason="unsubscribe")
        await db.flush()

        people = [apollo_person(i) for i in range(1, 7)]
        people.append(
            apollo_person(
                7, title="Intern", seniority="intern", industry="retail", email_status="guessed"
            )
        )
        people[-1]["organization"]["keywords"] = []
        people[-1]["organization"]["short_description"] = "Shoes."
        client = FakeApolloClient(people)
        engine = RevenueEngineSettings(enabled=True, daily_enrich_credit_cap=100)

        outcome = await run_icp_prospecting(db, icp, client, engine)  # type: ignore[arg-type]
        assert outcome.budget == 4
        assert outcome.enriched == 4 and outcome.credits_used == 4
        assert outcome.created == 3 and outcome.merged == 1
        assert outcome.suppressed == 1
        assert icp.search_cursor["page"] == 1  # stopped mid-page

        rows = (
            (await db.execute(select(LeadProspect).where(LeadProspect.workspace_id == ws.id)))
            .scalars()
            .all()
        )
        assert len(rows) == 4  # 3 new + merged existing
        merged = next(r for r in rows if r.id == existing.id)
        assert merged.icp_id == icp.id and merged.provenance["apollo"]["person_id"] == "apollo-2"
        suppressed = next(r for r in rows if r.source_external_id == "apollo-3")
        assert suppressed.status == ProspectStatus.SUPPRESSED
        fresh = next(r for r in rows if r.source_external_id == "apollo-1")
        assert fresh.status == ProspectStatus.ENRICHED and (fresh.fit_score or 0) >= 55
        assert fresh.provenance["apollo"]["organization"]["primary_domain"] == "fund1.com"

        # Same day re-run: cap reached -> no Apollo spend at all.
        again = await run_icp_prospecting(db, icp, client, engine)  # type: ignore[arg-type]
        assert again.budget == 0 and again.created == 0
        assert len(client.enrich_calls) == 1

        events = (
            (
                await db.execute(
                    select(RevenueEngineEvent.event_type).where(
                        RevenueEngineEvent.workspace_id == ws.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert events.count("sourced") == 4 and events.count("enriched") == 4

        # Next day with a bigger cap: known people are skipped before enrichment.
        icp.daily_prospect_cap = 50
        for e in (
            await db.execute(
                select(RevenueEngineEvent).where(RevenueEngineEvent.workspace_id == ws.id)
            )
        ).scalars():
            await db.delete(e)
        await db.flush()
        third = await run_icp_prospecting(db, icp, client, engine)  # type: ignore[arg-type]
        assert third.already_known == 4
        assert third.skipped_low_fit == 1  # the intern never costs a credit
        assert third.created == 2 and third.exhausted
        enriched_ids = {d["id"] for call in client.enrich_calls for d in call}
        assert "apollo-7" not in enriched_ids
        await db.rollback()
