"""Komendly voice bridge: auth, gates, idempotency, events, suppress, tool, worker hook."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v1 import komendly_bridge as api_module
from app.core.config import settings
from app.db.session import get_db
from app.models.campaign import CampaignContactStatus
from app.services.komendly import bridge
from app.workers import voice_campaign_worker as worker_module

WS = uuid.UUID("6a2de7f8-23c6-47c2-9d41-37084d075c61")
TOKEN = "test-bridge-token"
FIXED = {"data": {"carrier": {"type": "fixed line"}, "portability": {"line_type": "fixed line"}}}
MOBILE = {"data": {"carrier": {"type": "mobile"}, "portability": {"line_type": "mobile"}}}
VOIP = {"data": {"carrier": {"type": "voip"}, "portability": {"line_type": "voip"}}}
TOLL = {"data": {"carrier": {"type": "toll free"}, "portability": {"line_type": "toll free"}}}


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "komendly_bridge_token", TOKEN)
    monkeypatch.setattr(settings, "komendly_workspace_id", str(WS))
    monkeypatch.setattr(settings, "komendly_voice_enabled", True)
    monkeypatch.setattr(settings, "komendly_daily_call_cap", 1000)
    monkeypatch.setattr(settings, "komendly_hourly_call_cap", 100)
    monkeypatch.setattr(settings, "komendly_max_concurrent_calls", 8)
    monkeypatch.setattr(settings, "telnyx_api_key", "KEY")
    bridge._consecutive_failures.clear()
    yield


class FakeDb:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commit = AsyncMock()
        self.flush = AsyncMock()
        self.get = AsyncMock(return_value=None)

    def add(self, obj: Any) -> None:
        self.added.append(obj)


@pytest.fixture
def db() -> FakeDb:
    return FakeDb()


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Default: all gates pass; telnyx answers fixed line."""
    state: dict[str, Any] = {
        "leads": {},
        "opted_out": False,
        "dup": False,
        "today": 0,
        "cached": None,
        "lookup": FIXED,
        "lookup_calls": 0,
        "events": [],
    }

    async def get_lead(_db: Any, external_id: str) -> Any:
        return state["leads"].get(external_id)

    async def add_event(_db: Any, _ws: Any, external_id: str, etype: str, **kw: Any) -> Any:
        ev = SimpleNamespace(
            id=len(state["events"]) + 1,
            external_id=external_id,
            type=etype,
            created_at=datetime.now(UTC),
            email=kw.get("email"),
            detail=kw.get("detail"),
            call_id=kw.get("call_id"),
        )
        state["events"].append(ev)
        return ev

    async def queue_lead(*_a: Any, **_k: Any) -> tuple[int, uuid.UUID]:
        return 1, uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        state["lookup_calls"] += 1
        assert request.url.path.startswith("/v2/number_lookup/")
        assert request.url.params["type"] == "carrier"
        if isinstance(state["lookup"], int):
            return httpx.Response(state["lookup"])
        return httpx.Response(200, json=state["lookup"])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        bridge.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(bridge, "get_lead", get_lead)
    monkeypatch.setattr(bridge, "add_event", add_event)
    monkeypatch.setattr(bridge, "queue_lead", queue_lead)
    monkeypatch.setattr(bridge, "resolve_campaign", AsyncMock(return_value=None))
    monkeypatch.setattr(
        bridge, "is_phone_opted_out", AsyncMock(side_effect=lambda *a: state["opted_out"])
    )
    monkeypatch.setattr(
        bridge, "has_other_accepted_lead", AsyncMock(side_effect=lambda *a: state["dup"])
    )
    monkeypatch.setattr(
        bridge, "calls_placed_today", AsyncMock(side_effect=lambda *a: state["today"])
    )
    monkeypatch.setattr(
        bridge, "cached_line_type", AsyncMock(side_effect=lambda *a: state["cached"])
    )
    return state


def _lead(**kw: Any) -> dict[str, Any]:
    base = {
        "external_id": "L1",
        "business_name": "Joe's Plumbing",
        "phone": "+13035550100",
        "email": None,
        "website": "https://joe.example",
        "niche": "plumber",
        "city": "Denver",
        "timezone": "America/Denver",
        "gift_url": None,
        "reason": "cold",
    }
    base.update(kw)
    return base


def _app(db: FakeDb) -> FastAPI:
    app = FastAPI()
    app.include_router(api_module.router, prefix="/api/v1/komendly-bridge")

    async def _db() -> Any:
        yield db

    app.dependency_overrides[get_db] = _db
    return app


async def _post(db: FakeDb, path: str, body: Any, token: str | None = TOKEN) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://t") as c:
        return await c.post(f"/api/v1/komendly-bridge{path}", json=body, headers=headers)


# ── Auth ──


async def test_missing_token_config_is_503(db: FakeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "komendly_bridge_token", "")
    resp = await _post(db, "/leads", {"leads": []})
    assert resp.status_code == 503


@pytest.mark.parametrize("token", [None, "wrong"])
async def test_wrong_or_missing_bearer_is_401(db: FakeDb, token: str | None) -> None:
    resp = await _post(db, "/leads", {"leads": []}, token=token)
    assert resp.status_code == 401


async def test_more_than_50_leads_rejected(db: FakeDb, gates: dict[str, Any]) -> None:
    resp = await _post(db, "/leads", {"leads": [_lead(external_id=str(i)) for i in range(51)]})
    assert resp.status_code == 422


# ── Gates ──


async def _decide(db: FakeDb, **kw: Any) -> dict[str, Any]:
    resp = await _post(db, "/leads", {"leads": [_lead(**kw)]})
    assert resp.status_code == 200
    result: dict[str, Any] = resp.json()["results"][0]
    return result


async def test_fixed_line_cold_lead_accepted_with_null_gift_and_email(
    db: FakeDb, gates: dict[str, Any]
) -> None:
    assert await _decide(db) == {"external_id": "L1", "accepted": True, "reason": "accepted"}
    assert [e.type for e in gates["events"]] == ["accepted"]


@pytest.mark.parametrize("payload", [MOBILE, VOIP, TOLL, {"data": {}}])
async def test_non_landline_cold_rejected(
    db: FakeDb, gates: dict[str, Any], payload: dict[str, Any]
) -> None:
    gates["lookup"] = payload
    result = await _decide(db)
    assert result["accepted"] is False
    assert result["reason"] in {"not_landline", "lookup_failed"}
    assert gates["events"][-1].type == "rejected"


async def test_lookup_error_rejected_never_allowed(db: FakeDb, gates: dict[str, Any]) -> None:
    gates["lookup"] = 500
    assert (await _decide(db))["reason"] == "lookup_failed"


async def test_landline_via_portability_only(db: FakeDb, gates: dict[str, Any]) -> None:
    gates["lookup"] = {
        "data": {"carrier": {"type": None}, "portability": {"line_type": "landline"}}
    }
    assert (await _decide(db))["accepted"] is True


async def test_callback_skips_line_type_gate(db: FakeDb, gates: dict[str, Any]) -> None:
    gates["lookup"] = MOBILE
    assert (await _decide(db, reason="callback_requested"))["accepted"] is True


async def test_cached_line_type_skips_lookup(db: FakeDb, gates: dict[str, Any]) -> None:
    gates["cached"] = "fixed line"
    assert (await _decide(db))["accepted"] is True
    assert gates["lookup_calls"] == 0


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ({"opted_out": True}, "opted_out"),
        ({"dup": True}, "duplicate_phone"),
        ({"today": 1000}, "daily_cap"),
    ],
)
async def test_gate_rejections(
    db: FakeDb, gates: dict[str, Any], setup: dict[str, Any], reason: str
) -> None:
    gates.update(setup)
    assert (await _decide(db))["reason"] == reason
    assert gates["lookup_calls"] == 0


async def test_invalid_phone(db: FakeDb, gates: dict[str, Any]) -> None:
    assert (await _decide(db, phone="12345"))["reason"] == "invalid_phone"


async def test_voice_disabled(
    db: FakeDb, gates: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "komendly_voice_enabled", False)
    assert (await _decide(db))["reason"] == "voice_disabled"


async def test_idempotent_on_external_id(db: FakeDb, gates: dict[str, Any]) -> None:
    gates["leads"]["L1"] = SimpleNamespace(accepted=True, reason="accepted")
    queue = AsyncMock()
    bridge.queue_lead = queue  # type: ignore[assignment]  # restored by monkeypatch fixture
    assert (await _decide(db, phone="bad"))["accepted"] is True
    queue.assert_not_awaited()
    assert gates["events"] == []


# ── Line type parsing (real Telnyx shape) ──


def test_line_type_parsing_exact_shapes() -> None:
    assert bridge.is_landline(bridge.line_type_from_lookup(FIXED))
    assert not bridge.is_landline(bridge.line_type_from_lookup(MOBILE))
    assert not bridge.is_landline(bridge.line_type_from_lookup(TOLL))
    assert bridge.line_type_from_lookup({"data": {}}) is None


# ── Events cursor ──


async def test_events_cursor(db: FakeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    rows = [
        SimpleNamespace(
            id=i,
            external_id="L1",
            type="accepted",
            email=None,
            detail=None,
            call_id=None,
            created_at=now,
        )
        for i in (6, 7)
    ]
    seen: dict[str, Any] = {}

    async def list_events(_db: Any, ws: Any, after: int, limit: int) -> list[Any]:
        seen.update(ws=ws, after=after, limit=limit)
        return rows if after < 7 else []

    monkeypatch.setattr(bridge, "list_events", list_events)
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://t") as c:
        h = {"Authorization": f"Bearer {TOKEN}"}
        r = await c.get("/api/v1/komendly-bridge/events?after=5", headers=h)
        assert r.status_code == 200
        assert [e["id"] for e in r.json()["events"]] == [6, 7]
        assert r.json()["next"] == 7
        assert seen == {"ws": WS, "after": 5, "limit": 200}
        r = await c.get("/api/v1/komendly-bridge/events?after=7", headers=h)
        assert r.json() == {"events": [], "next": 7}


# ── Suppress ──


async def test_suppress_opts_out_and_stops_pending(
    db: FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = SimpleNamespace(
        status=CampaignContactStatus.PENDING,
        next_follow_up_at=datetime.now(UTC),
        suppressed_reason=None,
        suppressed_at=None,
        opted_out=False,
        opted_out_at=None,
    )
    db.get = AsyncMock(return_value=entry)
    opt = AsyncMock()
    monkeypatch.setattr(bridge, "add_opt_out", opt)
    monkeypatch.setattr(
        bridge,
        "get_lead",
        AsyncMock(return_value=SimpleNamespace(campaign_contact_id=uuid.uuid4())),
    )
    body = {"phone": "(303) 555-0100", "email": None, "external_id": "L1", "reason": "unsubscribe"}
    for _ in range(2):  # idempotent
        resp = await _post(db, "/suppress", body)
        assert resp.json() == {"ok": True}
    assert opt.await_args is not None and opt.await_args.args[2] == "+13035550100"
    assert entry.status == CampaignContactStatus.OPTED_OUT
    assert entry.next_follow_up_at is None


# ── Tool ──


def _exec_result(value: Any) -> MagicMock:
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


async def _run_tool(
    monkeypatch: pytest.MonkeyPatch, outcome: str, email: str | None = None
) -> tuple[dict[str, Any], list[Any], SimpleNamespace, AsyncMock]:
    campaign = SimpleNamespace(id=uuid.uuid4(), workspace_id=WS, contacts_opted_out=0)
    entry = SimpleNamespace(
        id=uuid.uuid4(),
        campaign_id=campaign.id,
        contact_id=1,
        status=CampaignContactStatus.CALLING,
        next_follow_up_at=None,
        suppressed_reason=None,
        suppressed_at=None,
        opted_out=False,
        opted_out_at=None,
    )
    contact = SimpleNamespace(
        phone_number="+13035550100", business_intel={"komendly": {"email": "a@b.co"}}
    )
    db = FakeDb()
    db.execute = AsyncMock(  # type: ignore[attr-defined]
        side_effect=[_exec_result(SimpleNamespace(id=uuid.uuid4())), _exec_result(entry)]
    )
    db.get = AsyncMock(side_effect=lambda model, _id: campaign if _id == campaign.id else contact)
    events: list[Any] = []

    async def add_event(_db: Any, _ws: Any, ext: str, etype: str, **kw: Any) -> None:
        events.append((ext, etype, kw.get("email")))

    opt = AsyncMock()
    monkeypatch.setattr(bridge, "add_event", add_event)
    monkeypatch.setattr(bridge, "add_opt_out", opt)
    monkeypatch.setattr(
        bridge,
        "get_lead_for_campaign_contact",
        AsyncMock(return_value=SimpleNamespace(external_id="L1")),
    )
    result = await bridge.record_gift_interest(
        db,
        call_control_id="cc1",
        outcome=outcome,
        email=email,
        notes="n",  # type: ignore[arg-type]
    )
    return result, events, entry, opt


async def test_tool_gift_yes_writes_event_with_email(monkeypatch: pytest.MonkeyPatch) -> None:
    result, events, _, opt = await _run_tool(monkeypatch, "gift_yes", email="joe@x.co")
    assert result["success"] is True
    assert events == [("L1", "gift_yes", "joe@x.co")]
    opt.assert_not_awaited()


async def test_tool_info_requested_falls_back_to_known_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, events, _, _ = await _run_tool(monkeypatch, "info_requested")
    assert events == [("L1", "info_requested", "a@b.co")]


async def test_tool_opt_out_adds_global_opt_out_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, events, entry, opt = await _run_tool(monkeypatch, "opt_out")
    assert events[0][1] == "opt_out"
    opt.assert_awaited_once()
    assert entry.status == CampaignContactStatus.OPTED_OUT and entry.opted_out


async def test_tool_rejects_unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await bridge.record_gift_interest(
        FakeDb(),
        call_control_id="cc",
        outcome="buy",
        email=None,
        notes=None,  # type: ignore[arg-type]
    )
    assert result["success"] is False


def test_tool_exposed_only_when_enabled() -> None:
    from app.services.ai.voice_tools import get_tools_from_agent_config

    def names(tools: list[str]) -> set[str]:
        agent = SimpleNamespace(enabled_tools=tools, tool_settings={})
        return {t.get("name", "") for t in get_tools_from_agent_config(agent)}

    assert "record_gift_interest" in names(["record_gift_interest"])
    assert "record_gift_interest" not in names(["take_message"])


# ── Worker hook ──


def _campaign(ws: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=ws,
        voice_agent=None,
        voice_experiment=None,
        timezone="America/New_York",
        sending_days=list(range(7)),
        sending_hours_start=None,
        sending_hours_end=None,
        sms_fallback_enabled=False,
        sms_fallback_template=None,
        sms_fallback_use_ai=False,
        sms_fallback_agent_id=None,
        calls_per_minute=10,
        voice_connection_id=None,
        from_phone_number="+12025550199",
        voice_agent_id=None,
        enable_machine_detection=True,
        calls_attempted=0,
    )


def _entry() -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=CampaignContactStatus.PENDING,
        opted_out=False,
        opted_out_at=None,
        call_attempts=0,
        last_call_status=None,
        last_call_at=None,
        first_sent_at=None,
        next_follow_up_at=now - timedelta(minutes=1),
        last_reply_at=None,
        sms_fallback_sent_at=None,
        messages_sent=0,
        voice_assignment=None,
        last_error=None,
        call_message_id=None,
        suppressed_reason=None,
        suppressed_at=None,
        contact=SimpleNamespace(
            id=1,
            phone_number="+13035550100",
            last_engaged_at=None,
            business_intel={"komendly": {"timezone": "America/Denver"}},
        ),
    )


async def _dial(monkeypatch: pytest.MonkeyPatch, ws: uuid.UUID) -> tuple[MagicMock, Any]:
    entry = _entry()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [entry]
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    voice = MagicMock()
    voice.initiate_call = AsyncMock(
        return_value=SimpleNamespace(id=uuid.uuid4(), provider_message_id="cc")
    )
    monkeypatch.setattr(worker_module, "approved_best_hour", AsyncMock(return_value=None))
    monkeypatch.setattr(worker_module, "provider_cooling_down", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge, "record_call_event", AsyncMock())
    await worker_module.VoiceCampaignWorker()._process_pending_calls(
        _campaign(ws), voice, db, MagicMock()
    )
    return voice, entry


@pytest.fixture
def komendly_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge, "breaker_paused_until", AsyncMock(return_value=None))
    monkeypatch.setattr(bridge, "calls_started_since", AsyncMock(return_value=0))
    monkeypatch.setattr(bridge, "calls_placed_today", AsyncMock(return_value=0))
    monkeypatch.setattr(bridge, "active_calls", AsyncMock(return_value=0))
    monkeypatch.setattr(bridge, "is_phone_opted_out", AsyncMock(return_value=False))
    monkeypatch.setattr(bridge, "next_contact_window", lambda *_a: None)
    monkeypatch.setattr(bridge, "pick_from_number", AsyncMock(return_value="+13136123811"))
    monkeypatch.setattr(bridge, "phone_recently_dialed", AsyncMock(return_value=False))


async def test_komendly_dial_skips_recently_dialed_phone(
    monkeypatch: pytest.MonkeyPatch, komendly_ok: None
) -> None:
    monkeypatch.setattr(bridge, "phone_recently_dialed", AsyncMock(return_value=True))
    voice, _ = await _dial(monkeypatch, WS)
    voice.initiate_call.assert_not_awaited()


async def test_komendly_dial_uses_pool_number(
    monkeypatch: pytest.MonkeyPatch, komendly_ok: None
) -> None:
    voice, _ = await _dial(monkeypatch, WS)
    voice.initiate_call.assert_awaited_once()
    assert voice.initiate_call.await_args.kwargs["from_number"] == "+13136123811"


@pytest.mark.parametrize(
    "block",
    ["kill", "hourly", "daily", "concurrent", "breaker", "opt_out", "no_number"],
)
async def test_komendly_hook_blocks_dial(
    monkeypatch: pytest.MonkeyPatch, komendly_ok: None, block: str
) -> None:
    if block == "kill":
        monkeypatch.setattr(settings, "komendly_voice_enabled", False)
    elif block == "hourly":
        monkeypatch.setattr(bridge, "calls_started_since", AsyncMock(return_value=100))
    elif block == "daily":
        monkeypatch.setattr(bridge, "calls_placed_today", AsyncMock(return_value=1000))
    elif block == "concurrent":
        monkeypatch.setattr(bridge, "active_calls", AsyncMock(return_value=8))
    elif block == "breaker":
        monkeypatch.setattr(
            bridge, "breaker_paused_until", AsyncMock(return_value=datetime.now(UTC))
        )
    elif block == "opt_out":
        monkeypatch.setattr(bridge, "is_phone_opted_out", AsyncMock(return_value=True))
    else:
        monkeypatch.setattr(bridge, "pick_from_number", AsyncMock(return_value=None))
    voice, entry = await _dial(monkeypatch, WS)
    voice.initiate_call.assert_not_awaited()
    if block == "opt_out":
        assert entry.status == CampaignContactStatus.OPTED_OUT


async def test_non_komendly_campaign_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "komendly_voice_enabled", False)
    explode = AsyncMock(side_effect=AssertionError("komendly hook ran"))
    monkeypatch.setattr(bridge, "campaign_capacity", explode)
    monkeypatch.setattr(bridge, "pre_call_check", explode)
    voice, _ = await _dial(monkeypatch, uuid.uuid4())
    voice.initiate_call.assert_awaited_once()
    assert voice.initiate_call.await_args.kwargs["from_number"] == "+12025550199"


# ── Circuit breaker ──


async def test_breaker_trips_after_five_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    async def add_event(_db: Any, _ws: Any, _ext: str, etype: str, **kw: Any) -> None:
        events.append(etype)

    monkeypatch.setattr(bridge, "add_event", add_event)
    results = [await bridge.record_call_failure(FakeDb(), WS, "x") for _ in range(5)]  # type: ignore[arg-type]
    assert results == [False, False, False, False, True]
    assert events == ["paused"]
    bridge.record_call_success(WS)
    assert not await bridge.record_call_failure(FakeDb(), WS, "x")  # type: ignore[arg-type]


def test_contact_local_window() -> None:
    # Monday 10:00 Denver is inside; Saturday is deferred to Monday 9:00 Denver.
    monday = datetime(2026, 11, 9, 17, 0, tzinfo=UTC)
    assert bridge.next_contact_window(monday, "America/Denver") is None
    saturday = datetime(2026, 11, 14, 17, 0, tzinfo=UTC)
    assert bridge.next_contact_window(saturday, "America/Denver") == datetime(
        2026, 11, 16, 16, 0, tzinfo=UTC
    )


def test_completed_campaign_is_reopened_by_new_lead_source() -> None:
    """Guard: the reopen logic lives next to the PENDING enqueue in the bridge."""
    import inspect

    from app.services.komendly import bridge

    src = inspect.getsource(bridge)
    assert "campaign.status == CampaignStatus.COMPLETED" in src
    assert "campaign.status = CampaignStatus.RUNNING" in src


def test_voip_lookup_keeps_carrier_and_business_voip_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"data": {"carrier": {"type": "voip", "name": "RingCentral, Inc."}, "portability": {}}}
    lt = bridge.line_type_from_lookup(body)
    assert lt == "voip:ringcentral, inc."
    assert not bridge.is_landline(lt)
    monkeypatch.setattr(settings, "komendly_allow_business_voip", False)
    assert not bridge.is_cold_callable(lt)
    monkeypatch.setattr(settings, "komendly_allow_business_voip", True)
    assert bridge.is_cold_callable(lt)
    google = bridge.line_type_from_lookup(
        {"data": {"carrier": {"type": "voip", "name": "Google (Grand Central) - SVR"}}}
    )
    assert not bridge.is_cold_callable(google)
    assert not bridge.is_cold_callable("voip")
    assert not bridge.is_cold_callable("mobile")
    assert bridge.is_cold_callable("fixed line")
