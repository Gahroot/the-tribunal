"""Revenue engine replies API (stage 4).

Mounted under ``/workspaces/{workspace_id}/revenue-engine``.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import func, select

from app.api.deps import DB, WorkspaceAccess
from app.models.lead_prospect import LeadProspect
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.schemas.revenue_engine_replies import ReplyItem, ReplyListResponse
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.replies import EXCERPT_CHARS, process_reply_event

router = APIRouter()


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def _item(event: RevenueEngineEvent, prospect: LeadProspect | None) -> ReplyItem:
    p = event.payload or {}
    confidence = p.get("confidence")
    return ReplyItem(
        id=event.id,
        prospect_id=event.prospect_id,
        prospect_name=prospect.full_name if prospect else None,
        company_name=prospect.company_name if prospect else None,
        from_email=p.get("from"),
        subject=p.get("subject"),
        excerpt=(str(p.get("text") or "")[:EXCERPT_CHARS]) or None,
        classification=p.get("classification"),
        confidence=float(confidence) if isinstance(confidence, int | float) else None,
        received_at=event.occurred_at,
        suggested_action=p.get("suggested_action") or p.get("planned_action"),
        pending_action_id=_uuid_or_none(p.get("pending_action_id")),
        opportunity_id=_uuid_or_none(p.get("opportunity_id")),
        meeting_booked=bool(p.get("meeting_booked")),
    )


@router.get("/replies", response_model=ReplyListResponse)
async def list_replies(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    classification: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
) -> Any:
    conditions = [
        RevenueEngineEvent.workspace_id == workspace.id,
        RevenueEngineEvent.event_type == RevenueEventType.REPLY_RECEIVED.value,
    ]
    if classification:
        conditions.append(RevenueEngineEvent.payload["classification"].astext == classification)
    total = int(
        (
            await db.execute(select(func.count(RevenueEngineEvent.id)).where(*conditions))
        ).scalar_one()
    )
    rows = await db.execute(
        select(RevenueEngineEvent, LeadProspect)
        .outerjoin(LeadProspect, LeadProspect.id == RevenueEngineEvent.prospect_id)
        .where(*conditions)
        .order_by(RevenueEngineEvent.occurred_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = [_item(event, prospect) for event, prospect in rows.all()]
    return ReplyListResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/replies/{event_id}/reprocess", response_model=ReplyItem)
async def reprocess_reply(
    workspace_id: uuid.UUID,
    event_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
) -> Any:
    event = (
        await db.execute(
            select(RevenueEngineEvent).where(
                RevenueEngineEvent.id == event_id,
                RevenueEngineEvent.workspace_id == workspace.id,
                RevenueEngineEvent.event_type == RevenueEventType.REPLY_RECEIVED.value,
            )
        )
    ).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reply not found")
    await process_reply_event(db, event, engine=load_settings(workspace.settings), force=True)
    refreshed = await db.get(RevenueEngineEvent, event_id)
    assert refreshed is not None
    prospect = await db.get(LeadProspect, refreshed.prospect_id) if refreshed.prospect_id else None
    return _item(refreshed, prospect)
