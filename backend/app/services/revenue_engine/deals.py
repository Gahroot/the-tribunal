"""Stage 5 — deal progression for revenue-engine opportunities.

Scope: opportunities with ``source == "revenue_engine"`` plus any opportunity
referenced by a ``revenue_engine_events`` row. Per deal we compute health
(reusing :func:`deal_coach_service.assess_risk`), detect stalls (no activity
for ``engine.stall_after_days`` or stuck in a stage too long), recommend and
park a drafted next step, escalate high-value / at-risk late-stage deals,
draft proposals (always human-approved), and record won/lost transitions in
the funnel ledger exactly once.

All side effects go through :func:`approvals.park_or_run`. Functions flush;
``park_or_run`` commits, so callers should commit at the end as well.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.appointment import Appointment
from app.models.contact import Contact
from app.models.conversation import Conversation, Message
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect
from app.models.opportunity import Opportunity
from app.models.outbound_mission import OutboundMission
from app.models.pending_action import PendingAction
from app.models.pipeline import PipelineStage
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.services.opportunities.deal_coach_service import assess_risk
from app.services.revenue_engine.approvals import park_or_run
from app.services.revenue_engine.config import (
    ACTION_DEAL_NEXT_STEP,
    ACTION_ESCALATION,
    ACTION_SEND_PROPOSAL,
    RevenueEngineSettings,
)
from app.services.revenue_engine.events import record_event

logger = structlog.get_logger()

ENGINE_SOURCE = "revenue_engine"
_LLM_MODEL = "gpt-4o-mini"
# A deal sitting in one stage longer than this multiple of stall_after_days is stalled.
STAGE_AGE_MULTIPLIER = 3
# Probability at/above which a deal counts as late-stage for escalation.
LATE_STAGE_PROBABILITY = 50
# Engine bookkeeping events that are not "activity" on the deal.
_NON_ACTIVITY_EVENTS = (
    RevenueEventType.DEAL_STALLED.value,
    RevenueEventType.NEXT_ACTION_RECOMMENDED.value,
    RevenueEventType.ESCALATED.value,
    RevenueEventType.PROPOSAL_DRAFTED.value,
    RevenueEventType.OPTIMIZED.value,
)
_OPEN_ACTION_STATUSES = ("pending", "approved")


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DealState:
    opportunity: Opportunity
    contact: Contact | None
    prospect: LeadProspect | None
    stage_name: str | None
    last_activity_at: datetime | None
    days_since_activity: int | None
    days_in_stage: int | None
    health: str
    risk_score: int
    top_risk: str
    stalled: bool
    stall_reason: str | None
    stall_anchor: datetime | None


@dataclass(slots=True)
class NextActionDraft:
    action: str
    channel: Literal["email", "task"]
    subject: str
    body: str
    rationale: str
    generated_by: str = "heuristic"


class _NextActionOutput(BaseModel):
    action: str = Field(min_length=1, max_length=200)
    rationale: str = Field(min_length=1, max_length=600)
    subject: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=2000)


class _ProposalSection(BaseModel):
    heading: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=3000)


class _ProposalOutput(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=1500)
    sections: list[_ProposalSection] = Field(min_length=1, max_length=8)
    terms: str = Field(min_length=1, max_length=1500)


# ---------------------------------------------------------------------------
# Scope + lookups
# ---------------------------------------------------------------------------


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def engine_opportunity_filter(workspace_id: uuid.UUID) -> Any:
    """SQL predicate selecting the workspace's engine-owned opportunities."""
    linked = select(RevenueEngineEvent.opportunity_id).where(
        RevenueEngineEvent.workspace_id == workspace_id,
        RevenueEngineEvent.opportunity_id.is_not(None),
    )
    return (Opportunity.workspace_id == workspace_id) & or_(
        Opportunity.source == ENGINE_SOURCE, Opportunity.id.in_(linked)
    )


async def list_engine_opportunities(
    db: AsyncSession, workspace_id: uuid.UUID, *, open_only: bool = False
) -> list[Opportunity]:
    stmt = select(Opportunity).where(engine_opportunity_filter(workspace_id))
    if open_only:
        stmt = stmt.where(Opportunity.status == "open", Opportunity.is_active.is_(True))
    stmt = stmt.order_by(Opportunity.created_at.desc())
    return list((await db.execute(stmt)).scalars().all())


async def get_engine_opportunity(
    db: AsyncSession, workspace_id: uuid.UUID, opportunity_id: uuid.UUID
) -> Opportunity | None:
    stmt = select(Opportunity).where(
        Opportunity.id == opportunity_id, engine_opportunity_filter(workspace_id)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _contact(db: AsyncSession, opp: Opportunity) -> Contact | None:
    if opp.primary_contact_id is None:
        return None
    contact = await db.get(Contact, opp.primary_contact_id)
    if contact is None or contact.workspace_id != opp.workspace_id:
        return None
    return contact


async def _prospect(db: AsyncSession, opp: Opportunity) -> LeadProspect | None:
    if opp.primary_contact_id is None:
        return None
    stmt = (
        select(LeadProspect)
        .where(
            LeadProspect.workspace_id == opp.workspace_id,
            LeadProspect.contact_id == opp.primary_contact_id,
        )
        .order_by(LeadProspect.updated_at.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _last_activity_at(db: AsyncSession, opp: Opportunity) -> datetime | None:
    """Latest of opportunity update, messages, appointments and engine events."""
    candidates: list[datetime | None] = [_aware(opp.updated_at), _aware(opp.created_at)]
    if opp.primary_contact_id is not None:
        msg = await db.execute(
            select(func.max(Message.created_at))
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.workspace_id == opp.workspace_id,
                Conversation.contact_id == opp.primary_contact_id,
            )
        )
        candidates.append(_aware(msg.scalar_one_or_none()))
        appt = await db.execute(
            select(func.max(Appointment.created_at)).where(
                Appointment.workspace_id == opp.workspace_id,
                Appointment.contact_id == opp.primary_contact_id,
            )
        )
        candidates.append(_aware(appt.scalar_one_or_none()))
    ev = await db.execute(
        select(func.max(RevenueEngineEvent.occurred_at)).where(
            RevenueEngineEvent.workspace_id == opp.workspace_id,
            RevenueEngineEvent.opportunity_id == opp.id,
            RevenueEngineEvent.event_type.not_in(_NON_ACTIVITY_EVENTS),
        )
    )
    candidates.append(_aware(ev.scalar_one_or_none()))
    present = [c for c in candidates if c is not None]
    return max(present) if present else None


async def _latest_event(
    db: AsyncSession, opp: Opportunity, event_type: RevenueEventType
) -> RevenueEngineEvent | None:
    stmt = (
        select(RevenueEngineEvent)
        .where(
            RevenueEngineEvent.workspace_id == opp.workspace_id,
            RevenueEngineEvent.opportunity_id == opp.id,
            RevenueEngineEvent.event_type == event_type.value,
        )
        .order_by(RevenueEngineEvent.occurred_at.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _has_event_since(
    db: AsyncSession, opp: Opportunity, event_type: RevenueEventType, since: datetime | None
) -> bool:
    stmt = select(RevenueEngineEvent.id).where(
        RevenueEngineEvent.workspace_id == opp.workspace_id,
        RevenueEngineEvent.opportunity_id == opp.id,
        RevenueEngineEvent.event_type == event_type.value,
    )
    if since is not None:
        stmt = stmt.where(RevenueEngineEvent.occurred_at >= since)
    return (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None


async def _open_action(
    db: AsyncSession, opp: Opportunity, action_type: str
) -> PendingAction | None:
    stmt = (
        select(PendingAction)
        .where(
            PendingAction.workspace_id == opp.workspace_id,
            PendingAction.action_type == action_type,
            PendingAction.status.in_(_OPEN_ACTION_STATUSES),
            PendingAction.action_payload["opportunity_id"].astext == str(opp.id),
        )
        .order_by(PendingAction.created_at.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Health + stall
# ---------------------------------------------------------------------------


async def evaluate_deal(
    db: AsyncSession,
    opp: Opportunity,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> DealState:
    now = now or datetime.now(UTC)
    contact = await _contact(db, opp)
    prospect = await _prospect(db, opp)
    stage_name: str | None = None
    if opp.stage_id is not None:
        stage = await db.get(PipelineStage, opp.stage_id)
        stage_name = stage.name if stage else None

    last_activity = await _last_activity_at(db, opp)
    days_since = max(0, (now - last_activity).days) if last_activity else None
    stage_since = _aware(opp.stage_changed_at) or _aware(opp.created_at)
    days_in_stage = max(0, (now - stage_since).days) if stage_since else None
    overdue = bool(opp.expected_close_date and opp.expected_close_date < now.date())
    risk = assess_risk(
        days_since_last_contact=days_since,
        days_in_stage=days_in_stage,
        engagement_score=int(contact.engagement_score or 0) if contact else 0,
        lead_score=int(contact.lead_score or 0) if contact else 0,
        last_sentiment=None,
        awaiting_reply=False,
        objections=[],
        expected_close_overdue=overdue,
    )

    stalled = False
    reason: str | None = None
    anchor: datetime | None = None
    if opp.status == "open":
        if days_since is not None and days_since >= engine.stall_after_days:
            stalled, anchor = True, last_activity
            reason = f"No activity for {days_since} days"
        elif (
            days_in_stage is not None
            and days_in_stage >= engine.stall_after_days * STAGE_AGE_MULTIPLIER
        ):
            stalled, anchor = True, stage_since
            reason = f"{days_in_stage} days in stage {stage_name or ''}".strip()

    health: str = risk.health
    if opp.status in ("won", "lost", "abandoned"):
        health = opp.status
    elif stalled:
        health = "stalled"
    return DealState(
        opportunity=opp,
        contact=contact,
        prospect=prospect,
        stage_name=stage_name,
        last_activity_at=last_activity,
        days_since_activity=days_since,
        days_in_stage=days_in_stage,
        health=health,
        risk_score=risk.risk_score,
        top_risk=reason or risk.top_risk,
        stalled=stalled,
        stall_reason=reason,
        stall_anchor=anchor,
    )


# ---------------------------------------------------------------------------
# Next action
# ---------------------------------------------------------------------------


def _first_name(state: DealState) -> str:
    if state.contact and state.contact.first_name:
        return state.contact.first_name
    return "there"


def heuristic_next_action(state: DealState) -> NextActionDraft:
    name = _first_name(state)
    deal = state.opportunity.name
    has_email = bool(state.contact and state.contact.email)
    if (state.days_since_activity or 0) >= 14:
        action = "Send a break-up style check-in to re-open the conversation"
        body = (
            f"Hi {name},\n\nI haven't wanted to crowd your inbox, so this is a quick "
            f"check-in on {deal}. If the timing isn't right, just let me know and I'll "
            "close the loop on my side. If it is, would a 20-minute call next week help "
            "us agree on next steps?\n\nBest regards"
        )
    else:
        action = "Send a value-add follow-up proposing a concrete next step"
        body = (
            f"Hi {name},\n\nFollowing up on {deal}. Based on our conversation, the "
            "natural next step is a short working session to confirm scope and timing. "
            "Do you have 20 minutes later this week?\n\nBest regards"
        )
    if not has_email:
        action = f"Partner to reach out personally: {action.lower()}"
    return NextActionDraft(
        action=action,
        channel="email" if has_email else "task",
        subject=f"Next steps on {deal}"[:160],
        body=body,
        rationale=state.stall_reason or state.top_risk,
    )


async def _llm_next_action(state: DealState) -> NextActionDraft | None:
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured
    from app.services.ai.structured_output import generate_structured

    if not is_text_ai_configured():
        return None
    opp = state.opportunity
    payload = {
        "deal": {
            "name": opp.name,
            "amount": float(opp.amount) if opp.amount is not None else None,
            "stage": state.stage_name,
            "probability": opp.probability,
        },
        "contact_first_name": _first_name(state),
        "days_since_activity": state.days_since_activity,
        "days_in_stage": state.days_in_stage,
        "risk": state.top_risk,
        "research": (state.prospect.research if state.prospect else {}) or {},
    }
    out = await generate_structured(
        client=create_openai_client(),
        model=_LLM_MODEL,
        schema=_NextActionOutput,
        system_prompt=(
            "You are a B2B sales coach. Recommend the single best next action to move "
            "a stalled deal forward and draft a short, specific follow-up email "
            "(plain text, under 140 words, no placeholders)."
        ),
        user_prompt=f"Deal context (JSON):\n{json.dumps(payload, default=str)}",
        temperature=0.3,
    )
    has_email = bool(state.contact and state.contact.email)
    return NextActionDraft(
        action=out.action,
        channel="email" if has_email else "task",
        subject=out.subject,
        body=out.body,
        rationale=out.rationale,
        generated_by="llm",
    )


async def draft_next_action(state: DealState) -> NextActionDraft:
    try:
        drafted = await _llm_next_action(state)
    except Exception as exc:  # LLM failure must not block the deal loop
        logger.warning("revenue_deal_next_action_llm_failed", error=str(exc))
        drafted = None
    return drafted or heuristic_next_action(state)


async def recommend_next_action(
    db: AsyncSession,
    state: DealState,
    engine: RevenueEngineSettings,
) -> tuple[str, PendingAction]:
    """Draft + park a next step (reuses an already-open one for the deal)."""
    opp = state.opportunity
    existing = await _open_action(db, opp, ACTION_DEAL_NEXT_STEP)
    if existing is not None:
        return "pending", existing
    draft = await draft_next_action(state)
    amount = float(opp.amount) if opp.amount is not None else None
    payload = {
        "opportunity_id": str(opp.id),
        "action": draft.action,
        "draft": {"channel": draft.channel, "subject": draft.subject, "body": draft.body},
        "contact_id": state.contact.id if state.contact else None,
        "assigned_user_id": opp.assigned_user_id,
    }
    decision, action, _ = await park_or_run(
        db,
        workspace_id=opp.workspace_id,
        engine=engine,
        action_type=ACTION_DEAL_NEXT_STEP,
        action_payload=payload,
        description=f"Next step for {opp.name}: {draft.action}"[:500],
        context={"opportunity_id": str(opp.id), "rationale": draft.rationale},
        deal_amount=amount,
    )
    record_event(
        db,
        workspace_id=opp.workspace_id,
        event_type=RevenueEventType.NEXT_ACTION_RECOMMENDED,
        opportunity_id=opp.id,
        contact_id=opp.primary_contact_id,
        prospect_id=state.prospect.id if state.prospect else None,
        icp_id=state.prospect.icp_id if state.prospect else None,
        pending_action_id=action.id,
        cost_cents=engine.llm_call_cost_cents if draft.generated_by == "llm" else 0,
        payload={
            "action": draft.action,
            "channel": draft.channel,
            "rationale": draft.rationale,
            "decision": decision,
            "generated_by": draft.generated_by,
        },
    )
    await db.flush()
    return decision, action


async def _maybe_escalate(
    db: AsyncSession, state: DealState, engine: RevenueEngineSettings, now: datetime
) -> bool:
    opp = state.opportunity
    amount = float(opp.amount) if opp.amount is not None else 0.0
    high_value = amount >= engine.high_value_deal_threshold and amount > 0
    at_risk = state.health in ("at_risk", "critical", "stalled")
    late = (opp.probability or 0) >= LATE_STAGE_PROBABILITY
    if not ((high_value and at_risk) or (at_risk and late)):
        return False
    since = now - timedelta(days=engine.stall_after_days)
    if await _has_event_since(db, opp, RevenueEventType.ESCALATED, since):
        return False
    if await _open_action(db, opp, ACTION_ESCALATION) is not None:
        return False
    reason = "high-value deal at risk" if high_value else "late-stage deal at risk"
    _, action, _ = await park_or_run(
        db,
        workspace_id=opp.workspace_id,
        engine=engine,
        action_type=ACTION_ESCALATION,
        action_payload={
            "opportunity_id": str(opp.id),
            "reason": reason,
            "detail": state.top_risk,
            "assigned_user_id": opp.assigned_user_id,
            "contact_id": state.contact.id if state.contact else None,
        },
        description=f"Escalation: {opp.name} — {reason} ({state.top_risk})"[:500],
        context={"opportunity_id": str(opp.id)},
        urgency="high",
        deal_amount=amount or None,
    )
    record_event(
        db,
        workspace_id=opp.workspace_id,
        event_type=RevenueEventType.ESCALATED,
        opportunity_id=opp.id,
        contact_id=opp.primary_contact_id,
        pending_action_id=action.id,
        payload={"reason": reason, "detail": state.top_risk, "health": state.health},
    )
    await db.flush()
    return True


async def process_deal(
    db: AsyncSession,
    opp: Opportunity,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> DealState:
    """Evaluate one open deal: record stall once per episode, recommend, escalate."""
    now = now or datetime.now(UTC)
    state = await evaluate_deal(db, opp, engine, now=now)
    if opp.status != "open":
        return state
    if state.stalled and not await _has_event_since(
        db, opp, RevenueEventType.DEAL_STALLED, state.stall_anchor
    ):
        record_event(
            db,
            workspace_id=opp.workspace_id,
            event_type=RevenueEventType.DEAL_STALLED,
            opportunity_id=opp.id,
            contact_id=opp.primary_contact_id,
            prospect_id=state.prospect.id if state.prospect else None,
            icp_id=state.prospect.icp_id if state.prospect else None,
            amount=float(opp.amount) if opp.amount is not None else None,
            payload={
                "reason": state.stall_reason,
                "days_since_activity": state.days_since_activity,
                "days_in_stage": state.days_in_stage,
                "anchor": state.stall_anchor.isoformat() if state.stall_anchor else None,
            },
        )
        await db.flush()
        await recommend_next_action(db, state, engine)
    await _maybe_escalate(db, state, engine, now)
    return state


# ---------------------------------------------------------------------------
# Won / lost
# ---------------------------------------------------------------------------


async def sync_closed_deals(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Record ``deal_won``/``deal_lost`` for closed engine deals not yet recorded."""
    recorded = 0
    stmt = select(Opportunity).where(
        engine_opportunity_filter(workspace_id), Opportunity.status.in_(("won", "lost"))
    )
    for opp in (await db.execute(stmt)).scalars().all():
        event_type = (
            RevenueEventType.DEAL_WON if opp.status == "won" else RevenueEventType.DEAL_LOST
        )
        if await _has_event_since(db, opp, event_type, None):
            continue
        prospect = await _prospect(db, opp)
        record_event(
            db,
            workspace_id=workspace_id,
            event_type=event_type,
            opportunity_id=opp.id,
            contact_id=opp.primary_contact_id,
            prospect_id=prospect.id if prospect else None,
            icp_id=prospect.icp_id if prospect else None,
            amount=float(opp.amount) if opp.amount is not None else None,
            payload={"lost_reason": opp.lost_reason} if opp.status == "lost" else {},
        )
        recorded += 1
    await db.flush()
    return recorded


async def process_workspace_deals(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    closed = await sync_closed_deals(db, workspace_id)
    stalled = 0
    opps = await list_engine_opportunities(db, workspace_id, open_only=True)
    for opp in opps:
        state = await process_deal(db, opp, engine, now=now)
        stalled += int(state.stalled)
    return {"closed_recorded": closed, "open": len(opps), "stalled": stalled}


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------


async def _offer_context(
    db: AsyncSession, prospect: LeadProspect | None
) -> tuple[Any | None, IdealCustomerProfile | None]:
    from app.models.offer import Offer

    icp: IdealCustomerProfile | None = None
    mission_id = prospect.mission_id if prospect else None
    if prospect and prospect.icp_id:
        icp = await db.get(IdealCustomerProfile, prospect.icp_id)
        mission_id = mission_id or (icp.mission_id if icp else None)
    offer = None
    if mission_id is not None:
        mission = await db.get(OutboundMission, mission_id)
        if mission is not None and mission.offer_id is not None:
            offer = await db.get(Offer, mission.offer_id)
    return offer, icp


def _qualification(prospect: LeadProspect | None) -> dict[str, Any]:
    if prospect is None:
        return {}
    prov = prospect.provenance or {}
    qual = prov.get("qualification")
    return qual if isinstance(qual, dict) else {}


def heuristic_proposal(
    opp: Opportunity,
    *,
    contact: Contact | None,
    prospect: LeadProspect | None,
    offer: Any | None,
    icp: IdealCustomerProfile | None,
) -> dict[str, Any]:
    research = (prospect.research if prospect else {}) or {}
    company = (
        (contact.company_name if contact else None)
        or (prospect.company_name if prospect else None)
        or "your firm"
    )
    offer_name = getattr(offer, "name", None) or opp.name
    value_prop = (icp.value_proposition if icp else None) or getattr(offer, "description", None)
    needs = [n for n in research.get("business_needs") or [] if isinstance(n, str)]
    pains = [p for p in research.get("pain_hypotheses") or [] if isinstance(p, str)]
    qual = _qualification(prospect)
    sections = [
        {
            "heading": "Where you are today",
            "body": research.get("summary")
            or f"{company} is evaluating how to move faster on {opp.name}.",
        },
        {
            "heading": "What we heard",
            "body": "\n".join(f"- {x}" for x in (needs + pains)[:5])
            or "- Priorities discussed in our recent conversations.",
        },
        {
            "heading": "Proposed solution",
            "body": f"{offer_name}: {value_prop}" if value_prop else str(offer_name),
        },
        {
            "heading": "Next steps",
            "body": "1. Confirm scope and timeline.\n2. Sign the agreement.\n3. Kick-off within "
            "one week of signature.",
        },
    ]
    if qual:
        sections.insert(
            2,
            {
                "heading": "Fit",
                "body": "\n".join(f"- {k}: {v}" for k, v in list(qual.items())[:6]),
            },
        )
    return {
        "title": f"Proposal for {company}: {offer_name}"[:200],
        "summary": (
            f"A proposal for {company} covering {offer_name}"
            + (f", focused on {needs[0].rstrip('.').lower()}" if needs else "")
            + "."
        ),
        "sections": sections,
        "price": _proposal_price(opp, offer),
        "terms": getattr(offer, "terms", None)
        or "Valid for 30 days. 50% due at signature, balance on delivery.",
    }


def _proposal_price(opp: Opportunity, offer: Any | None) -> float | None:
    if opp.amount is not None:
        return float(opp.amount)
    price = getattr(offer, "offer_price", None) or getattr(offer, "regular_price", None)
    return float(price) if price is not None else None


async def _llm_proposal(
    opp: Opportunity,
    *,
    contact: Contact | None,
    prospect: LeadProspect | None,
    offer: Any | None,
    icp: IdealCustomerProfile | None,
) -> dict[str, Any] | None:
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured
    from app.services.ai.structured_output import generate_structured

    if not is_text_ai_configured():
        return None
    context = {
        "deal": {"name": opp.name, "description": opp.description, "currency": opp.currency},
        "company": (contact.company_name if contact else None)
        or (prospect.company_name if prospect else None),
        "contact_title": prospect.title if prospect else None,
        "research": (prospect.research if prospect else {}) or {},
        "qualification": _qualification(prospect),
        "offer": {
            "name": getattr(offer, "name", None),
            "description": getattr(offer, "description", None),
            "terms": getattr(offer, "terms", None),
        },
        "value_proposition": icp.value_proposition if icp else None,
    }
    out = await generate_structured(
        client=create_openai_client(),
        model=_LLM_MODEL,
        schema=_ProposalOutput,
        system_prompt=(
            "You write concise, specific B2B sales proposals. Use only facts in the "
            "context; never invent prices, clients or guarantees."
        ),
        user_prompt=f"Proposal context (JSON):\n{json.dumps(context, default=str)}",
        temperature=0.3,
    )
    data = out.model_dump()
    data["price"] = _proposal_price(opp, offer)
    return data


async def draft_proposal(
    db: AsyncSession,
    opportunity: Opportunity,
    engine: RevenueEngineSettings,
) -> tuple[PendingAction, dict[str, Any]]:
    """Build a proposal and park it for approval (proposals are always gated)."""
    contact = await _contact(db, opportunity)
    prospect = await _prospect(db, opportunity)
    offer, icp = await _offer_context(db, prospect)
    proposal: dict[str, Any] | None = None
    generated_by = "heuristic"
    try:
        proposal = await _llm_proposal(
            opportunity, contact=contact, prospect=prospect, offer=offer, icp=icp
        )
        generated_by = "llm" if proposal else generated_by
    except Exception as exc:
        logger.warning("revenue_proposal_llm_failed", error=str(exc))
    if proposal is None:
        proposal = heuristic_proposal(
            opportunity, contact=contact, prospect=prospect, offer=offer, icp=icp
        )
    amount = float(opportunity.amount) if opportunity.amount is not None else None
    _, action, _ = await park_or_run(
        db,
        workspace_id=opportunity.workspace_id,
        engine=engine,
        action_type=ACTION_SEND_PROPOSAL,
        action_payload={
            "opportunity_id": str(opportunity.id),
            "proposal": proposal,
            "contact_id": contact.id if contact else None,
        },
        description=f"Send proposal: {proposal['title']}"[:500],
        context={"opportunity_id": str(opportunity.id), "generated_by": generated_by},
        deal_amount=amount,
    )
    record_event(
        db,
        workspace_id=opportunity.workspace_id,
        event_type=RevenueEventType.PROPOSAL_DRAFTED,
        opportunity_id=opportunity.id,
        contact_id=opportunity.primary_contact_id,
        prospect_id=prospect.id if prospect else None,
        icp_id=prospect.icp_id if prospect else None,
        pending_action_id=action.id,
        amount=proposal.get("price"),
        cost_cents=engine.llm_call_cost_cents if generated_by == "llm" else 0,
        payload={"title": proposal["title"], "generated_by": generated_by},
    )
    await db.flush()
    return action, proposal


# ---------------------------------------------------------------------------
# API item
# ---------------------------------------------------------------------------


async def deal_item(
    db: AsyncSession, state: DealState, *, now: datetime | None = None
) -> dict[str, Any]:
    opp = state.opportunity
    rec = await _latest_event(db, opp, RevenueEventType.NEXT_ACTION_RECOMMENDED)
    proposal_status = "none"
    if await _latest_event(db, opp, RevenueEventType.PROPOSAL_SENT) is not None:
        proposal_status = "sent"
    else:
        drafted = await _latest_event(db, opp, RevenueEventType.PROPOSAL_DRAFTED)
        if drafted is not None:
            proposal_status = "drafted"
            if drafted.pending_action_id is not None:
                pa = await db.get(PendingAction, drafted.pending_action_id)
                if pa is not None and pa.status in _OPEN_ACTION_STATUSES:
                    proposal_status = "pending_approval"
    last_event = await db.execute(
        select(func.max(RevenueEngineEvent.occurred_at)).where(
            RevenueEngineEvent.workspace_id == opp.workspace_id,
            RevenueEngineEvent.opportunity_id == opp.id,
        )
    )
    company = (state.contact.company_name if state.contact else None) or (
        state.prospect.company_name if state.prospect else None
    )
    return {
        "opportunity_id": opp.id,
        "name": opp.name,
        "contact_name": state.contact.full_name if state.contact else None,
        "company_name": company,
        "amount": float(opp.amount) if opp.amount is not None else None,
        "currency": opp.currency,
        "stage_name": state.stage_name,
        "status": opp.status,
        "probability": opp.probability,
        "health": state.health,
        "days_since_activity": state.days_since_activity,
        "stalled": state.stalled,
        "next_action": (rec.payload or {}).get("action") if rec else None,
        "next_action_pending_action_id": rec.pending_action_id if rec else None,
        "proposal_status": proposal_status,
        "last_event_at": last_event.scalar_one_or_none(),
    }
