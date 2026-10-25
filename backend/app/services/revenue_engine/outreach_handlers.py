"""Approved-action handlers for stage 3 (outreach).

:class:`SendEmailHandler` executes ``revenue_engine.send_email`` after approval
(approval worker) or immediately in autonomous mode (``park_or_run``). It
re-checks suppression and enrollment state, sends through
:class:`OutboundDeliveryService` (Resend, workspace credentials) with the
enrollment Reply-To token and RFC 8058 unsubscribe headers, then advances the
enrollment. The approval gate commits after ``execute`` returns.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import (
    OutboundSequence,
    OutboundSequenceEnrollment,
    OutboundSequenceStepAttempt,
    SequenceEnrollmentStatus,
    SequenceStepAttemptStatus,
)
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEventType
from app.models.workspace import Workspace
from app.services.outbound.delivery import (
    OutboundDeliveryChannel,
    OutboundDeliveryRequest,
    OutboundDeliveryService,
)
from app.services.revenue_engine.config import ACTION_SEND_EMAIL, load_settings
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.outreach import (
    advance_enrollment,
    list_unsubscribe_headers,
    sender_address,
    unsubscribe_url,
)
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.revenue_engine.tokens import build_reply_to

logger = structlog.get_logger()

MIN_ATTEMPTS_PER_STEP = 2
RETRY_AFTER_HOURS = 2


def get_delivery_service() -> OutboundDeliveryService:
    """Factory (monkeypatched in tests with a fake email provider)."""
    return OutboundDeliveryService()


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


class SendEmailHandler:
    action_type = ACTION_SEND_EMAIL

    async def execute(  # noqa: PLR0911, PLR0912, PLR0915
        self, db: AsyncSession, action: PendingAction
    ) -> dict[str, Any]:
        payload = action.action_payload or {}
        enrollment_id = _uuid(payload.get("enrollment_id"))
        prospect_id = _uuid(payload.get("prospect_id"))
        step_index = payload.get("step_index")
        if enrollment_id is None or prospect_id is None or not isinstance(step_index, int):
            return {"error": "invalid_payload"}
        enrollment = await db.get(OutboundSequenceEnrollment, enrollment_id)
        prospect = await db.get(LeadProspect, prospect_id)
        if (
            enrollment is None
            or prospect is None
            or enrollment.workspace_id != action.workspace_id
            or prospect.workspace_id != action.workspace_id
            or enrollment.prospect_id != prospect.id
        ):
            return {"error": "not_found"}
        attempt = (
            await db.execute(
                select(OutboundSequenceStepAttempt)
                .where(
                    OutboundSequenceStepAttempt.enrollment_id == enrollment.id,
                    OutboundSequenceStepAttempt.step_index == step_index,
                    OutboundSequenceStepAttempt.status == SequenceStepAttemptStatus.PENDING,
                )
                .order_by(OutboundSequenceStepAttempt.attempt_number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        now = datetime.now(UTC)
        if attempt is not None:
            attempt.pending_action_id = action.id

        def cancel(reason: str) -> dict[str, Any]:
            if attempt is not None:
                attempt.status = SequenceStepAttemptStatus.CANCELLED
                attempt.outcome = reason
                attempt.completed_at = now
            return {"error": reason}

        to = str(payload.get("to") or prospect.email or "")
        if await is_email_suppressed(db, prospect.workspace_id, to) or (
            prospect.status == ProspectStatus.SUPPRESSED
        ):
            if enrollment.status == SequenceEnrollmentStatus.ACTIVE:
                enrollment.status = SequenceEnrollmentStatus.OPTED_OUT
                enrollment.next_step_at = None
            return cancel("recipient_suppressed")
        if enrollment.status != SequenceEnrollmentStatus.ACTIVE:
            return cancel(f"enrollment_{enrollment.status.value}")
        if enrollment.current_step != step_index:
            return cancel("step_out_of_date")

        workspace = await db.get(Workspace, action.workspace_id)
        engine = load_settings(workspace.settings if workspace else None)
        sequence = await db.get(OutboundSequence, enrollment.sequence_id)
        unsub = unsubscribe_url(prospect.workspace_id, to, prospect.id)
        request = OutboundDeliveryRequest(
            workspace_id=action.workspace_id,
            channel=OutboundDeliveryChannel.EMAIL,
            to=to,
            from_=sender_address(engine),
            subject=str(payload.get("subject") or ""),
            html=payload.get("body_html"),
            text=payload.get("body_text"),
            reply_to=build_reply_to(engine.sender.reply_to, enrollment.id),
            headers=list_unsubscribe_headers(unsub),
            idempotency_key=action.id,
            action_type=ACTION_SEND_EMAIL,
        )
        result = await get_delivery_service().deliver(db, request)
        enrollment.attempts_made = (enrollment.attempts_made or 0) + 1
        enrollment.last_attempt_at = now

        if not result.delivered:
            enrollment.failed_attempts = (enrollment.failed_attempts or 0) + 1
            enrollment.last_outcome = "send_failed"
            prospect.last_failed_at = now
            if attempt is not None:
                attempt.status = SequenceStepAttemptStatus.FAILED
                attempt.outcome = "send_failed"
                attempt.error_message = result.reason
                attempt.completed_at = now
            max_attempts = max(
                MIN_ATTEMPTS_PER_STEP, sequence.max_attempts_per_step if sequence else 1
            )
            tried = attempt.attempt_number if attempt is not None else max_attempts
            if tried >= max_attempts:
                enrollment.status = SequenceEnrollmentStatus.FAILED
                enrollment.next_step_at = None
            else:
                enrollment.next_step_at = now + timedelta(hours=RETRY_AFTER_HOURS)
            logger.warning(
                "revenue_engine_email_failed",
                enrollment_id=str(enrollment.id),
                reason=result.reason,
            )
            return {"error": "send_failed", "reason": result.reason, "retryable": False}

        if attempt is not None:
            attempt.status = SequenceStepAttemptStatus.SUCCEEDED
            attempt.sent_at = now
            attempt.completed_at = now
            attempt.outcome = "sent"
            attempt.outcome_detail = {
                **(attempt.outcome_detail or {}),
                "provider_message_id": result.provider_message_id,
                "provider": result.provider,
            }
        enrollment.successful_attempts = (enrollment.successful_attempts or 0) + 1
        enrollment.last_outcome = "sent"
        enrollment.cancel_reason = None
        if sequence is not None:
            advance_enrollment(enrollment, sequence, now)
        if prospect.status in (
            ProspectStatus.NEW,
            ProspectStatus.ENRICHED,
            ProspectStatus.QUEUED,
            ProspectStatus.CONTACTED,
        ):
            prospect.status = ProspectStatus.CONTACTED
        prospect.last_contacted_at = now
        record_event(
            db,
            workspace_id=action.workspace_id,
            event_type=RevenueEventType.EMAIL_SENT,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            sequence_id=enrollment.sequence_id,
            pending_action_id=action.id,
            step_index=step_index,
            payload={
                "enrollment_id": str(enrollment.id),
                "provider_message_id": result.provider_message_id,
                "subject": payload.get("subject"),
            },
            occurred_at=now,
        )
        await db.flush()
        return {
            "status": "sent",
            "provider_message_id": result.provider_message_id,
            "enrollment_status": enrollment.status.value,
            "next_step": enrollment.current_step,
        }


HANDLERS: tuple[Any, ...] = (SendEmailHandler(),)
