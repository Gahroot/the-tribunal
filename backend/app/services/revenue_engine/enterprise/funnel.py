"""Attributable enterprise funnel from the ``revenue_engine_events`` ledger (PRD §11).

Each stage counts **distinct accounts** (``payload.account_id``) with at least
one event of the stage's type. Stage-to-stage conversion is
``|accounts(stage) ∩ accounts(previous)| / |accounts(previous)|`` with both
numbers returned, so every rate has an explicit denominator. Cost is the sum
of ``cost_cents`` over the stage's event group (e.g. build attempts count
against ``commissioned``); elapsed time is the median hours from an account's
first previous-stage event to its first stage event.

Booked vs held meetings and signed vs invoiced vs collected value are separate
stages / totals. The largest bottleneck is the lowest-converting transition
whose denominator is at least ``min_sample``; below that the answer is
``insufficient_data`` rather than a conclusion from a tiny sample.

The manual sales stages (meeting held, proposal, signed, invoiced, collected,
loss) are marked by a human through :func:`record_sales_stage` /
:func:`record_loss`.
"""

from __future__ import annotations

import statistics
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    DemoCommission,
    EnterpriseAccount,
    EnterpriseUseCase,
)
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.metrics import demo_economics

E = EAEvent
DEFAULT_MIN_SAMPLE = 10

# (stage, event that marks reaching it, events whose cost belongs to it)
STAGES: tuple[tuple[str, EAEvent, tuple[EAEvent, ...]], ...] = (
    ("discovered", E.DISCOVERED, (E.DISCOVERED, E.RESEARCHED)),
    ("qualified", E.QUALIFIED, (E.QUALIFIED, E.DISQUALIFIED)),
    (
        "commissioned",
        E.COMMISSIONED,
        (E.COMMISSIONED, E.BUILD_STARTED, E.BUILD_FINISHED, E.BUILD_FAILED, E.CANCELLED),
    ),
    ("verified", E.VERIFIED, (E.VERIFIED, E.VERIFICATION_FAILED)),
    ("deployed", E.DEPLOYED, (E.DEPLOYED,)),
    ("outreach_approved", E.OUTREACH_APPROVED, (E.OUTREACH_DRAFTED, E.OUTREACH_APPROVED)),
    ("sent", E.EMAIL_SENT, (E.EMAIL_SENT, E.EMAIL_BLOCKED)),
    ("positive_reply", E.POSITIVE_REPLY, (E.POSITIVE_REPLY,)),
    ("meeting_booked", E.MEETING_BOOKED, (E.MEETING_BOOKED,)),
    ("meeting_held", E.MEETING_HELD, (E.MEETING_HELD,)),
    ("proposal", E.PROPOSAL, (E.PROPOSAL,)),
    ("signed", E.SIGNED, (E.SIGNED,)),
    ("invoiced", E.INVOICED, (E.INVOICED,)),
    ("collected", E.COLLECTED, (E.COLLECTED,)),
)
STAGE_NAMES = tuple(s[0] for s in STAGES)

# Stages a human marks, with the stage that must already be recorded for the account.
MANUAL_STAGES: dict[str, tuple[EAEvent, EAEvent | None]] = {
    "positive_reply": (E.POSITIVE_REPLY, None),
    "meeting_booked": (E.MEETING_BOOKED, None),
    "meeting_held": (E.MEETING_HELD, E.MEETING_BOOKED),
    "proposal": (E.PROPOSAL, None),
    "signed": (E.SIGNED, None),
    "invoiced": (E.INVOICED, E.SIGNED),
    "collected": (E.COLLECTED, E.INVOICED),
}
AMOUNT_REQUIRED = frozenset({"signed", "invoiced", "collected"})
_STATUS_AFTER = {
    "positive_reply": AccountStatus.ENGAGED.value,
    "meeting_booked": AccountStatus.ENGAGED.value,
    "meeting_held": AccountStatus.ENGAGED.value,
    "proposal": AccountStatus.ENGAGED.value,
    "signed": AccountStatus.WON.value,
}
LOSS_REASONS = frozenset(
    {
        "no_response",
        "not_a_priority",
        "no_budget",
        "no_authority",
        "chose_competitor",
        "built_in_house",
        "security_or_procurement",
        "bad_fit",
        "timing",
        "price",
        "delivery_capacity",
        "demo_build_failed",
        "unsubscribed",
        "other",
    }
)


class FunnelError(ValueError):
    """Invalid manual stage mark (unknown stage, missing prerequisite, bad amount)."""


# --------------------------------------------------------------------------- recording


async def _account(
    db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID
) -> EnterpriseAccount:
    account = await db.get(EnterpriseAccount, account_id)
    if account is None or account.workspace_id != workspace_id:
        raise FunnelError("account_not_found")
    return account


async def _has_account_event(
    db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID, event: EAEvent
) -> bool:
    stmt = (
        select(RevenueEngineEvent.id)
        .where(
            RevenueEngineEvent.workspace_id == workspace_id,
            RevenueEngineEvent.event_type == event.value,
            RevenueEngineEvent.payload["account_id"].astext == str(account_id),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).first() is not None


async def record_sales_stage(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    stage: str,
    amount: float | None = None,
    note: str | None = None,
    actor_user_id: int | None = None,
    opportunity_id: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
) -> RevenueEngineEvent:
    """Human mark of a sales stage. Flushes (caller commits).

    ``signed``/``invoiced``/``collected`` need a positive ``amount`` (USD);
    ``meeting_held`` needs a prior ``meeting_booked``, ``invoiced`` a prior
    ``signed`` and ``collected`` a prior ``invoiced``.
    """
    if stage not in MANUAL_STAGES:
        raise FunnelError(f"unknown_stage: {stage}")
    event, prerequisite = MANUAL_STAGES[stage]
    if stage in AMOUNT_REQUIRED and (amount is None or amount <= 0):
        raise FunnelError(f"{stage} requires a positive amount")
    if amount is not None and amount < 0:
        raise FunnelError("amount must not be negative")
    account = await _account(db, workspace_id, account_id)
    if prerequisite is not None and not await _has_account_event(
        db, workspace_id, account_id, prerequisite
    ):
        raise FunnelError(f"{stage} requires {prerequisite.value} first")
    new_status = _STATUS_AFTER.get(stage)
    if new_status and account.status not in (AccountStatus.WON.value, AccountStatus.LOST.value):
        account.status = new_status
    if stage == "signed":
        account.status = AccountStatus.WON.value
    row = record(
        db,
        workspace_id=workspace_id,
        event=event,
        account_id=account_id,
        opportunity_id=opportunity_id or account.opportunity_id,
        amount=amount,
        payload={"source": "manual", "note": (note or "")[:1000] or None, "actor": actor_user_id},
        occurred_at=occurred_at,
    )
    await db.flush()
    return row


async def record_loss(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    reason: str,
    stage: str | None = None,
    note: str | None = None,
    actor_user_id: int | None = None,
    occurred_at: datetime | None = None,
) -> RevenueEngineEvent:
    """Mark an account lost with a reason (stops further outreach). Flushes."""
    if reason not in LOSS_REASONS:
        raise FunnelError(f"unknown loss reason: {reason}")
    if stage is not None and stage not in STAGE_NAMES:
        raise FunnelError(f"unknown_stage: {stage}")
    account = await _account(db, workspace_id, account_id)
    account.status = AccountStatus.LOST.value
    row = record(
        db,
        workspace_id=workspace_id,
        event=E.LOST,
        account_id=account_id,
        payload={
            "reason": reason,
            "stage": stage,
            "note": (note or "")[:1000] or None,
            "actor": actor_user_id,
        },
        occurred_at=occurred_at,
    )
    await db.flush()
    return row


# --------------------------------------------------------------------------- reporting


async def _account_filter(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    segment: str | None,
    use_case_key: str | None,
    cohort: str | None,
) -> set[str] | None:
    if segment is None and use_case_key is None and cohort is None:
        return None
    stmt = select(EnterpriseAccount.id, EnterpriseAccount.created_at).where(
        EnterpriseAccount.workspace_id == workspace_id
    )
    if segment is not None:
        stmt = stmt.where(EnterpriseAccount.segment == segment)
    if use_case_key is not None:
        stmt = stmt.where(
            EnterpriseAccount.id.in_(
                select(DemoCommission.account_id)
                .join(EnterpriseUseCase, EnterpriseUseCase.id == DemoCommission.use_case_id)
                .where(
                    DemoCommission.workspace_id == workspace_id,
                    EnterpriseUseCase.key == use_case_key,
                )
            )
        )
    rows = (await db.execute(stmt)).all()
    return {
        str(acct_id)
        for acct_id, created in rows
        if cohort is None or created.astimezone(UTC).strftime("%Y-%m") == cohort
    }


def _median_hours(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def largest_bottleneck(
    transitions: list[dict[str, Any]], *, min_sample: int = DEFAULT_MIN_SAMPLE
) -> dict[str, Any]:
    eligible = [t for t in transitions if t["denominator"] >= min_sample]
    if not eligible:
        return {"status": "insufficient_data", "stage": None, "min_sample": min_sample}
    worst = min(eligible, key=lambda t: (t["conversion"], -t["denominator"]))
    return {"status": "ok", "min_sample": min_sample, **worst}


async def funnel_report(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    segment: str | None = None,
    use_case_key: str | None = None,
    cohort: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """Stage counts, conversions (with denominators), cost, median time, values, bottleneck.

    ``cohort`` is the account discovery month ``YYYY-MM``; ``since``/``until``
    bound event times.
    """
    allowed = await _account_filter(db, workspace_id, segment, use_case_key, cohort)
    stmt = select(
        RevenueEngineEvent.event_type,
        RevenueEngineEvent.payload["account_id"].astext,
        RevenueEngineEvent.occurred_at,
        RevenueEngineEvent.cost_cents,
        RevenueEngineEvent.amount,
        RevenueEngineEvent.payload,
    ).where(
        RevenueEngineEvent.workspace_id == workspace_id,
        RevenueEngineEvent.event_type.like("ea\\_%"),
    )
    if since is not None:
        stmt = stmt.where(RevenueEngineEvent.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(RevenueEngineEvent.occurred_at < until)

    first_at: dict[str, dict[str, datetime]] = defaultdict(dict)  # event -> account -> first
    cost: Counter[str] = Counter()
    amount: defaultdict[str, float] = defaultdict(float)
    losses: Counter[str] = Counter()
    for event_type, account_id, occurred_at, cost_cents, amt, payload in (
        await db.execute(stmt)
    ).all():
        if not account_id or (allowed is not None and account_id not in allowed):
            continue
        if (payload or {}).get("test_send") and event_type in {
            E.OUTREACH_DRAFTED.value,
            E.OUTREACH_APPROVED.value,
            E.EMAIL_SENT.value,
        }:
            continue
        cost[event_type] += int(cost_cents or 0)
        amount[event_type] += float(amt or 0)
        seen = first_at[event_type]
        if account_id not in seen or occurred_at < seen[account_id]:
            seen[account_id] = occurred_at
        if event_type == E.LOST.value:
            losses[str((payload or {}).get("reason") or "unspecified")] += 1

    stages: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    prev: tuple[str, dict[str, datetime]] | None = None
    for name, event, cost_events in STAGES:
        reached = first_at.get(event.value, {})
        row: dict[str, Any] = {
            "stage": name,
            "event": event.value,
            "count": len(reached),
            "cost_cents": sum(cost[e.value] for e in cost_events),
            "median_hours_from_previous": None,
            "conversion_from_previous": None,
            "numerator": None,
            "denominator": None,
        }
        if prev is not None:
            prev_name, prev_reached = prev
            both = [a for a in reached if a in prev_reached]
            denominator = len(prev_reached)
            conversion = round(len(both) / denominator, 4) if denominator else None
            row.update(
                numerator=len(both),
                denominator=denominator,
                conversion_from_previous=conversion,
                median_hours_from_previous=_median_hours(
                    [max((reached[a] - prev_reached[a]).total_seconds(), 0) / 3600 for a in both]
                ),
            )
            if conversion is not None:
                transitions.append(
                    {
                        "stage": name,
                        "from_stage": prev_name,
                        "conversion": conversion,
                        "numerator": len(both),
                        "denominator": denominator,
                    }
                )
        stages.append(row)
        prev = (name, reached)

    booked = len(first_at.get(E.MEETING_BOOKED.value, {}))
    held = len(first_at.get(E.MEETING_HELD.value, {}))
    return {
        "workspace_id": str(workspace_id),
        "filters": {
            "segment": segment,
            "use_case_key": use_case_key,
            "cohort": cohort,
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
        },
        "stages": stages,
        "meetings": {
            "booked": booked,
            "held": held,
            "held_rate": round(held / booked, 4) if booked else None,
        },
        "value": {
            "signed": round(amount[E.SIGNED.value], 2),
            "invoiced": round(amount[E.INVOICED.value], 2),
            "collected": round(amount[E.COLLECTED.value], 2),
        },
        "total_cost_cents": sum(cost.values()),
        "demo_economics": await demo_economics(
            db, workspace_id, allowed_accounts=allowed, since=since, until=until
        ),
        "loss_reasons": dict(losses),
        "bottleneck": largest_bottleneck(transitions, min_sample=min_sample),
    }


async def record_calcom_booking(
    db: AsyncSession,
    *,
    booking_uid: str,
    attendee_emails: list[str],
    scheduled_at: datetime,
) -> RevenueEngineEvent | None:
    """Cal.com BOOKING_CREATED for an enterprise stakeholder -> ``ea_meeting_booked``.

    Matches the unique stakeholder-linked prospect for any attendee email;
    idempotent per booking uid. Flushes (caller commits). Returns None when the
    booking is not an enterprise meeting or was already recorded.
    """
    from app.services.revenue_engine.enterprise.replies import match_prospect_by_email

    for email in attendee_emails:
        found = await match_prospect_by_email(db, email) if email else None
        if found is None:
            continue
        prospect, stakeholder = found
        already = (
            await db.execute(
                select(RevenueEngineEvent.id)
                .where(
                    RevenueEngineEvent.workspace_id == prospect.workspace_id,
                    RevenueEngineEvent.event_type == E.MEETING_BOOKED.value,
                    RevenueEngineEvent.payload["booking_uid"].astext == booking_uid,
                )
                .limit(1)
            )
        ).first()
        if already is not None:
            return None
        account = await db.get(EnterpriseAccount, stakeholder.account_id)
        if account is not None and account.status not in (
            AccountStatus.WON.value,
            AccountStatus.LOST.value,
        ):
            account.status = AccountStatus.ENGAGED.value
        row = record(
            db,
            workspace_id=prospect.workspace_id,
            event=E.MEETING_BOOKED,
            account_id=stakeholder.account_id,
            prospect_id=prospect.id,
            payload={
                "source": "calcom",
                "booking_uid": booking_uid,
                "stakeholder_id": str(stakeholder.id),
                "scheduled_at": scheduled_at.isoformat(),
            },
        )
        await db.flush()
        return row
    return None
