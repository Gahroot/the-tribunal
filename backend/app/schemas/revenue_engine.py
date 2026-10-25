"""Schemas for the revenue-engine core API (settings, ICPs, status)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.services.revenue_engine.config import RevenueEngineSettings


class RevenueEngineSettingsResponse(RevenueEngineSettings):
    """Effective settings plus derived flags."""

    autonomous_active: bool = False


class IcpBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    value_proposition: str | None = None
    is_active: bool = True
    mission_id: uuid.UUID | None = None
    apollo_filters: dict[str, Any] = Field(default_factory=dict)
    scoring_weights: dict[str, Any] = Field(default_factory=dict)
    min_fit_score: int = Field(default=50, ge=0, le=100)
    daily_prospect_cap: int = Field(default=25, ge=0, le=1000)


class IcpCreate(IcpBase):
    pass


class IcpFromPreset(BaseModel):
    preset: str = Field(default="investment_fund_managers")
    name: str | None = None
    value_proposition: str | None = None
    mission_id: uuid.UUID | None = None


class IcpUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    value_proposition: str | None = None
    is_active: bool | None = None
    mission_id: uuid.UUID | None = None
    apollo_filters: dict[str, Any] | None = None
    scoring_weights: dict[str, Any] | None = None
    min_fit_score: int | None = Field(default=None, ge=0, le=100)
    daily_prospect_cap: int | None = Field(default=None, ge=0, le=1000)
    reset_cursor: bool = False


class IcpResponse(IcpBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    search_cursor: dict[str, Any] = Field(default_factory=dict)
    optimization_state: dict[str, Any] = Field(default_factory=dict)
    last_run_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class IcpPreset(BaseModel):
    key: str
    name: str
    description: str
    apollo_filters: dict[str, Any]
    min_fit_score: int


class ProspectingRunResponse(BaseModel):
    icp_id: str
    searched: int
    already_known: int
    skipped_low_fit: int
    enriched: int
    created: int
    merged: int
    suppressed: int
    credits_used: int
    exhausted: bool
    budget: int


class StageWorkerStatus(BaseModel):
    name: str
    enabled: bool
    running: bool


class RevenueEngineStatusResponse(BaseModel):
    enabled: bool
    autonomous_active: bool
    apollo_connected: bool
    resend_connected: bool
    calcom_connected: bool
    active_icps: int
    pending_approvals: int
    prospects_by_status: dict[str, int]
    workers: list[StageWorkerStatus]
    setup_gaps: list[str]
