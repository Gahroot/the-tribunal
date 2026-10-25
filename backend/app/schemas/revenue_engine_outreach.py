"""Schemas for the revenue-engine outreach API (stage 2 + 3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class ProspectSummary(BaseModel):
    id: uuid.UUID
    full_name: str | None = None
    title: str | None = None
    company_name: str | None = None
    email: str | None = None
    fit_score: int | None = None
    lead_score: int = 0
    status: str
    icp_id: uuid.UUID | None = None
    research_summary: str | None = None
    researched_at: datetime | None = None
    last_contacted_at: datetime | None = None
    enrollment_status: str | None = None
    current_step: int | None = None


class ProspectListResponse(BaseModel):
    items: list[ProspectSummary]
    total: int
    page: int
    page_size: int


class ProspectSignalItem(BaseModel):
    signal_type: str
    strength: int
    source: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ProspectEventItem(BaseModel):
    event_type: str
    occurred_at: datetime
    step_index: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ProspectAttemptItem(BaseModel):
    step_index: int
    channel: str
    status: str
    rendered_subject: str | None = None
    rendered_body: str | None = None
    scheduled_at: datetime | None = None
    sent_at: datetime | None = None
    pending_action_id: uuid.UUID | None = None


class ProspectDetail(ProspectSummary):
    linkedin_url: str | None = None
    website_url: str | None = None
    location_label: str | None = None
    research: dict[str, Any] = Field(default_factory=dict)
    fit_reasons: list[str] = Field(default_factory=list)
    signals: list[ProspectSignalItem] = Field(default_factory=list)
    events: list[ProspectEventItem] = Field(default_factory=list)
    attempts: list[ProspectAttemptItem] = Field(default_factory=list)


class EnrollRequest(BaseModel):
    sequence_id: uuid.UUID | None = None


class EnrollResponse(BaseModel):
    enrollment_id: uuid.UUID
    sequence_id: uuid.UUID
    status: str


class SuppressRequest(BaseModel):
    reason: str | None = None


class DefaultSequenceResponse(BaseModel):
    id: uuid.UUID
    name: str
    steps: list[dict[str, Any]]
