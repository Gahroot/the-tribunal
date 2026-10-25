"""Approved-action handlers for revenue-engine stage 4 (replies + booking).

* ``ACTION_SEND_REPLY`` — threaded email reply via :class:`OutboundDeliveryService`
  (channel EMAIL) with ``In-Reply-To``/``References``, the same plus-addressed
  ``Reply-To`` token, and the CAN-SPAM footer + one-click unsubscribe headers.
* ``ACTION_BOOK_MEETING`` — books the accepted slot through
  :class:`BookingService`, creates the :class:`Appointment` (like the existing
  approval booking flow) and records ``meeting_booked``.
* ``ACTION_ESCALATION`` — human review only; approval = acknowledged.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.appointment import Appointment, AppointmentStatus
from app.models.lead_prospect import LeadProspect
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.models.workspace import Workspace
from app.services.outbound.delivery import (
    EmailDeliveryProvider,
    OutboundDeliveryChannel,
    OutboundDeliveryRequest,
    OutboundDeliveryService,
    ResendEmailDeliveryProvider,
)
from app.services.revenue_engine import replies
from app.services.revenue_engine.config import (
    ACTION_BOOK_MEETING,
    ACTION_ESCALATION,
    ACTION_SEND_REPLY,
    RevenueEngineSettings,
    load_settings,
)
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.outreach import (
    build_email_bodies,
    list_unsubscribe_headers,
    sender_address,
    unsubscribe_url,
)
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.revenue_engine.tokens import build_reply_to

logger = structlog.get_logger()


def email_provider_factory(db: AsyncSession, workspace_id: uuid.UUID) -> EmailDeliveryProvider:
    """Resend provider for engine replies (tests monkeypatch this)."""
    return ResendEmailDeliveryProvider(db, workspace_id)


async def _engine(db: AsyncSession, workspace_id: uuid.UUID) -> RevenueEngineSettings:
    workspace = await db.get(Workspace, workspace_id)
    return load_settings(workspace.settings if workspace else None)


async def _update_reply_event(
    db: AsyncSession, event_id: Any, updates: dict[str, Any]
) -> RevenueEngineEvent | None:
    if not event_id:
        return None
    try:
        event = await db.get(RevenueEngineEvent, uuid.UUID(str(event_id)))
    except ValueError:
        return None
    if event is not None:
        merged = dict(event.payload or {})
        merged.update(updates)
        event.payload = merged
    return event


class SendReplyHandler:
    action_type = ACTION_SEND_REPLY

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        payload = action.action_payload or {}
        to = replies.bare_email(str(payload.get("to") or ""))
        prospect = (
            await db.get(LeadProspect, uuid.UUID(str(payload["prospect_id"])))
            if payload.get("prospect_id")
            else None
        )
        if prospect is None or prospect.workspace_id != action.workspace_id:
            return {"error": "prospect_not_found"}
        if not to:
            return {"error": "missing_recipient"}
        if not payload.get("final_close") and await is_email_suppressed(
            db, action.workspace_id, to
        ):
            return {"error": "recipient_suppressed"}
        engine = await _engine(db, action.workspace_id)
        unsub = unsubscribe_url(action.workspace_id, to, prospect.id)
        body_text, body_html = build_email_bodies(
            str(payload.get("body_text") or ""), engine, unsub
        )
        headers = dict(list_unsubscribe_headers(unsub))
        if payload.get("in_reply_to"):
            headers["In-Reply-To"] = str(payload["in_reply_to"])
        if payload.get("references"):
            headers["References"] = str(payload["references"])
        reply_to: str | None = None
        if payload.get("enrollment_id"):
            reply_to = build_reply_to(
                engine.sender.reply_to, uuid.UUID(str(payload["enrollment_id"]))
            )
        reply_to = reply_to or engine.sender.reply_to

        service = OutboundDeliveryService(
            email_provider=email_provider_factory(db, action.workspace_id)
        )
        result = await service.deliver(
            db,
            OutboundDeliveryRequest(
                workspace_id=action.workspace_id,
                channel=OutboundDeliveryChannel.EMAIL,
                to=to,
                subject=str(payload.get("subject") or "Re:"),
                text=body_text,
                html=body_html,
                from_=sender_address(engine),
                reply_to=reply_to,
                headers=headers,
                idempotency_key=action.id,
                action_type=ACTION_SEND_REPLY,
            ),
        )
        if not result.delivered:
            return {"error": result.reason or "delivery_failed", "status": result.status.value}
        record_event(
            db,
            workspace_id=action.workspace_id,
            event_type=RevenueEventType.REPLY_SENT,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            contact_id=prospect.contact_id,
            pending_action_id=action.id,
            payload={
                "reply_event_id": payload.get("reply_event_id"),
                "kind": payload.get("kind"),
                "provider_message_id": result.provider_message_id,
            },
        )
        prospect.last_contacted_at = datetime.now(UTC)
        await _update_reply_event(db, payload.get("reply_event_id"), {"reply_sent": True})
        return {"status": "sent", "provider_message_id": result.provider_message_id}


class BookMeetingHandler:
    action_type = ACTION_BOOK_MEETING

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        payload = action.action_payload or {}
        prospect = (
            await db.get(LeadProspect, uuid.UUID(str(payload["prospect_id"])))
            if payload.get("prospect_id")
            else None
        )
        if prospect is None or prospect.workspace_id != action.workspace_id:
            return {"error": "prospect_not_found"}
        email = replies.bare_email(str(payload.get("email") or prospect.email or ""))
        date_str, time_str = payload.get("date"), payload.get("time")
        if not email or not date_str or not time_str:
            return {"error": "booking_invalid_payload"}
        engine = await _engine(db, action.workspace_id)
        ctx = await replies.get_booking_context(db, action.workspace_id, engine)
        if ctx is None:
            return {"error": "calcom_not_configured", "booking_url": engine.booking.booking_url}
        duration = int(payload.get("duration_minutes") or engine.booking.meeting_length_minutes)
        try:
            booking = await ctx.service.book_appointment(
                date_str=str(date_str),
                time_str=str(time_str),
                email=email,
                contact_name=str(payload.get("name") or prospect.full_name or email),
                duration_minutes=duration,
                metadata={"source": "revenue_engine", "pending_action_id": str(action.id)},
                pre_validate=True,
            )
        finally:
            await ctx.service.close()
        if not booking.success:
            return {
                "error": booking.error_code or "booking_failed",
                "message": booking.error,
                "alternative_slots": [
                    {"date": s.date, "time": s.time, "iso": s.iso}
                    for s in booking.alternative_slots
                ],
            }

        opportunity_id = payload.get("opportunity_id")
        contact_id = prospect.contact_id
        if contact_id is None:
            contact_id, opp = await replies._promote_and_open(  # noqa: SLF001
                db,
                prospect,
                dict((prospect.research or {}).get("qualification") or {}),
                research=dict(prospect.research or {}),
            )
            opportunity_id = opportunity_id or (str(opp) if opp else None)

        appointment_id: int | None = None
        if contact_id is not None:
            try:
                scheduled_at = datetime.fromisoformat(
                    str(booking.start_iso or payload.get("start_iso")).replace("Z", "+00:00")
                )
            except ValueError:
                scheduled_at = datetime.now(UTC)
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(tzinfo=UTC)
            appointment = Appointment(
                workspace_id=action.workspace_id,
                contact_id=contact_id,
                scheduled_at=scheduled_at,
                duration_minutes=duration,
                status=AppointmentStatus.SCHEDULED,
                notes=f"Revenue engine meeting ({payload.get('label') or ''})".strip(),
                calcom_booking_uid=booking.booking_uid,
                calcom_booking_id=booking.booking_id,
                calcom_event_type_id=ctx.event_type_id,
                sync_status="synced",
                last_synced_at=datetime.now(UTC),
            )
            try:
                # Savepoint: keep the action claim if the insert fails.
                async with db.begin_nested():
                    db.add(appointment)
                    await db.flush()
            except Exception:
                # Cal.com booked it; never auto-retry (would double-book).
                logger.exception("revenue_booking_persist_failed", uid=booking.booking_uid)
                return {"error": "booking_persist_failed", "booking_uid": booking.booking_uid}
            appointment_id = appointment.id

        record_event(
            db,
            workspace_id=action.workspace_id,
            event_type=RevenueEventType.MEETING_BOOKED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            contact_id=contact_id,
            opportunity_id=uuid.UUID(str(opportunity_id)) if opportunity_id else None,
            pending_action_id=action.id,
            payload={
                "booking_uid": booking.booking_uid,
                "start_iso": booking.start_iso or payload.get("start_iso"),
                "appointment_id": appointment_id,
                "reply_event_id": payload.get("reply_event_id"),
            },
        )
        await _update_reply_event(db, payload.get("reply_event_id"), {"meeting_booked": True})
        await db.flush()
        return {
            "status": "booked",
            "booking_uid": booking.booking_uid,
            "appointment_id": appointment_id,
        }


class EscalationHandler:
    """Escalations are informational: approving one means a human took it."""

    action_type = ACTION_ESCALATION

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        payload = action.action_payload or {}
        await _update_reply_event(
            db, payload.get("reply_event_id"), {"escalation_acknowledged": True}
        )
        return {"status": "acknowledged"}


HANDLERS: tuple[Any, ...] = (SendReplyHandler(), BookMeetingHandler(), EscalationHandler())
