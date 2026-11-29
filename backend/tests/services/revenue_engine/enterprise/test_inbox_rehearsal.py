"""Rehearse the real HTTP boundaries without contacting Resend or any inbox."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v1.revenue_engine.public import router as public_router
from app.api.webhooks.resend import router as resend_router
from app.core.config import settings
from app.models.pending_action import PendingAction
from app.services.ai import openai_credentials
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine import replies
from app.services.revenue_engine.enterprise import outreach_handlers
from app.services.revenue_engine.enterprise.funnel import funnel_report
from app.services.revenue_engine.suppression import is_email_suppressed
from tests.contract._helpers import encode_body, new_resend_signer
from tests.services.revenue_engine.enterprise.commission_support import session
from tests.services.revenue_engine.enterprise.test_outreach import (
    _approve_and_send,
    _events,
    _queue,
    _setup,
    _stakeholder,
)
from tests.services.revenue_engine.outreach_support import FakeEmailProvider

RESEND_PATH = "/webhooks/resend"
FAKE_ORIGIN = "https://tribunal.example"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeEmailProvider:
    fake = FakeEmailProvider()
    monkeypatch.setattr(
        outreach_handlers,
        "get_delivery_service",
        lambda: OutboundDeliveryService(email_provider=fake),
    )
    monkeypatch.setattr(openai_credentials, "is_text_ai_configured", lambda: False)
    monkeypatch.setattr(settings, "api_base_url", FAKE_ORIGIN)
    return fake


def _client() -> AsyncClient:
    app = FastAPI()
    app.include_router(resend_router, prefix=RESEND_PATH)
    app.include_router(public_router, prefix="/api/v1/revenue-engine/public")
    return AsyncClient(transport=ASGITransport(app=app), base_url=FAKE_ORIGIN)


@pytest.mark.integration
async def test_signed_metadata_only_reply_is_fetched_and_stops_account(
    provider: FakeEmailProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sender = f"reply-{uuid.uuid4().hex}@granite-ridge.example"
    colleague_email = f"colleague-{uuid.uuid4().hex}@granite-ridge.example"
    signer = new_resend_signer()
    monkeypatch.setattr(settings, "resend_webhook_secret", signer.secret)
    reply_text = "Sounds good, happy to chat next week."
    fetch = AsyncMock(return_value={"text": reply_text})
    monkeypatch.setattr(replies, "fetch_received_email", fetch)
    async with session() as db, _client() as client:
        ws, acct, commission, recipient = await _setup(
            db, email=sender, test_recipient_allowlist=[sender, colleague_email]
        )
        colleague = await _stakeholder(db, acct, colleague_email, "Lee")
        await db.commit()
        queued = await _queue(db, ws, commission, recipient)
        assert (await _approve_and_send(db, queued.action_id))["status"] == "sent"
        other = await _queue(db, ws, commission, colleague)
        assert other.status == "pending" and other.action_id is not None

        email_id = str(uuid.uuid4())
        body = encode_body(
            {
                "type": "email.received",
                "data": {
                    "email_id": email_id,
                    "from": sender,
                    "to": ["forwarded@tribunal.example"],
                    "received_for": [provider.sent[0]["reply_to"]],
                    "subject": "Re: Concept demo",
                },
            }
        )
        unauthorized = await client.post(RESEND_PATH, content=body)
        assert unauthorized.status_code == 400
        assert await _events(db, ws.id, "reply_received") == []
        fetch.assert_not_awaited()

        headers = {"content-type": "application/json", **signer.sign(body)}
        accepted = await client.post(RESEND_PATH, content=body, headers=headers)
        assert accepted.status_code == 200 and accepted.json() == {"status": "ok"}
        replay = await client.post(RESEND_PATH, content=body, headers=headers)
        assert replay.status_code == 200 and replay.json()["deduped"] == "true"
        fetch.assert_awaited_once()
        assert fetch.await_args is not None and fetch.await_args.args[1:] == (ws.id, email_id)
        (event,) = await _events(db, ws.id, "reply_received")
        assert event.payload["matched_by"] == "ea_token"
        assert event.payload["text"] == reply_text
        action = await db.get(PendingAction, other.action_id)
        assert action is not None
        await db.refresh(action)
        assert action.status == "expired"
        outcome = await replies.process_reply_event(db, event)
        assert outcome is not None and outcome.classification == "interested"
        escalation = await db.get(PendingAction, outcome.pending_action_id)
        assert escalation is not None and escalation.status == "pending"
        assert len(provider.sent) == 1  # a human, not a worker, answers the reply


@pytest.mark.integration
async def test_generated_one_click_unsubscribe_suppresses_without_counting_test_send(
    provider: FakeEmailProvider,
) -> None:
    email = f"opt-out-{uuid.uuid4().hex}@granite-ridge.example"
    async with session() as db, _client() as client:
        ws, _, commission, recipient = await _setup(db, email=email)
        queued = await _queue(db, ws, commission, recipient)
        assert (await _approve_and_send(db, queued.action_id))["status"] == "sent"
        headers = provider.sent[0]["headers"]
        target = urlsplit(headers["List-Unsubscribe"].removeprefix("<").removesuffix(">"))
        assert target.scheme == "https" and target.netloc == "tribunal.example"
        # Use the URL emitted by Tribunal, not a token fabricated in the test.
        url = f"{target.path}?{target.query}"
        confirmation = await client.get(url)
        assert confirmation.status_code == 200 and "<form" in confirmation.text
        assert email not in confirmation.text
        assert not await is_email_suppressed(db, ws.id, email)
        for _ in range(2):
            confirmed = await client.post(
                url,
                content=headers["List-Unsubscribe-Post"],
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
            assert confirmed.status_code == 200 and email not in confirmed.text
        assert await is_email_suppressed(db, ws.id, email)
        assert len(await _events(db, ws.id, "unsubscribed")) == 1
        assert (await _queue(db, ws, commission, recipient)).reason == "suppressed"
        report = await funnel_report(db, ws.id)
        counts = {stage["stage"]: stage["count"] for stage in report["stages"]}
        assert counts["outreach_approved"] == counts["sent"] == 0
        assert len(provider.sent) == 1
