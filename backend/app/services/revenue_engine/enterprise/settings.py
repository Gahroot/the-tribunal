"""Per-workspace enterprise-acquisition settings.

Stored under ``workspace.settings["enterprise_acquisition"]`` (a sibling of the
``revenue_engine`` block, so saving revenue-engine settings never wipes these).
Defaults are safe: disabled, outreach not live (allowlist-only test sends),
small pilot caps, approval required for every send.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.config import settings as app_settings

SETTINGS_KEY = "enterprise_acquisition"

PLAYBOOK_DIR = "/Users/groot/.ezcoder/goals/acquire-clients/playbook"
REPO_SUBDIR = "repo"
# Building-block kits (KIT_CONTRACT.md): <kits_root>/<kit-id>/blocks.json.
DEFAULT_KITS_ROOT = "/Users/groot/blocks"

SEGMENTS = ("private_credit", "cre", "private_equity", "lender", "investment_manager", "other")


class EnterpriseSender(BaseModel):
    from_name: str = "Nolan Grout"
    from_email: str = "nolan@blackmountain.solutions"
    reply_to: str | None = "nolan@blackmountain.solutions"
    company_name: str = "Black Mountain"
    website: str = "https://blackmountain.solutions"


class ScoringWeights(BaseModel):
    """Relative weight of each qualification dimension (operator-adjustable)."""

    operational_complexity: float = 1.0
    budget_evidence: float = 1.2
    authority: float = 1.0
    value: float = 1.3
    urgency: float = 0.8
    tech_fit: float = 0.6
    procurement_friction: float = 0.8
    reachability: float = 0.9
    delivery_feasibility: float = 1.1


class EnterpriseAcquisitionSettings(BaseModel):
    enabled: bool = False
    # Workspace-level pause (stops job advancement + sends) and kill switch
    # (also cancels running builds on the next worker tick).
    paused: bool = False
    kill_switch: bool = False

    target_segments: list[str] = Field(
        default_factory=lambda: ["private_credit", "cre", "private_equity", "lender"]
    )
    scoring_weights: ScoringWeights = Field(default_factory=ScoringWeights)
    min_composite_score: float = Field(default=55, ge=0, le=100)
    min_expected_contribution_cents: int = Field(default=500_000, ge=0)
    target_contract_floor: float = Field(default=50_000, ge=0)
    # Domains that must never be targeted.
    current_client_domains: list[str] = Field(default_factory=list)
    restricted_domains: list[str] = Field(default_factory=list)
    suppressed_domains: list[str] = Field(default_factory=list)

    # Pilot sizing + budgets (cents).
    pilot_account_cap: int = Field(default=10, ge=0, le=1000)
    commission_budget_cents: int = Field(default=5_000, ge=0)
    account_budget_cents: int = Field(default=10_000, ge=0)
    monthly_budget_cents: int = Field(default=50_000, ge=0)
    estimated_build_cost_cents: int = Field(default=2_500, ge=0)
    estimated_delivery_cost_cents: int = Field(default=2_000_000, ge=0)
    estimated_acquisition_cost_cents: int = Field(default=150_000, ge=0)

    # Build execution.
    max_concurrent_builds: int = Field(default=2, ge=0, le=50)
    max_concurrent_builds_per_account: int = Field(default=1, ge=0, le=10)
    max_build_attempts: int = Field(default=3, ge=1, le=10)
    # Goal-mode builds (v1 + v2 refinement) take hours, not minutes.
    build_timeout_minutes: int = Field(default=720, ge=1, le=48 * 60)
    ezcoder_max_turns: int = Field(default=200, ge=1, le=5000)
    build_root: str | None = None
    # EZ Coder goal mode: goal folders live under ``goals_root`` (default ~/.ezcoder/goals).
    goals_root: str | None = None
    goal_runner_path: str | None = None  # default backend/scripts/ezcoder/ez-goal-run.mjs
    node_binary: str = "node"
    goal_max_rounds_v1: int = Field(default=8, ge=1, le=100)
    goal_max_rounds_v2: int = Field(default=6, ge=1, le=100)
    # Copied into the commission dir and attached to the goal as context files.
    context_files: list[str] = Field(
        default_factory=lambda: [
            f"{PLAYBOOK_DIR}/DEMO_QUALITY_BAR.md",
            f"{PLAYBOOK_DIR}/DOMAIN_KIT_PRIVATE_CREDIT_CRE.md",
        ]
    )
    # Read-only north-star references attached as folder context (when present).
    reference_folders: list[str] = Field(default_factory=lambda: ["/Users/groot/argosy-credit"])
    demo_ttl_days: int = Field(default=30, ge=1, le=365)
    # When true the worker deploys verified commissions itself (Vercel); otherwise an
    # operator triggers deploy. Off by default: deployment is an external action.
    auto_deploy_verified: bool = False
    # Where demos deploy; a kit's blocks.json ``deploy_target`` overrides this.
    deploy_target: Literal["vercel", "railway"] = "vercel"
    railway_workspace: str | None = None

    # Building-block kits: every demo is a fork of a kit + brand + modules + only
    # the firm's unique features (see kits.py / composition.py).
    kits_root: str | None = None  # default DEFAULT_KITS_ROOT
    kits_enabled: bool = True  # false -> no new kit-backed builds
    # 'neutral' = Black Mountain palette variants; 'prospect_palette' = palette from
    # public website colours in the dossier when available (else neutral).
    brand_policy: Literal["neutral", "prospect_palette"] = "prospect_palette"
    # Operator decision: may the prospect's public logo be shown (logo.mode=image)?
    allow_prospect_logo: bool = False
    npx_binary: str = "npx"
    fork_timeout_seconds: int = Field(default=900, ge=10, le=7200)
    # Harvest: promote reusable new modules back into the kit after verification.
    harvest_enabled: bool = True
    goal_max_rounds_harvest: int = Field(default=6, ge=1, le=100)
    harvest_timeout_minutes: int = Field(default=360, ge=1, le=48 * 60)

    # Outreach guards. While ``outreach_live`` is false, sends go only to
    # ``test_recipient_allowlist``. Non-test sends also need ``postal_address``.
    outreach_live: bool = False
    test_recipient_allowlist: list[str] = Field(default_factory=list)
    postal_address: str | None = None
    daily_send_cap: int = Field(default=10, ge=0, le=500)
    sender: EnterpriseSender = Field(default_factory=EnterpriseSender)


def load_settings(workspace_settings: Mapping[str, Any] | None) -> EnterpriseAcquisitionSettings:
    raw = (workspace_settings or {}).get(SETTINGS_KEY) or {}
    if not isinstance(raw, Mapping):
        raw = {}
    return EnterpriseAcquisitionSettings.model_validate(dict(raw))


def dump_settings(
    workspace_settings: Mapping[str, Any] | None, cfg: EnterpriseAcquisitionSettings
) -> dict[str, Any]:
    merged = dict(workspace_settings or {})
    merged[SETTINGS_KEY] = cfg.model_dump(mode="json")
    return merged


def global_kill_switch() -> bool:
    return bool(getattr(app_settings, "enterprise_acquisition_kill_switch", False))


def build_root(cfg: EnterpriseAcquisitionSettings) -> Path:
    root = cfg.build_root or getattr(app_settings, "enterprise_demo_build_root", "") or ""
    return Path(root).expanduser() if root else Path.home() / ".tribunal" / "demo-builds"


def process_build_cap() -> int:
    return int(getattr(app_settings, "enterprise_max_concurrent_builds", 2))


def goals_root(cfg: EnterpriseAcquisitionSettings) -> Path:
    return (
        Path(cfg.goals_root).expanduser() if cfg.goals_root else Path.home() / ".ezcoder" / "goals"
    )


def goal_runner_path(cfg: EnterpriseAcquisitionSettings) -> Path:
    if cfg.goal_runner_path:
        return Path(cfg.goal_runner_path).expanduser()
    # app/services/revenue_engine/enterprise/settings.py -> backend/
    return Path(__file__).resolve().parents[4] / "scripts" / "ezcoder" / "ez-goal-run.mjs"


def commission_repo_dir(cfg: EnterpriseAcquisitionSettings, commission_id: object) -> Path:
    """The demo repo the goal builds in: <build_root>/<commission_id>/repo."""
    return build_root(cfg) / str(commission_id) / REPO_SUBDIR


def kits_root(cfg: EnterpriseAcquisitionSettings) -> Path:
    return Path(cfg.kits_root or DEFAULT_KITS_ROOT).expanduser()
