"""Revenue engine outreach API (stage 2 research + stage 3 sequences).

Mounted under ``/workspaces/{workspace_id}/revenue-engine``. Every lookup is
workspace-scoped; rows of other workspaces return 404.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DB, WorkspaceAccess, WorkspaceAdminAccess
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import (
    OutboundSequence,
    OutboundSequenceEnrollment,
    OutboundSequenceStepAttempt,
    SequenceEnrollmentStatus,
)
from app.models.prospect_signal import ProspectSignal
from app.models.revenue_engine_event import RevenueEngineEvent
from app.schemas.revenue_engine_outreach import (
    DefaultSequenceResponse,
    EnrollRequest,
    EnrollResponse,
    ProspectAttemptItem,
    ProspectDetail,
    ProspectEventItem,
    ProspectListResponse,
    ProspectSignalItem,
    ProspectSummary,
    SuppressRequest,
)
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.outreach import (
    OutreachError,
    enroll_prospect,
    ensure_default_sequence,
)
from app.services.revenue_engine.research import research_prospect
from app.services.revenue_engine.suppression import SUPPRESSION_REASONS, suppress_email

router = APIRouter()


async def _latest_enrollments(
    db: AsyncSession, prospect_ids: list[uuid.UUID]
) -> dict[uuid.UUID, OutboundSequenceEnrollment]:
    if not prospect_ids:
        return {}
    rows = await db.execute(
        select(OutboundSequenceEnrollment)
        .where(OutboundSequenceEnrollment.prospect_id.in_(prospect_ids))
        .order_by(OutboundSequenceEnrollment.enrolled_at)
    )
    return {e.prospect_id: e for e in rows.scalars().all()}


def _summary(p: LeadProspect, e: OutboundSequenceEnrollment | None) -> dict[str, Any]:
    research = p.research or {}
    return {
        "id": p.id,
        "full_name": p.full_name,
        "title": p.title,
        "company_name": p.company_name,
        "email": p.email,
        "fit_score": p.fit_score,
        "lead_score": p.lead_score or 0,
        "status": p.status.value if hasattr(p.status, "value") else str(p.status),
        "icp_id": p.icp_id,
        "research_summary": research.get("summary") if isinstance(research, dict) else None,
        "researched_at": p.researched_at,
        "last_contacted_at": p.last_contacted_at,
        "enrollment_status": e.status.value if e else None,
        "current_step": e.current_step if e else None,
    }


async def _get_prospect(db: AsyncSession, workspace_id: uuid.UUID, pid: uuid.UUID) -> LeadProspect:
    prospect = await db.get(LeadProspect, pid)
    if prospect is None or prospect.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prospect not found")
    return prospect


async def _detail(db: AsyncSession, prospect: LeadProspect) -> ProspectDetail:
    enrollment = (await _latest_enrollments(db, [prospect.id])).get(prospect.id)
    signals = (
        (
            await db.execute(
                select(ProspectSignal)
                .where(ProspectSignal.prospect_id == prospect.id)
                .order_by(ProspectSignal.strength.desc())
            )
        )
        .scalars()
        .all()
    )
    events = (
        (
            await db.execute(
                select(RevenueEngineEvent)
                .where(
                    RevenueEngineEvent.prospect_id == prospect.id,
                    RevenueEngineEvent.workspace_id == prospect.workspace_id,
                )
                .order_by(RevenueEngineEvent.occurred_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    attempts = (
        (
            await db.execute(
                select(OutboundSequenceStepAttempt)
                .where(OutboundSequenceStepAttempt.prospect_id == prospect.id)
                .order_by(
                    OutboundSequenceStepAttempt.step_index,
                    OutboundSequenceStepAttempt.attempt_number,
                )
            )
        )
        .scalars()
        .all()
    )
    apollo = (prospect.provenance or {}).get("apollo") or {}
    return ProspectDetail(
        **_summary(prospect, enrollment),
        linkedin_url=prospect.linkedin_url,
        website_url=prospect.website_url,
        location_label=prospect.location_label,
        research=prospect.research or {},
        fit_reasons=[str(r) for r in apollo.get("fit_reasons") or []],
        signals=[
            ProspectSignalItem(
                signal_type=s.signal_type, strength=s.strength, source=s.source, payload=s.payload
            )
            for s in signals
        ],
        events=[
            ProspectEventItem(
                event_type=ev.event_type,
                occurred_at=ev.occurred_at,
                step_index=ev.step_index,
                payload=ev.payload or {},
            )
            for ev in events
        ],
        attempts=[
            ProspectAttemptItem(
                step_index=a.step_index,
                channel=a.channel.value,
                status=a.status.value,
                rendered_subject=a.rendered_subject,
                rendered_body=a.rendered_body,
                scheduled_at=a.scheduled_at,
                sent_at=a.sent_at,
                pending_action_id=a.pending_action_id,
            )
            for a in attempts
        ],
    )


@router.get("/prospects", response_model=ProspectListResponse)
async def list_prospects(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    status_filter: ProspectStatus | None = Query(default=None, alias="status"),
    icp_id: uuid.UUID | None = None,
    min_fit: int | None = Query(default=None, ge=0, le=100),
    q: str | None = Query(default=None, max_length=200),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> Any:
    """Engine prospects (those attached to an ICP)."""
    conds: list[Any] = [
        LeadProspect.workspace_id == workspace.id,
        LeadProspect.icp_id.is_not(None),
    ]
    if status_filter is not None:
        conds.append(LeadProspect.status == status_filter)
    if icp_id is not None:
        conds.append(LeadProspect.icp_id == icp_id)
    if min_fit is not None:
        conds.append(LeadProspect.fit_score >= min_fit)
    if q:
        like = f"%{q.strip()}%"
        conds.append(
            or_(
                LeadProspect.full_name.ilike(like),
                LeadProspect.company_name.ilike(like),
                LeadProspect.title.ilike(like),
            )
        )
    total = int((await db.execute(select(func.count(LeadProspect.id)).where(*conds))).scalar_one())
    rows = (
        (
            await db.execute(
                select(LeadProspect)
                .where(*conds)
                .order_by(LeadProspect.lead_score.desc(), LeadProspect.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    enrollments = await _latest_enrollments(db, [p.id for p in rows])
    return ProspectListResponse(
        items=[ProspectSummary(**_summary(p, enrollments.get(p.id))) for p in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/prospects/{prospect_id}", response_model=ProspectDetail)
async def get_prospect(
    workspace_id: uuid.UUID, prospect_id: uuid.UUID, workspace: WorkspaceAccess, db: DB
) -> Any:
    return await _detail(db, await _get_prospect(db, workspace.id, prospect_id))


@router.post("/prospects/{prospect_id}/research", response_model=ProspectDetail)
async def rerun_research(
    workspace_id: uuid.UUID, prospect_id: uuid.UUID, workspace: WorkspaceAccess, db: DB
) -> Any:
    """Re-run signals + research brief now."""
    prospect = await _get_prospect(db, workspace.id, prospect_id)
    await research_prospect(db, prospect, load_settings(workspace.settings))
    await db.commit()
    return await _detail(db, prospect)


@router.post("/prospects/{prospect_id}/enroll", response_model=EnrollResponse)
async def enroll(
    workspace_id: uuid.UUID,
    prospect_id: uuid.UUID,
    body: EnrollRequest,
    workspace: WorkspaceAccess,
    db: DB,
) -> Any:
    prospect = await _get_prospect(db, workspace.id, prospect_id)
    sequence = None
    if body.sequence_id is not None:
        sequence = await db.get(OutboundSequence, body.sequence_id)
        if sequence is None or sequence.workspace_id != workspace.id:
            raise HTTPException(status_code=404, detail="Sequence not found")
    try:
        enrollment = await enroll_prospect(
            db, prospect, load_settings(workspace.settings), sequence=sequence
        )
    except OutreachError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.reason) from exc
    if enrollment.status == SequenceEnrollmentStatus.PAUSED:
        enrollment.status = SequenceEnrollmentStatus.ACTIVE
    await db.commit()
    return EnrollResponse(
        enrollment_id=enrollment.id,
        sequence_id=enrollment.sequence_id,
        status=enrollment.status.value,
    )


@router.post("/prospects/{prospect_id}/suppress", status_code=status.HTTP_204_NO_CONTENT)
async def suppress(
    workspace_id: uuid.UUID,
    prospect_id: uuid.UUID,
    body: SuppressRequest,
    workspace: WorkspaceAccess,
    db: DB,
) -> Response:
    prospect = await _get_prospect(db, workspace.id, prospect_id)
    reason = body.reason if body.reason in SUPPRESSION_REASONS else "manual"
    if prospect.email:
        await suppress_email(db, workspace.id, prospect.email, reason=reason, source="api")
    prospect.status = ProspectStatus.SUPPRESSED
    prospect.suppression_reason = (body.reason or reason)[:255]
    enrollments = (
        (
            await db.execute(
                select(OutboundSequenceEnrollment).where(
                    OutboundSequenceEnrollment.prospect_id == prospect.id,
                    OutboundSequenceEnrollment.status.in_(
                        (SequenceEnrollmentStatus.ACTIVE, SequenceEnrollmentStatus.PAUSED)
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    for e in enrollments:
        e.status = SequenceEnrollmentStatus.CANCELLED
        e.next_step_at = None
        e.cancel_reason = "suppressed"
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sequences/default", response_model=DefaultSequenceResponse)
async def default_sequence(workspace_id: uuid.UUID, workspace: WorkspaceAdminAccess, db: DB) -> Any:
    sequence = await ensure_default_sequence(db, workspace.id)
    await db.commit()
    return DefaultSequenceResponse(id=sequence.id, name=sequence.name, steps=sequence.steps)
