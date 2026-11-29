"""Schemas for the enterprise demo-led acquisition API.

Mounted under ``/workspaces/{workspace_id}/revenue-engine/enterprise``. Responses
never expose demo passcode hashes/nonces; the plaintext passcode is returned
exactly once, by the deploy endpoint.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.revenue_engine.enterprise.settings import (
    EnterpriseAcquisitionSettings,
    ScoringWeights,
)

AccountSort = Literal["expected_contribution", "composite_score", "name", "created_at"]
QualificationDecision = Literal["qualified", "disqualified", "needs_review"]


# --- accounts -----------------------------------------------------------------


class EnterpriseAccountSummary(BaseModel):
    id: uuid.UUID
    name: str
    domain: str | None = None
    website_url: str | None = None
    cik: str | None = None
    crd: str | None = None
    segment: str
    status: str
    source: str
    excluded: bool
    exclusion_reason: str | None = None
    paused: bool
    kill_switch: bool
    spent_cents: int
    composite_score: float | None = None
    expected_contribution_cents: int | None = None
    decision: str | None = None
    created_at: datetime
    updated_at: datetime


class EnterpriseAccountListResponse(BaseModel):
    items: list[EnterpriseAccountSummary]
    total: int
    page: int
    page_size: int


class EvidenceItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    category: str
    claim: str
    source_url: str | None = None
    retrieved_at: datetime | None = None
    confidence: float
    excerpt: str | None = None
    created_at: datetime


class QualificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version: int = 1
    dimensions: dict[str, Any] = Field(default_factory=dict)
    composite_score: float
    win_probability: float
    contract_value_low: float | None = None
    contract_value_high: float | None = None
    acquisition_cost_cents: int
    delivery_cost_cents: int
    expected_contribution_cents: int
    decision: str
    reasons: list[Any] = Field(default_factory=list)
    overridden_by_id: int | None = None
    override_note: str | None = None
    created_at: datetime


class UseCaseItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    key: str
    title: str
    problem: str
    workflows: list[Any] = Field(default_factory=list)
    personas: list[Any] = Field(default_factory=list)
    annual_value_low: float
    annual_value_high: float
    assumptions: list[Any] = Field(default_factory=list)
    value_equation: dict[str, Any] = Field(default_factory=dict)
    unknowns: list[Any] = Field(default_factory=list)
    feasibility: float
    score: float
    selected: bool


class StakeholderItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    title: str | None = None
    role: str
    source_url: str | None = None
    confidence: float
    prospect_id: uuid.UUID | None = None
    likely_objections: list[Any] = Field(default_factory=list)


class TimelineEvent(BaseModel):
    id: uuid.UUID
    event_type: str
    occurred_at: datetime
    cost_cents: int = 0
    amount: float | None = None
    commission_id: uuid.UUID | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class GateStatus(BaseModel):
    passed: bool
    complete: bool
    failures: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class CommissionMetrics(BaseModel):
    mode: Literal["kit", "scratch"]
    kit_id: str | None = None
    kit_version: str | None = None
    modules_reused_count: int
    new_modules_count: int
    new_modules: list[str] | None = None
    files_changed: dict[str, Any] | None = None
    phase_seconds: dict[str, float]
    build_seconds: float | None = None
    fork_seconds: float | None = None
    build_attempts: int
    verification_attempts: int
    cost_cents: int
    harvest_status: str | None = None
    finalized: bool


class CommissionResponse(BaseModel):
    metrics: CommissionMetrics
    id: uuid.UUID
    account_id: uuid.UUID
    use_case_id: uuid.UUID | None = None
    idempotency_key: str
    state: str
    attempts: int
    max_attempts: int
    budget_cents: int
    cost_cents: int
    goal: str
    brief: dict[str, Any] = Field(default_factory=dict)
    build_dir: str | None = None
    log_path: str | None = None
    exit_code: int | None = None
    cancel_requested: bool
    blocked_reason: str | None = None
    failure_reason: str | None = None
    artifacts: dict[str, Any] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)
    gate: GateStatus
    history: list[Any] = Field(default_factory=list)
    deployment_provider: str | None = None
    deployed_url: str | None = None
    url_verified_at: datetime | None = None
    verified_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    revoke_reason: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class EnterpriseAccountDetail(EnterpriseAccountSummary):
    parent_account_id: uuid.UUID | None = None
    contact_id: int | None = None
    opportunity_id: uuid.UUID | None = None
    is_current_client: bool
    is_restricted: bool
    is_suppressed: bool
    source_refs: list[Any] = Field(default_factory=list)
    profile: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None
    dossier: dict[str, Any] = Field(default_factory=dict)
    dossier_generated_at: datetime | None = None
    dossier_model: str | None = None
    evidence: dict[str, list[EvidenceItem]] = Field(default_factory=dict)
    qualification: QualificationResponse | None = None
    qualification_history: list[QualificationResponse] = Field(default_factory=list)
    use_cases: list[UseCaseItem] = Field(default_factory=list)
    stakeholders: list[StakeholderItem] = Field(default_factory=list)
    commissions: list[CommissionResponse] = Field(default_factory=list)
    timeline: list[TimelineEvent] = Field(default_factory=list)


class AccountUpdate(BaseModel):
    """Operator controls. ``excluded`` true suppresses the account (with a reason)."""

    model_config = ConfigDict(extra="forbid")

    paused: bool | None = None
    kill_switch: bool | None = None
    excluded: bool | None = None
    exclusion_reason: str | None = Field(default=None, min_length=1, max_length=255)
    notes: str | None = Field(default=None, max_length=5000)


# --- import / discovery -------------------------------------------------------


class ImportEvidence(BaseModel):
    claim: str = Field(min_length=1, max_length=4000)
    source_url: str | None = Field(default=None, max_length=1024)
    retrieved_at: str | None = None
    confidence: str | float | None = None
    kind: str | None = None
    category: str | None = None


class ImportAccountRow(BaseModel):
    """One ``pilot_accounts.json`` row (unknown keys are kept and ignored)."""

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1, max_length=255)
    id: str | None = None
    rank: int | None = None
    website: str | None = Field(default=None, max_length=1024)
    hq: str | None = None
    cik: list[str | int] | str | int | None = None
    crd: str | int | None = None
    segment: str | None = None
    verification_status: str | None = None
    evidence: list[ImportEvidence] = Field(default_factory=list)
    likely_operational_pain: str | None = None
    excluded_reason: str | None = None


class ImportAccountsRequest(BaseModel):
    accounts: list[ImportAccountRow] = Field(min_length=1, max_length=500)


class ImportedAccount(BaseModel):
    id: uuid.UUID
    name: str
    created: bool
    matched_by: str | None = None
    evidence_added: int
    status: str
    excluded: bool


class ImportAccountsResponse(BaseModel):
    total: int
    created: int
    matched: int
    excluded: int
    evidence_added: int
    accounts: list[ImportedAccount]


class DiscoveryRunRequest(BaseModel):
    queries: list[str] = Field(min_length=1, max_length=10)
    start_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    fetch_form_d: bool = True
    limit: int = Field(default=25, ge=1, le=200)


class DiscoveryRunResponse(BaseModel):
    total: int
    created: int
    matched: int
    excluded: int
    evidence_added: int


# --- research / qualification -------------------------------------------------


class ResearchRequest(BaseModel):
    use_ai: bool = True


class QualifyRequest(BaseModel):
    use_ai: bool = True
    refresh_dossier: bool = True


class QualificationOverride(BaseModel):
    decision: QualificationDecision
    reason: str = Field(min_length=3, max_length=2000)


class SelectUseCaseRequest(BaseModel):
    """Pin ``use_case_id`` manually, or omit it to (re)run the selector."""

    use_case_id: uuid.UUID | None = None
    use_ai: bool = True


# --- commissions --------------------------------------------------------------


class CommissionCreate(BaseModel):
    use_case_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=100)


class CommissionReason(BaseModel):
    reason: str = Field(min_length=3, max_length=255)


class VerificationCheckRequest(BaseModel):
    category: Literal["functional", "visual", "domain", "security"]
    item: str = Field(min_length=1, max_length=10)
    passed: bool
    verifier: str = Field(min_length=1, max_length=100)
    artifacts: list[str] = Field(default_factory=list, max_length=50)
    note: str | None = Field(default=None, max_length=2000)


class HostedVerificationRequest(BaseModel):
    """Independent browser proof; passcodes never travel through this endpoint."""

    evidence: str = Field(min_length=5, max_length=500)


class DeployResponse(BaseModel):
    commission: CommissionResponse
    passcode: str = Field(description="Demo access passcode; shown once, never stored in plaintext")


# --- settings -----------------------------------------------------------------


class EnterpriseSettingsResponse(EnterpriseAcquisitionSettings):
    global_kill_switch: bool = False


class EnterpriseSenderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_name: str | None = Field(default=None, max_length=200)
    from_email: str | None = Field(default=None, max_length=320)
    reply_to: str | None = Field(default=None, max_length=320)
    company_name: str | None = Field(default=None, max_length=200)
    website: str | None = Field(default=None, max_length=1024)


class EnterpriseSettingsUpdate(BaseModel):
    """Partial update; only provided fields change (validated against the full model)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    paused: bool | None = None
    kill_switch: bool | None = None
    target_segments: list[str] | None = None
    scoring_weights: ScoringWeights | None = None
    min_composite_score: float | None = None
    min_expected_contribution_cents: int | None = None
    target_contract_floor: float | None = None
    current_client_domains: list[str] | None = None
    restricted_domains: list[str] | None = None
    suppressed_domains: list[str] | None = None
    pilot_account_cap: int | None = None
    commission_budget_cents: int | None = None
    account_budget_cents: int | None = None
    monthly_budget_cents: int | None = None
    estimated_build_cost_cents: int | None = None
    estimated_delivery_cost_cents: int | None = None
    estimated_acquisition_cost_cents: int | None = None
    max_concurrent_builds: int | None = None
    max_concurrent_builds_per_account: int | None = None
    max_build_attempts: int | None = None
    build_timeout_minutes: int | None = None
    ezcoder_max_turns: int | None = None
    demo_ttl_days: int | None = None
    auto_deploy_verified: bool | None = None
    # Deploy / kits / brand / harvest. Filesystem paths and binaries (kits_root,
    # npx_binary, reference_folders) are deliberately not operator-editable via API.
    deploy_target: Literal["vercel", "railway"] | None = None
    railway_workspace: str | None = Field(default=None, max_length=200)
    kits_enabled: bool | None = None
    brand_policy: Literal["neutral", "prospect_palette"] | None = None
    allow_prospect_logo: bool | None = None
    fork_timeout_seconds: int | None = None
    harvest_enabled: bool | None = None
    goal_max_rounds_harvest: int | None = None
    harvest_timeout_minutes: int | None = None
    outreach_live: bool | None = None
    test_recipient_allowlist: list[str] | None = None
    postal_address: str | None = Field(default=None, max_length=500)
    daily_send_cap: int | None = None
    sender: EnterpriseSenderUpdate | None = None


# --- outreach, stakeholders, funnel ---------------------------------------------


class FirstTouchRequest(BaseModel):
    stakeholder_id: uuid.UUID
    use_ai: bool = True


class FirstTouchResponse(BaseModel):
    status: str  # pending | executed | failed | blocked
    reason: str | None = None
    pending_action_id: uuid.UUID | None = None
    draft_source: str | None = None
    subject: str | None = None
    body_text: str | None = None


StakeholderRole = Literal[
    "buyer", "champion", "user", "security", "procurement", "executive", "unknown"
]


class StakeholderUpdate(BaseModel):
    """Operator-entered contact details. ``email: null`` unlinks the email."""

    model_config = ConfigDict(extra="forbid")

    email: str | None = Field(default=None, max_length=320)
    role: StakeholderRole | None = None


class StakeholderUpdateResponse(StakeholderItem):
    created_prospect: bool = False
    suppressed: bool = False


class FunnelStage(BaseModel):
    stage: str
    event: str
    count: int
    cost_cents: int
    median_hours_from_previous: float | None = None
    conversion_from_previous: float | None = None
    numerator: int | None = None
    denominator: int | None = None


class DemoEconomicsRollup(BaseModel):
    commissions: int
    demos_built: int
    spend_cents: int
    cost_per_demo_cents: float | None = None
    kit_reuse_rate: float | None = None
    avg_modules_reused: float | None = None
    avg_new_modules: float | None = None
    avg_files_changed: float | None = None
    avg_build_seconds: float | None = None


class DemoEconomicsKit(DemoEconomicsRollup):
    kit_id: str
    kit_version: str | None = None


class DemoEconomicsMonth(DemoEconomicsRollup):
    month: str


class DemoEconomics(DemoEconomicsRollup):
    by_kit: list[DemoEconomicsKit]
    trend: list[DemoEconomicsMonth]


class FunnelResponse(BaseModel):
    demo_economics: DemoEconomics
    workspace_id: uuid.UUID
    filters: dict[str, Any]
    stages: list[FunnelStage]
    meetings: dict[str, Any]
    value: dict[str, float]
    total_cost_cents: int
    loss_reasons: dict[str, int]
    bottleneck: dict[str, Any]


SalesStage = Literal[
    "positive_reply",
    "meeting_booked",
    "meeting_held",
    "proposal",
    "signed",
    "invoiced",
    "collected",
]


class SalesStageRequest(BaseModel):
    stage: SalesStage
    amount: float | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=1000)
    opportunity_id: uuid.UUID | None = None
    occurred_at: datetime | None = None


class LossRequest(BaseModel):
    reason: str = Field(min_length=2, max_length=50)
    stage: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=1000)


class FunnelEventResponse(BaseModel):
    id: uuid.UUID
    event_type: str
    account_id: uuid.UUID
    amount: float | None = None
    occurred_at: datetime
    account_status: str
