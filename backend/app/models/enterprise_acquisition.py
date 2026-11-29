"""Enterprise demo-led acquisition: accounts, evidence, scorecards, use cases,
stakeholders and EZCODER demo commissions.

Company-level records that sit *beside* the existing CRM rather than replacing
it: an :class:`EnterpriseAccount` links to the workspace's ``contacts`` /
``opportunities`` rows, and each :class:`EnterpriseStakeholder` with an email is
materialised as a ``LeadProspect`` (so inbound replies, suppression and
unsubscribe reuse the revenue-engine flow). Funnel stage cost/time events go to
the existing ``revenue_engine_events`` ledger with ``payload.account_id``.

All tables are workspace-scoped (``workspace_id`` CASCADE) and additive.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _now() -> datetime:
    return datetime.now(UTC)


class AccountStatus(StrEnum):
    DISCOVERED = "discovered"
    RESEARCHED = "researched"
    QUALIFIED = "qualified"
    DISQUALIFIED = "disqualified"
    EXCLUDED = "excluded"
    COMMISSIONED = "commissioned"
    DEMO_READY = "demo_ready"
    IN_OUTREACH = "in_outreach"
    ENGAGED = "engaged"
    WON = "won"
    LOST = "lost"


class EvidenceKind(StrEnum):
    VERIFIED_FACT = "verified_fact"
    INDUSTRY_ASSUMPTION = "industry_assumption"
    HYPOTHESIS = "hypothesis"


class CommissionState(StrEnum):
    QUEUED = "queued"
    BUILDING = "building"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    REMEDIATION = "remediation"
    REJECTED = "rejected"
    DEPLOYED = "deployed"
    EXPIRED = "expired"
    REVOKED = "revoked"
    CANCELLED = "cancelled"


class EnterpriseAccount(Base):
    """A target company. Dedupe keys: domain, SEC CIK, IARD/CRD number."""

    __tablename__ = "enterprise_accounts"
    __table_args__ = (
        Index(
            "uq_enterprise_accounts_ws_domain",
            "workspace_id",
            "domain",
            unique=True,
            postgresql_where=text("domain IS NOT NULL"),
        ),
        Index(
            "uq_enterprise_accounts_ws_cik",
            "workspace_id",
            "cik",
            unique=True,
            postgresql_where=text("cik IS NOT NULL"),
        ),
        Index(
            "uq_enterprise_accounts_ws_crd",
            "workspace_id",
            "crd",
            unique=True,
            postgresql_where=text("crd IS NOT NULL"),
        ),
        Index("ix_enterprise_accounts_ws_status", "workspace_id", "status"),
        Index("ix_enterprise_accounts_ws_name", "workspace_id", "normalized_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    parent_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="SET NULL"), nullable=True
    )
    # Links into the existing CRM (no parallel contact/deal store).
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True
    )
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    website_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    cik: Mapped[str | None] = mapped_column(String(10), nullable=True)
    crd: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # private_credit | cre | private_equity | lender | investment_manager | other
    segment: Mapped[str] = mapped_column(String(50), nullable=False, default="other")
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AccountStatus.DISCOVERED.value
    )
    source: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    # Every public record that contributed (SEC filings, IAPD firm, merged vehicles).
    source_refs: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    # Structured public profile (state, SIC, Form D offering amounts, ADV scope...).
    profile: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    # Exclusions (any true => never commissioned / contacted).
    is_current_client: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_restricted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_suppressed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    exclusion_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Operator controls.
    paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    dossier: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    dossier_generated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dossier_model: Mapped[str | None] = mapped_column(String(50), nullable=True)
    spent_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    @property
    def excluded(self) -> bool:
        return self.is_current_client or self.is_restricted or self.is_suppressed


class EnterpriseEvidence(Base):
    """One sourced claim about an account."""

    __tablename__ = "enterprise_evidence"
    __table_args__ = (Index("ix_enterprise_evidence_account", "account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    # business_model | budget | authority | urgency | technology | workflow | pain | other
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="other")
    claim: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )


class EnterpriseQualification(Base):
    """A versioned qualification scorecard (latest row is current)."""

    __tablename__ = "enterprise_qualifications"
    __table_args__ = (Index("ix_enterprise_qual_account_time", "account_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="CASCADE"), nullable=False
    )
    # {dimension: {"score": 0-5, "rationale": str, "evidence_ids": [...]}}
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    composite_score: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    win_probability: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    contract_value_low: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    contract_value_high: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    acquisition_cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    delivery_cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # p(win) * (contract mid - delivery cost) - acquisition cost, in cents.
    expected_contribution_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # qualified | disqualified | needs_review
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    reasons: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    criteria: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    overridden_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    override_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )


class EnterpriseUseCase(Base):
    """A candidate opportunity / demo use case with explicit value assumptions."""

    __tablename__ = "enterprise_use_cases"
    __table_args__ = (Index("ix_enterprise_use_cases_account", "account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    workflows: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    personas: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    annual_value_low: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    annual_value_high: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    # [{"name", "value", "unit", "kind", "source"}] — every number is an assumption.
    assumptions: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    # {"dream_outcome", "likelihood", "time_delay", "effort", "score"}
    value_equation: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    unknowns: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    feasibility: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    selected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )


class EnterpriseStakeholder(Base):
    """Stakeholder-map entry. Email/PII lives on the linked LeadProspect."""

    __tablename__ = "enterprise_stakeholders"
    __table_args__ = (Index("ix_enterprise_stakeholders_account", "account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="CASCADE"), nullable=False
    )
    prospect_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("lead_prospects.id", ondelete="SET NULL"), nullable=True
    )
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # buyer | champion | user | security | procurement | executive | unknown
    role: Mapped[str] = mapped_column(String(30), nullable=False, default="unknown")
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    likely_objections: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )


class DemoCommission(Base):
    """One EZCODER build job for an account demo (durable state machine)."""

    __tablename__ = "demo_commissions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "idempotency_key", name="uq_demo_commissions_ws_idem"),
        Index("ix_demo_commissions_state", "state"),
        Index("ix_demo_commissions_account", "account_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("enterprise_accounts.id", ondelete="CASCADE"), nullable=False
    )
    use_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("enterprise_use_cases.id", ondelete="SET NULL"),
        nullable=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(
        String(20), nullable=False, default=CommissionState.QUEUED.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    budget_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    brief: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    build_dir: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    log_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=5400)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Why a queued job is not launching right now (budget/concurrency/kill switch).
    blocked_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    artifacts: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # {"functional": {...}, "visual": {...}, "domain": {...}, "security": {...},
    #  "verifier": str, "url_check": {...}}
    verification: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    history: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    deployment_provider: Mapped[str | None] = mapped_column(String(30), nullable=True)
    deployed_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    url_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_passcode_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    passcode_nonce: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )
