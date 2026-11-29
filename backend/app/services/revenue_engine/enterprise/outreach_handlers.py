"""Approved-action handler for enterprise first-touch emails.

Registered in ``revenue_engine.approvals._HANDLER_MODULES`` so the existing
approval worker / ``approval_gate_service.execute_approved_action`` runs it.
Every guard in :func:`outreach.check_send_guards` is re-checked here under a
row lock on the stakeholder, so allowlist, postal address, suppression,
dedupe, stop conditions and the daily cap hold at send time.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import AccountStatus
from app.models.lead_prospect import ProspectStatus
from app.models.pending_action import PendingAction
from app.services.outbound.delivery import (
    OutboundDeliveryChannel,
    OutboundDeliveryRequest,
    OutboundDeliveryService,
)
from app.services.revenue_engine.approvals import AUTONOMY_REVIEW_CHANNEL
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.outreach import (
    ACTION_SEND_FIRST_TOUCH,
    OutreachError,
    check_send_guards,
    headers_for,
    idempotency_key,
    is_allowlisted,
    load_context,
    record_block,
    sender_address,
    workspace_settings,
)
from app.services.revenue_engine.enterprise.replies import build_reply_to
from app.services.revenue_engine.outreach import unsubscribe_url

logger = structlog.get_logger()


def get_delivery_service() -> OutboundDeliveryService:
    """Factory (monkeypatched in tests with a fake email provider)."""
    return OutboundDeliveryService()


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


class SendFirstTouchHandler:
    action_type = ACTION_SEND_FIRST_TOUCH

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        payload = action.action_payload or {}
        commission_id = _uuid(payload.get("commission_id"))
        stakeholder_id = _uuid(payload.get("stakeholder_id"))
        if commission_id is None or stakeholder_id is None:
            return {"error": "invalid_payload"}
        try:
            ctx = await load_context(
                db,
                workspace_id=action.workspace_id,
                commission_id=commission_id,
                stakeholder_id=stakeholder_id,
                lock=True,
            )
        except OutreachError as exc:
            return {"error": str(exc)}
        now = datetime.now(UTC)
        key = idempotency_key(commission_id, stakeholder_id)
        if payload.get("idempotency_key") != key:
            return {"error": "invalid_payload"}
        if action.review_channel != AUTONOMY_REVIEW_CHANNEL:
            record(
                db,
                workspace_id=action.workspace_id,
                event=EAEvent.OUTREACH_APPROVED,
                account_id=ctx.account.id,
                commission_id=commission_id,
                prospect_id=ctx.prospect.id if ctx.prospect else None,
                pending_action_id=action.id,
                payload={
                    "stakeholder_id": str(stakeholder_id),
                    "idempotency_key": key,
                    "test_send": bool((payload.get("approval_snapshot") or {}).get("test_send")),
                },
                occurred_at=now,
            )
        cfg = await workspace_settings(db, action.workspace_id)
        # The recipient is always the stakeholder's current prospect email, never the payload's.
        to = ctx.prospect.email if ctx.prospect else None
        reason = await check_send_guards(db, cfg=cfg, ctx=ctx, to=to, now=now, stage="send")
        if reason is None and ctx.prospect is not None:
            snapshot = {
                "sender": cfg.sender.model_dump(mode="json"),
                "postal_address": cfg.postal_address,
                "demo_url": ctx.commission.deployed_url,
                "test_send": is_allowlisted(cfg, to),
            }
            if (
                action.review_channel == AUTONOMY_REVIEW_CHANNEL
                or payload.get("to") != to
                or payload.get("prospect_id") != str(ctx.prospect.id)
                or payload.get("approval_snapshot") != snapshot
            ):
                reason = "approval_context_changed_redraft_required"
        if reason:
            record_block(db, ctx, reason, stage="send", now=now, pending_action_id=action.id)
            await db.flush()
            return {"error": reason, "blocked": True}
        assert ctx.prospect is not None and to is not None

        unsub = unsubscribe_url(action.workspace_id, to, ctx.prospect.id)
        request = OutboundDeliveryRequest(
            workspace_id=action.workspace_id,
            channel=OutboundDeliveryChannel.EMAIL,
            to=to,
            from_=sender_address(cfg),
            subject=str(payload.get("subject") or ""),
            html=payload.get("body_html"),
            text=payload.get("body_text"),
            reply_to=build_reply_to(cfg.sender.reply_to, stakeholder_id) or cfg.sender.reply_to,
            headers=headers_for(unsub),
            idempotency_key=uuid.uuid5(uuid.NAMESPACE_URL, key),
            action_type=ACTION_SEND_FIRST_TOUCH,
        )
        result = await get_delivery_service().deliver(db, request)
        if not result.delivered:
            record_block(db, ctx, "send_failed", stage="send", now=now, pending_action_id=action.id)
            await db.flush()
            logger.warning("ea_first_touch_failed", action_id=str(action.id), reason=result.reason)
            return {"error": "send_failed", "reason": result.reason, "retryable": False}

        prospect = ctx.prospect
        if prospect.status in (ProspectStatus.NEW, ProspectStatus.ENRICHED, ProspectStatus.QUEUED):
            prospect.status = ProspectStatus.CONTACTED
        prospect.last_contacted_at = now
        if ctx.account.status in (
            AccountStatus.DEMO_READY.value,
            AccountStatus.COMMISSIONED.value,
            AccountStatus.QUALIFIED.value,
        ):
            ctx.account.status = AccountStatus.IN_OUTREACH.value
        record(
            db,
            workspace_id=action.workspace_id,
            event=EAEvent.EMAIL_SENT,
            account_id=ctx.account.id,
            commission_id=commission_id,
            prospect_id=prospect.id,
            pending_action_id=action.id,
            payload={
                "stakeholder_id": str(stakeholder_id),
                "idempotency_key": key,
                "provider_message_id": result.provider_message_id,
                "subject": payload.get("subject"),
                "test_send": is_allowlisted(cfg, to),
            },
            occurred_at=now,
        )
        await db.flush()
        return {"status": "sent", "provider_message_id": result.provider_message_id}


HANDLERS: tuple[Any, ...] = (SendFirstTouchHandler(),)
