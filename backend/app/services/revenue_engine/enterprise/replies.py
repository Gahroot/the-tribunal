"""Inbound replies to enterprise first-touch emails.

Routing mirrors the revenue engine's ``tokens`` mechanism: first touches set
``Reply-To: <local>+ea-<stakeholder_id_hex>@<domain>`` (plus-addressing on the
enterprise ``sender.reply_to`` inbox). The Resend ``email.received`` webhook
runs :func:`app.services.revenue_engine.replies.ingest_inbound_email`, which
calls :func:`match_reply` — the token first, else a unique stakeholder-linked
prospect for the sender email hash — so a reply is never dropped because the
token was stripped. On a match the shared ``reply_received`` event is stored
with ``payload.ea_account_id``/``ea_stakeholder_id``, the prospect is marked
replied (which by itself stops every further send to the account: see
``outreach._account_stopped``), and queued first touches for the whole account
are expired.

The reply worker then calls :func:`process_enterprise_reply` instead of the
SMB auto-reply planner: it classifies with the shared ``classify_reply``,
applies opt-out/bounce suppression, records ``ea_positive_reply`` only for an
``interested`` classification, and always parks an escalation
``PendingAction`` so a human answers every enterprise reply.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.enterprise_acquisition import (
    AccountStatus,
    EnterpriseAccount,
    EnterpriseStakeholder,
)
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.services.revenue_engine.enterprise.events import EAEvent, record

_TOKEN_RE = re.compile(r"\+ea-([0-9a-f]{32})@", re.IGNORECASE)
POSITIVE_CLASSIFICATIONS = frozenset({"interested"})
_OPEN_STATUSES = (AccountStatus.ENGAGED.value, AccountStatus.WON.value, AccountStatus.LOST.value)


def build_reply_to(reply_to: str | None, stakeholder_id: uuid.UUID) -> str | None:
    """Plus-address ``reply_to`` with the stakeholder token (None if unset)."""
    if not reply_to or "@" not in reply_to:
        return None
    local, domain = reply_to.rsplit("@", 1)
    return f"{local.split('+', 1)[0]}+ea-{stakeholder_id.hex}@{domain}"


def parse_reply_token(addresses: list[str] | str | None) -> uuid.UUID | None:
    if not addresses:
        return None
    for address in [addresses] if isinstance(addresses, str) else addresses:
        match = _TOKEN_RE.search(address or "")
        if match:
            return uuid.UUID(hex=match.group(1))
    return None


@dataclass
class EnterpriseReplyMatch:
    prospect: LeadProspect
    stakeholder: EnterpriseStakeholder
    matched_by: str  # "ea_token" | "ea_email_hash"


async def match_prospect_by_email(
    db: AsyncSession, email: str
) -> tuple[LeadProspect, EnterpriseStakeholder] | None:
    """The unique stakeholder-linked prospect for ``email`` (any workspace), else None."""
    rows = (
        await db.execute(
            select(LeadProspect, EnterpriseStakeholder)
            .join(EnterpriseStakeholder, EnterpriseStakeholder.prospect_id == LeadProspect.id)
            .where(LeadProspect.email_hash == hash_value(email))
            .order_by(EnterpriseStakeholder.created_at)
        )
    ).all()
    if len({p.id for p, _ in rows}) != 1:
        return None
    prospect, stakeholder = rows[0]
    return prospect, stakeholder


async def match_bounced_prospect(
    db: AsyncSession, provider_message_id: str | None, recipients: list[str]
) -> LeadProspect | None:
    """Enterprise recipient of a bounce/complaint: by sent message id, else unique email."""
    from app.services.revenue_engine.replies import bare_email

    if provider_message_id:
        prospect_id = (
            await db.execute(
                select(RevenueEngineEvent.prospect_id)
                .where(
                    RevenueEngineEvent.event_type == EAEvent.EMAIL_SENT.value,
                    RevenueEngineEvent.payload["provider_message_id"].astext == provider_message_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if prospect_id is not None:
            return await db.get(LeadProspect, prospect_id)
    for address in recipients:
        email = bare_email(address)
        found = await match_prospect_by_email(db, email) if email else None
        if found is not None:
            return found[0]
    return None


async def match_reply(
    db: AsyncSession, *, to: list[str], sender: str | None
) -> EnterpriseReplyMatch | None:
    stakeholder_id = parse_reply_token(to)
    if stakeholder_id is not None:
        stakeholder = await db.get(EnterpriseStakeholder, stakeholder_id)
        if stakeholder is not None and stakeholder.prospect_id is not None:
            prospect = await db.get(LeadProspect, stakeholder.prospect_id)
            if prospect is not None and prospect.workspace_id == stakeholder.workspace_id:
                return EnterpriseReplyMatch(prospect, stakeholder, "ea_token")
    if not sender:
        return None
    found = await match_prospect_by_email(db, sender)
    if found is None:
        return None
    return EnterpriseReplyMatch(found[0], found[1], "ea_email_hash")


def reply_payload(match: EnterpriseReplyMatch) -> dict[str, Any]:
    return {
        "ea_account_id": str(match.stakeholder.account_id),
        "ea_stakeholder_id": str(match.stakeholder.id),
    }


async def stop_account_outreach(
    db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID, *, reason: str
) -> int:
    """Expire every queued (not yet approved) first touch for the account."""
    from app.services.revenue_engine.enterprise.outreach import ACTION_SEND_FIRST_TOUCH

    rows = (
        (
            await db.execute(
                select(PendingAction).where(
                    PendingAction.workspace_id == workspace_id,
                    PendingAction.action_type == ACTION_SEND_FIRST_TOUCH,
                    PendingAction.status == "pending",
                    PendingAction.action_payload["account_id"].astext == str(account_id),
                )
            )
        )
        .scalars()
        .all()
    )
    for action in rows:
        action.status = "expired"
        action.rejection_reason = reason
    return len(rows)


async def process_enterprise_reply(
    db: AsyncSession, event: RevenueEngineEvent, prospect: LeadProspect, *, engine: Any
) -> Any:
    """Classify an enterprise reply, suppress opt-outs, record positives, escalate. Commits."""
    from app.services.revenue_engine.approvals import park_or_run
    from app.services.revenue_engine.config import ACTION_ESCALATION
    from app.services.revenue_engine.events import record_event
    from app.services.revenue_engine.replies import (
        EXCERPT_CHARS,
        ProcessOutcome,
        classify_reply,
    )
    from app.services.revenue_engine.suppression import suppress_email

    payload = dict(event.payload or {})
    account_id = uuid.UUID(str(payload["ea_account_id"]))
    stakeholder_id = payload.get("ea_stakeholder_id")
    account = await db.get(EnterpriseAccount, account_id)
    text = str(payload.get("text") or "")
    result, model = await classify_reply(
        text,
        payload.get("subject"),
        prospect_context={"title": prospect.title, "company": prospect.company_name},
    )
    cls = result.classification
    now = datetime.now(UTC)
    record_event(
        db,
        workspace_id=event.workspace_id,
        event_type=RevenueEventType.REPLY_CLASSIFIED,
        prospect_id=prospect.id,
        cost_cents=engine.llm_call_cost_cents if model != "heuristic" else 0,
        payload={
            "reply_event_id": str(event.id),
            "classification": cls,
            "confidence": result.confidence,
            "model": model,
            "ea_account_id": str(account_id),
        },
    )
    if cls in ("bounce", "unsubscribe", "not_interested") and prospect.email:
        await suppress_email(
            db,
            prospect.workspace_id,
            prospect.email,
            reason="bounce" if cls == "bounce" else "reply_opt_out",
            source="enterprise_reply",
        )
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = f"reply_{cls}"
    positive = cls in POSITIVE_CLASSIFICATIONS
    if positive:
        record(
            db,
            workspace_id=event.workspace_id,
            event=EAEvent.POSITIVE_REPLY,
            account_id=account_id,
            prospect_id=prospect.id,
            payload={
                "reply_event_id": str(event.id),
                "stakeholder_id": stakeholder_id,
                "confidence": result.confidence,
                "source": "classified_reply",
            },
            occurred_at=event.occurred_at,
        )
        if account is not None and account.status not in _OPEN_STATUSES:
            account.status = AccountStatus.ENGAGED.value
    await stop_account_outreach(db, event.workspace_id, account_id, reason="account_replied")
    payload.update(
        {
            "processed": True,
            "classification": cls,
            "confidence": result.confidence,
            "model": model,
            "planned_action": "escalate_enterprise",
            "suggested_action": "Human reply to enterprise prospect",
            "ea_positive": positive,
            "processed_at": now.isoformat(),
        }
    )
    event.payload = payload
    await db.flush()
    name = prospect.full_name or prospect.email or "prospect"
    company = account.name if account else prospect.company_name or "account"
    _decision, action, _ = await park_or_run(
        db,
        workspace_id=event.workspace_id,
        engine=engine,
        action_type=ACTION_ESCALATION,  # always human-approved
        action_payload={
            "prospect_id": str(prospect.id),
            "reply_event_id": str(event.id),
            "reason": "enterprise_reply",
            "classification": cls,
            "account_id": str(account_id),
            "stakeholder_id": stakeholder_id,
            "excerpt": text[:EXCERPT_CHARS],
        },
        description=f"Enterprise demo reply from {name} at {company} ({cls})"[:500],
        context={
            "prospect_id": str(prospect.id),
            "reply_event_id": str(event.id),
            "classification": cls,
            "account_id": str(account_id),
        },
        urgency="high" if positive or result.high_stakes else "normal",
    )
    refreshed = await db.get(RevenueEngineEvent, event.id)
    if refreshed is not None:
        refreshed.payload = {**(refreshed.payload or {}), "pending_action_id": str(action.id)}
    await db.commit()
    return ProcessOutcome(
        event_id=event.id,
        classification=cls,
        confidence=result.confidence,
        planned_action="escalate_enterprise",
        pending_action_id=action.id,
    )
