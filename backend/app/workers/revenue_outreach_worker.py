"""Revenue engine stage 3 — personalized email sequence executor (approval-gated).

Each tick, per active workspace with the engine + outreach stage enabled:
reconcile rejected/expired approvals, auto-enroll researched prospects, then
draft and park (or autonomously send) due sequence steps.
"""

from __future__ import annotations

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.workspace import Workspace
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.outreach import (
    auto_enroll,
    process_due_enrollments,
    reconcile_rejected_attempts,
)
from app.workers.base import BaseWorker, WorkerRegistry

MAX_ENROLL_PER_TICK = 25
MAX_STEPS_PER_TICK = 25


class RevenueOutreachWorker(BaseWorker):
    """Revenue engine stage 3 — personalized email sequence executor (approval-gated)."""

    POLL_INTERVAL_SECONDS = getattr(settings, "revenue_outreach_poll_interval", 60)
    COMPONENT_NAME = "revenue_outreach_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(Workspace.id, Workspace.settings).where(Workspace.is_active.is_(True))
            )
            targets = []
            for ws_id, ws_settings in rows.all():
                engine = load_settings(ws_settings)
                if engine.enabled and engine.outreach_enabled:
                    targets.append((ws_id, engine))
        for ws_id, engine in targets:
            async with AsyncSessionLocal() as db:
                try:
                    await reconcile_rejected_attempts(db, ws_id)
                    await auto_enroll(db, ws_id, engine, limit=MAX_ENROLL_PER_TICK)
                    counts = await process_due_enrollments(
                        db, ws_id, engine, limit=MAX_STEPS_PER_TICK
                    )
                except Exception as exc:  # noqa: BLE001 - keep other workspaces running
                    await db.rollback()
                    self.logger.warning(
                        "revenue_outreach_failed", workspace_id=str(ws_id), error=str(exc)
                    )
                    continue
                self.record_items_processed(sum(counts.values()))


_registry = WorkerRegistry(RevenueOutreachWorker)
start_revenue_outreach_worker = _registry.start
stop_revenue_outreach_worker = _registry.stop
get_revenue_outreach_worker = _registry.get
