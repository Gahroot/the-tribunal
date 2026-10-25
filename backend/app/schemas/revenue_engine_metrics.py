"""Schemas for the revenue-engine metrics + optimizations API (stage 6).

Rates are stage-to-stage conversions (``None`` when the denominator is 0):
reply = replies/emails_sent, positive_reply = positive/replies,
meeting = meetings/positive_replies, opportunity = opportunities/meetings,
win = won/(won+lost), sourced_to_meeting = meetings/sourced.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel


class FunnelCounts(BaseModel):
    sourced: int = 0
    enriched: int = 0
    researched: int = 0
    enrolled: int = 0
    emails_sent: int = 0
    replies: int = 0
    positive_replies: int = 0
    qualified: int = 0
    meetings_booked: int = 0
    opportunities: int = 0
    proposals_sent: int = 0
    deals_won: int = 0
    deals_lost: int = 0
    unsubscribed: int = 0
    bounced: int = 0


class FunnelRates(BaseModel):
    reply_rate: float | None = None
    positive_reply_rate: float | None = None
    meeting_rate: float | None = None
    opportunity_rate: float | None = None
    win_rate: float | None = None
    sourced_to_meeting_rate: float | None = None


class IcpMetrics(BaseModel):
    icp_id: uuid.UUID
    name: str
    sourced: int
    emails_sent: int
    replies: int
    meetings_booked: int
    deals_won: int
    revenue: float
    cost_cents: int


class StepMetrics(BaseModel):
    sequence_id: uuid.UUID | None = None
    step_index: int
    sent: int
    replies: int
    reply_rate: float | None = None


class TimeseriesPoint(BaseModel):
    date: date
    sourced: int
    emails_sent: int
    replies: int
    meetings_booked: int


class MetricsResponse(BaseModel):
    window_days: int
    start: datetime
    end: datetime
    funnel: FunnelCounts
    rates: FunnelRates
    pipeline_value: float
    closed_revenue: float
    total_cost_cents: int
    cost_per_meeting_cents: int | None = None
    acquisition_cost_cents: int | None = None
    roi: float | None = None
    by_icp: list[IcpMetrics]
    by_step: list[StepMetrics]
    timeseries: list[TimeseriesPoint]


class OptimizationItem(BaseModel):
    id: uuid.UUID
    kind: Literal["icp_weights", "sequence_step", "targeting"]
    icp_id: uuid.UUID | None = None
    title: str
    rationale: str
    change: dict[str, Any]
    status: Literal["proposed", "pending_approval", "applied", "rejected"]
    pending_action_id: uuid.UUID | None = None
    created_at: datetime | None = None
