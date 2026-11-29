"""Stage 2 — prospect research: buying signals + an outreach research brief.

For each engine prospect (has ``icp_id``, status NEW/ENRICHED, not suppressed,
fit at/above the ICP bar, research missing or older than 30 days):

1. Run the existing :class:`SignalAggregator` (failures isolated in a
   savepoint), then the offline Apollo firmographics provider (recent funding,
   headcount growth, new role) so their ``ProspectSignal`` rows are upserted.
2. Fold signal boosts into ``lead_score`` (``fit_score`` is left alone).
3. Build the research brief (shape fixed in DESIGN) with the LLM when OpenAI is
   configured, else a deterministic heuristic built only from stored facts.
4. Record a ``researched`` funnel event (LLM cost attached when used).

Flushes, never commits — callers own the transaction.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_mission import OutboundMission
from app.models.prospect_signal import ProspectSignal, ProspectSignalStatus
from app.models.revenue_engine_event import RevenueEventType
from app.services.revenue_engine.config import RevenueEngineSettings
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.signals.aggregator import SignalAggregator
from app.services.signals.providers.apollo_firmographics import (
    ApolloFirmographicsSignalProvider,
)

logger = structlog.get_logger()

RESEARCH_TTL = timedelta(days=30)
RESEARCHABLE_STATUSES = (ProspectStatus.NEW, ProspectStatus.ENRICHED)
MAX_SIGNAL_BOOST = 25
LLM_MODEL = "gpt-4o-mini"

_SYSTEM_PROMPT = (
    "You are a B2B sales researcher preparing a cold-outreach brief about one prospect. "
    "Use ONLY the facts in the supplied JSON (Apollo data, buying signals, our value "
    "proposition and offer). Never invent funds, deals, numbers, news or people that are "
    "not in the data; when unsure, say so in risk_flags and lower confidence. Keep every "
    "list item to one short sentence."
)


class BuyingSignalOut(BaseModel):
    type: str
    detail: str
    strength: int = Field(ge=0, le=100)


class ResearchBriefOut(BaseModel):
    summary: str
    business_needs: list[str] = Field(default_factory=list, max_length=6)
    buying_signals: list[BuyingSignalOut] = Field(default_factory=list, max_length=8)
    personalization_angles: list[str] = Field(default_factory=list, max_length=6)
    pain_hypotheses: list[str] = Field(default_factory=list, max_length=6)
    recommended_offer_angle: str
    talking_points: list[str] = Field(default_factory=list, max_length=6)
    risk_flags: list[str] = Field(default_factory=list, max_length=6)
    confidence: int = Field(ge=0, le=100)


def _apollo(prospect: LeadProspect) -> dict[str, Any]:
    data = (prospect.provenance or {}).get("apollo") or {}
    return data if isinstance(data, dict) else {}


async def _offer_text(db: AsyncSession, icp: IdealCustomerProfile | None) -> str | None:
    if icp is None or icp.mission_id is None:
        return None
    mission = await db.get(OutboundMission, icp.mission_id)
    if mission is None or mission.offer_id is None:
        return None
    from app.models.offer import Offer

    offer = await db.get(Offer, mission.offer_id)
    if offer is None:
        return None
    parts = [offer.headline or offer.name, offer.subheadline or offer.description]
    return " — ".join(p for p in parts if p) or None


async def _collect_signals(
    db: AsyncSession,
    prospect: LeadProspect,
    aggregator: SignalAggregator | None,
    now: datetime,
) -> list[ProspectSignal]:
    log = logger.bind(component="prospect_research", prospect_id=str(prospect.id))
    base = aggregator if aggregator is not None else SignalAggregator()
    try:
        async with db.begin_nested():
            await base.run(db, prospect)
    except Exception as exc:  # noqa: BLE001 - signals are best-effort
        log.warning("signal_aggregation_failed", error=str(exc))
    try:
        async with db.begin_nested():
            await SignalAggregator(providers=[ApolloFirmographicsSignalProvider(now=now)]).run(
                db, prospect
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("apollo_signal_failed", error=str(exc))
    rows = await db.execute(
        select(ProspectSignal).where(
            ProspectSignal.prospect_id == prospect.id,
            ProspectSignal.status == ProspectSignalStatus.ACTIVE,
        )
    )
    return list(rows.scalars().all())


def _signal_dicts(signals: list[ProspectSignal]) -> list[dict[str, Any]]:
    out = []
    for s in sorted(signals, key=lambda r: -r.strength):
        detail = (s.payload or {}).get("summary") or ""
        if not detail:
            detail = ", ".join(f"{k}: {v}" for k, v in (s.payload or {}).items() if v)[:200]
        out.append(
            {"type": s.signal_type, "detail": detail or s.signal_type, "strength": s.strength}
        )
    return out


def apply_signal_boost(prospect: LeadProspect, signals: list[ProspectSignal]) -> int:
    """Raise ``lead_score`` by a capped signal boost over fit (monotonic)."""
    boost = min(MAX_SIGNAL_BOOST, sum(max(0, s.strength) // 8 for s in signals))
    base = prospect.fit_score if prospect.fit_score is not None else prospect.lead_score or 0
    prospect.lead_score = max(prospect.lead_score or 0, min(100, base + boost))
    return boost


def heuristic_brief(
    prospect: LeadProspect,
    signals: list[dict[str, Any]],
    *,
    value_proposition: str | None,
    offer: str | None,
) -> dict[str, Any]:
    """Deterministic brief from stored facts only (no invention)."""
    apollo = _apollo(prospect)
    org = apollo.get("organization") or {}
    name = prospect.full_name or prospect.first_name or "This prospect"
    company = prospect.company_name or org.get("name") or "their firm"
    title = prospect.title or apollo.get("headline") or "a senior role"
    industry = org.get("industry")
    employees = org.get("estimated_num_employees")
    keywords = [k for k in (org.get("keywords") or []) if isinstance(k, str)][:3]

    summary_bits = [f"{name} is {title} at {company}"]
    if industry:
        summary_bits.append(f"a {industry} firm")
    if employees:
        summary_bits.append(f"with roughly {employees} employees")
    summary = ", ".join(summary_bits) + "."
    if org.get("short_description"):
        summary += f" {str(org['short_description']).strip()}"

    angles: list[str] = []
    for sig in signals:
        angles.append(f"Reference: {sig['detail']}")
    if keywords:
        angles.append(f"Their focus on {', '.join(keywords)}")
    angles.append(f"Their role as {title} at {company}")

    needs = [
        "Consistent, differentiated deal flow and investor relationships",
        "Operational leverage for a lean investment team",
    ]
    if any(s["type"] == "funding" for s in signals):
        needs.insert(0, "Deploying freshly raised capital efficiently")
    if any(s["type"] in ("hiring", "headcount_growth") for s in signals):
        needs.insert(0, "Scaling processes while the team grows")
    if any(s["type"] == "new_role" for s in signals):
        needs.insert(0, "Early wins in a new role")

    pains = [
        f"{company} likely spends partner time on manual sourcing and follow-up",
        "Limited bandwidth to personalise outreach at scale",
    ]
    offer_angle = value_proposition or offer or "Show how we save the team time on sourcing"
    if offer and value_proposition:
        offer_angle = f"{value_proposition} (offer: {offer})"

    risks: list[str] = []
    if apollo.get("email_status") not in (None, "verified"):
        risks.append(f"Email status is {apollo.get('email_status')}")
    if not signals:
        risks.append("No recent buying signals found")
    if not org:
        risks.append("Limited firmographic data")

    confidence = 40 + min(30, 10 * len(signals)) + (10 if org else 0)
    confidence += 10 if prospect.fit_score and prospect.fit_score >= 70 else 0
    talking = [f"Why {company} specifically: {angles[0]}", offer_angle]
    return {
        "summary": summary,
        "business_needs": needs[:4],
        "buying_signals": signals,
        "personalization_angles": angles[:5],
        "pain_hypotheses": pains,
        "recommended_offer_angle": offer_angle,
        "talking_points": talking,
        "risk_flags": risks,
        "confidence": max(0, min(100, confidence)),
    }


async def llm_brief(
    prospect: LeadProspect,
    signals: list[dict[str, Any]],
    *,
    value_proposition: str | None,
    offer: str | None,
) -> dict[str, Any] | None:
    """Structured LLM brief; None when OpenAI isn't configured."""
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured
    from app.services.ai.structured_output import generate_structured

    if not is_text_ai_configured():
        return None
    apollo = _apollo(prospect)
    facts = {
        "prospect": {
            "name": prospect.full_name,
            "title": prospect.title,
            "company": prospect.company_name,
            "location": prospect.location_label,
            "seniority": apollo.get("seniority"),
            "headline": apollo.get("headline"),
            "employment_history": apollo.get("employment_history"),
        },
        "organization": apollo.get("organization") or {},
        "fit_reasons": apollo.get("fit_reasons") or [],
        "buying_signals": signals,
        "our_value_proposition": value_proposition,
        "our_offer": offer,
    }
    output = await generate_structured(
        client=create_openai_client(),
        model=LLM_MODEL,
        schema=ResearchBriefOut,
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=(
            "Write the research brief for this prospect. Facts JSON:\n"
            + json.dumps(facts, default=str)
        ),
        temperature=0.3,
    )
    return output.model_dump(mode="json")


async def research_prospect(
    db: AsyncSession,
    prospect: LeadProspect,
    engine: RevenueEngineSettings,
    *,
    icp: IdealCustomerProfile | None = None,
    aggregator: SignalAggregator | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect signals, write ``prospect.research``, record ``researched``."""
    now = now or datetime.now(UTC)
    if icp is None and prospect.icp_id is not None:
        icp = await db.get(IdealCustomerProfile, prospect.icp_id)
    signal_rows = await _collect_signals(db, prospect, aggregator, now)
    apply_signal_boost(prospect, signal_rows)
    signals = _signal_dicts(signal_rows)
    value_prop = icp.value_proposition if icp else None
    offer = await _offer_text(db, icp)

    brief: dict[str, Any] | None = None
    model = "heuristic"
    try:
        brief = await llm_brief(prospect, signals, value_proposition=value_prop, offer=offer)
        if brief is not None:
            model = LLM_MODEL
    except Exception as exc:  # noqa: BLE001 - fall back to the heuristic
        logger.warning("research_llm_failed", prospect_id=str(prospect.id), error=str(exc))
        brief = None
    if brief is None:
        brief = heuristic_brief(prospect, signals, value_proposition=value_prop, offer=offer)

    brief["model"] = model
    brief["generated_at"] = now.isoformat()
    prospect.research = brief
    prospect.researched_at = now
    record_event(
        db,
        workspace_id=prospect.workspace_id,
        event_type=RevenueEventType.RESEARCHED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        cost_cents=engine.llm_call_cost_cents if model != "heuristic" else 0,
        payload={"model": model, "signals": len(signals), "confidence": brief.get("confidence")},
        occurred_at=now,
    )
    await db.flush()
    return brief


def _due_filter(now: datetime) -> list[Any]:
    return [
        LeadProspect.status.in_(RESEARCHABLE_STATUSES),
        LeadProspect.fit_score >= IdealCustomerProfile.min_fit_score,
        or_(
            LeadProspect.researched_at.is_(None),
            LeadProspect.researched_at < now - RESEARCH_TTL,
        ),
    ]


async def research_due_prospects(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    limit: int = 10,
    now: datetime | None = None,
    aggregator: SignalAggregator | None = None,
) -> int:
    """Research up to ``limit`` due prospects; lock + commit one at a time."""
    now = now or datetime.now(UTC)
    ids = (
        (
            await db.execute(
                select(LeadProspect.id)
                .join(IdealCustomerProfile, IdealCustomerProfile.id == LeadProspect.icp_id)
                .where(LeadProspect.workspace_id == workspace_id, *_due_filter(now))
                .order_by(LeadProspect.fit_score.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    done = 0
    for prospect_id in ids:
        locked = await db.execute(
            select(LeadProspect)
            .join(IdealCustomerProfile, IdealCustomerProfile.id == LeadProspect.icp_id)
            .where(LeadProspect.id == prospect_id, *_due_filter(now))
            .with_for_update(of=LeadProspect, skip_locked=True)
        )
        prospect = locked.scalar_one_or_none()
        if prospect is None:
            continue
        if await is_email_suppressed(db, workspace_id, prospect.email):
            prospect.status = ProspectStatus.SUPPRESSED
            prospect.suppression_reason = "email_suppressed"
        else:
            await research_prospect(db, prospect, engine, aggregator=aggregator, now=now)
            done += 1
        await db.commit()
    return done
