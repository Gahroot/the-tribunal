"""Ideal customer profile (ICP) for the Apollo-backed revenue engine.

An :class:`IdealCustomerProfile` is a workspace-scoped targeting definition. It
carries the Apollo people-search filters used to source leads, the scoring
weights the engine uses to rank them (tuned over time by the optimizer), and a
small cursor so the prospecting worker pages through Apollo results instead of
re-fetching (and re-paying for) the same people every run.
"""

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.outbound_mission import OutboundMission
    from app.models.workspace import Workspace


class IdealCustomerProfile(Base):
    """Workspace-scoped targeting + scoring definition."""

    __tablename__ = "ideal_customer_profiles"
    __table_args__ = (Index("ix_icp_workspace_active", "workspace_id", "is_active"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Mission that receives this ICP's prospects (offer, agent, default sequence).
    mission_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("outbound_missions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Free-text value proposition / offer summary used by research + copywriting.
    value_proposition: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Apollo people-search filters (person_titles, person_seniorities,
    # organization_num_employees_ranges, person_locations,
    # q_organization_keyword_tags, q_keywords, ...). Passed through verbatim.
    apollo_filters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Scoring weights: {"title_keywords": {...}, "seniority": {...},
    # "industry_keywords": {...}, "employee_ranges": {...}, "signals": {...}}.
    scoring_weights: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Prospects below this fit score are stored but never sequenced.
    min_fit_score: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    daily_prospect_cap: Mapped[int] = mapped_column(Integer, default=25, nullable=False)

    # {"page": int, "exhausted": bool, "total_entries": int}
    search_cursor: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Optimizer output: last tuning summary, per-segment conversion snapshot.
    optimization_state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    workspace: Mapped["Workspace"] = relationship("Workspace")
    mission: Mapped["OutboundMission | None"] = relationship(
        "OutboundMission", foreign_keys=[mission_id]
    )

    def __repr__(self) -> str:
        return f"<IdealCustomerProfile(id={self.id}, name={self.name!r})>"
