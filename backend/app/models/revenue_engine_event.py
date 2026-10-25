"""Append-only revenue-engine funnel events + email suppression list.

:class:`RevenueEngineEvent` is the single funnel ledger for the Apollo revenue
engine: every stage (sourced, enriched, researched, email_sent, reply_received,
meeting_booked, proposal_sent, deal_won, ...) appends one row. The optimizer
and the metrics API read conversion rates, pipeline value, revenue, and
acquisition cost straight from this table, so stages never need to share
mutable counters.

:class:`EmailSuppression` is the workspace email do-not-contact list
(unsubscribes, hard bounces, complaints, manual blocks). ``GlobalOptOut`` is
phone-keyed, so email outreach needs its own list.
"""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encryption import LookupHash
from app.db.base import Base


class RevenueEventType(StrEnum):
    """Funnel event types. Stored as plain strings; extend freely."""

    SOURCED = "sourced"
    ENRICHED = "enriched"
    RESEARCHED = "researched"
    ENROLLED = "enrolled"
    EMAIL_DRAFTED = "email_drafted"
    EMAIL_SENT = "email_sent"
    EMAIL_BLOCKED = "email_blocked"
    EMAIL_BOUNCED = "email_bounced"
    REPLY_RECEIVED = "reply_received"
    REPLY_CLASSIFIED = "reply_classified"
    REPLY_SENT = "reply_sent"
    INTERESTED = "interested"
    QUALIFIED = "qualified"
    DISQUALIFIED = "disqualified"
    UNSUBSCRIBED = "unsubscribed"
    MEETING_BOOKED = "meeting_booked"
    OPPORTUNITY_CREATED = "opportunity_created"
    PROPOSAL_DRAFTED = "proposal_drafted"
    PROPOSAL_SENT = "proposal_sent"
    NEXT_ACTION_RECOMMENDED = "next_action_recommended"
    DEAL_STALLED = "deal_stalled"
    DEAL_WON = "deal_won"
    DEAL_LOST = "deal_lost"
    ESCALATED = "escalated"
    OPTIMIZED = "optimized"


class RevenueEngineEvent(Base):
    """One funnel event. Append-only."""

    __tablename__ = "revenue_engine_events"
    __table_args__ = (
        Index("ix_rev_events_ws_type_time", "workspace_id", "event_type", "occurred_at"),
        Index("ix_rev_events_prospect", "prospect_id"),
        Index("ix_rev_events_opportunity", "opportunity_id"),
        Index("ix_rev_events_icp_time", "icp_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    icp_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ideal_customer_profiles.id", ondelete="SET NULL"),
        nullable=True,
    )
    prospect_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("lead_prospects.id", ondelete="SET NULL"), nullable=True
    )
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True
    )
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True
    )
    sequence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("outbound_sequences.id", ondelete="SET NULL"), nullable=True
    )
    pending_action_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pending_actions.id", ondelete="SET NULL"), nullable=True
    )

    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Sequence step index for email events (variant analysis).
    step_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Spend attributed to this event (Apollo credits, LLM, email), in cents.
    cost_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Money attached to this event (pipeline value / closed revenue).
    amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )

    def __repr__(self) -> str:
        return f"<RevenueEngineEvent({self.event_type}, prospect={self.prospect_id})>"


class EmailSuppression(Base):
    """Workspace email do-not-contact entry (lookup-hash keyed, no plaintext)."""

    __tablename__ = "email_suppressions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "email_hash", name="uq_email_suppressions_ws_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    email_hash: Mapped[str] = mapped_column(LookupHash(), nullable=False)
    # unsubscribe | bounce | complaint | manual | reply_opt_out
    reason: Mapped[str] = mapped_column(String(50), nullable=False)
    source: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
