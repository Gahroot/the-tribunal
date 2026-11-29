"""Enterprise reply routing: replayed Resend inbound/bounce payloads stop the account."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import AccountStatus
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine.config import ACTION_ESCALATION
from app.services.revenue_engine.enterprise import outreach_handlers
from app.services.revenue_engine.enterprise.replies import build_reply_to, parse_reply_token
from app.services.revenue_engine.replies import process_reply_event
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.webhooks.resend import (
    check_resend_idempotency,
    dispatch_resend_event,
    parse_resend_event,
)
from tests.services.revenue_engine.enterprise.commission_support import session
from tests.services.revenue_engine.enterprise.test_outreach import (
    TO,
    _approve_and_send,
    _events,
    _queue,
    _set_cfg,
    _setup,
    _stakeholder,
)
from tests.services.revenue_engine.outreach_support import FakeEmailProvider

LOG = structlog.get_logger()
COLLEAGUE = f"lee-{uuid.uuid4().hex[:8]}@granite-ridge.example"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeEmailProvider:
    fake = FakeEmailProvider()
    monkeypatch.setattr(
        outreach_handlers,
        "get_delivery_service",
        lambda: OutboundDeliveryService(email_provider=fake),
    )
    return fake


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds

    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: False)


def _inbound(sender: str, to: str, text: str) -> dict[str, Any]:
    return {
        "type": "email.received",
        "created_at": "2026-11-27T10:00:00Z",
        "data": {
            "email_id": uuid.uuid4().hex,
            "from": f"Dana Smith <{sender}>",
            "to": [to],
            "subject": "Re: Concept demo",
            "message_id": "<abc@mail>",
            "text": text,
        },
    }


async def _replay(db: AsyncSession, payload: dict[str, Any]) -> str:
    event = parse_resend_event(payload, provider_event_id=f"svix-{uuid.uuid4().hex[:8]}")
    decision = await check_resend_idempotency(db, event, LOG)
    assert decision.should_process
    return (await dispatch_resend_event(db, event, LOG)).status


async def _reply_event(db: AsyncSession, ws_id: uuid.UUID) -> RevenueEngineEvent:
    rows = await _events(db, ws_id, "reply_received")
    assert len(rows) == 1
    return rows[0]


def test_reply_token_round_trip() -> None:
    sid = uuid.uuid4()
    addr = build_reply_to("nolan+x@blackmountain.solutions", sid)
    assert addr == f"nolan+ea-{sid.hex}@blackmountain.solutions"
    assert parse_reply_token(["other@x.com", addr or ""]) == sid
    assert build_reply_to(None, sid) is None


@pytest.mark.integration
async def test_tokened_positive_reply_stops_account_and_escalates(
    provider: FakeEmailProvider,
) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db)
        other = await _stakeholder(db, acct, COLLEAGUE, "Lee")
        await _set_cfg(db, ws, test_recipient_allowlist=[TO, COLLEAGUE])
        sent = await _queue(db, ws, c, sh)
        assert (await _approve_and_send(db, sent.action_id))["status"] == "sent"
        reply_to = provider.sent[0]["reply_to"]
        assert parse_reply_token(reply_to) == sh.id
        queued_other = await _queue(db, ws, c, other)
        assert queued_other.status == "pending"

        status = await _replay(db, _inbound(TO, reply_to, "Sounds good, happy to chat next week."))
        assert status == "processed"
        event = await _reply_event(db, ws.id)
        assert event.payload["matched_by"] == "ea_token"
        assert event.payload["ea_account_id"] == str(acct.id)
        prospect = await db.get(LeadProspect, sh.prospect_id)
        await db.refresh(prospect)
        assert prospect is not None and prospect.last_replied_at is not None
        # The colleague's queued first touch is expired and new ones are blocked.
        expired = await db.get(PendingAction, queued_other.action_id)
        await db.refresh(expired)
        assert expired is not None and expired.status == "expired"
        blocked = await _queue(db, ws, c, other)
        assert blocked.reason == "account_replied"

        outcome = await process_reply_event(db, event)
        assert outcome is not None and outcome.classification == "interested"
        assert len(await _events(db, ws.id, "ea_positive_reply")) == 1
        escalation = await db.get(PendingAction, outcome.pending_action_id)
        assert escalation is not None
        assert (escalation.action_type, escalation.status) == (ACTION_ESCALATION, "pending")
        assert escalation.action_payload["account_id"] == str(acct.id)
        await db.refresh(acct)
        assert acct.status == AccountStatus.ENGAGED.value
        assert len(provider.sent) == 1  # nothing auto-replied


@pytest.mark.integration
async def test_untokened_negative_reply_matched_by_sender(
    provider: FakeEmailProvider,
) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db)
        status = await _replay(
            db, _inbound(TO, "nolan@blackmountain.solutions", "Not interested, thanks.")
        )
        assert status == "processed"
        event = await _reply_event(db, ws.id)
        assert event.payload["matched_by"] == "ea_email_hash"
        outcome = await process_reply_event(db, event)
        assert outcome is not None and outcome.classification == "not_interested"
        assert await _events(db, ws.id, "ea_positive_reply") == []
        assert await is_email_suppressed(db, ws.id, TO)
        escalations = await db.execute(
            select(PendingAction).where(
                PendingAction.workspace_id == ws.id, PendingAction.action_type == ACTION_ESCALATION
            )
        )
        assert len(escalations.scalars().all()) == 1
        assert (await _queue(db, ws, c, sh)).reason == "suppressed"
        await db.refresh(acct)
        assert acct.status != AccountStatus.ENGAGED.value


@pytest.mark.integration
async def test_bounce_of_first_touch_suppresses(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        sent = await _queue(db, ws, c, sh)
        assert (await _approve_and_send(db, sent.action_id))["status"] == "sent"
        data = {
            "email_id": "re_1",
            "to": [TO],
            "bounce": {"type": "Permanent", "subType": "General"},
        }
        event = parse_resend_event({"type": "email.bounced", "data": data}, provider_event_id=None)
        assert (await dispatch_resend_event(db, event, LOG)).status == "processed"
        assert await is_email_suppressed(db, ws.id, TO)
        prospect = await db.get(LeadProspect, sh.prospect_id)
        await db.refresh(prospect)
        assert prospect is not None and prospect.status == ProspectStatus.SUPPRESSED
