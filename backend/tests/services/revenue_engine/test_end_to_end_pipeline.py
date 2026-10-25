"""End-to-end: Apollo lead -> research -> approved email -> reply -> meeting-ready
opportunity -> proposal (gated) -> won deal -> metrics.

Fake Apollo + fake email provider, heuristic AI (OpenAI disabled), real DB.
Proves the stages hand off through the shared contracts and that outreach stays
behind approval in the default (unvalidated) mode.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.opportunity import Opportunity
from app.models.outbound_sequence import OutboundSequenceEnrollment, SequenceEnrollmentStatus
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.approval.approval_gate_service import approval_gate_service
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine import deals, metrics, outreach, outreach_handlers, replies
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset
from app.services.revenue_engine.prospecting import run_icp_prospecting
from app.services.revenue_engine.research import research_prospect
from app.services.revenue_engine.tokens import build_reply_to
from tests.services.revenue_engine.fakes import FakeApolloClient, apollo_person
from tests.services.revenue_engine.outreach_support import (
    FakeEmailProvider,
    drop_workspace,
    engine_settings,
    make_workspace,
)


@pytest.fixture(autouse=True)
async def _isolate(monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.db.session import engine
    from app.services.ai import openai_credentials as creds

    monkeypatch.setattr(creds, "is_openai_configured", lambda: False)
    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


async def _events(db: Any, ws: uuid.UUID) -> list[str]:
    rows = await db.execute(
        select(RevenueEngineEvent.event_type).where(RevenueEngineEvent.workspace_id == ws)
    )
    return list(rows.scalars().all())


@pytest.mark.integration
@pytest.mark.asyncio
async def test_full_revenue_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: PLR0915
    provider = FakeEmailProvider()
    monkeypatch.setattr(
        outreach_handlers,
        "get_delivery_service",
        lambda: OutboundDeliveryService(email_provider=provider),
    )
    eng = engine_settings()  # approval_required, not validated
    ws = await make_workspace(eng)
    try:
        async with AsyncSessionLocal() as db:
            # 1. Prospecting from Apollo.
            d = preset(INVESTMENT_FUND_MANAGERS_KEY)
            icp = IdealCustomerProfile(
                workspace_id=ws,
                name=d["name"],
                apollo_filters=d["apollo_filters"],
                scoring_weights=d["scoring_weights"],
                min_fit_score=d["min_fit_score"],
                daily_prospect_cap=5,
                value_proposition="We automate investor reporting for small funds.",
            )
            db.add(icp)
            await db.flush()
            out = await run_icp_prospecting(
                db,
                icp,
                FakeApolloClient([apollo_person(1)]),  # type: ignore[arg-type]
                eng,
            )
            assert out.created == 1
            prospect = (
                await db.execute(select(LeadProspect).where(LeadProspect.workspace_id == ws))
            ).scalar_one()
            await db.commit()

            # 2. Research.
            brief = await research_prospect(db, prospect, eng, icp=icp)
            assert brief["summary"] and brief["personalization_angles"]
            await db.commit()

            # 3. Outreach: enrolled, drafted, parked for approval, nothing sent.
            assert await outreach.auto_enroll(db, ws, eng) == 1
            seq = await outreach.ensure_default_sequence(db, ws)
            seq.sending_hours_start = seq.sending_hours_end = None
            seq.sending_days = None
            await db.commit()
            await outreach.process_due_enrollments(db, ws, eng)
            action = (
                await db.execute(
                    select(PendingAction).where(
                        PendingAction.workspace_id == ws,
                        PendingAction.action_type == "revenue_engine.send_email",
                    )
                )
            ).scalar_one()
            assert action.status == "pending" and provider.sent == []
            assert "First1" in action.action_payload["body_text"]

            # Human approves -> the existing approval path sends it.
            action.status = "approved"
            await db.commit()
            await approval_gate_service.execute_approved_action(db, action)
            assert len(provider.sent) == 1
            enrollment = (
                await db.execute(
                    select(OutboundSequenceEnrollment).where(
                        OutboundSequenceEnrollment.prospect_id == prospect.id
                    )
                )
            ).scalar_one()
            assert enrollment.current_step == 1

            # 4. Interested reply -> follow-ups stop, opportunity created.
            reply_to = build_reply_to(eng.sender.reply_to, enrollment.id)
            inbound = await replies.ingest_inbound_email(
                db,
                {
                    "email_id": f"in-{uuid.uuid4().hex}",
                    "from": prospect.email,
                    "to": [reply_to],
                    "subject": "Re: quick question",
                    "text": "Yes, interested - we have budget this quarter. Can we talk next week?",
                },
            )
            await db.commit()
            assert inbound is not None
            await db.refresh(enrollment)
            assert enrollment.status == SequenceEnrollmentStatus.REPLIED
            reply_event = (
                await db.execute(
                    select(RevenueEngineEvent).where(
                        RevenueEngineEvent.workspace_id == ws,
                        RevenueEngineEvent.event_type == "reply_received",
                    )
                )
            ).scalar_one()
            await replies.process_reply_event(db, reply_event, engine=eng)
            opp = (
                await db.execute(
                    select(Opportunity).where(
                        Opportunity.workspace_id == ws, Opportunity.source == "revenue_engine"
                    )
                )
            ).scalar_one()
            await db.refresh(prospect)
            assert prospect.contact_id is not None
            assert prospect.status in (ProspectStatus.QUALIFIED, ProspectStatus.CONVERTED)

            # 5. Proposal is always gated; then the deal is won.
            proposal_action, proposal = await deals.draft_proposal(db, opp, eng)
            assert proposal_action.status == "pending" and proposal["sections"]
            opp.amount = 30000
            opp.status = "won"
            await db.commit()
            assert await deals.sync_closed_deals(db, ws) == 1
            assert await deals.sync_closed_deals(db, ws) == 0
            await db.commit()

            # 6. Metrics reflect the funnel and money.
            m = await metrics.compute_metrics(
                db, ws, days=7, now=datetime.now(UTC) + timedelta(seconds=1)
            )
            f = m["funnel"]
            assert f["sourced"] == 1 and f["emails_sent"] == 1 and f["replies"] == 1
            assert f["opportunities"] == 1 and f["deals_won"] == 1
            assert float(m["closed_revenue"]) == 30000
            assert m["total_cost_cents"] > 0 and m["acquisition_cost_cents"] is not None
            events = await _events(db, ws)
            for expected in (
                "sourced",
                "enriched",
                "researched",
                "enrolled",
                "email_drafted",
                "email_sent",
                "reply_received",
                "reply_classified",
                "opportunity_created",
                "proposal_drafted",
                "deal_won",
            ):
                assert expected in events, expected
    finally:
        await drop_workspace(ws)
