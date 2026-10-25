"""Revenue engine stage 1 — Apollo prospecting worker.

Every tick, for each active ICP whose workspace has the revenue engine enabled
(``workspace.settings["revenue_engine"]``) and an active Apollo integration,
and whose prospecting interval has elapsed: run
:func:`run_icp_prospecting` and commit per ICP. ICP rows are claimed with
``FOR UPDATE SKIP LOCKED`` so replicas never double-spend Apollo credits.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.workspace import Workspace
from app.services.revenue_engine.apollo_client import (
    ApolloAuthError,
    ApolloError,
    ApolloNotConfiguredError,
    ApolloRateLimitError,
    resolve_apollo_client,
)
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.prospecting import due_for_run, run_icp_prospecting
from app.workers.base import BaseWorker, WorkerRegistry

MAX_ICPS_PER_TICK = 5


class ApolloProspectingWorker(BaseWorker):
    """Source new Apollo prospects for due ICPs."""

    POLL_INTERVAL_SECONDS = getattr(settings, "apollo_prospecting_poll_interval", 300)
    COMPONENT_NAME = "apollo_prospecting_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as db:
            icp_ids = await self._due_icp_ids(db, now)
        for icp_id in icp_ids:
            async with AsyncSessionLocal() as db:
                await self._run_one(db, icp_id, now)

    async def _due_icp_ids(self, db: AsyncSession, now: datetime) -> list[object]:
        rows = await db.execute(
            select(IdealCustomerProfile, Workspace.settings)
            .join(Workspace, Workspace.id == IdealCustomerProfile.workspace_id)
            .where(IdealCustomerProfile.is_active.is_(True), Workspace.is_active.is_(True))
            .order_by(IdealCustomerProfile.last_run_at.asc().nullsfirst())
        )
        due: list[object] = []
        for icp, ws_settings in rows.all():
            engine = load_settings(ws_settings)
            if engine.enabled and engine.prospecting_enabled and due_for_run(icp, engine, now):
                due.append(icp.id)
            if len(due) >= MAX_ICPS_PER_TICK:
                break
        return due

    async def _run_one(self, db: AsyncSession, icp_id: object, now: datetime) -> None:
        locked = await db.execute(
            select(IdealCustomerProfile)
            .where(IdealCustomerProfile.id == icp_id)
            .with_for_update(skip_locked=True)
        )
        icp = locked.scalar_one_or_none()
        if icp is None:
            return
        workspace = await db.get(Workspace, icp.workspace_id)
        engine = load_settings(workspace.settings if workspace else None)
        if not due_for_run(icp, engine, now):
            return
        log = self.logger.bind(icp_id=str(icp.id), workspace_id=str(icp.workspace_id))
        try:
            client = await resolve_apollo_client(db, icp.workspace_id)
        except ApolloNotConfiguredError:
            icp.last_run_at = now  # don't hot-loop on unconfigured workspaces
            await db.commit()
            log.info("apollo_prospecting_skipped_not_configured")
            return
        try:
            async with client:
                outcome = await run_icp_prospecting(db, icp, client, engine, now=now)
            await db.commit()
            self.record_items_processed(outcome.created + outcome.merged)
        except ApolloRateLimitError as exc:
            await db.rollback()
            log.warning("apollo_rate_limited", retry_after=exc.retry_after)
        except ApolloAuthError as exc:
            await db.rollback()
            log.warning("apollo_auth_failed", error=str(exc))
            await self._mark_ran(icp_id, now)
        except ApolloError as exc:
            await db.rollback()
            log.warning("apollo_prospecting_failed", error=str(exc))
            await self._mark_ran(icp_id, now)

    async def _mark_ran(self, icp_id: object, now: datetime) -> None:
        async with AsyncSessionLocal() as db:
            icp = await db.get(IdealCustomerProfile, icp_id)
            if icp is not None:
                icp.last_run_at = now
                state = dict(icp.optimization_state or {})
                state["last_error_at"] = now.isoformat()
                icp.optimization_state = state
                await db.commit()


_registry = WorkerRegistry(ApolloProspectingWorker)
start_apollo_prospecting_worker = _registry.start
stop_apollo_prospecting_worker = _registry.stop
get_apollo_prospecting_worker = _registry.get
