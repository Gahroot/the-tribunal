"""Workspace revenue-engine settings and the outreach approval policy.

Settings live under ``workspace.settings["revenue_engine"]`` so no migration is
needed to add knobs. :func:`requires_approval` is the single answer to "may the
engine do this without a human?": production outreach stays behind explicit
approval until an operator marks the engine ``validated`` *and* switches
``outreach_mode`` to ``autonomous`` — and even then, actions listed in
``ALWAYS_APPROVE_ACTIONS`` (proposals, high-value decisions) and deals above
``high_value_deal_threshold`` still go to a human.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

SETTINGS_KEY = "revenue_engine"

# Action types the engine emits through the PendingAction approval queue.
ACTION_SEND_EMAIL = "revenue_engine.send_email"
ACTION_SEND_REPLY = "revenue_engine.send_reply"
ACTION_BOOK_MEETING = "revenue_engine.book_meeting"
ACTION_SEND_PROPOSAL = "revenue_engine.send_proposal"
ACTION_DEAL_NEXT_STEP = "revenue_engine.deal_next_step"
ACTION_APPLY_OPTIMIZATION = "revenue_engine.apply_optimization"
ACTION_ESCALATION = "revenue_engine.escalation"

# Never auto-executed regardless of mode: high-value sales decisions.
ALWAYS_APPROVE_ACTIONS = frozenset({ACTION_SEND_PROPOSAL, ACTION_ESCALATION})


class SenderIdentity(BaseModel):
    from_email: str | None = None
    from_name: str | None = None
    reply_to: str | None = None


class BookingConfig(BaseModel):
    # Cal.com event type used for partner meetings; falls back to workspace default.
    calcom_event_type_id: str | None = None
    # Public booking link offered in replies when direct booking isn't possible.
    booking_url: str | None = None
    # Workspace user ids of partners whose calendars receive meetings.
    partner_user_ids: list[int] = Field(default_factory=list)
    meeting_length_minutes: int = 30


class RevenueEngineSettings(BaseModel):
    """Per-workspace engine configuration (defaults are safe: off + approval)."""

    enabled: bool = False
    # approval_required: every outbound message is a PendingAction.
    # autonomous: honoured only when ``validated`` is True.
    outreach_mode: Literal["approval_required", "autonomous"] = "approval_required"
    validated: bool = False

    prospecting_enabled: bool = True
    research_enabled: bool = True
    outreach_enabled: bool = True
    replies_enabled: bool = True
    deals_enabled: bool = True
    optimization_enabled: bool = True
    # Optimizer may apply ICP weight changes itself (else proposes them).
    auto_apply_optimizations: bool = False

    daily_email_cap: int = Field(default=40, ge=0, le=2000)
    daily_enrich_credit_cap: int = Field(default=50, ge=0, le=10000)
    prospecting_interval_minutes: int = Field(default=60, ge=5, le=10080)
    # Spend accounting for acquisition cost.
    apollo_credit_cost_cents: int = Field(default=10, ge=0)
    llm_call_cost_cents: int = Field(default=1, ge=0)
    high_value_deal_threshold: float = Field(default=25000, ge=0)
    # Deals with no activity for this many days are flagged as stalled.
    stall_after_days: int = Field(default=7, ge=1, le=180)

    sender: SenderIdentity = Field(default_factory=SenderIdentity)
    booking: BookingConfig = Field(default_factory=BookingConfig)
    # CAN-SPAM: postal address appended to every outreach email footer.
    physical_address: str | None = None
    company_name: str | None = None
    # Default sequence used when the ICP's mission has none.
    default_sequence_id: str | None = None

    @property
    def autonomous(self) -> bool:
        return self.outreach_mode == "autonomous" and self.validated


def load_settings(workspace_settings: Mapping[str, Any] | None) -> RevenueEngineSettings:
    """Parse engine settings from a workspace ``settings`` JSON blob."""
    raw = (workspace_settings or {}).get(SETTINGS_KEY) or {}
    if not isinstance(raw, Mapping):
        raw = {}
    return RevenueEngineSettings.model_validate(dict(raw))


def dump_settings(
    workspace_settings: Mapping[str, Any] | None, engine: RevenueEngineSettings
) -> dict[str, Any]:
    """Return a new workspace settings dict with the engine block replaced."""
    merged = dict(workspace_settings or {})
    merged[SETTINGS_KEY] = engine.model_dump(mode="json")
    return merged


def requires_approval(
    engine: RevenueEngineSettings,
    action_type: str,
    *,
    deal_amount: float | None = None,
) -> bool:
    """Whether ``action_type`` must be parked for a human before executing."""
    if action_type in ALWAYS_APPROVE_ACTIONS:
        return True
    if deal_amount is not None and deal_amount >= engine.high_value_deal_threshold:
        return True
    if action_type == ACTION_APPLY_OPTIMIZATION:
        return not engine.auto_apply_optimizations
    return not engine.autonomous
