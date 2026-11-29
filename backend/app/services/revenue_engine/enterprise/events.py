"""Enterprise funnel event types, recorded on the shared ``revenue_engine_events``
ledger with ``payload.account_id`` (and ``payload.commission_id`` when relevant)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.revenue_engine.events import record_event


class EAEvent(StrEnum):
    DISCOVERED = "ea_discovered"
    RESEARCHED = "ea_researched"
    QUALIFIED = "ea_qualified"
    DISQUALIFIED = "ea_disqualified"
    COMMISSIONED = "ea_commissioned"
    BUILD_STARTED = "ea_build_started"
    BUILD_FINISHED = "ea_build_finished"
    BUILD_FAILED = "ea_build_failed"
    VERIFIED = "ea_verified"
    VERIFICATION_FAILED = "ea_verification_failed"
    DEPLOYED = "ea_deployed"
    EXPIRED = "ea_expired"
    REVOKED = "ea_revoked"
    CANCELLED = "ea_cancelled"
    OUTREACH_DRAFTED = "ea_outreach_drafted"
    OUTREACH_APPROVED = "ea_outreach_approved"
    EMAIL_SENT = "ea_email_sent"
    EMAIL_BLOCKED = "ea_email_blocked"
    POSITIVE_REPLY = "ea_positive_reply"
    MEETING_BOOKED = "ea_meeting_booked"
    MEETING_HELD = "ea_meeting_held"
    PROPOSAL = "ea_proposal"
    SIGNED = "ea_signed"
    INVOICED = "ea_invoiced"
    COLLECTED = "ea_collected"
    LOST = "ea_lost"
    CONTROL = "ea_control"


def record(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    event: EAEvent,
    account_id: uuid.UUID | None,
    commission_id: uuid.UUID | None = None,
    prospect_id: uuid.UUID | None = None,
    opportunity_id: uuid.UUID | None = None,
    pending_action_id: uuid.UUID | None = None,
    cost_cents: int = 0,
    amount: float | None = None,
    payload: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> RevenueEngineEvent:
    body: dict[str, Any] = {"account_id": str(account_id) if account_id else None}
    if commission_id is not None:
        body["commission_id"] = str(commission_id)
    body.update(payload or {})
    return record_event(
        db,
        workspace_id=workspace_id,
        event_type=event.value,
        prospect_id=prospect_id,
        opportunity_id=opportunity_id,
        pending_action_id=pending_action_id,
        cost_cents=cost_cents,
        amount=amount,
        payload=body,
        occurred_at=occurred_at,
    )
