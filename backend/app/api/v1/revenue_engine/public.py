"""Public (unauthenticated) revenue-engine endpoints: one-click unsubscribe.

Mounted at ``/revenue-engine/public``. ``GET /unsubscribe?token=`` shows a tiny
confirmation page with a button; ``POST`` (the button, or a mail client's
RFC 8058 ``List-Unsubscribe-Post`` one-click request) suppresses the address.
Pages never echo the email address or any other PII.
"""

from __future__ import annotations

import uuid
from html import escape

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.api.deps import DB
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import OutboundSequenceEnrollment, SequenceEnrollmentStatus
from app.models.revenue_engine_event import EmailSuppression, RevenueEventType
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.tokens import verify_unsubscribe_token

router = APIRouter()

_PAGE = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
    "<title>{title}</title></head>"
    "<body style='font-family:Arial,sans-serif;max-width:480px;margin:60px auto;"
    "padding:0 20px;color:#222'><h2>{title}</h2>{body}</body></html>"
)


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=escape(title), body=body), status_code=status_code)


def _invalid() -> HTMLResponse:
    return _page(
        "Invalid link",
        "<p>This unsubscribe link is invalid or has expired.</p>",
        status_code=400,
    )


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_page(token: str = Query(default="")) -> HTMLResponse:
    """Confirmation page with a one-click button."""
    if not token or verify_unsubscribe_token(token) is None:
        return _invalid()
    safe = escape(token, quote=True)
    return _page(
        "Unsubscribe",
        "<p>Click below to stop receiving these emails.</p>"
        f"<form method='post' action='?token={safe}'>"
        "<button type='submit' style='padding:10px 18px;font-size:15px'>Unsubscribe</button>"
        "</form>",
    )


@router.post("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(db: DB, token: str = Query(default="")) -> HTMLResponse:
    """One-click unsubscribe: suppress, stop sequences, record the event."""
    data = verify_unsubscribe_token(token) if token else None
    if data is None:
        return _invalid()
    workspace_id: uuid.UUID = data["workspace_id"]
    email_hash: str = data["email_hash"]
    inserted = await db.execute(
        insert(EmailSuppression)
        .values(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            email_hash=email_hash,
            reason="unsubscribe",
            source="revenue_engine_unsubscribe_link",
        )
        .on_conflict_do_nothing(constraint="uq_email_suppressions_ws_hash")
        .returning(EmailSuppression.id)
    )
    newly_suppressed = inserted.first() is not None

    prospects = (
        (
            await db.execute(
                select(LeadProspect).where(
                    LeadProspect.workspace_id == workspace_id,
                    LeadProspect.email_hash == email_hash,
                )
            )
        )
        .scalars()
        .all()
    )
    pid = data.get("prospect_id")
    if pid is not None and all(p.id != pid for p in prospects):
        extra = await db.get(LeadProspect, pid)
        if extra is not None and extra.workspace_id == workspace_id:
            prospects = [*prospects, extra]
    for prospect in prospects:
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = "unsubscribe"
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
        for enrollment in enrollments:
            enrollment.status = SequenceEnrollmentStatus.OPTED_OUT
            enrollment.next_step_at = None
            enrollment.cancel_reason = "unsubscribed"
        if newly_suppressed:
            record_event(
                db,
                workspace_id=workspace_id,
                event_type=RevenueEventType.UNSUBSCRIBED,
                icp_id=prospect.icp_id,
                prospect_id=prospect.id,
                payload={"source": "unsubscribe_link", "enrollments_stopped": len(enrollments)},
            )
    if newly_suppressed and not prospects:
        record_event(
            db,
            workspace_id=workspace_id,
            event_type=RevenueEventType.UNSUBSCRIBED,
            payload={"source": "unsubscribe_link"},
        )
    await db.commit()
    return _page("You're unsubscribed", "<p>You won't receive further emails from us.</p>")
