"""Komendly bridge v1.1 text delivery: tool args/events, POST /sms checks, STOP hook."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.encryption import hash_phone
from app.models.campaign import CampaignContactStatus
from app.models.conversation import MessageChannel
from app.services.komendly import bridge
from app.services.telephony import inbound_text
from tests.services.komendly.test_komendly_bridge import TOKEN, WS, FakeDb, _app, _exec_result

CELL = "+17205550123"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "komendly_bridge_token", TOKEN)
    monkeypatch.setattr(settings, "komendly_workspace_id", str(WS))
    monkeypatch.setattr(settings, "komendly_sms_enabled", True)
    monkeypatch.setattr(settings, "komendly_sms_from", "")
    yield


# ── Tool ──


async def _tool(
    monkeypatch: pytest.MonkeyPatch, outcome: str, **kw: Any
) -> tuple[dict[str, Any], list[dict[str, Any]], SimpleNamespace]:
    campaign = SimpleNamespace(id=uuid.uuid4(), workspace_id=WS, contacts_opted_out=0)
    entry = SimpleNamespace(
        id=uuid.uuid4(),
        campaign_id=campaign.id,
        contact_id=1,
        status=CampaignContactStatus.CALLING,
        next_follow_up_at=None,
        suppressed_reason=None,
    )
    contact = SimpleNamespace(
        phone_number="+13035550100", business_intel={"komendly": {"email": "a@b.co"}}
    )
    db = FakeDb()
    db.execute = AsyncMock(  # type: ignore[attr-defined]
        side_effect=[_exec_result(SimpleNamespace(id=uuid.uuid4())), _exec_result(entry)]
    )
    db.get = AsyncMock(side_effect=lambda model, _id: campaign if _id == campaign.id else contact)
    events: list[dict[str, Any]] = []

    async def add_event(_db: Any, _ws: Any, ext: str, etype: str, **k: Any) -> None:
        events.append({"external_id": ext, "type": etype, **k})

    monkeypatch.setattr(bridge, "add_event", add_event)
    monkeypatch.setattr(bridge, "add_opt_out", AsyncMock())
    monkeypatch.setattr(
        bridge,
        "get_lead_for_campaign_contact",
        AsyncMock(return_value=SimpleNamespace(external_id="L1")),
    )
    result = await bridge.record_gift_interest(
        db, call_control_id="cc1", outcome=outcome, email=None, notes=None, **kw
    )
    return result, events, contact


async def test_tool_sms_delivery_normalized_and_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    result, events, contact = await _tool(
        monkeypatch, "gift_yes", delivery="sms", sms_phone="(720) 555-0123"
    )
    assert result == {"success": True, "recorded": "gift_yes"}
    assert events[0]["delivery"] == "sms" and events[0]["sms_phone"] == CELL
    consent = contact.business_intel["komendly_sms_consent"]
    assert consent["phone"] == CELL and consent["call_id"] == "cc1" and consent["at"]
    assert contact.business_intel["komendly"] == {"email": "a@b.co"}


async def test_tool_invalid_sms_phone_stored_null_with_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, events, contact = await _tool(
        monkeypatch, "info_requested", delivery="sms", sms_phone="555-01"
    )
    assert events[0]["sms_phone"] is None and events[0]["delivery"] == "sms"
    assert "invalid sms_phone" in events[0]["detail"]
    assert "warning" in result
    assert "komendly_sms_consent" not in contact.business_intel


async def test_tool_email_delivery_and_non_link_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    _, events, _ = await _tool(monkeypatch, "gift_yes", delivery="email")
    assert events[0]["delivery"] == "email" and events[0]["sms_phone"] is None
    _, events, contact = await _tool(monkeypatch, "not_interested", delivery="sms", sms_phone=CELL)
    assert events[0]["delivery"] is None and events[0]["sms_phone"] is None
    assert "komendly_sms_consent" not in contact.business_intel


def test_tool_schema_has_delivery_args() -> None:
    from app.services.ai.tool_definitions import TOOL_DEFINITIONS

    params = TOOL_DEFINITIONS["record_gift_interest"].arguments.model_json_schema()
    assert {"delivery", "sms_phone"} <= set(params["properties"])
    assert params.get("required") == ["outcome"]


async def test_events_expose_delivery_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    row = SimpleNamespace(
        id=1,
        external_id="L1",
        type="gift_yes",
        email=None,
        detail=None,
        call_id="cc1",
        delivery="sms",
        sms_phone=CELL,
        created_at=datetime.now(UTC),
    )
    monkeypatch.setattr(bridge, "list_events", AsyncMock(return_value=[row]))
    async with AsyncClient(transport=ASGITransport(app=_app(FakeDb())), base_url="http://t") as c:
        r = await c.get(
            "/api/v1/komendly-bridge/events", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    ev = r.json()["events"][0]
    assert ev["delivery"] == "sms" and ev["sms_phone"] == CELL


# ── POST /sms ──


@pytest.fixture
def sms(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "lead": SimpleNamespace(accepted=True, sms_sends=None),
        "requested": CELL,
        "opted_out": False,
        "sent": [],
    }

    async def requested(_db: Any, _ws: Any, _ext: str, phone: str) -> Any:
        return SimpleNamespace(call_id="cc1") if phone == state["requested"] else None

    async def send(_db: Any, _ws: Any, **kw: Any) -> str:
        if state.get("fail"):
            raise RuntimeError("telnyx down")
        state["sent"].append(kw)
        return f"msg-{len(state['sent'])}"

    monkeypatch.setattr(bridge, "get_lead", AsyncMock(side_effect=lambda *_: state["lead"]))
    monkeypatch.setattr(bridge, "requested_sms_event", requested)
    monkeypatch.setattr(
        bridge, "is_phone_opted_out", AsyncMock(side_effect=lambda *_: state["opted_out"])
    )
    monkeypatch.setattr(bridge, "pick_sms_from", AsyncMock(return_value="+13135550000"))
    monkeypatch.setattr(bridge, "telnyx_send", send)
    return state


async def _sms(body: dict[str, Any]) -> httpx.Response:
    async with AsyncClient(transport=ASGITransport(app=_app(FakeDb())), base_url="http://t") as c:
        return await c.post(
            "/api/v1/komendly-bridge/sms",
            json=body,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )


def _body(text: str = "Hi from Komendly! https://komendly.com/gift/x", to: str = CELL) -> Any:
    return {"external_id": "L1", "to": to, "body": text}


async def test_sms_success_appends_stop_and_is_idempotent(sms: dict[str, Any]) -> None:
    r = await _sms(_body())
    assert r.status_code == 200 and r.json() == {"ok": True, "message_id": "msg-1"}
    sent = sms["sent"][0]
    assert sent["to"] == CELL and sent["from_number"] == "+13135550000"
    assert sent["body"].endswith(" Reply STOP to opt out.")
    r = await _sms(_body())
    assert r.json() == {"ok": True, "message_id": "msg-1"}
    assert len(sms["sent"]) == 1


async def test_sms_disabled(sms: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "komendly_sms_enabled", False)
    r = await _sms(_body())
    assert r.status_code == 409 and r.json() == {"reason": "sms_disabled"}


async def test_sms_not_requested(sms: dict[str, Any]) -> None:
    r = await _sms(_body(to="+17205559999"))
    assert r.status_code == 409 and r.json() == {"reason": "not_requested"}
    sms["lead"] = None
    r = await _sms(_body())
    assert r.json() == {"reason": "not_requested"}
    assert sms["sent"] == []


async def test_sms_opted_out(sms: dict[str, Any]) -> None:
    sms["opted_out"] = True
    r = await _sms(_body())
    assert r.status_code == 409 and r.json() == {"reason": "opted_out"}


async def test_sms_limit_two_per_lead(sms: dict[str, Any]) -> None:
    for i in range(2):
        assert (await _sms(_body(f"text {i}"))).status_code == 200
    r = await _sms(_body("text 3"))
    assert r.status_code == 409 and r.json() == {"reason": "limit"}
    assert len(sms["sent"]) == 2


async def test_sms_send_failed(sms: dict[str, Any]) -> None:
    sms["fail"] = True
    r = await _sms(_body())
    assert r.status_code == 502 and r.json() == {"reason": "send_failed"}
    assert not sms["lead"].sms_sends


async def test_sms_body_too_long_rejected(sms: dict[str, Any]) -> None:
    assert (await _sms(_body("x" * 321))).status_code == 422


# ── Inbound STOP hook ──


def _scalars(values: list[Any]) -> MagicMock:
    r = MagicMock()
    r.scalars.return_value.all.return_value = values
    return r


async def test_stop_emits_opt_out_for_matching_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb()
    db.execute = AsyncMock(side_effect=[_scalars(["L1"]), _scalars([])])  # type: ignore[attr-defined]
    events: list[tuple[str, str]] = []

    async def add_event(_db: Any, _ws: Any, ext: str, etype: str, **_k: Any) -> None:
        events.append((ext, etype))

    opt = AsyncMock()
    monkeypatch.setattr(bridge, "add_event", add_event)
    monkeypatch.setattr(bridge, "add_opt_out", opt)
    assert await bridge.handle_inbound_stop(db, WS, "7205550123", "STOP") == 1  # type: ignore[arg-type]
    assert events == [("L1", "opt_out")]
    assert opt.await_args is not None and opt.await_args.args[2] == CELL
    db.commit.assert_awaited_once()


async def test_stop_ignored_for_other_workspace_and_non_stop() -> None:
    db = FakeDb()
    db.execute = AsyncMock()  # type: ignore[attr-defined]
    assert await bridge.handle_inbound_stop(db, uuid.uuid4(), CELL, "STOP") == 0  # type: ignore[arg-type]
    assert await bridge.handle_inbound_stop(db, WS, CELL, "thanks!") == 0  # type: ignore[arg-type]
    db.execute.assert_not_awaited()


async def test_inbound_side_effects_call_stop_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    hook = AsyncMock(return_value=0)
    monkeypatch.setattr(bridge, "handle_inbound_stop", hook)
    monkeypatch.setattr(inbound_text, "_load_conversation", AsyncMock(return_value=None))
    monkeypatch.setattr(inbound_text, "_send_push_notification", AsyncMock())
    monkeypatch.setattr(
        "app.services.message_tests.reply_attribution.attribute_message_test_reply", AsyncMock()
    )
    event = inbound_text.InboundTextEvent(
        provider_message_id="m1",
        from_number=CELL,
        to_number="+13135550000",
        body="STOP",
        workspace_id=WS,
        channel=MessageChannel.SMS,
    )
    await inbound_text.run_inbound_text_side_effects(
        db=MagicMock(),
        message=SimpleNamespace(conversation_id=uuid.uuid4()),
        event=event,
        log=MagicMock(),
    )
    hook.assert_awaited_once()
    assert hook.await_args is not None and hook.await_args.args[2:] == (CELL, "STOP")


def test_sms_phone_hash_matches_stored() -> None:
    assert hash_phone(CELL) == hash_phone(bridge.normalize_phone("720-555-0123") or "")
