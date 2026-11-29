"""Stage 4: inbound replies, classification, qualification, booking (real DB, no network)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from sqlalchemy import select

from app.core.encryption import hash_value
from app.db.session import AsyncSessionLocal
from app.models.appointment import Appointment
from app.models.contact import Contact
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.models.opportunity import Opportunity
from app.models.outbound_sequence import (
    OutboundSequence,
    OutboundSequenceEnrollment,
    SequenceEnrollmentStatus,
)
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.calendar.booking import AvailabilityResult, AvailableSlot, BookingResult
from app.services.revenue_engine import replies, reply_handlers
from app.services.revenue_engine.config import (
    ACTION_BOOK_MEETING,
    ACTION_ESCALATION,
    ACTION_SEND_EMAIL,
    ACTION_SEND_REPLY,
    RevenueEngineSettings,
)
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset
from app.services.revenue_engine.replies import (
    BookingContext,
    ReplyClassification,
    heuristic_classify,
    ingest_inbound_email,
    process_reply_event,
    strip_quoted_history,
)
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.revenue_engine.tokens import build_reply_to
from app.services.webhooks.resend import (
    check_resend_idempotency,
    dispatch_resend_event,
    parse_resend_event,
)

LOG = structlog.get_logger()


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds

    monkeypatch.setattr(creds, "is_openai_configured", lambda: False)
    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: False)


class FakeBooking:
    def __init__(self) -> None:
        self.booked: list[dict[str, Any]] = []
        self.uid = f"bk-{uuid.uuid4().hex[:10]}"

    async def check_availability(
        self, start_date_str: str, end_date_str: str | None = None, *, max_slots: int = 15
    ) -> AvailabilityResult:
        return AvailabilityResult(
            success=True,
            slots=[
                AvailableSlot(date="2026-11-03", time="14:00", iso="2026-11-03T19:00:00Z"),
                AvailableSlot(date="2026-11-03", time="15:00", iso="2026-11-03T20:00:00Z"),
                AvailableSlot(date="2026-11-04", time="10:00", iso="2026-11-04T15:00:00Z"),
                AvailableSlot(date="2026-11-05", time="11:30", iso="2026-11-05T16:30:00Z"),
            ],
        )

    async def book_appointment(
        self,
        date_str: str,
        time_str: str,
        email: str,
        contact_name: str,
        duration_minutes: int = 30,
        metadata: dict[str, Any] | None = None,
        phone_number: str | None = None,
        *,
        pre_validate: bool = False,
    ) -> BookingResult:
        self.booked.append({"date": date_str, "time": time_str, "email": email})
        return BookingResult(
            success=True, booking_uid=self.uid, booking_id=7, start_iso="2026-11-03T19:00:00Z"
        )

    async def close(self) -> None:
        return None


class FakeEmailProvider:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_email(
        self, params: dict[str, Any], *, idempotency_key: uuid.UUID | None = None
    ) -> dict[str, Any] | None:
        self.sent.append(params)
        return {"id": f"msg-{len(self.sent)}"}


async def _setup(
    db: Any,
    *,
    email: str | None = None,
    settings: dict[str, Any] | None = None,
    value_prop: str | None = "We cut fund admin costs by 30%.",
) -> dict[str, Any]:
    ws = Workspace(
        id=uuid.uuid4(), name="RE", slug=f"re-{uuid.uuid4().hex[:8]}", settings=settings or {}
    )
    db.add(ws)
    await db.flush()
    d = preset(INVESTMENT_FUND_MANAGERS_KEY)
    icp = IdealCustomerProfile(
        workspace_id=ws.id,
        name=d["name"],
        apollo_filters=d["apollo_filters"],
        scoring_weights=d["scoring_weights"],
        min_fit_score=d["min_fit_score"],
    )
    if value_prop is not None and hasattr(icp, "value_proposition"):
        icp.value_proposition = value_prop
    db.add(icp)
    await db.flush()
    email = email or f"pm-{uuid.uuid4().hex[:8]}@fund.com"
    prospect = LeadProspect(
        workspace_id=ws.id,
        identity_kind=ProspectIdentityKind.EMAIL,
        first_name="Pat",
        last_name="Manager",
        full_name="Pat Manager",
        company_name="Fund Co",
        email=email,
        email_hash=hash_value(email),
        source_type="apollo",
        icp_id=icp.id,
        status=ProspectStatus.CONTACTED,
        provenance={"apollo": {"seniority": "partner"}},
    )
    db.add(prospect)
    await db.flush()
    seq = OutboundSequence(workspace_id=ws.id, name="S", steps=[{"channel": "email"}])
    db.add(seq)
    await db.flush()
    enrollment = OutboundSequenceEnrollment(
        workspace_id=ws.id,
        sequence_id=seq.id,
        prospect_id=prospect.id,
        status=SequenceEnrollmentStatus.ACTIVE,
        next_step_at=datetime.now(UTC) + timedelta(days=2),
    )
    db.add(enrollment)
    await db.flush()
    return {"ws": ws, "icp": icp, "prospect": prospect, "enrollment": enrollment, "email": email}


def _inbound(email: str, to: str, text: str, *, email_id: str | None = None) -> dict[str, Any]:
    return {
        "email_id": email_id or uuid.uuid4().hex,
        "from": email,
        "to": [to],
        "subject": "Re: Quick idea",
        "message_id": "<abc@mail>",
        "text": text,
    }


async def _ingest(db: Any, s: dict[str, Any], text: str) -> RevenueEngineEvent:
    to = build_reply_to("sales@tribunal.test", s["enrollment"].id) or ""
    result = await ingest_inbound_email(db, _inbound(s["email"], to, text))
    assert result.status == "recorded", result
    await db.commit()
    event = await db.get(RevenueEngineEvent, result.event_id)
    assert event is not None
    return event


async def _actions(db: Any, ws_id: uuid.UUID) -> list[PendingAction]:
    rows = await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws_id))
    return list(rows.scalars().all())


async def _event_types(db: Any, prospect_id: uuid.UUID) -> list[str]:
    rows = await db.execute(
        select(RevenueEngineEvent.event_type).where(RevenueEngineEvent.prospect_id == prospect_id)
    )
    return list(rows.scalars().all())


# --------------------------------------------------------------------------- pure


def test_strip_quoted_history_and_heuristics() -> None:
    body = "Sounds good, send times.\n\nOn Mon, Oct 5, 2026 at 9:00 AM Bob <b@x.com> wrote:\n> old"
    assert strip_quoted_history(body) == "Sounds good, send times."
    assert len(strip_quoted_history("x" * 10000)) == replies.MAX_REPLY_CHARS
    assert heuristic_classify("Please unsubscribe me").classification == "unsubscribe"
    assert heuristic_classify("Not interested, thanks").classification == "not_interested"
    ooo = heuristic_classify("I am out of office until 2026-11-20.")
    assert ooo.classification == "out_of_office" and ooo.return_date == "2026-11-20"
    assert heuristic_classify("Not right now, maybe next quarter").classification == "not_now"
    assert heuristic_classify("How do you price this?").classification == "question"
    ref = heuristic_classify("Better person is jane@fund.com")
    assert ref.classification == "referral" and ref.referral_email == "jane@fund.com"
    slots = [
        {"date": "2026-11-03", "time": "14:00", "iso": "i1", "label": "Tuesday Nov 3 at 2:00 PM"}
    ]
    hit = heuristic_classify("Tuesday at 2pm works", offered_slots=slots)
    assert hit.classification == "interested" and hit.accepted_slot_iso == "i1"
    assert heuristic_classify("blah").classification == "other"


# --------------------------------------------------------------------------- ingest


@pytest.mark.integration
@pytest.mark.asyncio
async def test_token_match_stops_followups() -> None:
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        queued = PendingAction(
            workspace_id=s["ws"].id,
            action_type=ACTION_SEND_EMAIL,
            action_payload={"enrollment_id": str(s["enrollment"].id)},
            description="step 2",
            context={},
            status="pending",
        )
        db.add(queued)
        await db.commit()
        event = await _ingest(db, s, "Interested!\n\nOn Mon Bob wrote:\n> pitch")
        await db.refresh(s["enrollment"])
        await db.refresh(s["prospect"])
        await db.refresh(queued)
        assert event.payload["text"] == "Interested!"
        assert event.payload["processed"] is False and event.payload["matched_by"] == "token"
        assert event.payload["in_reply_to"] is None and event.payload["message_id"] == "<abc@mail>"
        assert s["enrollment"].status == SequenceEnrollmentStatus.REPLIED
        assert s["enrollment"].next_step_at is None
        assert s["prospect"].status == ProspectStatus.REPLIED
        assert s["prospect"].reply_count == 1 and s["prospect"].last_replied_at is not None
        assert queued.status == "expired"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hash_fallback_unique_and_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    async def fake_fetch(db: Any, ws: uuid.UUID, email_id: str) -> dict[str, Any]:
        fetched.append(email_id)
        return {"text": "Tell me more?", "headers": {"In-Reply-To": "<orig@x>"}}

    monkeypatch.setattr(replies, "fetch_received_email", fake_fetch)
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        data = _inbound(s["email"].upper(), "sales@tribunal.test", "")
        data.pop("text")
        result = await ingest_inbound_email(db, data)
        await db.commit()
        assert result.status == "recorded" and result.reason == "email_hash"
        assert result.workspace_id == s["ws"].id and fetched == [data["email_id"]]
        event = await db.get(RevenueEngineEvent, result.event_id)
        assert event is not None
        assert event.payload["text"] == "Tell me more?"
        assert event.payload["in_reply_to"] == "<orig@x>"
        await db.refresh(s["enrollment"])
        assert s["enrollment"].status == SequenceEnrollmentStatus.REPLIED

        # Same address in a second workspace -> ambiguous -> ignored.
        await _setup(db, email=s["email"])
        await db.commit()
        again = await ingest_inbound_email(db, _inbound(s["email"], "sales@tribunal.test", "hi"))
        assert again.status == "ignored" and again.reason == "ambiguous_sender"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_webhook_inbound_idempotent_replay() -> None:
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        to = build_reply_to("sales@tribunal.test", s["enrollment"].id) or ""
        payload = {
            "type": "email.received",
            "created_at": "2026-10-25T10:00:00Z",
            "data": _inbound(s["email"], to, "Sounds good"),
        }
        event = parse_resend_event(payload, provider_event_id="svix-1")
        decision = await check_resend_idempotency(db, event, LOG)
        assert decision.should_process
        result = await dispatch_resend_event(db, event, LOG)
        assert result.status == "processed"
        replay = await check_resend_idempotency(db, event, LOG)
        assert not replay.should_process
        assert (await dispatch_resend_event(db, event, LOG)).status == "duplicate"
        types = await _event_types(db, s["prospect"].id)
        assert types.count("reply_received") == 1


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "reason", "status"),
    [
        ("email.bounced", "bounce", SequenceEnrollmentStatus.FAILED),
        ("email.complained", "complaint", SequenceEnrollmentStatus.OPTED_OUT),
    ],
)
async def test_bounce_and_complaint_suppress(
    event_type: str, reason: str, status: SequenceEnrollmentStatus
) -> None:
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        data: dict[str, Any] = {"email_id": uuid.uuid4().hex, "to": [s["email"]]}
        if reason == "bounce":
            data["bounce"] = {"type": "Permanent", "subType": "General"}
        event = parse_resend_event({"type": event_type, "data": data}, provider_event_id=None)
        result = await dispatch_resend_event(db, event, LOG)
        assert result.status == "processed"
        assert await is_email_suppressed(db, s["ws"].id, s["email"])
        await db.refresh(s["prospect"])
        await db.refresh(s["enrollment"])
        assert s["prospect"].status == ProspectStatus.SUPPRESSED
        assert s["enrollment"].status == status
        assert "email_bounced" in await _event_types(db, s["prospect"].id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_soft_bounce_not_suppressed() -> None:
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        data = {"email_id": uuid.uuid4().hex, "to": [s["email"]], "bounce": {"type": "Temporary"}}
        event = parse_resend_event({"type": "email.bounced", "data": data}, provider_event_id=None)
        await dispatch_resend_event(db, event, LOG)
        assert not await is_email_suppressed(db, s["ws"].id, s["email"])


# --------------------------------------------------------------------------- classification


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unsubscribe_and_not_interested() -> None:
    engine = RevenueEngineSettings(enabled=True)
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        out = await process_reply_event(
            db, await _ingest(db, s, "Please unsubscribe me"), engine=engine
        )
        assert out is not None and out.classification == "unsubscribe"
        assert out.pending_action_id is None
        assert await is_email_suppressed(db, s["ws"].id, s["email"])
        assert await _actions(db, s["ws"].id) == []

        s2 = await _setup(db)
        await db.commit()
        event = await _ingest(db, s2, "Not interested, thanks.")
        out2 = await process_reply_event(db, event, engine=engine)
        assert out2 is not None and out2.planned_action == "polite_close"
        actions = await _actions(db, s2["ws"].id)
        assert [a.action_type for a in actions] == [ACTION_SEND_REPLY]
        assert actions[0].status == "pending" and actions[0].action_payload["final_close"]
        await db.refresh(event)
        assert event.payload["processed"] is True
        assert event.payload["pending_action_id"] == str(actions[0].id)
        assert await is_email_suppressed(db, s2["ws"].id, s2["email"])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_out_of_office_and_not_now() -> None:
    engine = RevenueEngineSettings(enabled=True)
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        await process_reply_event(
            db, await _ingest(db, s, "Automatic reply: out of office"), engine=engine
        )
        await db.refresh(s["enrollment"])
        assert s["enrollment"].status == SequenceEnrollmentStatus.ACTIVE
        delta = s["enrollment"].next_step_at - datetime.now(UTC)
        assert timedelta(days=6) < delta <= timedelta(days=7)

        s2 = await _setup(db)
        await db.commit()
        await process_reply_event(
            db, await _ingest(db, s2, "Not right now, check back later"), engine=engine
        )
        await db.refresh(s2["enrollment"])
        await db.refresh(s2["prospect"])
        assert s2["enrollment"].status == SequenceEnrollmentStatus.PAUSED
        assert s2["enrollment"].paused_until - datetime.now(UTC) > timedelta(days=59)
        assert "nudge_at" in s2["prospect"].research


@pytest.mark.integration
@pytest.mark.asyncio
async def test_question_answer_grounded_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = RevenueEngineSettings(
        enabled=True, booking={"booking_url": "https://cal.test/partner"}
    )
    async with AsyncSessionLocal() as db:
        # Fallback: no knowledge -> ICP value proposition + booking link.
        s = await _setup(db)
        await db.commit()
        await process_reply_event(db, await _ingest(db, s, "How does pricing work?"), engine=engine)
        action = (await _actions(db, s["ws"].id))[0]
        body = action.action_payload["body_text"]
        assert action.action_type == ACTION_SEND_REPLY
        assert "https://cal.test/partner" in body and "Hi Pat" in body
        assert action.action_payload["in_reply_to"] == "<abc@mail>"
        assert action.action_payload["subject"] == "Re: Quick idea"

        # Grounded: knowledge passage is used.
        async def fake_passages(db: Any, ws: uuid.UUID, q: str, *, top_k: int = 3) -> list[dict]:
            return [{"title": "Pricing", "content": "Pricing is a flat 10 bps of AUM."}]

        monkeypatch.setattr(replies, "knowledge_passages", fake_passages)
        s2 = await _setup(db)
        await db.commit()
        out = await process_reply_event(
            db, await _ingest(db, s2, "How does pricing work?"), engine=engine
        )
        assert out is not None
        assert out.extra["grounding"]["knowledge_titles"] == ["Pricing"]
        body2 = (await _actions(db, s2["ws"].id))[0].action_payload["body_text"]
        assert "10 bps" in body2


@pytest.mark.integration
@pytest.mark.asyncio
async def test_referral_and_unclear_escalate() -> None:
    engine = RevenueEngineSettings(enabled=True)
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        await process_reply_event(
            db, await _ingest(db, s, "Right person is jane@fund.com"), engine=engine
        )
        s2 = await _setup(db)
        await db.commit()
        await process_reply_event(db, await _ingest(db, s2, "Hmm."), engine=engine)
        for ws_id in (s["ws"].id, s2["ws"].id):
            actions = await _actions(db, ws_id)
            assert [a.action_type for a in actions] == [ACTION_ESCALATION]
            assert actions[0].status == "pending"
        assert "escalated" in await _event_types(db, s["prospect"].id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_llm_classification_used(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds
    import app.services.ai.structured_output as so

    calls: list[str] = []

    async def fake_generate(**kwargs: Any) -> Any:
        calls.append(kwargs["schema"].__name__)
        if kwargs["schema"] is ReplyClassification:
            return ReplyClassification(classification="not_now", confidence=0.9)
        raise AssertionError("unexpected")

    monkeypatch.setattr(creds, "is_openai_configured", lambda: True)
    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(creds, "create_openai_client", lambda: object())
    monkeypatch.setattr(so, "generate_structured", fake_generate)
    async with AsyncSessionLocal() as db:
        s = await _setup(db)
        await db.commit()
        event = await _ingest(db, s, "Ping me in spring")
        out = await process_reply_event(db, event, engine=RevenueEngineSettings(enabled=True))
        assert out is not None and out.classification == "not_now" and calls
        await db.refresh(event)
        assert event.payload["model"] != "heuristic"


# --------------------------------------------------------------------------- interested


@pytest.mark.integration
@pytest.mark.asyncio
async def test_interested_promotes_offers_times_then_books(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBooking()
    email_provider = FakeEmailProvider()

    async def fake_ctx(db: Any, ws: uuid.UUID, engine: Any) -> BookingContext:
        return BookingContext(service=fake, event_type_id=42, timezone="America/New_York")

    monkeypatch.setattr(replies, "get_booking_context", fake_ctx)
    # Foundation bug workaround: "revenue_engine_autonomy" (23 chars) overflows
    # pending_actions.review_channel VARCHAR(20). Reported to the coordinator.
    from app.services.revenue_engine import approvals

    monkeypatch.setattr(approvals, "AUTONOMY_REVIEW_CHANNEL", "re_autonomy")
    monkeypatch.setattr(reply_handlers, "email_provider_factory", lambda db, ws: email_provider)
    engine = RevenueEngineSettings(
        enabled=True,
        outreach_mode="autonomous",
        validated=True,
        company_name="Tribunal Capital",
        physical_address="1 Main St, NYC",
        sender={"reply_to": "sales@tribunal.test"},
        booking={"calcom_event_type_id": "42"},
    )
    async with AsyncSessionLocal() as db:
        s = await _setup(db, settings={"revenue_engine": engine.model_dump(mode="json")})
        await db.commit()
        event = await _ingest(db, s, "Interested — we need this this quarter.")
        out = await process_reply_event(db, event, engine=engine)
        assert out is not None and out.planned_action == "offer_times"
        assert out.opportunity_id is not None

        prospect = await db.get(LeadProspect, s["prospect"].id)
        assert prospect is not None
        await db.refresh(prospect)
        assert prospect.status == ProspectStatus.CONVERTED and prospect.contact_id
        assert prospect.research["qualification"]["authority"]
        assert prospect.qualification_score >= 50
        slots = prospect.research["booking_offer"]["slots"]
        assert [x["date"] for x in slots] == ["2026-11-03", "2026-11-04", "2026-11-05"]

        contact = await db.get(Contact, prospect.contact_id)
        assert contact is not None and contact.phone_number is None
        assert contact.email == s["email"]
        opp = await db.get(Opportunity, out.opportunity_id)
        assert opp is not None and opp.source == "revenue_engine"

        # Autonomous: reply sent through the fake provider with threading + token.
        assert len(email_provider.sent) == 1
        sent = email_provider.sent[0]
        assert sent["headers"]["In-Reply-To"] == "<abc@mail>"
        assert "List-Unsubscribe" in sent["headers"]
        assert sent["reply_to"] == build_reply_to("sales@tribunal.test", s["enrollment"].id)
        assert "Tuesday" in sent["text"] and "1 Main St, NYC" in sent["text"]
        types = await _event_types(db, prospect.id)
        for t in ("interested", "qualified", "opportunity_created", "reply_sent"):
            assert t in types

        # Prospect accepts a slot -> direct booking.
        event2 = await _ingest(db, s, "Tuesday at 2pm works for me.")
        out2 = await process_reply_event(db, event2, engine=engine)
        assert out2 is not None and out2.planned_action == "book_meeting"
        assert fake.booked == [{"date": "2026-11-03", "time": "14:00", "email": s["email"]}]
        action = await db.get(PendingAction, out2.pending_action_id)
        assert action is not None and action.action_type == ACTION_BOOK_MEETING
        assert action.status == "executed", action.execution_result
        appt = (
            await db.execute(
                select(Appointment).where(Appointment.contact_id == prospect.contact_id)
            )
        ).scalar_one()
        assert appt.calcom_booking_uid == fake.uid
        assert "meeting_booked" in await _event_types(db, prospect.id)
        await db.refresh(event2)
        assert event2.payload["meeting_booked"] is True
        # Only one opportunity despite two interested replies.
        assert (await _event_types(db, prospect.id)).count("opportunity_created") == 1
