"""Approved-action handler for stage 6: apply an optimization proposal.

Re-validates bounds against the ICP's *current* values (a weight can move at
most ``MAX_STEP`` from where it is now), writes the change, appends to
``optimization_state["history"]``, marks the proposal ``applied`` and records
an ``optimized`` funnel event.
"""

from __future__ import annotations

import copy
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.outbound_sequence import OutboundSequence
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEventType
from app.services.revenue_engine.config import ACTION_APPLY_OPTIMIZATION
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.icp import DEFAULT_SENIORITY_WEIGHTS
from app.services.revenue_engine.optimizer import (
    CAP_MAX,
    CAP_MIN,
    FIT_MAX,
    FIT_MIN,
    FIT_STEP,
    KIND_ICP,
    KIND_STEP,
    KIND_TARGETING,
    MAX_STEP,
    WEIGHT_GROUPS,
    WEIGHT_MAX,
    WEIGHT_MIN,
)


def _clamp_relative(current: int, target: int, lo: int, hi: int, *, min_delta: int = 0) -> int:
    span = max(min_delta, math.floor(abs(current) * MAX_STEP))
    return max(lo, min(hi, max(current - span, min(current + span, target))))


def _apply_icp_weights(icp: IdealCustomerProfile, change: dict[str, Any]) -> dict[str, Any]:
    weights = copy.deepcopy(icp.scoring_weights or {})
    applied: list[dict[str, Any]] = []
    for item in change.get("weights") or []:
        group, key = item.get("group"), item.get("key")
        if group not in WEIGHT_GROUPS or not isinstance(key, str):
            continue
        group_weights = dict(
            weights.get(group) or (DEFAULT_SENIORITY_WEIGHTS if group == "seniority" else {})
        )
        current = int(group_weights.get(key, 0))
        new = _clamp_relative(current, int(item.get("new", current)), WEIGHT_MIN, WEIGHT_MAX)
        if new != current:
            group_weights[key] = new
            weights[group] = group_weights
            applied.append({"group": group, "key": key, "old": current, "new": new})
    icp.scoring_weights = weights
    result: dict[str, Any] = {"weights": applied}
    fit = change.get("min_fit_score")
    if isinstance(fit, dict) and "new" in fit:
        current = icp.min_fit_score
        new = _clamp_relative(current, int(fit["new"]), FIT_MIN, FIT_MAX, min_delta=FIT_STEP)
        if new != current:
            icp.min_fit_score = new
            result["min_fit_score"] = {"old": current, "new": new}
    return result


def _apply_targeting(icp: IdealCustomerProfile, change: dict[str, Any]) -> dict[str, Any]:
    cap = change.get("daily_prospect_cap") or {}
    current = icp.daily_prospect_cap
    new = _clamp_relative(current, int(cap.get("new", current)), CAP_MIN, CAP_MAX, min_delta=1)
    icp.daily_prospect_cap = new
    return {"daily_prospect_cap": {"old": current, "new": new}}


async def _apply_sequence_step(
    db: AsyncSession, icp: IdealCustomerProfile, change: dict[str, Any]
) -> dict[str, Any] | None:
    try:
        seq_id = uuid.UUID(str(change.get("sequence_id")))
    except ValueError:
        return None
    sequence = await db.get(OutboundSequence, seq_id)
    idx = change.get("step_index")
    if sequence is None or sequence.workspace_id != icp.workspace_id or not isinstance(idx, int):
        return None
    steps = copy.deepcopy(sequence.steps or [])
    if not 0 <= idx < len(steps) or not isinstance(steps[idx], dict):
        return None
    # Advisory metadata for copywriters/LLM drafting; the send path is untouched.
    steps[idx]["copy_suggestion"] = change.get("suggestion") or {}
    sequence.steps = steps
    return {"sequence_id": str(seq_id), "step_index": idx, "copy_suggestion": True}


@dataclass(slots=True, frozen=True)
class ApplyOptimizationHandler:
    action_type: str = ACTION_APPLY_OPTIMIZATION

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        payload = action.action_payload
        try:
            icp_id = uuid.UUID(str(payload.get("icp_id")))
        except ValueError:
            return {"error": "invalid_icp_id"}
        icp = await db.get(IdealCustomerProfile, icp_id)
        if icp is None or icp.workspace_id != action.workspace_id:
            return {"error": "icp_not_found"}
        kind = payload.get("kind")
        raw_change = payload.get("change")
        change: dict[str, Any] = raw_change if isinstance(raw_change, dict) else {}
        applied: dict[str, Any] | None
        if kind == KIND_ICP:
            applied = _apply_icp_weights(icp, change)
        elif kind == KIND_TARGETING:
            applied = _apply_targeting(icp, change)
        elif kind == KIND_STEP:
            applied = await _apply_sequence_step(db, icp, change)
        else:
            return {"error": "unknown_optimization_kind", "kind": kind}
        if applied is None:
            return {"error": "optimization_target_missing"}

        now = datetime.now(UTC)
        state = copy.deepcopy(icp.optimization_state or {})
        opt_id = payload.get("optimization_id")
        for item in state.get("proposals") or []:
            if item.get("id") == opt_id:
                item["status"] = "applied"
                item["applied_at"] = now.isoformat()
        state.setdefault("history", []).append(
            {
                "optimization_id": opt_id,
                "kind": kind,
                "applied": applied,
                "pending_action_id": str(action.id),
                "applied_at": now.isoformat(),
            }
        )
        icp.optimization_state = state
        record_event(
            db,
            workspace_id=action.workspace_id,
            event_type=RevenueEventType.OPTIMIZED,
            icp_id=icp.id,
            pending_action_id=action.id,
            payload={"optimization_id": opt_id, "kind": kind, "applied": applied},
        )
        await db.flush()
        return {"status": "applied", "kind": kind, "applied": applied}


HANDLERS: tuple[Any, ...] = (ApplyOptimizationHandler(),)
