"""Revenue engine stage 6 — daily ICP / sequence / targeting optimization.

Polls hourly but only analyzes a workspace once its ICPs are due (24h since
``optimization_state["last_optimized_at"]``). Proposals are parked through the
approval queue; nothing is applied without minimum data.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.workspace import Workspace
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.optimizer import due_for_optimization, run_optimizer
from app.workers.base import BaseWorker, WorkerRegistry


class RevenueOptimizationWorker(BaseWorker):
    """Revenue engine stage 6 — funnel metrics snapshot and ICP/sequence optimization."""

    POLL_INTERVAL_SECONDS = getattr(settings, "revenue_optimization_poll_interval", 3600)
    COMPONENT_NAME = "revenue_optimization_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(IdealCustomerProfile, Workspace.settings)
                .join(Workspace, Workspace.id == IdealCustomerProfile.workspace_id)
                .where(IdealCustomerProfile.is_active.is_(True), Workspace.is_active.is_(True))
            )
            due: set[uuid.UUID] = set()
            for icp, ws_settings in rows.all():
                engine = load_settings(ws_settings)
                if (
                    engine.enabled
                    and engine.optimization_enabled
                    and due_for_optimization(icp, now)
                ):
                    due.add(icp.workspace_id)
        for ws_id in due:
            async with AsyncSessionLocal() as db:
                workspace = await db.get(Workspace, ws_id)
                engine = load_settings(workspace.settings if workspace else None)
                try:
                    created = await run_optimizer(db, ws_id, engine, now=now)
                    await db.commit()
                    self.record_items_processed(len(created))
                except Exception:
                    await db.rollback()
                    self.logger.exception("revenue_optimization_failed", workspace_id=str(ws_id))


_registry = WorkerRegistry(RevenueOptimizationWorker)
start_revenue_optimization_worker = _registry.start
stop_revenue_optimization_worker = _registry.stop
get_revenue_optimization_worker = _registry.get
