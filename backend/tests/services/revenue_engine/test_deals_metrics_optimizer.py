"""Stages 5+6: deals, metrics, optimizer and their API (real DB, no network/LLM)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.models.contact import Contact
from app.models.human_nudge import HumanNudge
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.models.opportunity import Opportunity
from app.models.pending_action import PendingAction
from app.models.pipeline import Pipeline
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.approval.approval_gate_service import approval_gate_service
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine import deal_handlers, deals, optimizer
from app.services.revenue_engine.config import (
    ACTION_APPLY_OPTIMIZATION,
    ACTION_DEAL_NEXT_STEP,
    ACTION_SEND_PROPOSAL,
    RevenueEngineSettings,
)
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset
from app.services.revenue_engine.metrics import compute_metrics
from app.services.revenue_engine.optimizer_handlers import ApplyOptimizationHandler

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


class FakeEmailProvider:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_email(
        self, params: dict[str, Any], *, idempotency_key: uuid.UUID | None = None
    ) -> dict[str, Any]:
        self.sent.append(params)
        return {"id": f"msg-{len(self.sent)}"}


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture
def fake_email(monkeypatch: pytest.MonkeyPatch) -> FakeEmailProvider:
    provider = FakeEmailProvider()
    monkeypatch.setattr(
        deal_handlers,
        "build_delivery_service",
        lambda: OutboundDeliveryService(email_provider=provider),
    )
    return provider


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.ai.openai_credentials.is_openai_configured", lambda: False)


@pytest.fixture
async def workspaces() -> AsyncIterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created
    async with AsyncSessionLocal() as db:
        for ws_id in created:
            await db.execute(
                delete(RevenueEngineEvent).where(RevenueEngineEvent.workspace_id == ws_id)
            )
            await db.execute(delete(Workspace).where(Workspace.id == ws_id))
        await db.commit()


async def _workspace(
    db: AsyncSession, created: list[uuid.UUID], engine: RevenueEngineSettings | None = None
) -> Workspace:
    ws = Workspace(
        id=uuid.uuid4(),
        name="RE deals",
        slug=f"re-d-{uuid.uuid4().hex[:8]}",
        settings={"revenue_engine": (engine or RevenueEngineSettings(enabled=True)).model_dump()},
    )
    db.add(ws)
    created.append(ws.id)
    await db.flush()
    return ws


async def _deal(
    db: AsyncSession,
    ws: Workspace,
    *,
    amount: float = 5000,
    idle_days: int = 10,
    email: str | None = "lp@fund.com",
    source: str = "revenue_engine",
    status: str = "open",
    probability: int = 20,
) -> Opportunity:
    pipeline = Pipeline(workspace_id=ws.id, name="Sales")
    db.add(pipeline)
    contact = Contact(
        workspace_id=ws.id,
        first_name="Lena",
        last_name="Park",
        email=email,
        company_name="Park Capital",
    )
    db.add(contact)
    await db.flush()
    past = NOW - timedelta(days=idle_days)
    opp = Opportunity(
        workspace_id=ws.id,
        pipeline_id=pipeline.id,
        primary_contact_id=contact.id,
        name="Park Capital engagement",
        amount=amount,
        source=source,
        status=status,
        probability=probability,
        created_at=past,
        updated_at=past,
        stage_changed_at=past,
    )
    db.add(opp)
    await db.flush()
    return opp


async def _events(db: AsyncSession, ws_id: uuid.UUID, opp: Opportunity, kind: str) -> list[Any]:
    rows = await db.execute(
        select(RevenueEngineEvent).where(
            RevenueEngineEvent.workspace_id == ws_id,
            RevenueEngineEvent.opportunity_id == opp.id,
            RevenueEngineEvent.event_type == kind,
        )
    )
    return list(rows.scalars().all())


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@pytest.mark.integration
async def test_metrics_math_on_seeded_ledger(workspaces: list[uuid.UUID]) -> None:  # noqa: PLR0915
    async with AsyncSessionLocal() as db:
        ws = await _workspace(db, workspaces)
        icp_a = IdealCustomerProfile(workspace_id=ws.id, name="A")
        icp_b = IdealCustomerProfile(workspace_id=ws.id, name="B")
        db.add_all([icp_a, icp_b])
        await db.flush()

        empty = await compute_metrics(db, ws.id, days=7, now=NOW)
        assert empty["rates"]["reply_rate"] is None
        assert empty["cost_per_meeting_cents"] is None and empty["roi"] is None
        assert empty["acquisition_cost_cents"] is None
        assert len(empty["timeseries"]) == 7

        seq = None
        day1, day2 = NOW - timedelta(days=2), NOW - timedelta(days=1)

        def ev(kind: str, at: datetime, icp: IdealCustomerProfile = icp_a, **kw: Any) -> None:
            record_event(
                db, workspace_id=ws.id, event_type=kind, icp_id=icp.id, occurred_at=at, **kw
            )

        prospects = [uuid.uuid4() for _ in range(10)]
        for p in prospects:
            db.add(
                LeadProspect(
                    id=p,
                    workspace_id=ws.id,
                    identity_kind=ProspectIdentityKind.EMAIL,
                    status=ProspectStatus.CONTACTED,
                )
            )
        await db.flush()
        for p in prospects:
            ev("sourced", day1, prospect_id=p, cost_cents=10)
            ev("email_sent", day1, prospect_id=p, step_index=0, sequence_id=seq)
        for p in prospects[:4]:
            ev(
                "reply_received",
                day2,
                prospect_id=p,
                payload={"classification": "interested" if p in prospects[:2] else "not_now"},
            )
        ev("meeting_booked", day2, prospect_id=prospects[0])
        ev("opportunity_created", day2, prospect_id=prospects[0], amount=1000)
        ev("deal_won", day2, prospect_id=prospects[0], amount=2000)
        ev("deal_lost", day2, prospect_id=prospects[1])
        ev("sourced", day2, icp=icp_b, cost_cents=50)
        ev("sourced", NOW - timedelta(days=40), cost_cents=999)  # outside window
        await db.flush()

        m = await compute_metrics(db, ws.id, days=7, now=NOW)
        f = m["funnel"]
        assert f["sourced"] == 11 and f["emails_sent"] == 10 and f["replies"] == 4
        assert f["positive_replies"] == 2 and f["meetings_booked"] == 1
        assert m["rates"]["reply_rate"] == 0.4
        assert m["rates"]["positive_reply_rate"] == 0.5
        assert m["rates"]["meeting_rate"] == 0.5
        assert m["rates"]["win_rate"] == 0.5
        assert m["total_cost_cents"] == 150
        assert m["closed_revenue"] == 2000
        assert m["cost_per_meeting_cents"] == 150
        assert m["acquisition_cost_cents"] == 150
        assert m["roi"] == round((200000 - 150) / 150, 4)
        assert {r["name"]: r["sourced"] for r in m["by_icp"]} == {"A": 10, "B": 1}
        step0 = next(r for r in m["by_step"] if r["step_index"] == 0)
        assert step0["sent"] == 10 and step0["replies"] == 4 and step0["reply_rate"] == 0.4
        by_day = {p["date"]: p for p in m["timeseries"]}
        assert by_day[day1.date()]["emails_sent"] == 10
        assert by_day[day2.date()]["replies"] == 4

        only_b = await compute_metrics(db, ws.id, days=7, icp_id=icp_b.id, now=NOW)
        assert only_b["funnel"]["sourced"] == 1 and only_b["total_cost_cents"] == 50
        assert only_b["rates"]["reply_rate"] is None
        assert [r["name"] for r in only_b["by_icp"]] == ["B"]
        await db.rollback()


# ---------------------------------------------------------------------------
# Deals
# ---------------------------------------------------------------------------


@pytest.mark.integration
async def test_stall_detected_once_per_episode_and_next_step_parked(
    workspaces: list[uuid.UUID],
) -> None:
    async with AsyncSessionLocal() as db:
        engine = RevenueEngineSettings(enabled=True, stall_after_days=7)
        ws = await _workspace(db, workspaces, engine)
        opp = await _deal(db, ws, idle_days=10)
        fresh = await _deal(db, ws, idle_days=1)
        await db.commit()

        state = await deals.process_deal(db, opp, engine, now=NOW)
        assert state.stalled and state.health == "stalled"
        again = await deals.process_deal(db, opp, engine, now=NOW + timedelta(hours=2))
        assert again.stalled
        assert not (await deals.process_deal(db, fresh, engine, now=NOW)).stalled
        await db.commit()

        assert len(await _events(db, ws.id, opp, "deal_stalled")) == 1
        recs = await _events(db, ws.id, opp, "next_action_recommended")
        assert len(recs) == 1
        actions = (
            (
                await db.execute(
                    select(PendingAction).where(
                        PendingAction.workspace_id == ws.id,
                        PendingAction.action_type == ACTION_DEAL_NEXT_STEP,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(actions) == 1 and actions[0].status == "pending"  # approval mode
        assert actions[0].action_payload["draft"]["channel"] == "email"
        assert recs[0].pending_action_id == actions[0].id
        assert await _events(db, ws.id, fresh, "deal_stalled") == []


@pytest.mark.integration
async def test_next_step_autonomous_sends_but_high_value_forced_to_human(
    workspaces: list[uuid.UUID], fake_email: FakeEmailProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Foundation bug: "revenue_engine_autonomy" (23) overflows review_channel VARCHAR(20).
    from app.services.revenue_engine import approvals

    monkeypatch.setattr(approvals, "AUTONOMY_REVIEW_CHANNEL", "re_autonomy")
    async with AsyncSessionLocal() as db:
        engine = RevenueEngineSettings(
            enabled=True,
            outreach_mode="autonomous",
            validated=True,
            high_value_deal_threshold=25000,
            sender={"from_email": "deals@tribunal.test", "from_name": "Deals"},
        )
        ws = await _workspace(db, workspaces, engine)
        small = await _deal(db, ws, amount=5000)
        big = await _deal(db, ws, amount=50000)
        no_email = await _deal(db, ws, amount=1000, email=None)
        await db.commit()

        s_small = await deals.evaluate_deal(db, small, engine, now=NOW)
        decision, action = await deals.recommend_next_action(db, s_small, engine)
        assert decision == "executed" and action.status == "executed"
        assert len(fake_email.sent) == 1 and fake_email.sent[0]["to"] == ["lp@fund.com"]

        s_big = await deals.evaluate_deal(db, big, engine, now=NOW)
        decision, action = await deals.recommend_next_action(db, s_big, engine)
        assert decision == "pending" and action.status == "pending"
        assert len(fake_email.sent) == 1

        s_none = await deals.evaluate_deal(db, no_email, engine, now=NOW)
        decision, action = await deals.recommend_next_action(db, s_none, engine)
        assert decision == "executed"
        nudges = (
            (await db.execute(select(HumanNudge).where(HumanNudge.workspace_id == ws.id)))
            .scalars()
            .all()
        )
        assert len(nudges) == 1 and nudges[0].contact_id == no_email.primary_contact_id


@pytest.mark.integration
async def test_proposal_always_gated_and_handler_sends(
    workspaces: list[uuid.UUID], fake_email: FakeEmailProvider
) -> None:
    async with AsyncSessionLocal() as db:
        engine = RevenueEngineSettings(enabled=True, outreach_mode="autonomous", validated=True)
        ws = await _workspace(db, workspaces, engine)
        opp = await _deal(db, ws, amount=100)
        await db.commit()

        action, proposal = await deals.draft_proposal(db, opp, engine)
        await db.commit()
        assert action.status == "pending" and action.action_type == ACTION_SEND_PROPOSAL
        assert proposal["price"] == 100 and proposal["sections"] and proposal["terms"]
        assert fake_email.sent == []
        assert len(await _events(db, ws.id, opp, "proposal_drafted")) == 1
        item = await deals.deal_item(db, await deals.evaluate_deal(db, opp, engine, now=NOW))
        assert item["proposal_status"] == "pending_approval"

        action.status = "approved"
        result = await approval_gate_service.execute_approved_action(db, action)
        assert result["status"] == "sent", result
        assert len(fake_email.sent) == 1
        assert fake_email.sent[0]["subject"] == proposal["title"]
        sent = await _events(db, ws.id, opp, "proposal_sent")
        assert len(sent) == 1 and sent[0].pending_action_id == action.id
        item = await deals.deal_item(db, await deals.evaluate_deal(db, opp, engine, now=NOW))
        assert item["proposal_status"] == "sent"


@pytest.mark.integration
async def test_won_lost_recorded_idempotently(workspaces: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        ws = await _workspace(db, workspaces)
        won = await _deal(db, ws, amount=7000, status="won")
        lost = await _deal(db, ws, amount=3000, status="lost")
        await _deal(db, ws, amount=999, status="won", source="manual")  # out of scope
        await db.commit()
        assert await deals.sync_closed_deals(db, ws.id) == 2
        assert await deals.sync_closed_deals(db, ws.id) == 0
        await db.commit()
        won_ev = await _events(db, ws.id, won, "deal_won")
        assert len(won_ev) == 1 and float(won_ev[0].amount) == 7000
        assert len(await _events(db, ws.id, lost, "deal_lost")) == 1


# ---------------------------------------------------------------------------
# Optimizer
# ---------------------------------------------------------------------------


def _icp_model(ws_id: uuid.UUID) -> IdealCustomerProfile:
    d = preset(INVESTMENT_FUND_MANAGERS_KEY)
    return IdealCustomerProfile(
        workspace_id=ws_id,
        name=d["name"],
        apollo_filters=d["apollo_filters"],
        scoring_weights=d["scoring_weights"],
        min_fit_score=55,
        daily_prospect_cap=25,
    )


async def _seed_outcomes(
    db: AsyncSession, ws: Workspace, icp: IdealCustomerProfile, groups: list[tuple[str, int, int]]
) -> None:
    """groups: (seniority, contacted, positives)."""
    for seniority, n, positives in groups:
        for i in range(n):
            p = LeadProspect(
                workspace_id=ws.id,
                identity_kind=ProspectIdentityKind.EMAIL,
                icp_id=icp.id,
                title="Fund Manager",
                status=ProspectStatus.CONTACTED,
                provenance={
                    "apollo": {
                        "seniority": seniority,
                        "organization": {"industry": "hedge fund", "estimated_num_employees": 20},
                    }
                },
            )
            db.add(p)
            await db.flush()
            record_event(
                db,
                workspace_id=ws.id,
                event_type="email_sent",
                icp_id=icp.id,
                prospect_id=p.id,
                occurred_at=NOW - timedelta(days=5),
            )
            if i < positives:
                record_event(
                    db,
                    workspace_id=ws.id,
                    event_type="meeting_booked",
                    icp_id=icp.id,
                    prospect_id=p.id,
                    occurred_at=NOW - timedelta(days=3),
                )
    await db.flush()


@pytest.mark.integration
async def test_optimizer_nothing_on_thin_data(workspaces: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        ws = await _workspace(db, workspaces)
        icp = _icp_model(ws.id)
        db.add(icp)
        await db.flush()
        await _seed_outcomes(db, ws, icp, [("partner", 10, 5), ("director", 10, 0)])
        engine = RevenueEngineSettings(enabled=True)
        assert await optimizer.run_optimizer(db, ws.id, engine, now=NOW) == []
        actions = (
            (await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws.id)))
            .scalars()
            .all()
        )
        assert actions == []


@pytest.mark.integration
async def test_optimizer_bounded_change_then_apply(workspaces: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        ws = await _workspace(db, workspaces)
        icp = _icp_model(ws.id)
        db.add(icp)
        await db.flush()
        await _seed_outcomes(db, ws, icp, [("partner", 30, 12), ("director", 30, 1)])
        engine = RevenueEngineSettings(enabled=True)  # auto_apply off -> approval

        created = await optimizer.run_optimizer(db, ws.id, engine, now=NOW)
        await db.commit()
        assert len(created) == 1
        entry = created[0]
        assert entry["kind"] == "icp_weights" and entry["status"] == "pending_approval"
        changes = {c["key"]: c for c in entry["change"]["weights"]}
        assert changes["partner"]["old"] == 30 and changes["partner"]["new"] == 36
        assert changes["director"]["old"] == 15 and changes["director"]["new"] == 12
        for c in changes.values():
            assert abs(c["new"] - c["old"]) <= 0.2 * c["old"]
        await db.refresh(icp)
        assert icp.scoring_weights["seniority"]["partner"] == 30  # not applied yet

        # Re-run does not duplicate an open proposal.
        assert await optimizer.run_optimizer(db, ws.id, engine, now=NOW) == []

        action = await db.get(PendingAction, uuid.UUID(entry["pending_action_id"]))
        assert action is not None and action.action_type == ACTION_APPLY_OPTIMIZATION
        result = await ApplyOptimizationHandler().execute(db, action)
        await db.commit()
        assert result["status"] == "applied"
        await db.refresh(icp)
        assert icp.scoring_weights["seniority"]["partner"] == 36
        assert icp.scoring_weights["seniority"]["director"] == 12
        history = icp.optimization_state["history"]
        assert len(history) == 1 and history[0]["optimization_id"] == entry["id"]
        listed = await optimizer.list_optimizations(db, ws.id)
        assert listed[0]["status"] == "applied"
        optimized = (
            (
                await db.execute(
                    select(RevenueEngineEvent).where(
                        RevenueEngineEvent.workspace_id == ws.id,
                        RevenueEngineEvent.event_type == "optimized",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(optimized) == 1


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield


@pytest.mark.integration
async def test_api_happy_path_and_cross_workspace_404(workspaces: list[uuid.UUID]) -> None:
    from app.api.deps import get_db, get_workspace, get_workspace_admin
    from app.api.v1.revenue_engine import router as re_router

    async with AsyncSessionLocal() as setup:
        ws = await _workspace(setup, workspaces)
        other = await _workspace(setup, workspaces)
        mine = await _deal(setup, ws, idle_days=10)
        theirs = await _deal(setup, other, idle_days=10)
        await setup.commit()
        ws_id, mine_id, theirs_id = ws.id, mine.id, theirs.id

    app = FastAPI(lifespan=_lifespan)
    app.include_router(re_router, prefix="/api/v1/workspaces/{workspace_id}/revenue-engine")

    async def _db() -> AsyncIterator[AsyncSession]:
        async with AsyncSessionLocal() as session:
            yield session

    async def _ws(workspace_id: uuid.UUID) -> Workspace:
        async with AsyncSessionLocal() as session:
            found = await session.get(Workspace, workspace_id)
            assert found is not None
            return found

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_workspace] = _ws
    app.dependency_overrides[get_workspace_admin] = _ws
    base = f"/api/v1/workspaces/{ws_id}/revenue-engine"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r = await client.get(f"{base}/deals")
        assert r.status_code == 200, r.text
        assert [d["opportunity_id"] for d in r.json()] == [str(mine_id)]
        assert r.json()[0]["stalled"] is True

        r = await client.post(f"{base}/deals/{mine_id}/proposal")
        assert r.status_code == 200, r.text
        assert r.json()["pending_action_id"] and r.json()["proposal"]["title"]

        r = await client.post(f"{base}/deals/{mine_id}/next-action")
        assert r.status_code == 200, r.text
        assert r.json()["next_action"] and r.json()["proposal_status"] == "pending_approval"

        for path in (f"deals/{theirs_id}/proposal", f"deals/{theirs_id}/next-action"):
            assert (await client.post(f"{base}/{path}")).status_code == 404

        r = await client.get(f"{base}/metrics", params={"days": 14})
        assert r.status_code == 200, r.text
        assert r.json()["pipeline_value"] == 5000 and len(r.json()["timeseries"]) == 14
        r = await client.get(f"{base}/metrics", params={"icp_id": str(uuid.uuid4())})
        assert r.status_code == 404

        assert (await client.get(f"{base}/optimizations")).json() == []
        r = await client.post(f"{base}/optimizations/run")
        assert r.status_code == 200 and r.json() == []
