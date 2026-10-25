"""Revenue engine stage 2 — prospect research worker (buying signals + AI research brief).

Each tick, for every active workspace with the revenue engine and research
stage enabled, research a bounded batch of due prospects (row-locked with
``FOR UPDATE SKIP LOCKED`` and committed one at a time).
"""

from __future__ import annotations

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.workspace import Workspace
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.research import research_due_prospects
from app.workers.base import BaseWorker, WorkerRegistry

MAX_PROSPECTS_PER_WORKSPACE_TICK = 10


class ProspectResearchWorker(BaseWorker):
    """Revenue engine stage 2 — prospect research worker (buying signals + AI research brief)."""

    POLL_INTERVAL_SECONDS = getattr(settings, "prospect_research_poll_interval", 120)
    COMPONENT_NAME = "prospect_research_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(Workspace.id, Workspace.settings).where(Workspace.is_active.is_(True))
            )
            targets = []
            for ws_id, ws_settings in rows.all():
                engine = load_settings(ws_settings)
                if engine.enabled and engine.research_enabled:
                    targets.append((ws_id, engine))
        for ws_id, engine in targets:
            async with AsyncSessionLocal() as db:
                try:
                    done = await research_due_prospects(
                        db, ws_id, engine, limit=MAX_PROSPECTS_PER_WORKSPACE_TICK
                    )
                except Exception as exc:  # noqa: BLE001 - keep other workspaces running
                    await db.rollback()
                    self.logger.warning(
                        "prospect_research_failed", workspace_id=str(ws_id), error=str(exc)
                    )
                    continue
                self.record_items_processed(done)


_registry = WorkerRegistry(ProspectResearchWorker)
start_prospect_research_worker = _registry.start
stop_prospect_research_worker = _registry.stop
get_prospect_research_worker = _registry.get
