"""Approval plumbing for the revenue engine.

Every outbound/side-effecting engine action becomes a ``PendingAction`` row so
there is one audit trail and one review UI (the existing pending-actions
queue). :func:`park_or_run` decides via :func:`config.requires_approval`:

* approval needed -> row stays ``pending`` for a human; the existing approval
  worker executes it after approval through the handler registered here.
* autonomous (validated workspace) -> row is created ``approved`` with
  ``review_channel="re_autonomy"`` and executed immediately
  through the same handler, so autonomous and approved paths are identical.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pending_action import PendingAction
from app.services.revenue_engine.config import RevenueEngineSettings, requires_approval

AUTONOMY_REVIEW_CHANNEL = "re_autonomy"  # pending_actions.review_channel is VARCHAR(20)
PENDING_TTL = timedelta(hours=72)

_HANDLER_MODULES = (
    "app.services.revenue_engine.outreach_handlers",
    "app.services.revenue_engine.reply_handlers",
    "app.services.revenue_engine.deal_handlers",
    "app.services.revenue_engine.optimizer_handlers",
    "app.services.revenue_engine.enterprise.outreach_handlers",
)


def revenue_engine_handlers() -> tuple[Any, ...]:
    """Collect approved-action handlers from every stage module."""
    handlers: list[Any] = []
    for module_name in _HANDLER_MODULES:
        module = importlib.import_module(module_name)
        handlers.extend(getattr(module, "HANDLERS", ()))
    return tuple(handlers)


async def park_or_run(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    action_type: str,
    action_payload: dict[str, Any],
    description: str,
    context: dict[str, Any] | None = None,
    urgency: str = "normal",
    deal_amount: float | None = None,
    agent_id: uuid.UUID | None = None,
) -> tuple[str, PendingAction, dict[str, Any] | None]:
    """Queue ``action_type`` for approval or execute it now.

    Returns ``(decision, action, execution_result)`` where decision is
    ``"pending"`` or ``"executed"``/``"failed"``. Commits (execution path
    commits through the approval gate).
    """
    from app.services.approval.approval_gate_service import approval_gate_service

    needs_human = requires_approval(engine, action_type, deal_amount=deal_amount)
    ctx = {**(context or {}), "source": "revenue_engine"}
    action = PendingAction(
        workspace_id=workspace_id,
        agent_id=agent_id,
        action_type=action_type,
        action_payload=action_payload,
        description=description,
        context=ctx,
        urgency=urgency,
        status="pending" if needs_human else "approved",
        expires_at=datetime.now(UTC) + PENDING_TTL if needs_human else None,
    )
    if not needs_human:
        action.reviewed_at = datetime.now(UTC)
        action.review_channel = AUTONOMY_REVIEW_CHANNEL
    db.add(action)
    await db.flush()
    if needs_human:
        await db.commit()
        return "pending", action, None

    result = await approval_gate_service.execute_approved_action(db, action)
    return ("failed" if result.get("error") else "executed"), action, result
