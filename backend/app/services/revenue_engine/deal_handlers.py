"""Approved-action handlers for stage 5 (deals).

* ``deal_next_step``: email the drafted follow-up to the deal's primary contact
  through :class:`OutboundDeliveryService` (channel EMAIL), or — when the
  contact has no email / the draft is a task — create a ``HumanNudge`` task for
  the deal owner/partner.
* ``send_proposal``: email the approved proposal and record ``proposal_sent``.
* ``escalation``: create a high-priority nudge for the deal owner.
"""

from __future__ import annotations

import html
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.contact import Contact
from app.models.human_nudge import HumanNudge
from app.models.opportunity import Opportunity
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEventType
from app.models.workspace import Workspace
from app.services.outbound.delivery import (
    OutboundDeliveryChannel,
    OutboundDeliveryRequest,
    OutboundDeliveryService,
)
from app.services.revenue_engine.config import (
    ACTION_DEAL_NEXT_STEP,
    ACTION_ESCALATION,
    ACTION_SEND_PROPOSAL,
    RevenueEngineSettings,
    load_settings,
)
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.suppression import is_email_suppressed


def build_delivery_service() -> OutboundDeliveryService:
    """Factory (monkeypatched in tests to inject a fake email provider)."""
    return OutboundDeliveryService()


def _parse_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


async def _load(
    db: AsyncSession, action: PendingAction
) -> tuple[Opportunity | None, Contact | None, RevenueEngineSettings]:
    opp_id = _parse_uuid(action.action_payload.get("opportunity_id"))
    opp = await db.get(Opportunity, opp_id) if opp_id else None
    if opp is not None and opp.workspace_id != action.workspace_id:
        opp = None
    contact = None
    if opp is not None and opp.primary_contact_id is not None:
        contact = await db.get(Contact, opp.primary_contact_id)
        if contact is not None and contact.workspace_id != action.workspace_id:
            contact = None
    workspace = await db.get(Workspace, action.workspace_id)
    return opp, contact, load_settings(workspace.settings if workspace else None)


def _from_address(engine: RevenueEngineSettings) -> str | None:
    sender = engine.sender
    if not sender.from_email:
        return None
    return f"{sender.from_name} <{sender.from_email}>" if sender.from_name else sender.from_email


def _text_to_html(text: str) -> str:
    paragraphs = [p for p in text.split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)


async def _send_email(
    db: AsyncSession,
    action: PendingAction,
    *,
    engine: RevenueEngineSettings,
    contact: Contact,
    subject: str,
    text: str,
    html_body: str | None = None,
) -> dict[str, Any]:
    to = contact.email
    if not to:
        return {"error": "missing_email_recipient"}
    if await is_email_suppressed(db, action.workspace_id, to):
        return {"error": "email_suppressed"}
    result = await build_delivery_service().deliver(
        db,
        OutboundDeliveryRequest(
            workspace_id=action.workspace_id,
            channel=OutboundDeliveryChannel.EMAIL,
            to=to,
            from_=_from_address(engine),
            subject=subject,
            text=text,
            html=html_body or _text_to_html(text),
            contact=contact,
            idempotency_key=uuid.uuid5(uuid.NAMESPACE_URL, f"revenue-engine:{action.id}"),
            action_type=action.action_type,
        ),
    )
    if not result.delivered:
        return {"error": result.reason or result.status.value, "status": result.status.value}
    return {
        "status": "sent",
        "channel": "email",
        "provider_message_id": result.provider_message_id,
    }


def _nudge(
    action: PendingAction,
    *,
    opp: Opportunity,
    title: str,
    message: str,
    priority: str,
    nudge_type: str,
) -> HumanNudge:
    assigned = action.action_payload.get("assigned_user_id") or opp.assigned_user_id
    return HumanNudge(
        workspace_id=action.workspace_id,
        contact_id=opp.primary_contact_id,
        nudge_type=nudge_type,
        title=title[:255],
        message=message,
        suggested_action="email",
        priority=priority,
        due_date=datetime.now(UTC),
        assigned_to_user_id=assigned if isinstance(assigned, int) else None,
        href=f"/opportunities/{opp.id}",
        dedup_key=f"revenue_engine:{action.id}",
    )


@dataclass(slots=True, frozen=True)
class DealNextStepHandler:
    action_type: str = ACTION_DEAL_NEXT_STEP

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        opp, contact, engine = await _load(db, action)
        if opp is None:
            return {"error": "opportunity_not_found"}
        payload = action.action_payload
        raw_draft = payload.get("draft")
        draft: dict[str, Any] = raw_draft if isinstance(raw_draft, dict) else {}
        subject = str(draft.get("subject") or f"Next steps on {opp.name}")
        body = str(draft.get("body") or "")
        if draft.get("channel") == "email" and contact is not None and contact.email and body:
            result = await _send_email(
                db, action, engine=engine, contact=contact, subject=subject, text=body
            )
        else:
            nudge = _nudge(
                action,
                opp=opp,
                title=f"Deal next step: {opp.name}",
                message=f"{payload.get('action') or 'Follow up'}\n\nSuggested message:\n{body}",
                priority="medium",
                nudge_type="follow_up",
            )
            db.add(nudge)
            await db.flush()
            result = {"status": "task_created", "channel": "task", "nudge_id": str(nudge.id)}
        if "error" not in result:
            opp.updated_at = datetime.now(UTC)
        return result


@dataclass(slots=True, frozen=True)
class SendProposalHandler:
    action_type: str = ACTION_SEND_PROPOSAL

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        opp, contact, engine = await _load(db, action)
        if opp is None:
            return {"error": "opportunity_not_found"}
        if contact is None or not contact.email:
            return {"error": "missing_email_recipient"}
        proposal = action.action_payload.get("proposal")
        if not isinstance(proposal, dict) or not proposal.get("title"):
            return {"error": "invalid_proposal"}
        text, html_body = render_proposal(proposal, currency=opp.currency, engine=engine)
        result = await _send_email(
            db,
            action,
            engine=engine,
            contact=contact,
            subject=str(proposal["title"])[:200],
            text=text,
            html_body=html_body,
        )
        if "error" in result:
            return result
        record_event(
            db,
            workspace_id=action.workspace_id,
            event_type=RevenueEventType.PROPOSAL_SENT,
            opportunity_id=opp.id,
            contact_id=contact.id,
            pending_action_id=action.id,
            amount=proposal.get("price")
            if isinstance(proposal.get("price"), int | float)
            else None,
            payload={
                "title": proposal["title"],
                "provider_message_id": result.get("provider_message_id"),
            },
        )
        opp.updated_at = datetime.now(UTC)
        await db.flush()
        return result


@dataclass(slots=True, frozen=True)
class EscalationHandler:
    action_type: str = ACTION_ESCALATION

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        opp, _contact, _engine = await _load(db, action)
        if opp is None:
            return {"error": "opportunity_not_found"}
        payload = action.action_payload
        nudge = _nudge(
            action,
            opp=opp,
            title=f"Escalated deal: {opp.name}",
            message=(
                f"{payload.get('reason') or 'Deal needs attention'}: {payload.get('detail') or ''}"
            ),
            priority="high",
            nudge_type="deal_milestone",
        )
        db.add(nudge)
        await db.flush()
        return {"status": "escalated", "nudge_id": str(nudge.id)}


def render_proposal(
    proposal: dict[str, Any], *, currency: str, engine: RevenueEngineSettings
) -> tuple[str, str]:
    """Plain-text + HTML renderings of a proposal dict."""
    lines = [str(proposal.get("title") or ""), "", str(proposal.get("summary") or "")]
    parts = [
        f"<h2>{html.escape(str(proposal.get('title') or ''))}</h2>",
        f"<p>{html.escape(str(proposal.get('summary') or ''))}</p>",
    ]
    for section in proposal.get("sections") or []:
        if not isinstance(section, dict):
            continue
        heading, body = str(section.get("heading") or ""), str(section.get("body") or "")
        lines += ["", heading, body]
        parts.append(f"<h3>{html.escape(heading)}</h3>{_text_to_html(body)}")
    price = proposal.get("price")
    if isinstance(price, int | float):
        lines += ["", f"Investment: {currency} {price:,.2f}"]
        parts.append(f"<p><strong>Investment:</strong> {currency} {price:,.2f}</p>")
    if proposal.get("terms"):
        lines += ["", "Terms", str(proposal["terms"])]
        parts.append(f"<h3>Terms</h3>{_text_to_html(str(proposal['terms']))}")
    footer = " · ".join(x for x in (engine.company_name, engine.physical_address) if x)
    if footer:
        lines += ["", footer]
        parts.append(f"<p style='color:#666;font-size:12px'>{html.escape(footer)}</p>")
    return "\n".join(lines).strip(), "".join(parts)


HANDLERS: tuple[Any, ...] = (DealNextStepHandler(), SendProposalHandler(), EscalationHandler())
