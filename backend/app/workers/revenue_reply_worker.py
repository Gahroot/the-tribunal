"""Revenue engine stage 4 — inbound reply classification, qualification, booking.

The Resend webhook records ``reply_received`` events with ``processed=false``
(and stops follow-ups immediately). Each tick this worker claims a batch of
unprocessed reply events (``FOR UPDATE SKIP LOCKED``) in workspaces where the
engine and the replies stage are enabled, and runs
:func:`process_reply_event` on each in its own session.
"""

from __future__ import annotations

import uuid

from sqlalchemy import or_, select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.models.workspace import Workspace
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.replies import process_reply_event
from app.workers.base import BaseWorker, WorkerRegistry

MAX_REPLIES_PER_TICK = 20


class RevenueReplyWorker(BaseWorker):
    """Classify and act on inbound replies to revenue-engine outreach."""

    POLL_INTERVAL_SECONDS = getattr(settings, "revenue_reply_poll_interval", 30)
    COMPONENT_NAME = "revenue_reply_worker"
    MAX_CONCURRENCY = 1

    async def _process_items(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(Workspace.id, Workspace.settings).where(Workspace.is_active.is_(True))
            )
            enabled: list[uuid.UUID] = []
            for ws_id, ws_settings in rows.all():
                engine = load_settings(ws_settings)
                if engine.enabled and engine.replies_enabled:
                    enabled.append(ws_id)
        if not enabled:
            return
        processed = 0
        for _ in range(MAX_REPLIES_PER_TICK):
            async with AsyncSessionLocal() as db:
                event = (
                    await db.execute(
                        select(RevenueEngineEvent)
                        .where(
                            RevenueEngineEvent.workspace_id.in_(enabled),
                            RevenueEngineEvent.event_type == RevenueEventType.REPLY_RECEIVED.value,
                            or_(
                                RevenueEngineEvent.payload["processed"].astext == "false",
                                ~RevenueEngineEvent.payload.has_key("processed"),
                            ),
                        )
                        .order_by(RevenueEngineEvent.occurred_at.asc())
                        .limit(1)
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if event is None:
                    break
                try:
                    await process_reply_event(db, event)
                    processed += 1
                except Exception:
                    await db.rollback()
                    self.logger.exception("revenue_reply_processing_failed", event_id=str(event.id))
                    await self._mark_failed(event.id)
        if processed:
            self.record_items_processed(processed)

    async def _mark_failed(self, event_id: uuid.UUID) -> None:
        """Stop a poison reply from hot-looping; it can be reprocessed via the API."""
        async with AsyncSessionLocal() as db:
            event = await db.get(RevenueEngineEvent, event_id)
            if event is not None:
                event.payload = {**(event.payload or {}), "processed": True, "error": True}
                await db.commit()


_registry = WorkerRegistry(RevenueReplyWorker)
start_revenue_reply_worker = _registry.start
stop_revenue_reply_worker = _registry.stop
get_revenue_reply_worker = _registry.get
