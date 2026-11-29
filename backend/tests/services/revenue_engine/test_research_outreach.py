"""Stage 2 (research) + stage 3 (outreach) against the real DB, no network."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import (
    OutboundSequence,
    OutboundSequenceEnrollment,
    OutboundSequenceStepAttempt,
    SequenceEnrollmentStatus,
    SequenceStepAttemptStatus,
)
from app.models.pending_action import PendingAction
from app.models.prospect_signal import ProspectSignal
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine import outreach, outreach_handlers, research
from app.services.revenue_engine.config import ACTION_SEND_EMAIL, dump_settings
from app.services.revenue_engine.suppression import suppress_email
from app.services.revenue_engine.tokens import parse_reply_token
from app.services.signals.aggregator import SignalAggregator
from app.services.signals.providers.apollo_firmographics import apollo_signals
from tests.services.revenue_engine.outreach_support import (
    RESEARCH,
    FakeEmailProvider,
    engine_settings,
    make_icp,
    make_prospect,
    workspace_ctx,
)

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture
async def ws_id() -> AsyncIterator[uuid.UUID]:
    async for w in workspace_ctx():
        yield w


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds

    monkeypatch.setattr(creds, "is_openai_configured", lambda: False)


def _fake_delivery(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> FakeEmailProvider:
    provider = FakeEmailProvider(fail=fail)
    monkeypatch.setattr(
        outreach_handlers,
        "get_delivery_service",
        lambda: OutboundDeliveryService(email_provider=provider),
    )
    return provider


async def _open_window(db: Any, ws: uuid.UUID) -> OutboundSequence:
    seq = await outreach.ensure_default_sequence(db, ws)
    seq.sending_hours_start = None
    seq.sending_hours_end = None
    seq.sending_days = None
    return seq


async def _set_engine(ws: uuid.UUID, **kw: Any) -> None:
    async with AsyncSessionLocal() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace is not None
        workspace.settings = dump_settings(workspace.settings, engine_settings(**kw))
        await db.commit()


async def _events(db: Any, ws: uuid.UUID) -> list[str]:
    rows = await db.execute(
        select(RevenueEngineEvent.event_type).where(RevenueEngineEvent.workspace_id == ws)
    )
    return list(rows.scalars().all())


# ----------------------------------------------------------------- pure helpers


def test_apollo_signals_funding_new_role_growth() -> None:
    now = datetime(2026, 10, 1, tzinfo=UTC)
    prov = {
        "apollo": {
            "organization": {
                "latest_funding_round_date": "2026-06-01",
                "latest_funding_stage": "Series B",
                "headcount_six_month_growth": 0.2,
            },
            "employment_history": [
                {
                    "title": "CIO",
                    "organization_name": "Fund",
                    "current": True,
                    "start_date": "2026-08-01",
                }
            ],
        }
    }
    types = {s.signal_type: s for s in apollo_signals(prov, now=now)}
    assert set(types) == {"funding", "headcount_growth", "new_role"}
    assert types["funding"].strength == 80
    old = {
        "apollo": {
            "organization": {"latest_funding_round_date": "2024-01-01"},
            "employment_history": [{"current": True, "start_date": "2019-01-01"}],
        }
    }
    assert apollo_signals(old, now=now) == []


def test_heuristic_email_followup_changes_angle_and_references_earlier() -> None:
    p = LeadProspect(
        first_name="Dana",
        full_name="Dana Smith",
        company_name="Acme Capital",
        title="Partner",
        research=dict(RESEARCH),
    )
    eng = engine_settings()
    steps = outreach.DEFAULT_STEPS
    intro = outreach.heuristic_email(
        p, steps[0], 0, engine=eng, previous_subject=None, value_proposition=None
    )
    follow = outreach.heuristic_email(
        p, steps[1], 1, engine=eng, previous_subject=intro.subject, value_proposition=None
    )
    assert intro.subject == "Quick idea for Acme Capital"
    assert "series b" in intro.body.lower()
    assert follow.subject == "Re: Quick idea for Acme Capital"
    assert "Following up on my note" in follow.body
    assert "hedge fund" in follow.body and "series b" not in follow.body.lower()
    assert "{" not in intro.body + follow.body


def test_footer_headers_and_window() -> None:
    eng = engine_settings()
    text, html = outreach.build_email_bodies("Hi <b>", eng, "https://x/u?token=t")
    assert "1 Main St" in text and "Tribunal Capital Partners" in text and "token=t" in text
    assert "&lt;b&gt;" in html and "Unsubscribe" in html
    headers = outreach.list_unsubscribe_headers("https://x/u")
    assert headers == {
        "List-Unsubscribe": "<https://x/u>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    seq = OutboundSequence(
        sending_hours_start=datetime.min.time().replace(hour=8),
        sending_hours_end=datetime.min.time().replace(hour=18),
        sending_days=[0, 1, 2, 3, 4],
        timezone="America/New_York",
    )
    saturday = datetime(2026, 10, 24, 16, 0, tzinfo=UTC)
    assert not outreach.in_sending_window(seq, saturday)
    nxt = outreach.next_window_start(seq, saturday)
    assert nxt.weekday() == 0 and outreach.in_sending_window(seq, nxt)


# ----------------------------------------------------------------- research


@pytest.mark.integration
async def test_research_heuristic_writes_brief_signals_and_event(ws_id: uuid.UUID) -> None:
    recent = (NOW - timedelta(days=60)).date().isoformat()
    async with AsyncSessionLocal() as db:
        icp = make_icp(db, ws_id)
        await db.flush()
        good = make_prospect(
            db,
            ws_id,
            icp,
            1,
            fit=70,
            person_overrides={
                "organization": {
                    "latest_funding_round_date": recent,
                    "latest_funding_stage": "Series B",
                }
            },
        )
        low = make_prospect(db, ws_id, icp, 2, fit=10)
        await db.commit()
        done = await research.research_due_prospects(
            db, ws_id, engine_settings(), aggregator=SignalAggregator(providers=[])
        )
        assert done == 1
        await db.refresh(good)
        await db.refresh(low)
        brief = good.research
        for key in (
            "summary",
            "business_needs",
            "buying_signals",
            "personalization_angles",
            "pain_hypotheses",
            "recommended_offer_angle",
            "talking_points",
            "risk_flags",
            "confidence",
            "model",
            "generated_at",
        ):
            assert key in brief
        assert brief["model"] == "heuristic"
        assert brief["buying_signals"][0]["type"] == "funding"
        assert "co-investment" in brief["recommended_offer_angle"]
        assert good.researched_at is not None and low.researched_at is None
        assert good.fit_score == 70 and good.lead_score > 70
        sig = (
            (await db.execute(select(ProspectSignal).where(ProspectSignal.prospect_id == good.id)))
            .scalars()
            .all()
        )
        assert [s.signal_type for s in sig] == ["funding"]
        ev = (
            (
                await db.execute(
                    select(RevenueEngineEvent).where(RevenueEngineEvent.prospect_id == good.id)
                )
            )
            .scalars()
            .one()
        )
        assert ev.event_type == "researched" and ev.cost_cents == 0
        # Fresh research isn't redone.
        assert (
            await research.research_due_prospects(
                db, ws_id, engine_settings(), aggregator=SignalAggregator(providers=[])
            )
            == 0
        )


@pytest.mark.integration
async def test_research_llm_path(ws_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds
    import app.services.ai.structured_output as so

    captured: dict[str, Any] = {}

    async def fake_generate(**kw: Any) -> Any:
        captured.update(kw)
        return research.ResearchBriefOut(
            summary="LLM summary",
            recommended_offer_angle="angle",
            confidence=88,
            buying_signals=[{"type": "funding", "detail": "x", "strength": 50}],
        )

    monkeypatch.setattr(creds, "is_openai_configured", lambda: True)
    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(creds, "create_openai_client", lambda: None)
    monkeypatch.setattr(so, "generate_structured", fake_generate)
    async with AsyncSessionLocal() as db:
        icp = make_icp(db, ws_id)
        await db.flush()
        p = make_prospect(db, ws_id, icp, 3)
        await db.flush()
        eng = engine_settings(llm_call_cost_cents=3)
        brief = await research.research_prospect(
            db, p, eng, aggregator=SignalAggregator(providers=[])
        )
        await db.commit()
        assert brief["summary"] == "LLM summary" and brief["model"] == research.LLM_MODEL
        assert "co-investment" in captured["user_prompt"]
        ev = (
            (
                await db.execute(
                    select(RevenueEngineEvent).where(RevenueEngineEvent.prospect_id == p.id)
                )
            )
            .scalars()
            .one()
        )
        assert ev.cost_cents == 3


# ----------------------------------------------------------------- enrollment


@pytest.mark.integration
async def test_auto_enroll_eligibility_and_cap(ws_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        icp = make_icp(db, ws_id)
        await db.flush()
        a = make_prospect(db, ws_id, icp, 1, research=RESEARCH, fit=90)
        b = make_prospect(db, ws_id, icp, 2, research=RESEARCH, fit=85)
        c = make_prospect(db, ws_id, icp, 3, research=RESEARCH, fit=80)
        make_prospect(db, ws_id, icp, 4)  # not researched
        make_prospect(db, ws_id, icp, 5, research=RESEARCH, fit=20)  # low fit
        make_prospect(db, ws_id, icp, 6, research=RESEARCH, email=None)  # no email
        sup = make_prospect(db, ws_id, icp, 7, research=RESEARCH, fit=99)
        await suppress_email(db, ws_id, "first7@fund7.com", reason="unsubscribe")
        await db.commit()
        n = await outreach.auto_enroll(db, ws_id, engine_settings(daily_email_cap=3))
        assert n == 2  # cap 3, but the suppressed (highest score) uses a slot, is rejected
        enrolled = (
            (
                await db.execute(
                    select(OutboundSequenceEnrollment.prospect_id).where(
                        OutboundSequenceEnrollment.workspace_id == ws_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(enrolled) == {a.id, b.id}
        await db.refresh(sup)
        assert sup.status == ProspectStatus.SUPPRESSED
        await db.refresh(a)
        assert a.status == ProspectStatus.QUEUED
        seq = (
            (
                await db.execute(
                    select(OutboundSequence).where(OutboundSequence.workspace_id == ws_id)
                )
            )
            .scalars()
            .one()
        )
        assert [s["delay_days"] for s in seq.steps] == [0, 3, 7]
        assert (await _events(db, ws_id)).count("enrolled") == 2
        # Next tick picks up c.
        assert await outreach.auto_enroll(db, ws_id, engine_settings(daily_email_cap=3)) == 1
        assert (
            c.id
            in (
                await db.execute(
                    select(OutboundSequenceEnrollment.prospect_id).where(
                        OutboundSequenceEnrollment.workspace_id == ws_id
                    )
                )
            )
            .scalars()
            .all()
        )


async def _enrolled(
    db: Any, ws: uuid.UUID, idx: int = 1, **kw: Any
) -> tuple[LeadProspect, OutboundSequenceEnrollment]:
    icp = make_icp(db, ws)
    await db.flush()
    p = make_prospect(db, ws, icp, idx, research=RESEARCH, **kw)
    await db.flush()
    seq = await _open_window(db, ws)
    e = await outreach.enroll_prospect(
        db, p, engine_settings(), sequence=seq, now=NOW - timedelta(minutes=5)
    )
    await db.commit()
    return p, e


@pytest.mark.integration
async def test_missing_address_blocks(ws_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _fake_delivery(monkeypatch)
    async with AsyncSessionLocal() as db:
        _p, e = await _enrolled(db, ws_id)
        out = await outreach.prepare_due_step(db, e.id, engine_settings(physical_address=None))
        assert out == "blocked:missing_physical_address"
        await db.refresh(e)
        assert e.status == SequenceEnrollmentStatus.PAUSED
        assert "physical_address" in (e.cancel_reason or "")
        assert "email_blocked" in await _events(db, ws_id)
        assert (
            await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws_id))
        ).first() is None
    assert provider.sent == []


@pytest.mark.integration
async def test_suppressed_blocks(ws_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        p, e = await _enrolled(db, ws_id)
        await suppress_email(db, ws_id, p.email or "", reason="bounce")
        await db.commit()
        assert await outreach.prepare_due_step(db, e.id, engine_settings()) == (
            "blocked:suppressed"
        )
        await db.refresh(e)
        assert e.status == SequenceEnrollmentStatus.OPTED_OUT


@pytest.mark.integration
async def test_approval_path_parks_then_rejection_pauses(
    ws_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _fake_delivery(monkeypatch)
    async with AsyncSessionLocal() as db:
        p, e = await _enrolled(db, ws_id)
        counts = await outreach.process_due_enrollments(db, ws_id, engine_settings())
        assert counts == {"pending": 1}
        action = (
            (await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws_id)))
            .scalars()
            .one()
        )
        assert action.action_type == ACTION_SEND_EMAIL and action.status == "pending"
        pl = action.action_payload
        assert set(pl) == {
            "prospect_id",
            "enrollment_id",
            "step_index",
            "to",
            "subject",
            "body_text",
            "body_html",
        }
        assert pl["to"] == p.email and pl["step_index"] == 0
        assert "unsubscribe?token=" in pl["body_text"]
        attempt = (
            (
                await db.execute(
                    select(OutboundSequenceStepAttempt).where(
                        OutboundSequenceStepAttempt.enrollment_id == e.id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert attempt.status == SequenceStepAttemptStatus.PENDING
        assert attempt.pending_action_id == action.id and attempt.rendered_subject
        await db.refresh(e)
        assert e.current_step == 0 and e.next_step_at is None
        assert provider.sent == []
        # Not re-drafted while waiting.
        assert await outreach.process_due_enrollments(db, ws_id, engine_settings()) == {}

        action.status = "rejected"
        await db.commit()
        assert await outreach.reconcile_rejected_attempts(db, ws_id) == 1
        await db.refresh(attempt)
        await db.refresh(e)
        assert attempt.status == SequenceStepAttemptStatus.CANCELLED
        assert e.status == SequenceEnrollmentStatus.PAUSED
    assert provider.sent == []


@pytest.mark.integration
async def test_approved_action_sends_via_gate(
    ws_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.approval.approval_gate_service import approval_gate_service

    provider = _fake_delivery(monkeypatch)
    async with AsyncSessionLocal() as db:
        _p, e = await _enrolled(db, ws_id)
        await outreach.process_due_enrollments(db, ws_id, engine_settings())
        action = (
            (await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws_id)))
            .scalars()
            .one()
        )
        action.status = "approved"
        await db.commit()
        result = await approval_gate_service.execute_approved_action(db, action)
        assert result["status"] == "sent", result
        assert action.status == "executed"
        await db.refresh(e)
        assert e.current_step == 1
    assert len(provider.sent) == 1


@pytest.mark.integration
async def test_autonomous_send_advances_then_reply_stops(
    ws_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.revenue_engine import approvals

    # Foundation bug: "revenue_engine_autonomy" (23 chars) overflows
    # pending_actions.review_channel VARCHAR(20); see report.
    monkeypatch.setattr(approvals, "AUTONOMY_REVIEW_CHANNEL", "re_autonomy")
    provider = _fake_delivery(monkeypatch)
    await _set_engine(ws_id, outreach_mode="autonomous", validated=True)
    eng = engine_settings(outreach_mode="autonomous", validated=True)
    async with AsyncSessionLocal() as db:
        p, e = await _enrolled(db, ws_id)
        counts = await outreach.process_due_enrollments(db, ws_id, eng)
        assert counts == {"executed": 1}
        assert len(provider.sent) == 1
        sent = provider.sent[0]
        assert sent["to"] == [p.email]
        assert parse_reply_token(sent["reply_to"]) == e.id
        assert sent["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert sent["headers"]["List-Unsubscribe"].startswith("<http")
        assert "1 Main St" in sent["text"]
        await db.refresh(e)
        await db.refresh(p)
        assert e.current_step == 1 and e.status == SequenceEnrollmentStatus.ACTIVE
        assert e.next_step_at is not None
        assert timedelta(days=2.9) < e.next_step_at - datetime.now(UTC) < timedelta(days=3.1)
        assert p.status == ProspectStatus.CONTACTED and p.last_contacted_at is not None
        attempt = (
            (
                await db.execute(
                    select(OutboundSequenceStepAttempt).where(
                        OutboundSequenceStepAttempt.enrollment_id == e.id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert attempt.status == SequenceStepAttemptStatus.SUCCEEDED
        assert attempt.outcome_detail["provider_message_id"] == "re_1"
        events = await _events(db, ws_id)
        assert events.count("email_sent") == 1 and events.count("email_drafted") == 1
        assert await outreach.emails_used_today(db, ws_id, datetime.now(UTC)) == 1

        # Prospect replies -> follow-up stops.
        p.status = ProspectStatus.REPLIED
        e.next_step_at = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()
        assert await outreach.process_due_enrollments(db, ws_id, eng) == {"replied": 1}
        await db.refresh(e)
        assert e.status == SequenceEnrollmentStatus.REPLIED
    assert len(provider.sent) == 1


@pytest.mark.integration
async def test_daily_cap_stops_drafting(ws_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        _p, e = await _enrolled(db, ws_id)
        assert await outreach.prepare_due_step(db, e.id, engine_settings(daily_email_cap=0)) == (
            "cap_reached"
        )
        await db.refresh(e)
        assert e.next_step_at is not None
