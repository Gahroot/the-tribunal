"""Revenue engine stage 5 — deal progression worker.

Each tick, for every active workspace with the revenue engine and the deals
stage enabled: record won/lost transitions, flag stalled deals (once per
stall episode), park drafted next steps and escalate risky high-value or
late-stage deals. Commits per workspace.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.workspace import Workspace
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.deals import process_workspace_deals
from app.workers.base import BaseWorker, WorkerRegistry


class RevenueDealWorker(BaseWorker):
    """Revenue engine stage 5 — deal progression: stall detection, proposals, next actions."""

    POLL_INTERVAL_SECONDS = getattr(settings, "revenue_deal_poll_interval", 900)
    COMPONENT_NAME = "revenue_deal_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(Workspace.id, Workspace.settings).where(Workspace.is_active.is_(True))
            )
            workspace_ids: list[uuid.UUID] = []
            for ws_id, ws_settings in rows.all():
                engine = load_settings(ws_settings)
                if engine.enabled and engine.deals_enabled:
                    workspace_ids.append(ws_id)
        for ws_id in workspace_ids:
            async with AsyncSessionLocal() as db:
                workspace = await db.get(Workspace, ws_id)
                engine = load_settings(workspace.settings if workspace else None)
                if not (engine.enabled and engine.deals_enabled):
                    continue
                try:
                    summary = await process_workspace_deals(db, ws_id, engine)
                    await db.commit()
                    self.record_items_processed(summary["open"])
                except Exception:
                    await db.rollback()
                    self.logger.exception("revenue_deal_workspace_failed", workspace_id=str(ws_id))


_registry = WorkerRegistry(RevenueDealWorker)
start_revenue_deal_worker = _registry.start
stop_revenue_deal_worker = _registry.stop
get_revenue_deal_worker = _registry.get
