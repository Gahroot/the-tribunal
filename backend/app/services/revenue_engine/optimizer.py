"""Stage 6 — conversion-driven optimization proposals.

Three analyses, all read-only until applied through
``park_or_run(ACTION_APPLY_OPTIMIZATION)`` (auto-applied only when
``engine.auto_apply_optimizations``):

a. **ICP weights** — segment contacted prospects (title keyword, seniority,
   industry keyword, firm-size bucket) and compare each segment's positive
   outcome rate (positive reply / interested / qualified / meeting) against the
   rest of the population with Beta(1+s, 1+f) posteriors. A segment whose
   P(segment > rest) clears ``CONFIDENCE`` (or falls below 1 - CONFIDENCE) gets
   its weight moved by at most ``MAX_STEP`` (20%) and clamped. ``min_fit_score``
   moves +/-5 from a near-threshold vs. high-fit comparison.
b. **Sequence steps** — per-step reply rate vs. the sequence's other steps;
   credibly worse steps get a copy-change proposal.
c. **Targeting** — ``daily_prospect_cap`` up/down from value-per-meeting vs.
   cost-per-meeting.

Nothing is proposed below the minimum sample sizes. Proposals and applied
history live in ``IdealCustomerProfile.optimization_state`` (the
``ImprovementSuggestion`` model is tied to agent prompt versions so it does not
fit). The Monte Carlo Beta comparison mirrors
``app.services.ai.bandit_statistics.compute_probability_best``.
"""

from __future__ import annotations

import copy
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect
from app.models.outbound_sequence import OutboundSequence
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.services.revenue_engine.approvals import park_or_run
from app.services.revenue_engine.config import ACTION_APPLY_OPTIMIZATION, RevenueEngineSettings
from app.services.revenue_engine.icp import (
    DEFAULT_SENIORITY_WEIGHTS,
    _best_keyword,
    _employee_range_bucket,
    _org_text,
)
from app.services.revenue_engine.metrics import POSITIVE_CLASSIFICATIONS, by_step, funnel_counts

logger = structlog.get_logger()

LOOKBACK_DAYS = 90
MIN_CONTACTED = 40
MIN_POSITIVES = 3
MIN_SEGMENT = 15
MIN_STEP_SENT = 30
MIN_MEETINGS = 3
MIN_CLOSED_DEALS = 2
CONFIDENCE = 0.9
MAX_STEP = 0.2
WEIGHT_MIN, WEIGHT_MAX = 0, 50
FIT_STEP, FIT_MIN, FIT_MAX = 5, 30, 90
CAP_MIN, CAP_MAX = 5, 500
MC_SAMPLES = 20000
RUN_INTERVAL = timedelta(hours=24)

KIND_ICP = "icp_weights"
KIND_STEP = "sequence_step"
KIND_TARGETING = "targeting"
OPEN_STATUSES = ("proposed", "pending_approval")

WEIGHT_GROUPS = ("title_keywords", "seniority", "industry_keywords", "employee_ranges")

_POSITIVE_EVENTS = (
    RevenueEventType.INTERESTED.value,
    RevenueEventType.QUALIFIED.value,
    RevenueEventType.MEETING_BOOKED.value,
)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def prob_greater(
    successes_a: int, trials_a: int, successes_b: int, trials_b: int, *, seed: int = 0
) -> float:
    """P(rate_a > rate_b) under independent Beta(1+s, 1+f) posteriors (Monte Carlo)."""
    rng = np.random.default_rng(seed)
    a = rng.beta(1 + successes_a, 1 + trials_a - successes_a, size=MC_SAMPLES)
    b = rng.beta(1 + successes_b, 1 + trials_b - successes_b, size=MC_SAMPLES)
    return float(np.mean(a > b))


def bounded_change(old: int, direction: int, *, lo: int, hi: int) -> int:
    """Move ``old`` by at most MAX_STEP (relative) in ``direction``, clamped."""
    delta = math.floor(abs(old) * MAX_STEP)
    if delta == 0:
        return old
    return max(lo, min(hi, old + direction * delta))


# ---------------------------------------------------------------------------
# Segmentation
# ---------------------------------------------------------------------------


def prospect_segments(prospect: LeadProspect, weights: dict[str, Any]) -> list[tuple[str, str]]:
    """(weight_group, key) segments a prospect falls into under ``weights``."""
    apollo = (prospect.provenance or {}).get("apollo") or {}
    if not isinstance(apollo, dict):
        apollo = {}
    segments: list[tuple[str, str]] = []
    title = (prospect.title or apollo.get("headline") or "").lower()
    match = _best_keyword(title, weights.get("title_keywords") or {})
    if match:
        segments.append(("title_keywords", match[0]))
    seniority = str(apollo.get("seniority") or "").lower()
    if seniority and seniority in (weights.get("seniority") or DEFAULT_SENIORITY_WEIGHTS):
        segments.append(("seniority", seniority))
    raw_org = apollo.get("organization")
    org: dict[str, Any] = raw_org if isinstance(raw_org, dict) else {}
    org_match = _best_keyword(_org_text(org), weights.get("industry_keywords") or {})
    if org_match:
        segments.append(("industry_keywords", org_match[0]))
    employees = org.get("estimated_num_employees")
    bucket = _employee_range_bucket(
        int(employees) if isinstance(employees, int | float) else None,
        weights.get("employee_ranges") or {},
    )
    if bucket:
        segments.append(("employee_ranges", bucket[0]))
    return segments


async def _contacted_outcomes(
    db: AsyncSession, icp: IdealCustomerProfile, since: datetime
) -> list[tuple[LeadProspect, bool]]:
    contacted = (
        select(RevenueEngineEvent.prospect_id)
        .where(
            RevenueEngineEvent.workspace_id == icp.workspace_id,
            RevenueEngineEvent.icp_id == icp.id,
            RevenueEngineEvent.event_type == RevenueEventType.EMAIL_SENT.value,
            RevenueEngineEvent.occurred_at >= since,
            RevenueEngineEvent.prospect_id.is_not(None),
        )
        .distinct()
    )
    prospects = (
        (
            await db.execute(
                select(LeadProspect).where(
                    LeadProspect.workspace_id == icp.workspace_id,
                    LeadProspect.id.in_(contacted),
                )
            )
        )
        .scalars()
        .all()
    )
    if not prospects:
        return []
    positive_rows = await db.execute(
        select(RevenueEngineEvent.prospect_id)
        .where(
            RevenueEngineEvent.workspace_id == icp.workspace_id,
            RevenueEngineEvent.prospect_id.in_([p.id for p in prospects]),
            (RevenueEngineEvent.event_type.in_(_POSITIVE_EVENTS))
            | (
                (RevenueEngineEvent.event_type == RevenueEventType.REPLY_RECEIVED.value)
                & RevenueEngineEvent.payload["classification"].astext.in_(POSITIVE_CLASSIFICATIONS)
            ),
        )
        .distinct()
    )
    positive = {row[0] for row in positive_rows.all()}
    return [(p, p.id in positive) for p in prospects]


# ---------------------------------------------------------------------------
# Analyses (pure-ish: return proposal dicts, no writes)
# ---------------------------------------------------------------------------


def analyze_icp_weights(
    icp: IdealCustomerProfile, outcomes: list[tuple[LeadProspect, bool]]
) -> dict[str, Any] | None:
    total = len(outcomes)
    positives = sum(1 for _, ok in outcomes if ok)
    if total < MIN_CONTACTED or positives < MIN_POSITIVES:
        return None
    weights = icp.scoring_weights or {}
    stats: dict[tuple[str, str], list[int]] = {}
    for prospect, ok in outcomes:
        for seg in prospect_segments(prospect, weights):
            bucket = stats.setdefault(seg, [0, 0])
            bucket[0] += int(ok)
            bucket[1] += 1

    changes: list[dict[str, Any]] = []
    for (group, key), (s, n) in sorted(stats.items()):
        rest_n, rest_s = total - n, positives - s
        if n < MIN_SEGMENT or rest_n < MIN_SEGMENT:
            continue
        p_better = prob_greater(s, n, rest_s, rest_n)
        direction = 1 if p_better >= CONFIDENCE else -1 if p_better <= 1 - CONFIDENCE else 0
        if direction == 0:
            continue
        group_weights = weights.get(group) or (
            DEFAULT_SENIORITY_WEIGHTS if group == "seniority" else {}
        )
        old = int(group_weights.get(key, 0))
        new = bounded_change(old, direction, lo=WEIGHT_MIN, hi=WEIGHT_MAX)
        if new == old:
            continue
        changes.append(
            {
                "group": group,
                "key": key,
                "old": old,
                "new": new,
                "segment_rate": round(s / n, 4),
                "rest_rate": round(rest_s / rest_n, 4),
                "n": n,
                "p_better": round(p_better, 4),
            }
        )

    fit_change = _analyze_min_fit(icp, outcomes)
    if not changes and fit_change is None:
        return None
    parts = [f"{c['group']}:{c['key']} {c['old']}→{c['new']}" for c in changes]
    if fit_change:
        parts.append(f"min_fit_score {fit_change['old']}→{fit_change['new']}")
    return {
        "kind": KIND_ICP,
        "key": KIND_ICP,
        "title": f"Tune {icp.name} scoring ({len(parts)} change{'s' if len(parts) != 1 else ''})",
        "rationale": (
            f"From {total} contacted prospects ({positives} positive outcomes): " + "; ".join(parts)
        ),
        "change": {"weights": changes, "min_fit_score": fit_change},
    }


def _analyze_min_fit(
    icp: IdealCustomerProfile, outcomes: list[tuple[LeadProspect, bool]]
) -> dict[str, Any] | None:
    floor = icp.min_fit_score
    near = [
        ok for p, ok in outcomes if p.fit_score is not None and floor <= p.fit_score < floor + 10
    ]
    high = [ok for p, ok in outcomes if p.fit_score is not None and p.fit_score >= floor + 10]
    if len(near) < MIN_SEGMENT or len(high) < MIN_SEGMENT:
        return None
    p_near_better = prob_greater(sum(near), len(near), sum(high), len(high))
    if p_near_better <= 1 - CONFIDENCE:
        new = min(FIT_MAX, floor + FIT_STEP)
    elif p_near_better >= CONFIDENCE:
        new = max(FIT_MIN, floor - FIT_STEP)
    else:
        return None
    if new == floor:
        return None
    return {
        "old": floor,
        "new": new,
        "near_rate": round(sum(near) / len(near), 4),
        "high_rate": round(sum(high) / len(high), 4),
        "p_near_better": round(p_near_better, 4),
    }


def analyze_sequence_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flag steps credibly worse than the rest of their sequence."""
    by_seq: dict[Any, list[dict[str, Any]]] = {}
    for row in steps:
        by_seq.setdefault(row["sequence_id"], []).append(row)
    flagged: list[dict[str, Any]] = []
    for seq_id, rows in by_seq.items():
        for row in rows:
            others = [r for r in rows if r is not row]
            o_sent = sum(r["sent"] for r in others)
            o_rep = sum(min(r["replies"], r["sent"]) for r in others)
            sent, rep = row["sent"], min(row["replies"], row["sent"])
            if sent < MIN_STEP_SENT or o_sent < MIN_STEP_SENT:
                continue
            p_better = prob_greater(rep, sent, o_rep, o_sent)
            if p_better > 1 - CONFIDENCE:
                continue
            flagged.append(
                {
                    "sequence_id": seq_id,
                    "step_index": row["step_index"],
                    "sent": sent,
                    "replies": rep,
                    "reply_rate": round(rep / sent, 4),
                    "baseline_rate": round(o_rep / o_sent, 4),
                    "p_better": round(p_better, 4),
                }
            )
    return flagged


def copy_suggestion(step_index: int, step_def: dict[str, Any] | None) -> dict[str, Any]:
    hints = {
        0: "Lead with one research-based personalization angle in the first line, cut to "
        "under 90 words, and end with a single low-friction question.",
        1: "Add new value instead of 'bumping': share one specific insight or case result "
        "relevant to their firm, and keep the same thread subject.",
    }
    return {
        "current_subject": (step_def or {}).get("subject"),
        "recommendation": hints.get(
            step_index,
            "Make this a short break-up note: acknowledge timing, offer to close the loop, "
            "and give a one-click yes/no.",
        ),
        "subject_hint": "Use a 2-4 word, lower-case, curiosity-driven subject line."
        if step_index == 0
        else "Reply in the existing thread (Re: original subject).",
    }


def analyze_targeting(
    icp: IdealCustomerProfile, funnel: dict[str, int], revenue: float, cost_cents: int
) -> dict[str, Any] | None:
    meetings = funnel["meetings_booked"]
    closed = funnel["deals_won"] + funnel["deals_lost"]
    if meetings < MIN_MEETINGS or closed < MIN_CLOSED_DEALS or cost_cents <= 0:
        return None
    cost_per_meeting = cost_cents / meetings
    value_per_meeting = revenue * 100 / meetings
    ratio = value_per_meeting / cost_per_meeting
    old = icp.daily_prospect_cap
    if ratio >= 3:
        direction = 1
    elif ratio < 1:
        direction = -1
    else:
        return None
    new = max(CAP_MIN, min(CAP_MAX, old + direction * max(1, math.floor(old * MAX_STEP))))
    if new == old:
        return None
    return {
        "kind": KIND_TARGETING,
        "key": KIND_TARGETING,
        "title": f"{'Raise' if direction > 0 else 'Lower'} {icp.name} daily prospect cap "
        f"{old}→{new}",
        "rationale": (
            f"Value per meeting ${value_per_meeting / 100:,.0f} vs cost per meeting "
            f"${cost_per_meeting / 100:,.2f} (ratio {ratio:.1f}x over {meetings} meetings)."
        ),
        "change": {
            "daily_prospect_cap": {"old": old, "new": new},
            "cost_per_meeting_cents": round(cost_per_meeting),
            "value_per_meeting_cents": round(value_per_meeting),
        },
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _has_open(state: dict[str, Any], key: str) -> bool:
    return any(
        p.get("key") == key and p.get("status") in OPEN_STATUSES
        for p in state.get("proposals") or []
    )


async def _propose(
    db: AsyncSession,
    icp: IdealCustomerProfile,
    engine: RevenueEngineSettings,
    proposal: dict[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    state = copy.deepcopy(icp.optimization_state or {})
    if _has_open(state, proposal["key"]):
        return None
    entry = {
        "id": str(uuid.uuid4()),
        "kind": proposal["kind"],
        "key": proposal["key"],
        "icp_id": str(icp.id),
        "title": proposal["title"],
        "rationale": proposal["rationale"],
        "change": proposal["change"],
        "status": "proposed",
        "pending_action_id": None,
        "created_at": now.isoformat(),
    }
    state.setdefault("proposals", []).append(entry)
    icp.optimization_state = state
    await db.flush()
    decision, action, _ = await park_or_run(
        db,
        workspace_id=icp.workspace_id,
        engine=engine,
        action_type=ACTION_APPLY_OPTIMIZATION,
        action_payload={
            "optimization_id": entry["id"],
            "icp_id": str(icp.id),
            "kind": entry["kind"],
            "change": entry["change"],
        },
        description=f"Optimization: {entry['title']}"[:500],
        context={"icp_id": str(icp.id), "rationale": entry["rationale"]},
        urgency="low",
    )
    await db.refresh(icp)
    state = copy.deepcopy(icp.optimization_state or {})
    for item in state.get("proposals") or []:
        if item.get("id") == entry["id"]:
            item["pending_action_id"] = str(action.id)
            if decision == "pending":
                item["status"] = "pending_approval"
            elif decision == "failed":
                item["status"] = "rejected"
            entry = item
    icp.optimization_state = state
    await db.flush()
    return entry


async def _icp_for_sequence(
    db: AsyncSession, workspace_id: uuid.UUID, sequence_id: Any, since: datetime
) -> IdealCustomerProfile | None:
    if sequence_id is None:
        return None
    row = await db.execute(
        select(RevenueEngineEvent.icp_id, func.count())
        .where(
            RevenueEngineEvent.workspace_id == workspace_id,
            RevenueEngineEvent.sequence_id == sequence_id,
            RevenueEngineEvent.event_type == RevenueEventType.EMAIL_SENT.value,
            RevenueEngineEvent.icp_id.is_not(None),
            RevenueEngineEvent.occurred_at >= since,
        )
        .group_by(RevenueEngineEvent.icp_id)
        .order_by(func.count().desc())
        .limit(1)
    )
    found = row.first()
    return await db.get(IdealCustomerProfile, found[0]) if found else None


async def run_optimizer(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Analyze every active ICP + the workspace's sequences; park proposals."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=LOOKBACK_DAYS)
    created: list[dict[str, Any]] = []
    icps = (
        (
            await db.execute(
                select(IdealCustomerProfile).where(
                    IdealCustomerProfile.workspace_id == workspace_id,
                    IdealCustomerProfile.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    for icp in icps:
        outcomes = await _contacted_outcomes(db, icp, since)
        proposals = [analyze_icp_weights(icp, outcomes)]
        funnel, revenue, cost = await funnel_counts(db, workspace_id, since, now, icp.id)
        proposals.append(analyze_targeting(icp, funnel, revenue, cost))
        for proposal in proposals:
            if proposal is not None:
                entry = await _propose(db, icp, engine, proposal, now)
                if entry:
                    created.append(entry)

    for flagged in analyze_sequence_steps(await by_step(db, workspace_id, since, now)):
        target_icp = await _icp_for_sequence(db, workspace_id, flagged["sequence_id"], since)
        if target_icp is None:
            continue
        sequence = await db.get(OutboundSequence, flagged["sequence_id"])
        if sequence is None or sequence.workspace_id != workspace_id:
            continue
        idx = flagged["step_index"]
        step_def = sequence.steps[idx] if 0 <= idx < len(sequence.steps or []) else None
        proposal = {
            "kind": KIND_STEP,
            "key": f"{KIND_STEP}:{sequence.id}:{idx}",
            "title": f"Rewrite step {idx + 1} of {sequence.name}",
            "rationale": (
                f"Step {idx + 1} reply rate {flagged['reply_rate']:.1%} over {flagged['sent']} "
                f"sends vs {flagged['baseline_rate']:.1%} for the other steps "
                f"(P(better)={flagged['p_better']:.2f})."
            ),
            "change": {
                **flagged,
                "sequence_id": str(sequence.id),
                "suggestion": copy_suggestion(
                    idx, step_def if isinstance(step_def, dict) else None
                ),
            },
        }
        entry = await _propose(db, target_icp, engine, proposal, now)
        if entry:
            created.append(entry)

    for icp in icps:
        state = copy.deepcopy(icp.optimization_state or {})
        state["last_optimized_at"] = now.isoformat()
        icp.optimization_state = state
    await db.flush()
    return created


def due_for_optimization(icp: IdealCustomerProfile, now: datetime) -> bool:
    raw = (icp.optimization_state or {}).get("last_optimized_at")
    if not isinstance(raw, str):
        return True
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return now - last >= RUN_INTERVAL


async def list_optimizations(db: AsyncSession, workspace_id: uuid.UUID) -> list[dict[str, Any]]:
    """All proposals across the workspace's ICPs, newest first, statuses resolved."""
    icps = (
        (
            await db.execute(
                select(IdealCustomerProfile).where(
                    IdealCustomerProfile.workspace_id == workspace_id
                )
            )
        )
        .scalars()
        .all()
    )
    items = [p for icp in icps for p in (icp.optimization_state or {}).get("proposals") or []]
    action_ids = []
    for p in items:
        try:
            action_ids.append(uuid.UUID(str(p.get("pending_action_id"))))
        except ValueError:
            continue
    statuses: dict[str, str] = {}
    if action_ids:
        rows = await db.execute(
            select(PendingAction.id, PendingAction.status).where(
                PendingAction.workspace_id == workspace_id, PendingAction.id.in_(action_ids)
            )
        )
        statuses = {str(r[0]): r[1] for r in rows.all()}
    out: list[dict[str, Any]] = []
    for p in items:
        status = p.get("status") or "proposed"
        pa_status = statuses.get(str(p.get("pending_action_id")))
        if status != "applied" and pa_status in ("rejected", "expired", "failed"):
            status = "rejected"
        out.append(
            {
                "id": p.get("id"),
                "kind": p.get("kind"),
                "icp_id": p.get("icp_id"),
                "title": p.get("title") or "",
                "rationale": p.get("rationale") or "",
                "change": p.get("change") or {},
                "status": status,
                "pending_action_id": p.get("pending_action_id"),
                "created_at": p.get("created_at"),
            }
        )
    out.sort(key=lambda item: str(item["created_at"] or ""), reverse=True)
    return out
