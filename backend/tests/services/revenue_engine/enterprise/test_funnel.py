"""Enterprise funnel: denominators, booked vs held, value stages, bottleneck, manual marks."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import AccountStatus
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.funnel import (
    STAGE_NAMES,
    FunnelError,
    funnel_report,
    largest_bottleneck,
    record_loss,
    record_sales_stage,
)
from tests.services.revenue_engine.enterprise.commission_support import (
    NOW,
    account,
    cfg,
    session,
    workspace,
)


def _emit(
    db: AsyncSession,
    ws: Workspace,
    event: EAEvent,
    ids: list[uuid.UUID],
    *,
    hours: float = 0,
    cost: int = 0,
) -> None:
    for acct_id in ids:
        record(
            db,
            workspace_id=ws.id,
            event=event,
            account_id=acct_id,
            cost_cents=cost,
            occurred_at=NOW + timedelta(hours=hours),
        )


def _stage(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in report["stages"] if s["stage"] == name)


@pytest.mark.integration
async def test_counts_conversions_have_explicit_denominators() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        ids = [uuid.uuid4() for _ in range(20)]
        stray = uuid.uuid4()  # qualified without a discovered event: not attributable
        _emit(db, ws, EAEvent.DISCOVERED, ids, cost=1)
        _emit(db, ws, EAEvent.RESEARCHED, ids, cost=2)
        _emit(db, ws, EAEvent.QUALIFIED, [*ids[:12], stray], hours=10)
        _emit(db, ws, EAEvent.COMMISSIONED, ids[:6], hours=30)
        _emit(db, ws, EAEvent.BUILD_FAILED, ids[:2], hours=31, cost=500)
        await db.commit()

        report = await funnel_report(db, ws.id)
        assert [s["stage"] for s in report["stages"]] == list(STAGE_NAMES)
        disc, qual, com = (_stage(report, n) for n in ("discovered", "qualified", "commissioned"))
        assert disc["count"] == 20 and disc["denominator"] is None
        assert disc["cost_cents"] == 60
        assert qual["count"] == 13
        assert (qual["numerator"], qual["denominator"]) == (12, 20)
        assert qual["conversion_from_previous"] == 0.6
        assert qual["median_hours_from_previous"] == 10
        assert (com["numerator"], com["denominator"], com["conversion_from_previous"]) == (
            6,
            13,
            round(6 / 13, 4),
        )
        assert com["median_hours_from_previous"] == 20
        assert com["cost_cents"] == 1000
        verified = _stage(report, "verified")
        assert (verified["numerator"], verified["denominator"]) == (0, 6)
        assert _stage(report, "deployed")["conversion_from_previous"] is None  # 0 denominator
        assert report["total_cost_cents"] == 1060


@pytest.mark.integration
async def test_booked_vs_held_and_value_stages_distinct() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        accts = [await account(db, ws, name=f"Acct {i}") for i in range(4)]
        for a in accts:
            await record_sales_stage(
                db, workspace_id=ws.id, account_id=a.id, stage="meeting_booked"
            )
        for a in accts[:2]:
            await record_sales_stage(db, workspace_id=ws.id, account_id=a.id, stage="meeting_held")
        win = accts[0]
        await record_sales_stage(
            db, workspace_id=ws.id, account_id=win.id, stage="signed", amount=120_000
        )
        await record_sales_stage(
            db, workspace_id=ws.id, account_id=win.id, stage="invoiced", amount=60_000
        )
        await record_sales_stage(
            db, workspace_id=ws.id, account_id=win.id, stage="collected", amount=30_000
        )
        await db.commit()

        report = await funnel_report(db, ws.id)
        assert report["meetings"] == {"booked": 4, "held": 2, "held_rate": 0.5}
        held = _stage(report, "meeting_held")
        assert (held["numerator"], held["denominator"]) == (2, 4)
        assert report["value"] == {"signed": 120_000, "invoiced": 60_000, "collected": 30_000}
        assert win.status == AccountStatus.WON.value
        assert accts[3].status == AccountStatus.ENGAGED.value


@pytest.mark.integration
async def test_manual_stage_prerequisites_and_amounts() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        a = await account(db, ws)
        with pytest.raises(FunnelError, match="meeting_booked"):
            await record_sales_stage(db, workspace_id=ws.id, account_id=a.id, stage="meeting_held")
        with pytest.raises(FunnelError, match="positive amount"):
            await record_sales_stage(db, workspace_id=ws.id, account_id=a.id, stage="signed")
        with pytest.raises(FunnelError, match="ea_invoiced"):
            await record_sales_stage(
                db, workspace_id=ws.id, account_id=a.id, stage="collected", amount=5
            )
        with pytest.raises(FunnelError, match="unknown_stage"):
            await record_sales_stage(db, workspace_id=ws.id, account_id=a.id, stage="deployed")
        other = await workspace(db, cfg())
        with pytest.raises(FunnelError, match="account_not_found"):
            await record_sales_stage(
                db, workspace_id=other.id, account_id=a.id, stage="meeting_booked"
            )


@pytest.mark.integration
async def test_bottleneck_requires_min_sample() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        ids = [uuid.uuid4() for _ in range(5)]
        _emit(db, ws, EAEvent.DISCOVERED, ids)
        _emit(db, ws, EAEvent.QUALIFIED, ids[:4], hours=1)
        _emit(db, ws, EAEvent.COMMISSIONED, ids[:1], hours=2)
        await db.commit()

        small = await funnel_report(db, ws.id)  # default min_sample=10
        assert small["bottleneck"]["status"] == "insufficient_data"
        assert small["bottleneck"]["stage"] is None
        relaxed = await funnel_report(db, ws.id, min_sample=4)
        assert relaxed["bottleneck"]["stage"] == "commissioned"
        assert relaxed["bottleneck"]["denominator"] == 4
        assert relaxed["bottleneck"]["conversion"] == 0.25


@pytest.mark.integration
async def test_segment_filter_and_loss_reasons() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        credit = await account(db, ws, name="Credit Co")
        cre = await account(db, ws, name="CRE Co")
        cre.segment = "cre"
        _emit(db, ws, EAEvent.DISCOVERED, [credit.id, cre.id])
        await record_loss(db, workspace_id=ws.id, account_id=cre.id, reason="no_budget")
        await db.commit()
        with pytest.raises(FunnelError):
            await record_loss(db, workspace_id=ws.id, account_id=cre.id, reason="vibes")

        all_ = await funnel_report(db, ws.id)
        assert _stage(all_, "discovered")["count"] == 2
        assert all_["loss_reasons"] == {"no_budget": 1}
        only_credit = await funnel_report(db, ws.id, segment="private_credit")
        assert _stage(only_credit, "discovered")["count"] == 1
        assert only_credit["loss_reasons"] == {}
        assert cre.status == AccountStatus.LOST.value
        cohort = await funnel_report(db, ws.id, cohort="1999-01")
        assert _stage(cohort, "discovered")["count"] == 0


def test_largest_bottleneck_picks_lowest_eligible() -> None:
    rows = [
        {"stage": "qualified", "from_stage": "discovered", "conversion": 0.5, "denominator": 40},
        {"stage": "sent", "from_stage": "outreach_approved", "conversion": 0.0, "denominator": 3},
        {"stage": "positive_reply", "from_stage": "sent", "conversion": 0.1, "denominator": 20},
    ]
    assert largest_bottleneck(rows, min_sample=10)["stage"] == "positive_reply"
    assert largest_bottleneck(rows, min_sample=50)["status"] == "insufficient_data"


@pytest.mark.integration
async def test_calcom_booking_records_meeting_booked_once() -> None:
    import structlog

    from app.api.webhooks.calcom_handlers import handle_booking_created
    from tests.services.revenue_engine.enterprise.test_outreach import _stakeholder

    async with session() as db:
        ws = await workspace(db, cfg())
        acct = await account(db, ws)
        email = f"cal-{uuid.uuid4().hex[:6]}@granite-ridge.example"
        await _stakeholder(db, acct, email)
        await db.commit()
        data = {
            "uid": f"bk-{uuid.uuid4().hex[:8]}",
            "id": 1,
            "startTime": "2026-12-02T15:00:00Z",
            "attendees": [{"email": email.upper(), "name": "Dana Smith"}],
        }
        log = structlog.get_logger()
        await handle_booking_created(data, log)
        await handle_booking_created(data, log)  # webhook retry
        report = await funnel_report(db, ws.id)
        assert report["meetings"]["booked"] == 1
        await db.refresh(acct)
        assert acct.status == AccountStatus.ENGAGED.value
        rows = await db.execute(
            select(RevenueEngineEvent).where(
                RevenueEngineEvent.workspace_id == ws.id,
                RevenueEngineEvent.event_type == "ea_meeting_booked",
            )
        )
        events = rows.scalars().all()
        assert len(events) == 1 and events[0].payload["booking_uid"] == data["uid"]
