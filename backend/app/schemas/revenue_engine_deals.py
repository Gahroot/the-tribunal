"""Schemas for the revenue-engine deals API (stage 5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class DealItem(BaseModel):
    opportunity_id: uuid.UUID
    name: str
    contact_name: str | None = None
    company_name: str | None = None
    amount: float | None = None
    currency: str = "USD"
    stage_name: str | None = None
    status: str
    probability: int = 0
    # healthy | watch | at_risk | critical | stalled | won | lost | abandoned
    health: str
    days_since_activity: int | None = None
    stalled: bool = False
    next_action: str | None = None
    next_action_pending_action_id: uuid.UUID | None = None
    proposal_status: Literal["none", "drafted", "pending_approval", "sent"] = "none"
    last_event_at: datetime | None = None


class ProposalSection(BaseModel):
    heading: str
    body: str


class Proposal(BaseModel):
    title: str
    summary: str
    sections: list[ProposalSection]
    price: float | None = None
    terms: str


class ProposalDraftResponse(BaseModel):
    pending_action_id: uuid.UUID
    proposal: Proposal
