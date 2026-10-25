"""Funnel ledger helpers (append-only :class:`RevenueEngineEvent`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType


def record_event(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    event_type: RevenueEventType | str,
    icp_id: uuid.UUID | None = None,
    prospect_id: uuid.UUID | None = None,
    contact_id: int | None = None,
    opportunity_id: uuid.UUID | None = None,
    sequence_id: uuid.UUID | None = None,
    pending_action_id: uuid.UUID | None = None,
    step_index: int | None = None,
    cost_cents: int = 0,
    amount: float | None = None,
    payload: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> RevenueEngineEvent:
    """Add one funnel event to the session (caller flushes/commits)."""
    event = RevenueEngineEvent(
        workspace_id=workspace_id,
        event_type=str(event_type),
        icp_id=icp_id,
        prospect_id=prospect_id,
        contact_id=contact_id,
        opportunity_id=opportunity_id,
        sequence_id=sequence_id,
        pending_action_id=pending_action_id,
        step_index=step_index,
        cost_cents=cost_cents,
        amount=amount,
        payload=payload or {},
    )
    if occurred_at is not None:
        event.occurred_at = occurred_at
    db.add(event)
    return event


async def count_events_since(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    event_type: RevenueEventType | str,
    since: datetime,
    icp_id: uuid.UUID | None = None,
) -> int:
    """Count events of one type since ``since`` (workspace, optionally ICP)."""
    stmt = select(func.count(RevenueEngineEvent.id)).where(
        RevenueEngineEvent.workspace_id == workspace_id,
        RevenueEngineEvent.event_type == str(event_type),
        RevenueEngineEvent.occurred_at >= since,
    )
    if icp_id is not None:
        stmt = stmt.where(RevenueEngineEvent.icp_id == icp_id)
    return int((await db.execute(stmt)).scalar_one())


async def has_event(
    db: AsyncSession,
    *,
    prospect_id: uuid.UUID,
    event_type: RevenueEventType | str,
) -> bool:
    """Whether the prospect already has an event of this type (idempotency)."""
    stmt = (
        select(RevenueEngineEvent.id)
        .where(
            RevenueEngineEvent.prospect_id == prospect_id,
            RevenueEngineEvent.event_type == str(event_type),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None
