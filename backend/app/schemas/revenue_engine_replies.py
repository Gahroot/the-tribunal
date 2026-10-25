"""Schemas for the revenue-engine replies API (stage 4)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel


class ReplyItem(BaseModel):
    id: uuid.UUID
    prospect_id: uuid.UUID | None
    prospect_name: str | None
    company_name: str | None
    from_email: str | None
    subject: str | None
    excerpt: str | None
    classification: str | None
    confidence: float | None
    received_at: datetime
    suggested_action: str | None
    pending_action_id: uuid.UUID | None
    opportunity_id: uuid.UUID | None
    meeting_booked: bool


class ReplyListResponse(BaseModel):
    items: list[ReplyItem]
    total: int
    page: int
    page_size: int
