"""Enterprise acquisition — demo commission worker.

Each tick, for every workspace that has non-terminal demo commissions: cancel
work under a kill switch, launch queued/remediation builds within budget and
concurrency caps, poll running builds (pid/exit files, so it resumes after a
restart), apply the independent verification gate, optionally deploy verified
demos (``auto_deploy_verified``) and expire deployments past their TTL.
Launches are blocked (not polling) when the workspace is disabled or paused.
Commits per workspace; a failing workspace rolls back only its own tick.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.enterprise_acquisition import (
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
)
from app.models.workspace import Workspace
from app.services.revenue_engine.enterprise.commissions import (
    TERMINAL,
    CommissionError,
    advance_commission,
)
from app.services.revenue_engine.enterprise.deploy import (
    Deployer,
    default_deployer,
    deploy_commission,
    expire_if_due,
)
from app.services.revenue_engine.enterprise.executor import Executor, EzcoderGoalExecutor
from app.services.revenue_engine.enterprise.harvest import stage_harvest
from app.services.revenue_engine.enterprise.settings import load_settings
from app.workers.base import BaseWorker, WorkerRegistry

_OPEN_STATES = [s.value for s in CommissionState if s not in TERMINAL]


async def step_commission(
    db: AsyncSession,
    commission: DemoCommission,
    *,
    executor: Executor,
    deployer: Deployer | None,
    now: datetime | None = None,
) -> str:
    """Advance one commission by one step. Returns the resulting state."""
    workspace = await db.get(Workspace, commission.workspace_id)
    account = await db.get(EnterpriseAccount, commission.account_id)
    if workspace is None or account is None or account.workspace_id != commission.workspace_id:
        return commission.state
    cfg = load_settings(workspace.settings)
    state = CommissionState(commission.state)
    if state == CommissionState.DEPLOYED:
        expire_if_due(db, commission, deployer=deployer, now=now)
    elif state == CommissionState.VERIFIED:
        stage_harvest(commission, cfg)
        if cfg.auto_deploy_verified and deployer is not None:
            try:
                deploy_commission(
                    db, commission, account=account, cfg=cfg, deployer=deployer, now=now
                )
            except (CommissionError, RuntimeError) as exc:
                commission.blocked_reason = f"deploy: {exc}"[:255]
    else:
        await advance_commission(
            db, commission, account=account, cfg=cfg, executor=executor, now=now
        )
    return commission.state


async def process_workspace_commissions(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    executor: Executor,
    deployer: Deployer | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Advance every open commission in one workspace (caller commits)."""
    rows = await db.execute(
        select(DemoCommission)
        .where(
            DemoCommission.workspace_id == workspace_id,
            DemoCommission.state.in_(_OPEN_STATES),
        )
        .order_by(DemoCommission.created_at)
    )
    summary: dict[str, Any] = {"processed": 0, "states": {}}
    for commission in rows.scalars().all():
        state = await step_commission(
            db, commission, executor=executor, deployer=deployer, now=now or datetime.now(UTC)
        )
        await db.flush()  # later launches must see this one in the concurrency counts
        summary["processed"] += 1
        summary["states"][state] = summary["states"].get(state, 0) + 1
    return summary


class EnterpriseCommissionWorker(BaseWorker):
    """Advances EZCODER demo commissions through build, verification and lifecycle."""

    POLL_INTERVAL_SECONDS = getattr(settings, "enterprise_acquisition_poll_interval", 60)
    COMPONENT_NAME = "enterprise_commission_worker"
    MAX_CONCURRENCY = 1

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.executor: Executor = EzcoderGoalExecutor()
        self.deployer: Deployer | None = default_deployer()

    async def _process_items(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(DemoCommission.workspace_id)
                .where(DemoCommission.state.in_(_OPEN_STATES))
                .distinct()
            )
            workspace_ids = [r[0] for r in rows.all()]
        for ws_id in workspace_ids:
            async with AsyncSessionLocal() as db:
                try:
                    summary = await process_workspace_commissions(
                        db, ws_id, executor=self.executor, deployer=self.deployer
                    )
                    await db.commit()
                    self.record_items_processed(summary["processed"])
                except Exception:
                    await db.rollback()
                    self.logger.exception(
                        "enterprise_commission_workspace_failed", workspace_id=str(ws_id)
                    )


_registry = WorkerRegistry(EnterpriseCommissionWorker)
start_enterprise_commission_worker = _registry.start
stop_enterprise_commission_worker = _registry.stop
get_enterprise_commission_worker = _registry.get
