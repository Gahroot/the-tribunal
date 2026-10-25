"""Stage 6 — funnel metrics straight from the ``revenue_engine_events`` ledger.

Everything is SQL aggregation (Postgres ``count(*) FILTER (WHERE ...)``) over
one time window, plus live pipeline value from open engine opportunities.
Rates are stage-to-stage conversions and are ``None`` when the denominator is
zero (never divide-by-zero, never a misleading 0%):

* reply_rate = replies / emails_sent
* positive_reply_rate = positive_replies / replies
* meeting_rate = meetings_booked / positive_replies
* opportunity_rate = opportunities / meetings_booked
* win_rate = deals_won / (deals_won + deals_lost)
* sourced_to_meeting_rate = meetings_booked / sourced

A reply is "positive" when its ``reply_received`` payload classification is
``interested`` or ``referral``. Replies are attributed to a sequence step via
their own ``sequence_id``/``step_index`` or, if absent, the prospect's latest
``email_sent`` before the reply.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.opportunity import Opportunity
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.services.revenue_engine.deals import engine_opportunity_filter

POSITIVE_CLASSIFICATIONS = ("interested", "referral")

E = RevenueEngineEvent
T = RevenueEventType

FUNNEL_EVENTS: dict[str, str] = {
    "sourced": T.SOURCED,
    "enriched": T.ENRICHED,
    "researched": T.RESEARCHED,
    "enrolled": T.ENROLLED,
    "emails_sent": T.EMAIL_SENT,
    "replies": T.REPLY_RECEIVED,
    "qualified": T.QUALIFIED,
    "meetings_booked": T.MEETING_BOOKED,
    "opportunities": T.OPPORTUNITY_CREATED,
    "proposals_sent": T.PROPOSAL_SENT,
    "deals_won": T.DEAL_WON,
    "deals_lost": T.DEAL_LOST,
    "unsubscribed": T.UNSUBSCRIBED,
    "bounced": T.EMAIL_BOUNCED,
}


def safe_div(num: float | int, den: float | int) -> float | None:
    return None if not den else float(num) / float(den)


def _rate(num: float | int, den: float | int) -> float | None:
    value = safe_div(num, den)
    return None if value is None else round(value, 4)


def _is(event_type: str) -> Any:
    return E.event_type == str(event_type)


def _positive() -> Any:
    return _is(T.REPLY_RECEIVED) & E.payload["classification"].astext.in_(POSITIVE_CLASSIFICATIONS)


def _count(cond: Any) -> Any:
    return func.count(E.id).filter(cond)


def _window_filters(
    workspace_id: uuid.UUID, start: datetime, end: datetime, icp_id: uuid.UUID | None
) -> list[Any]:
    filters = [E.workspace_id == workspace_id, E.occurred_at >= start, E.occurred_at < end]
    if icp_id is not None:
        filters.append(E.icp_id == icp_id)
    return filters


async def funnel_counts(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    start: datetime,
    end: datetime,
    icp_id: uuid.UUID | None = None,
) -> tuple[dict[str, int], float, int]:
    """Return (funnel counts, closed_revenue, total_cost_cents) for the window."""
    columns = [_count(_is(et)).label(key) for key, et in FUNNEL_EVENTS.items()]
    columns.append(_count(_positive()).label("positive_replies"))
    columns.append(
        func.coalesce(func.sum(E.amount).filter(_is(T.DEAL_WON)), 0).label("closed_revenue")
    )
    columns.append(func.coalesce(func.sum(E.cost_cents), 0).label("total_cost_cents"))
    row = (
        (
            await db.execute(
                select(*columns).where(*_window_filters(workspace_id, start, end, icp_id))
            )
        )
        .one()
        ._mapping
    )
    order = [
        "sourced",
        "enriched",
        "researched",
        "enrolled",
        "emails_sent",
        "replies",
        "positive_replies",
        "qualified",
        "meetings_booked",
        "opportunities",
        "proposals_sent",
        "deals_won",
        "deals_lost",
        "unsubscribed",
        "bounced",
    ]
    funnel = {key: int(row[key] or 0) for key in order}
    return funnel, float(row["closed_revenue"] or 0), int(row["total_cost_cents"] or 0)


async def pipeline_value(
    db: AsyncSession, workspace_id: uuid.UUID, icp_id: uuid.UUID | None = None
) -> float:
    """Sum of amounts of open engine opportunities (live, not windowed)."""
    stmt = select(func.coalesce(func.sum(Opportunity.amount), 0)).where(
        engine_opportunity_filter(workspace_id),
        Opportunity.status == "open",
        Opportunity.is_active.is_(True),
    )
    if icp_id is not None:
        stmt = stmt.where(
            Opportunity.id.in_(
                select(E.opportunity_id).where(
                    E.workspace_id == workspace_id,
                    E.icp_id == icp_id,
                    E.opportunity_id.is_not(None),
                )
            )
        )
    return float((await db.execute(stmt)).scalar_one() or 0)


async def by_icp(
    db: AsyncSession, workspace_id: uuid.UUID, start: datetime, end: datetime
) -> list[dict[str, Any]]:
    stmt = (
        select(
            E.icp_id,
            IdealCustomerProfile.name,
            _count(_is(T.SOURCED)).label("sourced"),
            _count(_is(T.EMAIL_SENT)).label("emails_sent"),
            _count(_is(T.REPLY_RECEIVED)).label("replies"),
            _count(_is(T.MEETING_BOOKED)).label("meetings_booked"),
            _count(_is(T.DEAL_WON)).label("deals_won"),
            func.coalesce(func.sum(E.amount).filter(_is(T.DEAL_WON)), 0).label("revenue"),
            func.coalesce(func.sum(E.cost_cents), 0).label("cost_cents"),
        )
        .join(IdealCustomerProfile, IdealCustomerProfile.id == E.icp_id)
        .where(*_window_filters(workspace_id, start, end, None), E.icp_id.is_not(None))
        .group_by(E.icp_id, IdealCustomerProfile.name)
        .order_by(IdealCustomerProfile.name)
    )
    return [
        {
            "icp_id": r.icp_id,
            "name": r.name,
            "sourced": int(r.sourced),
            "emails_sent": int(r.emails_sent),
            "replies": int(r.replies),
            "meetings_booked": int(r.meetings_booked),
            "deals_won": int(r.deals_won),
            "revenue": float(r.revenue or 0),
            "cost_cents": int(r.cost_cents or 0),
        }
        for r in (await db.execute(stmt)).all()
    ]


async def by_step(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    start: datetime,
    end: datetime,
    icp_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Per (sequence, step) sends and attributed replies."""
    sent_e = aliased(RevenueEngineEvent)

    def _last_send(col: Any) -> Any:
        return (
            select(col)
            .where(
                sent_e.workspace_id == E.workspace_id,
                sent_e.prospect_id == E.prospect_id,
                sent_e.event_type == str(T.EMAIL_SENT),
                sent_e.occurred_at <= E.occurred_at,
            )
            .order_by(sent_e.occurred_at.desc())
            .limit(1)
            .correlate(E)
            .scalar_subquery()
        )

    is_sent = _is(T.EMAIL_SENT)
    seq = func.coalesce(E.sequence_id, _last_send(sent_e.sequence_id))
    step = func.coalesce(E.step_index, _last_send(sent_e.step_index))
    inner = (
        select(
            seq.label("sequence_id"),
            step.label("step_index"),
            is_sent.label("is_sent"),
        )
        .where(
            *_window_filters(workspace_id, start, end, icp_id),
            E.event_type.in_((str(T.EMAIL_SENT), str(T.REPLY_RECEIVED))),
        )
        .subquery()
    )
    stmt = (
        select(
            inner.c.sequence_id,
            inner.c.step_index,
            func.count().filter(inner.c.is_sent.is_(True)).label("sent"),
            func.count().filter(inner.c.is_sent.is_(False)).label("replies"),
        )
        .where(inner.c.step_index.is_not(None))
        .group_by(inner.c.sequence_id, inner.c.step_index)
        .order_by(inner.c.sequence_id, inner.c.step_index)
    )
    return [
        {
            "sequence_id": r.sequence_id,
            "step_index": int(r.step_index),
            "sent": int(r.sent),
            "replies": int(r.replies),
            "reply_rate": _rate(int(r.replies), int(r.sent)),
        }
        for r in (await db.execute(stmt)).all()
    ]


async def timeseries(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    start: datetime,
    end: datetime,
    icp_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    day = cast(func.timezone("UTC", E.occurred_at), Date).label("day")
    stmt = (
        select(
            day,
            _count(_is(T.SOURCED)).label("sourced"),
            _count(_is(T.EMAIL_SENT)).label("emails_sent"),
            _count(_is(T.REPLY_RECEIVED)).label("replies"),
            _count(_is(T.MEETING_BOOKED)).label("meetings_booked"),
        )
        .where(*_window_filters(workspace_id, start, end, icp_id))
        .group_by(day)
    )
    rows = {r.day: r for r in (await db.execute(stmt)).all()}
    out: list[dict[str, Any]] = []
    current: date = start.astimezone(UTC).date()
    last: date = (end - timedelta(microseconds=1)).astimezone(UTC).date()
    while current <= last:
        r = rows.get(current)
        out.append(
            {
                "date": current,
                "sourced": int(r.sourced) if r else 0,
                "emails_sent": int(r.emails_sent) if r else 0,
                "replies": int(r.replies) if r else 0,
                "meetings_booked": int(r.meetings_booked) if r else 0,
            }
        )
        current += timedelta(days=1)
    return out


async def compute_metrics(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    days: int = 30,
    icp_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Full metrics payload per the DESIGN metrics contract."""
    end = now or datetime.now(UTC)
    # Window = the last ``days`` UTC calendar days including today.
    today = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days - 1)
    funnel, closed_revenue, total_cost = await funnel_counts(db, workspace_id, start, end, icp_id)
    rates = {
        "reply_rate": _rate(funnel["replies"], funnel["emails_sent"]),
        "positive_reply_rate": _rate(funnel["positive_replies"], funnel["replies"]),
        "meeting_rate": _rate(funnel["meetings_booked"], funnel["positive_replies"]),
        "opportunity_rate": _rate(funnel["opportunities"], funnel["meetings_booked"]),
        "win_rate": _rate(funnel["deals_won"], funnel["deals_won"] + funnel["deals_lost"]),
        "sourced_to_meeting_rate": _rate(funnel["meetings_booked"], funnel["sourced"]),
    }
    per_meeting = safe_div(total_cost, funnel["meetings_booked"])
    per_win = safe_div(total_cost, funnel["deals_won"])
    roi = safe_div(closed_revenue * 100 - total_cost, total_cost)
    icps = await by_icp(db, workspace_id, start, end)
    if icp_id is not None:
        icps = [row for row in icps if row["icp_id"] == icp_id]
    return {
        "window_days": days,
        "start": start,
        "end": end,
        "funnel": funnel,
        "rates": rates,
        "pipeline_value": await pipeline_value(db, workspace_id, icp_id),
        "closed_revenue": closed_revenue,
        "total_cost_cents": total_cost,
        "cost_per_meeting_cents": round(per_meeting) if per_meeting is not None else None,
        "acquisition_cost_cents": round(per_win) if per_win is not None else None,
        "roi": round(roi, 4) if roi is not None else None,
        "by_icp": icps,
        "by_step": await by_step(db, workspace_id, start, end, icp_id),
        "timeseries": await timeseries(db, workspace_id, start, end, icp_id),
    }
