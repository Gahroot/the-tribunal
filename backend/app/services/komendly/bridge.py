"""Komendly voice bridge domain logic.

Kly (Komendly's cold-email worker) posts leads; Tribunal gates them (opt-out,
duplicate, daily cap, Telnyx line type), queues accepted ones on the Komendly
voice campaign, and records every decision and call outcome as a
``KomendlyBridgeEvent`` that Kly reads back by cursor.

Compliance: cold AI-voice calls only ever go to fixed lines. Any lookup error
or non-landline type rejects the lead; there is no fallback that allows a call.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import hash_phone
from app.models.campaign import (
    Campaign,
    CampaignContact,
    CampaignContactStatus,
    CampaignStatus,
    CampaignType,
)
from app.models.contact import Contact
from app.models.komendly_bridge import KomendlyBridgeEvent, KomendlyBridgeLead
from app.models.opt_out import GlobalOptOut
from app.models.tag import ContactTag, Tag

logger = structlog.get_logger()

CAMPAIGN_NAME = "Komendly free-ads outreach"
AGENT_NAME = "Ava | Komendly"
LEGACY_AGENT_NAMES = ("Komendly Gift Line",)
CONTACT_TAG = "komendly-outbound"
MAX_KOMENDLY_CALL_ATTEMPTS = 2
CALL_WINDOW_START = time(9)
CALL_WINDOW_END = time(17)
LANDLINE_TYPES = frozenset({"fixed line", "landline"})
GIFT_OUTCOMES = (
    "gift_yes",
    "info_requested",
    "not_interested",
    "callback_requested",
    "opt_out",
    "human_handoff",
)
# Transient rejections are re-evaluated on re-post; final ones are remembered.
TRANSIENT_REASONS = frozenset({"voice_disabled", "daily_cap", "lookup_failed"})
DNC_CONTACT_STATUSES = frozenset({"dnc", "do_not_call", "do_not_contact", "opted_out"})
_US_E164 = re.compile(r"^\+1[2-9]\d{9}$")
TELNYX_LOOKUP_URL = "https://api.telnyx.com/v2/number_lookup/{phone}"


class LineTypeLookupError(Exception):
    """Telnyx Number Lookup failed; the lead must be rejected."""


@dataclass(frozen=True)
class LeadInput:
    external_id: str
    business_name: str
    phone: str
    email: str | None
    website: str | None
    niche: str | None
    city: str | None
    timezone: str | None
    gift_url: str | None
    reason: str  # "cold" | "callback_requested"


@dataclass(frozen=True)
class LeadDecision:
    external_id: str
    accepted: bool
    reason: str


# ── Settings helpers ────────────────────────────────────────────────


def komendly_workspace_id() -> uuid.UUID | None:
    """Configured Komendly workspace, or None when unset/invalid."""
    try:
        return uuid.UUID(settings.komendly_workspace_id) if settings.komendly_workspace_id else None
    except ValueError:
        return None


def is_komendly_workspace(workspace_id: uuid.UUID | None) -> bool:
    ws = komendly_workspace_id()
    return ws is not None and workspace_id == ws


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    phone = re.sub(r"[\s().-]", "", raw)
    if phone.isdigit() and len(phone) == 10:
        phone = "+1" + phone
    elif phone.isdigit() and len(phone) == 11 and phone.startswith("1"):
        phone = "+" + phone
    return phone if _US_E164.match(phone) else None


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "America/New_York")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/New_York")


def next_contact_window(now: datetime, tz_name: str | None) -> datetime | None:
    """None when ``now`` is inside the contact-local weekday 9-17 window,
    otherwise the next window start (UTC)."""
    tz = _tz(tz_name)
    local = now.astimezone(tz)
    if local.weekday() < 5 and CALL_WINDOW_START <= local.time() < CALL_WINDOW_END:
        return None
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        start = datetime.combine(day, CALL_WINDOW_START, tzinfo=tz)
        if start > local:
            return start.astimezone(UTC)
    raise ValueError("no weekday call window within a week")  # pragma: no cover


# ── Telnyx Number Lookup ────────────────────────────────────────────


def line_type_from_lookup(payload: dict[str, Any]) -> str | None:
    """Extract the line type from a Telnyx ``number_lookup?type=carrier`` body.

    Prefers a landline value from either ``carrier.type`` or
    ``portability.line_type``; otherwise returns whatever non-empty type exists.
    """
    data = payload.get("data") or {}
    carrier = data.get("carrier") or {}
    portability = data.get("portability") or {}
    values = [
        str(v).strip().lower()
        for v in (carrier.get("type"), portability.get("line_type"))
        if isinstance(v, str) and v.strip()
    ]
    for value in values:
        if value in LANDLINE_TYPES:
            return value
    if not values:
        return None
    # Keep the carrier for VoIP so business-VoIP policy can be decided (and cached).
    name = carrier.get("name") or portability.get("spid_carrier_name") or ""
    if values[0] == "voip" and isinstance(name, str) and name.strip():
        return f"voip:{name.strip().lower()}"[:40]
    return values[0]


async def lookup_line_type(phone: str) -> str:
    """Return the lowercased line type, or raise ``LineTypeLookupError``."""
    if not settings.telnyx_api_key:
        raise LineTypeLookupError("telnyx_api_key not configured")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                TELNYX_LOOKUP_URL.format(phone=phone),
                params={"type": "carrier"},
                headers={"Authorization": f"Bearer {settings.telnyx_api_key}"},
            )
        response.raise_for_status()
        line_type = line_type_from_lookup(response.json())
    except (httpx.HTTPError, ValueError) as exc:
        raise LineTypeLookupError(type(exc).__name__) from exc
    if not line_type:
        raise LineTypeLookupError("no line type in lookup response")
    return line_type


def is_landline(line_type: str | None) -> bool:
    return (line_type or "").strip().lower() in LANDLINE_TYPES


def is_business_voip(line_type: str | None) -> bool:
    """VoIP whose carrier is a known business phone provider (allow-list, substring)."""
    value = (line_type or "").strip().lower()
    if not value.startswith("voip:"):
        return False
    carrier = value.removeprefix("voip:")
    allowed = [c.strip().lower() for c in settings.komendly_business_voip_carriers.split(",")]
    return any(c and c in carrier for c in allowed)


def is_cold_callable(line_type: str | None) -> bool:
    """Cold-call policy: landlines; business VoIP only when explicitly enabled."""
    if is_landline(line_type):
        return True
    return settings.komendly_allow_business_voip and is_business_voip(line_type)


# ── Persistence helpers (small so tests can stub them) ──────────────


async def add_event(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    external_id: str,
    event_type: str,
    *,
    email: str | None = None,
    detail: str | None = None,
    call_id: str | None = None,
    campaign_id: uuid.UUID | None = None,
    delivery: str | None = None,
    sms_phone: str | None = None,
) -> KomendlyBridgeEvent:
    event = KomendlyBridgeEvent(
        workspace_id=workspace_id,
        external_id=external_id,
        type=event_type,
        email=email,
        detail=detail,
        call_id=call_id,
        delivery=delivery,
        sms_phone=sms_phone,
        sms_phone_hash=hash_phone(sms_phone) if sms_phone else None,
        campaign_id=campaign_id,
        created_at=datetime.now(UTC),
    )
    db.add(event)
    return event


async def get_lead(db: AsyncSession, external_id: str) -> KomendlyBridgeLead | None:
    result = await db.execute(
        select(KomendlyBridgeLead).where(KomendlyBridgeLead.external_id == external_id)
    )
    return result.scalar_one_or_none()


async def get_lead_for_campaign_contact(
    db: AsyncSession, campaign_contact_id: uuid.UUID
) -> KomendlyBridgeLead | None:
    result = await db.execute(
        select(KomendlyBridgeLead).where(
            KomendlyBridgeLead.campaign_contact_id == campaign_contact_id
        )
    )
    return result.scalars().first()


async def is_phone_opted_out(db: AsyncSession, workspace_id: uuid.UUID, phone: str) -> bool:
    opt_out = await db.execute(
        select(GlobalOptOut.id).where(
            GlobalOptOut.workspace_id == workspace_id, GlobalOptOut.phone_number == phone
        )
    )
    if opt_out.first() is not None:
        return True
    dnc = await db.execute(
        select(Contact.id).where(
            Contact.workspace_id == workspace_id,
            Contact.phone_hash == hash_phone(phone),
            func.lower(Contact.status).in_(DNC_CONTACT_STATUSES),
        )
    )
    return dnc.first() is not None


async def has_other_accepted_lead(db: AsyncSession, phone_hash: str, external_id: str) -> bool:
    result = await db.execute(
        select(KomendlyBridgeLead.id).where(
            KomendlyBridgeLead.phone_hash == phone_hash,
            KomendlyBridgeLead.accepted.is_(True),
            KomendlyBridgeLead.external_id != external_id,
        )
    )
    return result.first() is not None


async def cached_line_type(
    db: AsyncSession, workspace_id: uuid.UUID, phone_hash: str
) -> str | None:
    """Line type already looked up for this number (lead cache, then contact)."""
    result = await db.execute(
        select(KomendlyBridgeLead.line_type)
        .where(
            KomendlyBridgeLead.phone_hash == phone_hash, KomendlyBridgeLead.line_type.is_not(None)
        )
        .limit(1)
    )
    line_type = result.scalar_one_or_none()
    if line_type:
        return str(line_type)
    contact_result = await db.execute(
        select(Contact.business_intel).where(
            Contact.workspace_id == workspace_id, Contact.phone_hash == phone_hash
        )
    )
    for intel in contact_result.scalars():
        cached = ((intel or {}).get("komendly") or {}).get("line_type")
        if cached:
            return str(cached)
    return None


async def calls_placed_today(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Komendly calls started since midnight UTC (from the durable event log)."""
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    result = await db.execute(
        select(func.count(KomendlyBridgeEvent.id)).where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.type == "call_started",
            KomendlyBridgeEvent.created_at >= midnight,
        )
    )
    return int(result.scalar() or 0)


async def resolve_campaign(db: AsyncSession, workspace_id: uuid.UUID) -> Campaign | None:
    """``KOMENDLY_CAMPAIGN_ID`` if set (must be in the workspace), else by name."""
    query = select(Campaign).where(
        Campaign.workspace_id == workspace_id,
        Campaign.campaign_type == CampaignType.VOICE_SMS_FALLBACK,
    )
    if settings.komendly_campaign_id:
        try:
            campaign_id = uuid.UUID(settings.komendly_campaign_id)
        except ValueError:
            return None
        query = query.where(Campaign.id == campaign_id)
    else:
        query = query.where(Campaign.name == CAMPAIGN_NAME).order_by(Campaign.created_at)
    result = await db.execute(query.limit(1))
    return result.scalar_one_or_none()


def campaign_defaults() -> dict[str, Any]:
    """Komendly campaign shape shared by the bridge and komendly_setup.py.

    Campaign sending hours are campaign-timezone only, so the campaign window
    is the union of US mainland 9-17 (09:00-20:00 Eastern) and the Komendly
    worker hook enforces 9-17 weekdays in each contact's own timezone.
    """
    return {
        "name": CAMPAIGN_NAME,
        "campaign_type": CampaignType.VOICE_SMS_FALLBACK,
        "timezone": "America/New_York",
        "sending_hours_start": time(9),
        "sending_hours_end": time(20),
        "sending_days": [0, 1, 2, 3, 4],
        "sms_fallback_enabled": False,
        "sms_fallback_use_ai": False,
        "max_follow_ups": 0,
        "follow_up_enabled": False,
        # Worker ticks every 10s with <=5 dials; the Komendly hook enforces the
        # hourly/daily/concurrency caps, so this only bounds bursts.
        "calls_per_minute": 5,
        "max_call_duration_seconds": 150,
        "enable_machine_detection": False,  # basic AMD hangs up on humans
    }


async def get_or_create_campaign(
    db: AsyncSession, workspace_id: uuid.UUID, *, from_phone_number: str = ""
) -> Campaign:
    campaign = await resolve_campaign(db, workspace_id)
    if campaign is not None:
        return campaign
    # Created as DRAFT: an operator (or komendly_setup.py) assigns agent/number.
    campaign = Campaign(
        workspace_id=workspace_id,
        status=CampaignStatus.DRAFT,
        from_phone_number=from_phone_number,
        **campaign_defaults(),
    )
    db.add(campaign)
    await db.flush()
    return campaign


async def _ensure_tag(db: AsyncSession, workspace_id: uuid.UUID, contact: Contact) -> None:
    tag = (
        await db.execute(
            select(Tag).where(Tag.workspace_id == workspace_id, Tag.name == CONTACT_TAG)
        )
    ).scalar_one_or_none()
    if tag is None:
        tag = Tag(workspace_id=workspace_id, name=CONTACT_TAG)
        db.add(tag)
        await db.flush()
    linked = await db.execute(
        select(ContactTag.id).where(
            ContactTag.contact_id == contact.id, ContactTag.tag_id == tag.id
        )
    )
    if linked.first() is None:
        db.add(ContactTag(contact_id=contact.id, tag_id=tag.id))


def _contact_notes(lead: LeadInput) -> str:
    parts = [f"Business: {lead.business_name}"]
    parts.append(
        f"Email on file: {lead.email}"
        if lead.email
        else "Email on file: none (ask for the best email)"
    )
    parts.append(
        "Free ad designs: ALREADY MADE"
        if lead.gift_url
        else "Free ad designs: NOT MADE YET (offer to make them)"
    )
    if lead.website:
        parts.append(f"Website: {lead.website}")
    if lead.niche:
        parts.append(f"Niche: {lead.niche}")
    if lead.city:
        parts.append(f"City: {lead.city}")
    return ". ".join(parts)


async def queue_lead(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    lead: LeadInput,
    phone: str,
    line_type: str | None,
) -> tuple[int, uuid.UUID]:
    """Upsert the contact and enrol it as pending on the Komendly campaign."""
    campaign = await get_or_create_campaign(db, workspace_id)
    phone_hash = hash_phone(phone)
    contact = (
        (
            await db.execute(
                select(Contact).where(
                    Contact.workspace_id == workspace_id, Contact.phone_hash == phone_hash
                )
            )
        )
        .scalars()
        .first()
    )
    if contact is None:
        contact = Contact(
            workspace_id=workspace_id,
            first_name=lead.business_name[:100] or "Business",
            phone_number=phone,
            source="komendly",
        )
        db.add(contact)
    contact.company_name = lead.business_name[:255]
    if lead.email:
        contact.email = lead.email
    if lead.website:
        contact.website_url = lead.website[:500]
    contact.notes = _contact_notes(lead)
    intel = dict(contact.business_intel or {})
    intel["komendly"] = {
        "external_id": lead.external_id,
        "gift_url": lead.gift_url,
        "email": lead.email,
        "timezone": lead.timezone,
        "line_type": line_type,
        "reason": lead.reason,
    }
    contact.business_intel = intel
    await db.flush()
    await _ensure_tag(db, workspace_id, contact)

    entry = (
        await db.execute(
            select(CampaignContact).where(
                CampaignContact.campaign_id == campaign.id,
                CampaignContact.contact_id == contact.id,
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        entry = CampaignContact(campaign_id=campaign.id, contact_id=contact.id)
        db.add(entry)
        campaign.total_contacts += 1
    entry.status = CampaignContactStatus.PENDING
    entry.priority = 10 if lead.reason == "callback_requested" else 0
    # The worker marks a drained campaign COMPLETED; new Kly leads reopen it.
    # A PAUSED/CANCELED campaign stays as the operator left it (manual stop).
    if campaign.status == CampaignStatus.COMPLETED:
        campaign.status = CampaignStatus.RUNNING
        campaign.completed_at = None
    # Per-contact local window at queue time (campaign hours are campaign-tz only).
    entry.next_follow_up_at = next_contact_window(datetime.now(UTC), lead.timezone) or datetime.now(
        UTC
    )
    await db.flush()
    return contact.id, entry.id


# ── Lead gating ─────────────────────────────────────────────────────


async def _evaluate(  # noqa: PLR0911 - one return per contract gate
    db: AsyncSession, workspace_id: uuid.UUID, lead: LeadInput
) -> tuple[str | None, str | None, str | None]:
    """Return (reject_reason | None, normalized phone, line type)."""
    if not settings.komendly_voice_enabled:
        return "voice_disabled", None, None
    phone = normalize_phone(lead.phone)
    if phone is None:
        return "invalid_phone", None, None
    if await is_phone_opted_out(db, workspace_id, phone):
        return "opted_out", phone, None
    phone_hash = hash_phone(phone)
    if await has_other_accepted_lead(db, phone_hash, lead.external_id):
        return "duplicate_phone", phone, None
    if await calls_placed_today(db, workspace_id) >= settings.komendly_daily_call_cap:
        return "daily_cap", phone, None
    line_type = await cached_line_type(db, workspace_id, phone_hash)
    if line_type is None:
        try:
            line_type = await lookup_line_type(phone)
        except LineTypeLookupError as exc:
            logger.warning("komendly_line_lookup_failed", error=str(exc))
            return ("lookup_failed" if lead.reason == "cold" else None), phone, None
    if lead.reason == "cold" and not is_cold_callable(line_type):
        return "not_landline", phone, line_type
    return None, phone, line_type


async def process_lead(db: AsyncSession, workspace_id: uuid.UUID, lead: LeadInput) -> LeadDecision:
    existing = await get_lead(db, lead.external_id)
    if existing is not None:
        return LeadDecision(lead.external_id, existing.accepted, existing.reason)

    reject, phone, line_type = await _evaluate(db, workspace_id, lead)
    phone_hash = hash_phone(phone) if phone else None
    if reject is not None:
        await add_event(db, workspace_id, lead.external_id, "rejected", detail=reject)
        if reject not in TRANSIENT_REASONS:
            db.add(
                KomendlyBridgeLead(
                    workspace_id=workspace_id,
                    external_id=lead.external_id,
                    phone_hash=phone_hash,
                    accepted=False,
                    reason=reject,
                    line_type=line_type,
                )
            )
        await db.commit()
        return LeadDecision(lead.external_id, False, reject)

    assert phone is not None and phone_hash is not None
    contact_id, entry_id = await queue_lead(db, workspace_id, lead, phone, line_type)
    db.add(
        KomendlyBridgeLead(
            workspace_id=workspace_id,
            external_id=lead.external_id,
            phone_hash=phone_hash,
            accepted=True,
            reason="accepted",
            line_type=line_type,
            contact_id=contact_id,
            campaign_contact_id=entry_id,
        )
    )
    campaign = await resolve_campaign(db, workspace_id)
    await add_event(
        db,
        workspace_id,
        lead.external_id,
        "accepted",
        email=lead.email,
        detail=line_type,
        campaign_id=campaign.id if campaign else None,
    )
    await db.commit()
    return LeadDecision(lead.external_id, True, "accepted")


# ── Events + suppression ────────────────────────────────────────────


async def list_events(
    db: AsyncSession, workspace_id: uuid.UUID, after: int, limit: int
) -> list[KomendlyBridgeEvent]:
    result = await db.execute(
        select(KomendlyBridgeEvent)
        .where(KomendlyBridgeEvent.workspace_id == workspace_id, KomendlyBridgeEvent.id > after)
        .order_by(KomendlyBridgeEvent.id)
        .limit(limit)
    )
    return list(result.scalars().all())


async def add_opt_out(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    phone: str,
    *,
    keyword: str,
    campaign_id: uuid.UUID | None = None,
    channel: str = "voice",
) -> None:
    """Idempotent global opt-out insert (does not commit)."""
    exists = await db.execute(
        select(GlobalOptOut.id).where(
            GlobalOptOut.workspace_id == workspace_id, GlobalOptOut.phone_number == phone
        )
    )
    if exists.first() is not None:
        return
    db.add(
        GlobalOptOut(
            workspace_id=workspace_id,
            phone_number=phone,
            opt_out_keyword=keyword[:50],
            source_campaign_id=campaign_id,
            source_type="komendly_bridge",
            source_channel=channel,
            opted_out_at=datetime.now(UTC),
        )
    )


def stop_entry(entry: CampaignContact, *, opted_out: bool, reason: str) -> None:
    entry.next_follow_up_at = None
    entry.suppressed_reason = reason[:100]
    entry.suppressed_at = datetime.now(UTC)
    if opted_out:
        entry.opted_out = True
        entry.opted_out_at = entry.suppressed_at
        entry.status = CampaignContactStatus.OPTED_OUT
    else:
        entry.status = CampaignContactStatus.COMPLETED


async def suppress(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    phone: str | None,
    external_id: str | None,
    reason: str,
) -> None:
    normalized = normalize_phone(phone)
    if normalized:
        await add_opt_out(db, workspace_id, normalized, keyword=f"komendly:{reason}")
    if external_id:
        lead = await get_lead(db, external_id)
        if lead is not None and lead.campaign_contact_id is not None:
            entry = await db.get(CampaignContact, lead.campaign_contact_id)
            if entry is not None and entry.status in {
                CampaignContactStatus.PENDING,
                CampaignContactStatus.SMS_FALLBACK_SENT,
            }:
                stop_entry(entry, opted_out=normalized is not None, reason=f"komendly:{reason}")
    await db.commit()


# ── Voice worker hook + call outcomes ───────────────────────────────


async def calls_started_since(db: AsyncSession, workspace_id: uuid.UUID, since: datetime) -> int:
    result = await db.execute(
        select(func.count(KomendlyBridgeEvent.id)).where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.type == "call_started",
            KomendlyBridgeEvent.created_at >= since,
        )
    )
    return int(result.scalar() or 0)


async def active_calls(db: AsyncSession, campaign: Campaign) -> int:
    result = await db.execute(
        select(func.count(CampaignContact.id)).where(
            CampaignContact.campaign_id == campaign.id,
            CampaignContact.status == CampaignContactStatus.CALLING,
        )
    )
    return int(result.scalar() or 0)


async def campaign_capacity(db: AsyncSession, campaign: Campaign) -> str | None:
    """Return a block reason (kill switch, breaker, caps) or None when dialing is allowed."""
    if not settings.komendly_voice_enabled:
        return "voice_disabled"
    if await breaker_paused_until(db, campaign.workspace_id) is not None:
        return "circuit_open"
    now = datetime.now(UTC)
    if await calls_started_since(db, campaign.workspace_id, now - timedelta(hours=1)) >= (
        settings.komendly_hourly_call_cap
    ):
        return "hourly_cap"
    if await calls_placed_today(db, campaign.workspace_id) >= settings.komendly_daily_call_cap:
        return "daily_cap"
    if await active_calls(db, campaign) >= settings.komendly_max_concurrent_calls:
        return "max_concurrent"
    return None


async def pick_from_number(db: AsyncSession, workspace_id: uuid.UUID) -> str | None:
    """Least-used healthy voice number in the Komendly workspace under its caps.

    Usage is counted from outbound voice ``messages`` joined to their
    conversation's ``workspace_phone`` (the caller ID used for the dial).
    """
    from app.models.conversation import Conversation, Message
    from app.models.phone_number import PhoneNumber, PhoneNumberHealthStatus

    numbers = (
        (
            await db.execute(
                select(PhoneNumber.phone_number).where(
                    PhoneNumber.workspace_id == workspace_id,
                    PhoneNumber.is_active.is_(True),
                    PhoneNumber.voice_enabled.is_(True),
                    PhoneNumber.health_status == PhoneNumberHealthStatus.HEALTHY,
                    PhoneNumber.quarantined_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not numbers:
        return None
    now = datetime.now(UTC)
    hour_ago = now - timedelta(hours=1)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    from sqlalchemy import case

    usage = await db.execute(
        select(
            Conversation.workspace_phone,
            func.count(Message.id),
            func.count(case((Message.created_at >= hour_ago, Message.id))),
        )
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Conversation.workspace_id == workspace_id,
            Conversation.workspace_phone.in_(list(numbers)),
            Message.channel == "voice",
            Message.direction == "outbound",
            Message.created_at >= midnight,
        )
        .group_by(Conversation.workspace_phone)
    )
    counts = {row[0]: (int(row[1]), int(row[2])) for row in usage.all()}
    eligible = [
        (counts.get(n, (0, 0))[0], counts.get(n, (0, 0))[1], n)
        for n in numbers
        if counts.get(n, (0, 0))[0] < settings.komendly_per_number_daily_cap
        and counts.get(n, (0, 0))[1] < settings.komendly_per_number_hourly_cap
    ]
    if not eligible:
        return None
    return min(eligible)[2]


PHONE_REDIAL_GAP = timedelta(hours=20)
CALLBACK_REDIAL_GAP = timedelta(minutes=5)


async def phone_recently_dialed(
    db: AsyncSession, workspace_id: uuid.UUID, phone: str, gap: timedelta = PHONE_REDIAL_GAP
) -> bool:
    """True if any outbound voice call to ``phone`` started in this workspace within the gap."""
    from app.models.conversation import Conversation, Message

    result = await db.execute(
        select(func.count(Message.id))
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.workspace_id == workspace_id,
            Conversation.contact_phone == phone,
            Message.channel == "voice",
            Message.direction == "outbound",
            Message.created_at > datetime.now(UTC) - gap,
        )
    )
    return bool(result.scalar())


async def pre_call_check(
    db: AsyncSession, campaign: Campaign, entry: CampaignContact, contact: Contact
) -> str | None:
    """Per-dial re-check for Komendly campaigns; returns the caller ID or None to skip.

    Re-checks kill switch, breaker, opt-out, attempts, hourly/daily/concurrency
    caps, the contact-local weekday 9-17 window and per-number caps.
    """
    if await campaign_capacity(db, campaign) is not None:
        return None
    phone = contact.phone_number or ""
    if not phone or await is_phone_opted_out(db, campaign.workspace_id, phone):
        stop_entry(entry, opted_out=True, reason="komendly:opted_out")
        return None
    if entry.call_attempts >= MAX_KOMENDLY_CALL_ATTEMPTS:
        stop_entry(entry, opted_out=False, reason="komendly:max_attempts")
        return None
    # Never ring the same person twice at once; cold leads at most once a day.
    # Requested callbacks (priority 10) only need a few minutes' gap.
    gap = CALLBACK_REDIAL_GAP if (getattr(entry, "priority", 0) or 0) >= 10 else PHONE_REDIAL_GAP
    if await phone_recently_dialed(db, campaign.workspace_id, phone, gap):
        entry.next_follow_up_at = datetime.now(UTC) + gap
        return None
    tz_name = ((contact.business_intel or {}).get("komendly") or {}).get("timezone")
    deferred = next_contact_window(datetime.now(UTC), tz_name)
    if deferred is not None:
        entry.next_follow_up_at = deferred
        return None
    return await pick_from_number(db, campaign.workspace_id)


# ── Circuit breaker ─────────────────────────────────────────────────

BREAKER_THRESHOLD = 5
BREAKER_PAUSE = timedelta(minutes=30)
_consecutive_failures: dict[uuid.UUID, int] = {}


async def breaker_paused_until(db: AsyncSession, workspace_id: uuid.UUID) -> datetime | None:
    """Durable: the latest ``paused`` event holds dialing for 30 minutes."""
    result = await db.execute(
        select(func.max(KomendlyBridgeEvent.created_at)).where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.type == "paused",
        )
    )
    last = result.scalar()
    if last is None:
        return None
    until: datetime = last + BREAKER_PAUSE
    return until if until > datetime.now(UTC) else None


def record_call_success(workspace_id: uuid.UUID) -> None:
    _consecutive_failures[workspace_id] = 0


async def record_call_failure(db: AsyncSession, workspace_id: uuid.UUID, reason: str) -> bool:
    """Count a voice-session/dial failure; trip the breaker at the threshold (no commit)."""
    count = _consecutive_failures.get(workspace_id, 0) + 1
    _consecutive_failures[workspace_id] = count
    if count < BREAKER_THRESHOLD:
        return False
    _consecutive_failures[workspace_id] = 0
    logger.error(
        "KOMENDLY_CIRCUIT_BREAKER_TRIPPED",
        workspace_id=str(workspace_id),
        consecutive_failures=count,
        reason=reason,
        paused_minutes=int(BREAKER_PAUSE.total_seconds() // 60),
    )
    await add_event(
        db, workspace_id, "", "paused", detail=f"{count} consecutive failures: {reason}"[:2000]
    )
    return True


async def record_call_event(
    db: AsyncSession,
    campaign: Campaign,
    entry: CampaignContact,
    event_type: str,
    *,
    call_id: str | None = None,
    detail: str | None = None,
) -> None:
    """Emit a call event for a Komendly campaign contact (no commit)."""
    if not is_komendly_workspace(campaign.workspace_id):
        return
    lead = await get_lead_for_campaign_contact(db, entry.id)
    if lead is None:
        return
    await add_event(
        db,
        campaign.workspace_id,
        lead.external_id,
        event_type,
        call_id=call_id,
        detail=detail,
        campaign_id=campaign.id,
    )


def outcome_event_type(call_outcome: str | None, answered: bool) -> str:
    if answered:
        return "completed"
    if call_outcome in {"no_answer", "voicemail", "busy"}:
        return call_outcome
    return "failed"


async def record_gift_interest(
    db: AsyncSession,
    *,
    call_control_id: str,
    outcome: str,
    email: str | None,
    notes: str | None,
    delivery: str | None = None,
    sms_phone: str | None = None,
) -> dict[str, Any]:
    """Execute the ``record_gift_interest`` voice tool for the live call."""
    from app.models.conversation import Message

    if outcome not in GIFT_OUTCOMES:
        return {"success": False, "error": f"outcome must be one of {', '.join(GIFT_OUTCOMES)}"}
    message = (
        await db.execute(select(Message).where(Message.provider_message_id == call_control_id))
    ).scalar_one_or_none()
    if message is None:
        return {"success": False, "error": "No active call found"}
    entry = (
        await db.execute(
            select(CampaignContact).where(CampaignContact.call_message_id == message.id)
        )
    ).scalar_one_or_none()
    campaign = await db.get(Campaign, entry.campaign_id) if entry else None
    if entry is None or campaign is None or not is_komendly_workspace(campaign.workspace_id):
        return {"success": False, "error": "This call is not a Komendly outreach call"}
    lead = await get_lead_for_campaign_contact(db, entry.id)
    if lead is None:
        return {"success": False, "error": "No Komendly lead linked to this call"}

    clean_email = (email or "").strip()[:320] or None
    clean_notes = (notes or "").strip()[:2000] or None
    contact = await db.get(Contact, entry.contact_id)
    wants_link = outcome in {"gift_yes", "info_requested"}
    if clean_email is None and wants_link and contact:
        clean_email = ((contact.business_intel or {}).get("komendly") or {}).get("email")
    clean_delivery = delivery if wants_link and delivery in DELIVERY_CHANNELS else None
    clean_sms = normalize_phone(sms_phone) if wants_link else None
    sms_invalid = wants_link and bool((sms_phone or "").strip()) and clean_sms is None
    if sms_invalid:
        clean_notes = f"{clean_notes + ' | ' if clean_notes else ''}invalid sms_phone"[:2000]
    if clean_sms and contact is not None:
        # The recipient asked for the text: consent for this single number.
        intel = dict(contact.business_intel or {})
        intel["komendly_sms_consent"] = {
            "at": datetime.now(UTC).isoformat(),
            "call_id": call_control_id,
            "phone": clean_sms,
        }
        contact.business_intel = intel
    await add_event(
        db,
        campaign.workspace_id,
        lead.external_id,
        outcome,
        email=clean_email if wants_link else None,
        detail=clean_notes,
        call_id=call_control_id,
        campaign_id=campaign.id,
        delivery=clean_delivery,
        sms_phone=clean_sms,
    )
    if outcome == "opt_out":
        phone = contact.phone_number if contact else None
        if phone:
            await add_opt_out(
                db, campaign.workspace_id, phone, keyword="voice_opt_out", campaign_id=campaign.id
            )
        stop_entry(entry, opted_out=True, reason="komendly:voice_opt_out")
        campaign.contacts_opted_out += 1
    elif outcome in {"gift_yes", "info_requested", "not_interested"}:
        # A decision was reached on a live call: never dial this lead again.
        entry.next_follow_up_at = None
        entry.suppressed_reason = f"komendly:{outcome}"
    await db.commit()
    if sms_invalid:
        return {
            "success": True,
            "recorded": outcome,
            "warning": "sms_phone was not a valid US number; the link will go by email.",
        }
    return {"success": True, "recorded": outcome}


# ── v1.1 text delivery ──────────────────────────────────────────────

DELIVERY_CHANNELS = frozenset({"sms", "email"})
LINK_EVENT_TYPES = ("gift_yes", "info_requested")
MAX_SMS_PER_LEAD = 2
STOP_SUFFIX = " Reply STOP to opt out."


@dataclass(frozen=True)
class SmsResult:
    ok: bool
    reason: str | None = None
    message_id: str | None = None


def sms_body_hash(external_id: str, body: str) -> str:
    return hashlib.sha256(f"{external_id}\n{body}".encode()).hexdigest()


def with_stop_suffix(body: str) -> str:
    return body if "reply stop" in body.lower() else body.rstrip() + STOP_SUFFIX


async def requested_sms_event(
    db: AsyncSession, workspace_id: uuid.UUID, external_id: str, phone: str
) -> KomendlyBridgeEvent | None:
    """The latest gift_yes/info_requested event that recorded ``phone`` for this lead."""
    result = await db.execute(
        select(KomendlyBridgeEvent)
        .where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.external_id == external_id,
            KomendlyBridgeEvent.type.in_(LINK_EVENT_TYPES),
            KomendlyBridgeEvent.sms_phone_hash == hash_phone(phone),
        )
        .order_by(KomendlyBridgeEvent.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def pick_sms_from(
    db: AsyncSession, workspace_id: uuid.UUID, call_id: str | None
) -> str | None:
    """``KOMENDLY_SMS_FROM`` override, else the number that called them if it can
    text, else any active SMS-capable Komendly-workspace number."""
    from app.models.conversation import Conversation, Message
    from app.models.phone_number import PhoneNumber

    if settings.komendly_sms_from:
        return normalize_phone(settings.komendly_sms_from) or settings.komendly_sms_from
    sms_numbers = select(PhoneNumber.phone_number).where(
        PhoneNumber.workspace_id == workspace_id,
        PhoneNumber.is_active.is_(True),
        PhoneNumber.sms_enabled.is_(True),
    )
    if call_id:
        caller = (
            await db.execute(
                select(Conversation.workspace_phone)
                .join(Message, Message.conversation_id == Conversation.id)
                .where(
                    Message.provider_message_id == call_id,
                    Conversation.workspace_id == workspace_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if caller:
            match = await db.execute(sms_numbers.where(PhoneNumber.phone_number == caller))
            if match.scalar_one_or_none():
                return str(caller)
    fallback = await db.execute(sms_numbers.order_by(PhoneNumber.created_at).limit(1))
    number = fallback.scalar_one_or_none()
    return str(number) if number else None


async def telnyx_send(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    to: str,
    from_number: str,
    body: str,
    idempotency_key: uuid.UUID,
) -> str:
    """Send through Tribunal's Telnyx SMS service; returns the message id."""
    from app.services.telephony.telnyx import TelnyxSMSService

    service = TelnyxSMSService(settings.telnyx_api_key)
    try:
        message = await service.send_message(
            to_number=to,
            from_number=from_number,
            body=body,
            db=db,
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
        )
    finally:
        await service.close()
    return str(message.provider_message_id or message.id)


async def send_sms(  # noqa: PLR0911 - one return per contract check
    db: AsyncSession, workspace_id: uuid.UUID, *, external_id: str, to: str, body: str
) -> SmsResult:
    """POST /sms: text the gift link to the number the recipient asked for."""
    if not settings.komendly_sms_enabled:
        return SmsResult(False, "sms_disabled")
    lead = await get_lead(db, external_id)
    phone = normalize_phone(to)
    if lead is None or not lead.accepted or phone is None:
        return SmsResult(False, "not_requested")
    event = await requested_sms_event(db, workspace_id, external_id, phone)
    if event is None:
        return SmsResult(False, "not_requested")
    digest = sms_body_hash(external_id, body)
    sends = list(lead.sms_sends or [])
    for sent in sends:
        if sent.get("hash") == digest:
            return SmsResult(True, message_id=sent.get("message_id"))
    if await is_phone_opted_out(db, workspace_id, phone):
        return SmsResult(False, "opted_out")
    if len(sends) >= MAX_SMS_PER_LEAD:
        return SmsResult(False, "limit")
    from_number = await pick_sms_from(db, workspace_id, event.call_id)
    if not from_number:
        logger.warning("komendly_sms_no_sender", external_id=external_id)
        return SmsResult(False, "send_failed")
    try:
        message_id = await telnyx_send(
            db,
            workspace_id,
            to=phone,
            from_number=from_number,
            body=with_stop_suffix(body),
            idempotency_key=uuid.uuid5(uuid.NAMESPACE_URL, f"komendly-sms:{digest}"),
        )
    except Exception as exc:
        logger.warning("komendly_sms_send_failed", external_id=external_id, error=str(exc))
        return SmsResult(False, "send_failed")
    lead.sms_sends = [
        *sends,
        {"hash": digest, "message_id": message_id, "at": datetime.now(UTC).isoformat()},
    ]
    await db.commit()
    return SmsResult(True, message_id=message_id)


async def handle_inbound_stop(
    db: AsyncSession, workspace_id: uuid.UUID, from_number: str, body: str
) -> int:
    """Inbound STOP to a Komendly number: opt the phone out and emit ``opt_out``
    for every lead that asked for a text at that number. Returns events added.

    No-op (no queries) for every other workspace.
    """
    if not is_komendly_workspace(workspace_id):
        return 0
    from app.services.rate_limiting.opt_out_manager import OptOutManager

    is_stop, keyword = OptOutManager().is_opt_out_keyword(body)
    phone = normalize_phone(from_number)
    if not is_stop or phone is None:
        return 0
    result = await db.execute(
        select(KomendlyBridgeEvent.external_id)
        .where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.type.in_(LINK_EVENT_TYPES),
            KomendlyBridgeEvent.sms_phone_hash == hash_phone(phone),
        )
        .distinct()
    )
    external_ids = [str(e) for e in result.scalars().all() if e]
    if not external_ids:
        return 0
    await add_opt_out(db, workspace_id, phone, keyword=f"sms:{keyword}", channel="sms")
    already = await db.execute(
        select(KomendlyBridgeEvent.external_id).where(
            KomendlyBridgeEvent.workspace_id == workspace_id,
            KomendlyBridgeEvent.type == "opt_out",
            KomendlyBridgeEvent.external_id.in_(external_ids),
        )
    )
    done = set(already.scalars().all())
    added = 0
    for external_id in external_ids:
        if external_id in done:
            continue
        await add_event(db, workspace_id, external_id, "opt_out", detail="sms_stop")
        added += 1
    await db.commit()
    logger.info("komendly_sms_stop", external_ids=len(external_ids), added=added)
    return added
