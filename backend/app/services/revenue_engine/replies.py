"""Revenue engine stage 4 — inbound replies, classification, qualification, booking.

Two halves:

* :func:`ingest_inbound_email` runs inside the Resend ``email.received``
  webhook. It is deliberately fast: match the reply to an enrollment (reply
  token) or prospect (sender email hash), persist a ``reply_received`` event
  with ``processed=false``, and immediately stop follow-ups (enrollment +
  prospect -> REPLIED). No LLM work happens here.
* :func:`process_reply_event` runs from the reply worker (or the reprocess
  API). It classifies the reply (LLM via ``generate_structured`` with a
  keyword heuristic fallback), records ``reply_classified`` and plans the next
  step. Every outbound/side effect goes through ``park_or_run``
  (``ACTION_SEND_REPLY`` / ``ACTION_BOOK_MEETING`` / ``ACTION_ESCALATION``).

Quoted-history stripping follows the marker approach used by
trycompai/crm ``apps/api/src/mailbox/message-text.ts`` (``On … wrote:``,
``-----Original Message-----``, ``From:`` header blocks, ``>`` quote lines).
"""

from __future__ import annotations

import html as html_lib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
import structlog
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.contact import Contact
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_document import KnowledgeDocument
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import (
    OutboundSequenceEnrollment,
    SequenceEnrollmentStatus,
)
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.models.workspace import Workspace
from app.services.calendar.booking import AvailabilityResult, BookingResult
from app.services.revenue_engine.approvals import park_or_run
from app.services.revenue_engine.config import (
    ACTION_BOOK_MEETING,
    ACTION_ESCALATION,
    ACTION_SEND_EMAIL,
    ACTION_SEND_REPLY,
    RevenueEngineSettings,
    load_settings,
)
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.suppression import suppress_email
from app.services.revenue_engine.tokens import parse_reply_token

logger = structlog.get_logger()

Classification = Literal[
    "interested",
    "question",
    "not_now",
    "not_interested",
    "unsubscribe",
    "out_of_office",
    "referral",
    "bounce",
    "other",
]
CLASSIFICATIONS: tuple[str, ...] = (
    "interested",
    "question",
    "not_now",
    "not_interested",
    "unsubscribe",
    "out_of_office",
    "referral",
    "bounce",
    "other",
)

MAX_REPLY_CHARS = 4000
EXCERPT_CHARS = 280
LOW_CONFIDENCE = 0.55
OOO_DEFAULT_DAYS = 7
NOT_NOW_DAYS = 60
QUALIFIED_SCORE = 50
RESEND_RECEIVING_URL = "https://api.resend.com/emails/receiving/{email_id}"
_LLM_MODEL = "gpt-4o-mini"

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

_QUOTE_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*On .{0,300}?wrote:\s*$", re.MULTILINE | re.DOTALL),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*_{5,}\s*$", re.MULTILINE),
    re.compile(r"^\s*From:\s.+$", re.MULTILINE),
    re.compile(r"^\s*Begin forwarded message:\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*-{3,}\s*Forwarded message\s*-{3,}\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*Sent from my \w+", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^>", re.MULTILINE),
)
_EMAIL_IN_ANGLE_RE = re.compile(r"<([^<>@\s]+@[^<>\s]+)>")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def html_to_text(value: str) -> str:
    """Very small HTML -> text conversion for reply bodies."""
    text = re.sub(r"<(script|style)[\s\S]*?</\1>", "", value, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|tr|li|h[1-6]|blockquote)>", "\n", text, flags=re.IGNORECASE)
    # Gmail/Outlook wrap quoted history in these; drop them entirely.
    text = re.sub(
        r'<div class="gmail_quote"[\s\S]*$|<blockquote[\s\S]*$', "", text, flags=re.IGNORECASE
    )
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def strip_quoted_history(body: str | None, *, limit: int = MAX_REPLY_CHARS) -> str:
    """Return only the new part of a reply (quoted history removed, capped)."""
    if not body:
        return ""
    text = body.replace("\r\n", "\n")
    cut = len(text)
    for marker in _QUOTE_MARKERS:
        match = marker.search(text)
        if match and match.start() < cut:
            cut = match.start()
    stripped = text[:cut].strip()
    if not stripped:  # whole body was quoted; keep something to classify
        stripped = text.strip()
    return stripped[:limit]


def bare_email(value: str | None) -> str | None:
    """``Name <a@b.com>`` -> ``a@b.com`` (lower-cased)."""
    if not value:
        return None
    match = _EMAIL_IN_ANGLE_RE.search(value)
    candidate = match.group(1) if match else value.strip()
    found = _EMAIL_RE.search(candidate)
    return found.group(0).lower() if found else None


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if v]
    return []


# ---------------------------------------------------------------------------
# Inbound ingestion (webhook path)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class InboundResult:
    status: Literal["recorded", "duplicate", "ignored"]
    reason: str | None = None
    event_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None


async def fetch_received_email(
    db: AsyncSession, workspace_id: uuid.UUID, email_id: str
) -> dict[str, Any] | None:
    """Fetch a received email (text/html/headers) from Resend's Receiving API.

    Uses the workspace's Resend key (platform key fallback). Returns None on
    any failure — the reply is still recorded from webhook metadata.
    """
    from app.services.integration_credentials import (
        IntegrationCredentialError,
        resolve_outbound_credentials,
    )

    try:
        credentials = await resolve_outbound_credentials(db, workspace_id, "resend")
    except IntegrationCredentialError:
        logger.warning("resend_inbound_no_credentials", workspace_id=str(workspace_id))
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                RESEND_RECEIVING_URL.format(email_id=email_id),
                headers={"Authorization": f"Bearer {credentials.api_key}"},
            )
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("resend_inbound_fetch_failed", error_type=type(exc).__name__)
        return None
    return data if isinstance(data, dict) else None


async def _existing_reply_event(db: AsyncSession, email_id: str | None) -> uuid.UUID | None:
    if not email_id:
        return None
    stmt = (
        select(RevenueEngineEvent.id)
        .where(
            RevenueEngineEvent.event_type == RevenueEventType.REPLY_RECEIVED.value,
            RevenueEngineEvent.payload["email_id"].astext == email_id,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def reply_already_recorded(db: AsyncSession, email_id: str | None) -> bool:
    return await _existing_reply_event(db, email_id) is not None


async def _match_recipient(
    db: AsyncSession, *, to: list[str], sender: str | None
) -> tuple[OutboundSequenceEnrollment | None, LeadProspect | None, str]:
    """Token -> enrollment; else sender email hash -> unique engine prospect."""
    enrollment_id = parse_reply_token(to)
    if enrollment_id is not None:
        enrollment = await db.get(OutboundSequenceEnrollment, enrollment_id)
        if enrollment is not None:
            prospect = await db.get(LeadProspect, enrollment.prospect_id)
            if prospect is not None:
                return enrollment, prospect, "token"
    if not sender:
        return None, None, "no_sender"
    rows = (
        (
            await db.execute(
                select(LeadProspect)
                .where(
                    LeadProspect.email_hash == hash_value(sender),
                    LeadProspect.icp_id.is_not(None),
                )
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != 1:
        return None, None, "no_match" if not rows else "ambiguous_sender"
    prospect = rows[0]
    enrollment = await latest_enrollment(db, prospect.id)
    return enrollment, prospect, "email_hash"


async def latest_enrollment(
    db: AsyncSession, prospect_id: uuid.UUID
) -> OutboundSequenceEnrollment | None:
    return (
        await db.execute(
            select(OutboundSequenceEnrollment)
            .where(OutboundSequenceEnrollment.prospect_id == prospect_id)
            .order_by(OutboundSequenceEnrollment.enrolled_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _cancel_pending_followups(
    db: AsyncSession, workspace_id: uuid.UUID, enrollment_id: uuid.UUID
) -> int:
    """Expire queued (not yet approved) outreach sends for this enrollment."""
    rows = (
        (
            await db.execute(
                select(PendingAction).where(
                    PendingAction.workspace_id == workspace_id,
                    PendingAction.action_type == ACTION_SEND_EMAIL,
                    PendingAction.status == "pending",
                    PendingAction.action_payload["enrollment_id"].astext == str(enrollment_id),
                )
            )
        )
        .scalars()
        .all()
    )
    for action in rows:
        action.status = "expired"
        action.rejection_reason = "prospect_replied"
    return len(rows)


def mark_replied(
    prospect: LeadProspect,
    enrollment: OutboundSequenceEnrollment | None,
    *,
    now: datetime,
) -> None:
    """Stop follow-ups: enrollment + prospect -> REPLIED."""
    if enrollment is not None and enrollment.status in (
        SequenceEnrollmentStatus.ACTIVE,
        SequenceEnrollmentStatus.PAUSED,
        SequenceEnrollmentStatus.COMPLETED,
    ):
        enrollment.status = SequenceEnrollmentStatus.REPLIED
        enrollment.next_step_at = None
        enrollment.last_outcome = "replied"
    if prospect.status not in (
        ProspectStatus.SUPPRESSED,
        ProspectStatus.CONVERTED,
        ProspectStatus.QUALIFIED,
    ):
        prospect.status = ProspectStatus.REPLIED
    prospect.reply_count = (prospect.reply_count or 0) + 1
    prospect.last_replied_at = now


async def ingest_inbound_email(
    db: AsyncSession,
    data: dict[str, Any],
    *,
    log: Any = None,
) -> InboundResult:
    """Persist one inbound reply (Resend ``email.received`` ``data``). Flushes."""
    log = log or logger
    email_id = str(data.get("email_id") or data.get("id") or "") or None
    if await reply_already_recorded(db, email_id):
        return InboundResult("duplicate", "already_recorded")

    to = _as_list(data.get("to")) + _as_list(data.get("received_for"))
    sender = bare_email(str(data.get("from") or ""))
    enrollment, prospect, matched_by = await _match_recipient(db, to=to, sender=sender)
    from app.services.revenue_engine.enterprise import replies as ea_replies

    ea_match = await ea_replies.match_reply(db, to=to, sender=sender)
    if ea_match is not None and (prospect is None or ea_match.matched_by == "ea_token"):
        enrollment, prospect, matched_by = None, ea_match.prospect, ea_match.matched_by
    else:
        ea_match = None
    if prospect is None:
        log.info("revenue_reply_unmatched", reason=matched_by, email_id=email_id)
        return InboundResult("ignored", matched_by)

    workspace_id = prospect.workspace_id
    body: dict[str, Any] = {}
    if not (data.get("text") or data.get("html")) and email_id:
        body = await fetch_received_email(db, workspace_id, email_id) or {}
    headers = body.get("headers") if isinstance(body.get("headers"), dict) else {}
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    raw_text = data.get("text") or body.get("text")
    raw_html = data.get("html") or body.get("html")
    text = str(raw_text) if raw_text else (html_to_text(str(raw_html)) if raw_html else "")
    message_id = data.get("message_id") or body.get("message_id")

    now = datetime.now(UTC)
    event = record_event(
        db,
        workspace_id=workspace_id,
        event_type=RevenueEventType.REPLY_RECEIVED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        contact_id=prospect.contact_id,
        sequence_id=enrollment.sequence_id if enrollment else None,
        payload={
            "email_id": email_id,
            "from": sender,
            "to": to,
            "subject": data.get("subject") or body.get("subject"),
            "text": strip_quoted_history(text),
            "message_id": message_id,
            "in_reply_to": headers.get("in-reply-to") or data.get("in_reply_to"),
            "references": headers.get("references"),
            "enrollment_id": str(enrollment.id) if enrollment else None,
            "matched_by": matched_by,
            "processed": False,
            **(ea_replies.reply_payload(ea_match) if ea_match else {}),
        },
        occurred_at=now,
    )
    mark_replied(prospect, enrollment, now=now)
    if enrollment is not None:
        await _cancel_pending_followups(db, workspace_id, enrollment.id)
    if ea_match is not None:
        await ea_replies.stop_account_outreach(
            db, workspace_id, ea_match.stakeholder.account_id, reason="account_replied"
        )
    await db.flush()
    log.info(
        "revenue_reply_recorded",
        workspace_id=str(workspace_id),
        prospect_id=str(prospect.id),
        matched_by=matched_by,
    )
    return InboundResult("recorded", matched_by, event.id, workspace_id)


# ---------------------------------------------------------------------------
# Bounce / complaint suppression (webhook path)
# ---------------------------------------------------------------------------


async def handle_engine_bounce(
    db: AsyncSession,
    *,
    provider_message_id: str | None,
    recipients: list[str],
    reason: Literal["bounce", "complaint"],
) -> LeadProspect | None:
    """Suppress a revenue-engine recipient after a hard bounce / complaint.

    Matches the prospect via the step attempt that carried the Resend message
    id, else via a unique engine prospect for the recipient email hash.
    Returns the prospect when handled (caller commits), else None.
    """
    from app.models.outbound_sequence import OutboundSequenceStepAttempt

    prospect: LeadProspect | None = None
    enrollment: OutboundSequenceEnrollment | None = None
    if provider_message_id:
        attempt = (
            await db.execute(
                select(OutboundSequenceStepAttempt)
                .where(
                    OutboundSequenceStepAttempt.outcome_detail["provider_message_id"].astext
                    == provider_message_id
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if attempt is not None:
            enrollment = await db.get(OutboundSequenceEnrollment, attempt.enrollment_id)
            prospect = await db.get(LeadProspect, attempt.prospect_id)
    if prospect is None:
        for address in recipients:
            email = bare_email(address)
            if not email:
                continue
            rows = (
                (
                    await db.execute(
                        select(LeadProspect)
                        .where(
                            LeadProspect.email_hash == hash_value(email),
                            LeadProspect.icp_id.is_not(None),
                        )
                        .limit(2)
                    )
                )
                .scalars()
                .all()
            )
            if len(rows) == 1:
                prospect = rows[0]
                break
    from app.services.revenue_engine.enterprise.replies import match_bounced_prospect

    prospect = prospect or await match_bounced_prospect(db, provider_message_id, recipients)
    if prospect is None or not prospect.email:
        return None
    if enrollment is None:
        enrollment = await latest_enrollment(db, prospect.id)

    await suppress_email(db, prospect.workspace_id, prospect.email, reason=reason, source="resend")
    already = (
        await db.execute(
            select(RevenueEngineEvent.id)
            .where(
                RevenueEngineEvent.prospect_id == prospect.id,
                RevenueEngineEvent.event_type == RevenueEventType.EMAIL_BOUNCED.value,
                RevenueEngineEvent.payload["reason"].astext == reason,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if already is None:
        record_event(
            db,
            workspace_id=prospect.workspace_id,
            event_type=RevenueEventType.EMAIL_BOUNCED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            sequence_id=enrollment.sequence_id if enrollment else None,
            payload={"reason": reason, "provider_message_id": provider_message_id},
        )
        if reason == "bounce":
            prospect.bounce_count = (prospect.bounce_count or 0) + 1
            prospect.last_failed_at = datetime.now(UTC)
    prospect.status = ProspectStatus.SUPPRESSED
    prospect.suppression_reason = f"email_{reason}"
    if enrollment is not None and enrollment.status in (
        SequenceEnrollmentStatus.ACTIVE,
        SequenceEnrollmentStatus.PAUSED,
    ):
        enrollment.status = (
            SequenceEnrollmentStatus.OPTED_OUT
            if reason == "complaint"
            else SequenceEnrollmentStatus.FAILED
        )
        enrollment.next_step_at = None
        enrollment.cancel_reason = f"email_{reason}"
    if enrollment is not None:
        await _cancel_pending_followups(db, prospect.workspace_id, enrollment.id)
    await db.flush()
    return prospect


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


class Qualification(BaseModel):
    budget: str | None = None
    authority: str | None = None
    need: str | None = None
    timing: str | None = None
    estimated_value: float | None = None


class ReplyClassification(BaseModel):
    classification: Classification
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = ""
    # out_of_office: ISO date the sender returns, if stated.
    return_date: str | None = None
    # interested: the ISO start of the offered slot the sender accepted, if any.
    accepted_slot_iso: str | None = None
    referral_name: str | None = None
    referral_email: str | None = None
    question: str | None = None
    high_stakes: bool = False
    qualification: Qualification = Field(default_factory=Qualification)


_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "bounce",
        (
            "delivery status notification",
            "undeliverable",
            "mail delivery failed",
            "address not found",
            "delivery has failed",
            "mailer-daemon",
        ),
    ),
    (
        "unsubscribe",
        (
            "unsubscribe",
            "remove me",
            "take me off",
            "stop emailing",
            "do not contact",
            "don't contact",
            "opt out",
            "opt-out",
        ),
    ),
    (
        "out_of_office",
        (
            "out of office",
            "out of the office",
            "on vacation",
            "on leave",
            "automatic reply",
            "auto-reply",
            "autoreply",
            "away from the office",
            "limited access to email",
        ),
    ),
    (
        "referral",
        (
            "better person",
            "right person",
            "reach out to",
            "contact my colleague",
            "cc'ing",
            "cc’ing",
            "looping in",
            "handles this",
        ),
    ),
    (
        "not_interested",
        (
            "not interested",
            "no thanks",
            "no thank you",
            "not a fit",
            "we're all set",
            "we are all set",
            "not for us",
            "pass on this",
        ),
    ),
    (
        "not_now",
        (
            "not right now",
            "not now",
            "maybe later",
            "next quarter",
            "next year",
            "circle back",
            "reach out in",
            "check back",
            "bad time",
        ),
    ),
    (
        "interested",
        (
            "interested",
            "let's talk",
            "lets talk",
            "set up a call",
            "schedule a call",
            "book a time",
            "happy to chat",
            "sounds good",
            "works for me",
            "send me times",
            "what times",
            "let's chat",
            "keen to",
            "would love to",
        ),
    ),
)
_HIGH_STAKES = re.compile(
    r"\b(lawyer|attorney|legal action|lawsuit|sue|gdpr|cease and desist|harass|regulator|sec)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_MONTHS = {
    m: i
    for i, m in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}
_MONTH_DATE_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r"|" + "|".join(m[:3] for m in _MONTHS) + r")\.?\s+(\d{1,2})\b",
    re.IGNORECASE,
)


def _return_date(text: str, today: date) -> str | None:
    match = _ISO_DATE_RE.search(text)
    if match:
        return match.group(1)
    for month_name, day in _MONTH_DATE_RE.findall(text):
        key = month_name.lower()
        month = _MONTHS.get(key) or next(v for k, v in _MONTHS.items() if k.startswith(key[:3]))
        try:
            candidate = date(today.year, month, int(day))
        except ValueError:
            continue
        if candidate < today:
            candidate = date(today.year + 1, month, int(day))
        return candidate.isoformat()
    return None


def _slot_matches(text: str, slot: dict[str, Any]) -> bool:
    """Does free text accept this offered slot (weekday/date + hour)?"""
    lowered = text.lower()
    iso = str(slot.get("iso") or "")
    if iso and iso[:16].lower() in lowered:
        return True
    label = str(slot.get("label") or "").lower()
    weekday = label.split(" ", 1)[0] if label else ""
    date_str = str(slot.get("date") or "")
    time_str = str(slot.get("time") or "")
    day_hit = bool(weekday and (weekday in lowered or weekday[:3] in lowered.split())) or bool(
        date_str and date_str in lowered
    )
    if not day_hit or not time_str:
        return False
    try:
        hour, minute = (int(x) for x in time_str.split(":"))
    except ValueError:
        return False
    hour12 = hour % 12 or 12
    suffix = "am" if hour < 12 else "pm"
    patterns = [
        time_str,
        f"{hour12}:{minute:02d}",
        f"{hour12}{suffix}",
        f"{hour12} {suffix}",
        f"{hour12}:{minute:02d}{suffix}",
        f"{hour12}:{minute:02d} {suffix}",
    ]
    return any(re.search(rf"(?<!\d){re.escape(p)}(?!\d)", lowered) for p in patterns)


def accepted_slot(text: str, offered: list[dict[str, Any]]) -> dict[str, Any] | None:
    for slot in offered:
        if _slot_matches(text, slot):
            return slot
    return None


def heuristic_classify(
    text: str,
    subject: str | None = None,
    *,
    offered_slots: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> ReplyClassification:
    """Deterministic keyword classifier (used when OpenAI isn't configured)."""
    haystack = f"{subject or ''}\n{text}".lower()
    today = today or datetime.now(UTC).date()
    high_stakes = bool(_HIGH_STAKES.search(haystack))
    slot = accepted_slot(text, offered_slots or [])
    if slot is not None:
        return ReplyClassification(
            classification="interested",
            confidence=0.8,
            reasoning="accepted an offered time",
            accepted_slot_iso=str(slot.get("iso") or "") or None,
            high_stakes=high_stakes,
        )
    for label, needles in _KEYWORDS:
        if any(n in haystack for n in needles):
            result = ReplyClassification(
                classification=label,  # type: ignore[arg-type]
                confidence=0.7,
                reasoning=f"keyword match: {label}",
                high_stakes=high_stakes,
            )
            if label == "not_interested" and "interested" in haystack:
                result.confidence = 0.75
            if label == "out_of_office":
                result.return_date = _return_date(text, today)
            if label == "referral":
                emails = list(_EMAIL_RE.findall(text))
                result.referral_email = emails[0].lower() if emails else None
            return result
    if "?" in text:
        question = next((s.strip() for s in re.split(r"(?<=\?)", text) if "?" in s), text)
        return ReplyClassification(
            classification="question",
            confidence=0.6,
            reasoning="contains a question",
            question=question[-500:],
            high_stakes=high_stakes,
        )
    return ReplyClassification(
        classification="other", confidence=0.3, reasoning="no signal", high_stakes=high_stakes
    )


_CLASSIFY_SYSTEM = (
    "You classify replies to B2B cold outreach emails. Return one classification: "
    "interested, question, not_now, not_interested, unsubscribe, out_of_office, referral, "
    "bounce, other. Confidence is 0-1. If they accept one of the offered meeting slots, set "
    "accepted_slot_iso to that slot's exact iso value. For out_of_office set return_date "
    "(YYYY-MM-DD) if stated. For referral give referral_name/referral_email. For question, "
    "quote the question. Extract BANT qualification (budget, authority, need, timing, "
    "estimated_value in USD) only from what the thread says. Set high_stakes for legal "
    "threats, regulators, complaints or anything a human must handle."
)


async def classify_reply(
    text: str,
    subject: str | None,
    *,
    offered_slots: list[dict[str, Any]] | None = None,
    prospect_context: dict[str, Any] | None = None,
) -> tuple[ReplyClassification, str]:
    """Classify via LLM when configured, else heuristic. Returns (result, model)."""
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured

    if is_text_ai_configured():
        from app.services.ai.structured_output import generate_structured

        try:
            result = await generate_structured(
                client=create_openai_client(),
                model=_LLM_MODEL,
                schema=ReplyClassification,
                system_prompt=_CLASSIFY_SYSTEM,
                user_prompt=json.dumps(
                    {
                        "subject": subject,
                        "reply": text,
                        "offered_slots": offered_slots or [],
                        "prospect": prospect_context or {},
                    },
                    default=str,
                ),
                temperature=0.0,
            )
            offered_isos = {str(s.get("iso")) for s in offered_slots or []}
            if result.accepted_slot_iso and result.accepted_slot_iso not in offered_isos:
                result.accepted_slot_iso = None
            return result, _LLM_MODEL
        except Exception as exc:  # LLM outage must not stall the reply queue
            logger.warning("reply_classify_llm_failed", error=str(exc))
    return heuristic_classify(text, subject, offered_slots=offered_slots), "heuristic"


# ---------------------------------------------------------------------------
# Qualification
# ---------------------------------------------------------------------------

_SENIOR = {"owner", "founder", "c_suite", "partner", "vp", "head", "director"}


def qualify(prospect: LeadProspect, result: ReplyClassification, text: str) -> dict[str, Any]:
    """Merge BANT from the reply with Apollo seniority into a 0-100 score."""
    apollo = (prospect.provenance or {}).get("apollo") or {}
    seniority = str(apollo.get("seniority") or "").lower()
    q = result.qualification
    lowered = text.lower()
    authority = q.authority or (f"Apollo seniority: {seniority}" if seniority in _SENIOR else None)
    need = q.need or ("expressed interest" if result.classification == "interested" else None)
    timing = q.timing
    if timing is None:
        for needle, label in (
            ("this week", "this week"),
            ("this month", "this month"),
            ("asap", "asap"),
            ("next week", "next week"),
            ("this quarter", "this quarter"),
        ):
            if needle in lowered:
                timing = label
                break
    budget = q.budget or ("mentioned budget" if "budget" in lowered else None)
    score = 0
    score += 25 if authority else 0
    score += 25 if need else 0
    score += 25 if timing else 0
    score += 25 if budget else 0
    if seniority in _SENIOR and not q.authority:
        score = max(score, 50 if need else score)
    return {
        "budget": budget,
        "authority": authority,
        "need": need,
        "timing": timing,
        "estimated_value": q.estimated_value,
        "seniority": seniority or None,
        "score": min(100, score),
        "qualified": score >= QUALIFIED_SCORE,
        "assessed_at": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# Booking offers
# ---------------------------------------------------------------------------


class BookingServiceLike(Protocol):
    async def check_availability(
        self, start_date_str: str, end_date_str: str | None = None, *, max_slots: int = 15
    ) -> AvailabilityResult: ...

    async def book_appointment(
        self,
        date_str: str,
        time_str: str,
        email: str,
        contact_name: str,
        duration_minutes: int = 30,
        metadata: dict[str, Any] | None = None,
        phone_number: str | None = None,
        *,
        pre_validate: bool = False,
    ) -> BookingResult: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class BookingContext:
    service: BookingServiceLike
    event_type_id: int
    timezone: str


async def get_booking_context(
    db: AsyncSession, workspace_id: uuid.UUID, engine: RevenueEngineSettings
) -> BookingContext | None:
    """BookingService for the engine's Cal.com event type, or None if unavailable.

    Tests monkeypatch this to inject a fake service.
    """
    from app.services.ai.message_context_builder import get_workspace_timezone
    from app.services.calendar.booking import BookingService
    from app.services.calendar.calcom_credentials import (
        CalComCredentialError,
        resolve_calcom_credentials,
    )

    raw_id = engine.booking.calcom_event_type_id
    if not raw_id or not str(raw_id).strip().isdigit():
        return None
    try:
        creds = await resolve_calcom_credentials(db, workspace_id)
    except CalComCredentialError:
        return None
    timezone = await get_workspace_timezone(workspace_id, db)
    service = BookingService(creds.api_key, int(raw_id), timezone=timezone)
    return BookingContext(service=service, event_type_id=int(raw_id), timezone=timezone)


def _slot_label(slot_date: str, slot_time: str) -> str:
    try:
        dt = datetime.strptime(f"{slot_date} {slot_time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return f"{slot_date} {slot_time}"
    hour12 = dt.hour % 12 or 12
    return f"{dt:%A} {dt:%b} {dt.day} at {hour12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


async def offer_times(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return ``{"slots": [...], "booking_url": str|None, "timezone": str|None}``."""
    now = now or datetime.now(UTC)
    offer: dict[str, Any] = {
        "slots": [],
        "booking_url": engine.booking.booking_url,
        "timezone": None,
        "offered_at": now.isoformat(),
    }
    ctx = await get_booking_context(db, workspace_id, engine)
    if ctx is None:
        return offer
    try:
        start = (now + timedelta(days=1)).date().isoformat()
        end = (now + timedelta(days=8)).date().isoformat()
        availability = await ctx.service.check_availability(start, end, max_slots=60)
    finally:
        await ctx.service.close()
    offer["timezone"] = ctx.timezone
    if not availability.success:
        return offer
    chosen: list[dict[str, Any]] = []
    seen_days: set[str] = set()
    for slot in availability.slots:
        if not slot.date or not slot.time or slot.date in seen_days:
            continue
        seen_days.add(slot.date)
        chosen.append(
            {
                "date": slot.date,
                "time": slot.time,
                "iso": slot.iso or f"{slot.date}T{slot.time}:00",
                "label": _slot_label(slot.date, slot.time),
            }
        )
        if len(chosen) == 3:
            break
    offer["slots"] = chosen
    return offer


def booking_offer_text(offer: dict[str, Any]) -> str:
    slots = offer.get("slots") or []
    if slots:
        tz = f" ({offer['timezone']})" if offer.get("timezone") else ""
        lines = "\n".join(f"- {s['label']}{tz}" for s in slots)
        tail = (
            f"\n\nIf none of those work, grab any time here: {offer['booking_url']}"
            if offer.get("booking_url")
            else "\n\nIf none of those work, just suggest a time."
        )
        return f"Would any of these work for a quick call?\n{lines}{tail}"
    if offer.get("booking_url"):
        return f"If it's helpful, you can grab a time that suits you here: {offer['booking_url']}"
    return "Would you be open to a short call next week? Let me know a time that suits."


# ---------------------------------------------------------------------------
# Knowledge-grounded answers
# ---------------------------------------------------------------------------


_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_STOP = {
    "the",
    "and",
    "for",
    "you",
    "your",
    "with",
    "that",
    "this",
    "what",
    "how",
    "are",
    "does",
    "can",
    "about",
    "have",
    "will",
    "from",
    "our",
    "they",
    "there",
}


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if w not in _STOP}


async def knowledge_passages(
    db: AsyncSession, workspace_id: uuid.UUID, query: str, *, top_k: int = 3
) -> list[dict[str, str]]:
    """Keyword-ranked knowledge chunks across the workspace's active documents.

    The hybrid :class:`KnowledgeRetrievalService` is agent-scoped and needs
    embeddings; replies are workspace-level, so rank chunk text by token
    overlap (falling back to whole documents when no chunks exist).
    """
    q = _tokens(query)
    if not q:
        return []
    rows = (
        await db.execute(
            select(KnowledgeChunk.content, KnowledgeDocument.title)
            .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
            .where(
                KnowledgeChunk.workspace_id == workspace_id,
                KnowledgeDocument.is_active.is_(True),
            )
            .limit(500)
        )
    ).all()
    candidates = [(str(content), str(title)) for content, title in rows]
    if not candidates:
        docs = (
            await db.execute(
                select(KnowledgeDocument.content, KnowledgeDocument.title)
                .where(
                    KnowledgeDocument.workspace_id == workspace_id,
                    KnowledgeDocument.is_active.is_(True),
                )
                .limit(100)
            )
        ).all()
        candidates = [(str(content)[:2000], str(title)) for content, title in docs]
    scored = []
    for content, title in candidates:
        overlap = len(q & _tokens(content))
        if overlap:
            scored.append((overlap, content, title))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [{"title": t, "content": c[:1200]} for _, c, t in scored[:top_k]]


class _DraftOutput(BaseModel):
    body: str


_ANSWER_SYSTEM = (
    "You write short, warm, plain-text replies to a prospect's question on behalf of a "
    "B2B firm. Answer ONLY from the provided knowledge passages, research and value "
    "proposition; if the answer isn't there, say you'll confirm on a call. 3-6 sentences, "
    "no signature, no placeholders. End by inviting them to book using the booking text "
    "provided verbatim."
)


def _first_name(prospect: LeadProspect) -> str:
    if prospect.first_name:
        return prospect.first_name
    if prospect.full_name:
        return prospect.full_name.split()[0]
    return "there"


async def draft_answer(
    db: AsyncSession,
    *,
    prospect: LeadProspect,
    question: str,
    icp: IdealCustomerProfile | None,
    offer: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Draft a knowledge-grounded answer. Returns (body, grounding metadata)."""
    passages = await knowledge_passages(db, prospect.workspace_id, question)
    research = prospect.research or {}
    value_prop = getattr(icp, "value_proposition", None) if icp else None
    booking = booking_offer_text(offer)
    grounding = {
        "knowledge_titles": [p["title"] for p in passages],
        "used_research": bool(research.get("summary")),
        "value_proposition": bool(value_prop),
    }
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured

    if is_text_ai_configured():
        from app.services.ai.structured_output import generate_structured

        try:
            out = await generate_structured(
                client=create_openai_client(),
                model=_LLM_MODEL,
                schema=_DraftOutput,
                system_prompt=_ANSWER_SYSTEM,
                user_prompt=json.dumps(
                    {
                        "prospect_first_name": _first_name(prospect),
                        "question": question,
                        "knowledge": passages,
                        "research_summary": research.get("summary"),
                        "talking_points": research.get("talking_points", []),
                        "value_proposition": value_prop,
                        "booking_text": booking,
                    },
                    default=str,
                ),
                temperature=0.3,
            )
            grounding["model"] = _LLM_MODEL
            return out.body.strip(), grounding
        except Exception as exc:
            logger.warning("reply_answer_llm_failed", error=str(exc))
    grounding["model"] = "template"
    parts = [f"Hi {_first_name(prospect)},", "", "Thanks for the question."]
    if passages:
        snippet = passages[0]["content"].strip().split("\n\n")[0][:600]
        parts.append(f"Short answer: {snippet}")
    elif value_prop:
        parts.append(f"In short: {value_prop}")
    else:
        parts.append("Happy to walk you through the specifics so you get an exact answer.")
    parts += ["", booking]
    return "\n".join(parts), grounding


# ---------------------------------------------------------------------------
# Processing (worker path)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ProcessOutcome:
    event_id: uuid.UUID
    classification: str
    confidence: float
    planned_action: str
    pending_action_id: uuid.UUID | None = None
    opportunity_id: uuid.UUID | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _reply_subject(subject: str | None) -> str:
    subject = (subject or "").strip() or "Following up"
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _reply_payload(
    event: RevenueEngineEvent,
    prospect: LeadProspect,
    body_text: str,
    *,
    kind: str,
    final_close: bool = False,
) -> dict[str, Any]:
    payload = event.payload or {}
    message_id = payload.get("message_id")
    references = " ".join(x for x in (payload.get("references"), message_id) if x) or None
    return {
        "prospect_id": str(prospect.id),
        "reply_event_id": str(event.id),
        "enrollment_id": payload.get("enrollment_id"),
        "to": payload.get("from") or prospect.email,
        "subject": _reply_subject(payload.get("subject")),
        "body_text": body_text,
        "in_reply_to": message_id,
        "references": references,
        "kind": kind,
        "final_close": final_close,
    }


async def _promote_and_open(
    db: AsyncSession,
    prospect: LeadProspect,
    qualification: dict[str, Any],
    *,
    research: dict[str, Any],
) -> tuple[int | None, uuid.UUID | None]:
    """Promote to Contact (email-only allowed) + open a revenue_engine Opportunity."""
    from app.models.opportunity import Opportunity
    from app.services.outbound.promotion import ProspectPromotionService
    from app.services.revenue_engine.events import has_event

    existing_opp = (
        await db.execute(
            select(RevenueEngineEvent.opportunity_id)
            .where(
                RevenueEngineEvent.prospect_id == prospect.id,
                RevenueEngineEvent.event_type == RevenueEventType.OPPORTUNITY_CREATED.value,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_opp is not None:
        return prospect.contact_id, existing_opp

    company = prospect.company_name or prospect.full_name or "Prospect"
    amount = qualification.get("estimated_value")
    service = ProspectPromotionService(db)
    result = await service.promote(
        prospect,
        create_opportunity=True,
        allow_email_only=True,
        contact_source="revenue_engine",
        default_tags=("revenue-engine",),
        opportunity_source="revenue_engine",
        opportunity_name=f"{company} — revenue engine",
        opportunity_description=(
            str(research.get("summary") or "")
            or f"Qualified via revenue engine reply (score {qualification.get('score')})."
        ),
        opportunity_amount=float(amount) if isinstance(amount, int | float) else None,
    )
    opportunity_id = result.opportunity_id
    contact_id = result.contact_id or prospect.contact_id
    if opportunity_id is None and contact_id is not None:
        # Already-promoted contact: open the engine opportunity directly.
        contact = await db.get(Contact, contact_id)
        if contact is not None:
            opp: Opportunity | None = await service._open_opportunity(  # noqa: SLF001
                prospect,
                contact,
                source="revenue_engine",
                name=f"{company} — revenue engine",
                description=str(research.get("summary") or "Revenue engine opportunity"),
                amount=float(amount) if isinstance(amount, int | float) else None,
            )
            opportunity_id = opp.id if opp else None
    if opportunity_id is not None and not await has_event(
        db, prospect_id=prospect.id, event_type=RevenueEventType.OPPORTUNITY_CREATED
    ):
        record_event(
            db,
            workspace_id=prospect.workspace_id,
            event_type=RevenueEventType.OPPORTUNITY_CREATED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            contact_id=contact_id,
            opportunity_id=opportunity_id,
            amount=float(amount) if isinstance(amount, int | float) else None,
        )
    return contact_id, opportunity_id


async def process_reply_event(  # noqa: PLR0912, PLR0915
    db: AsyncSession,
    event: RevenueEngineEvent,
    *,
    engine: RevenueEngineSettings | None = None,
    force: bool = False,
) -> ProcessOutcome | None:
    """Classify + plan one ``reply_received`` event. Commits."""
    payload = dict(event.payload or {})
    if payload.get("processed") and not force:
        return None
    if event.prospect_id is None:
        return None
    prospect = await db.get(LeadProspect, event.prospect_id)
    if prospect is None:
        return None
    if engine is None:
        workspace = await db.get(Workspace, event.workspace_id)
        engine = load_settings(workspace.settings if workspace else None)
    if payload.get("ea_account_id"):
        from app.services.revenue_engine.enterprise.replies import process_enterprise_reply

        outcome: ProcessOutcome = await process_enterprise_reply(db, event, prospect, engine=engine)
        return outcome
    enrollment: OutboundSequenceEnrollment | None = None
    if payload.get("enrollment_id"):
        enrollment = await db.get(
            OutboundSequenceEnrollment, uuid.UUID(str(payload["enrollment_id"]))
        )
    icp = await db.get(IdealCustomerProfile, prospect.icp_id) if prospect.icp_id else None
    research = dict(prospect.research or {})
    offered = list((research.get("booking_offer") or {}).get("slots") or [])
    text = str(payload.get("text") or "")
    subject = payload.get("subject")

    result, model = await classify_reply(
        text,
        subject,
        offered_slots=offered,
        prospect_context={
            "title": prospect.title,
            "company": prospect.company_name,
            "seniority": ((prospect.provenance or {}).get("apollo") or {}).get("seniority"),
        },
    )
    cls = result.classification
    record_event(
        db,
        workspace_id=event.workspace_id,
        event_type=RevenueEventType.REPLY_CLASSIFIED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        cost_cents=engine.llm_call_cost_cents if model != "heuristic" else 0,
        payload={
            "reply_event_id": str(event.id),
            "classification": cls,
            "confidence": result.confidence,
            "model": model,
        },
    )
    outcome = ProcessOutcome(
        event_id=event.id,
        classification=cls,
        confidence=result.confidence,
        planned_action="none",
    )
    now = datetime.now(UTC)
    name = prospect.full_name or prospect.email or "prospect"
    action_type: str | None = None
    action_payload: dict[str, Any] = {}
    description = ""
    urgency = "normal"

    escalate = result.high_stakes or (
        result.confidence < LOW_CONFIDENCE and cls not in ("bounce", "unsubscribe")
    )
    if escalate or cls == "other":
        action_type = ACTION_ESCALATION
        outcome.planned_action = "escalate"
        urgency = "high" if result.high_stakes else "normal"
        description = f"Review reply from {name} ({cls}, confidence {result.confidence:.2f})"
        action_payload = {
            "prospect_id": str(prospect.id),
            "reply_event_id": str(event.id),
            "reason": "high_stakes" if result.high_stakes else "unclear",
            "classification": cls,
            "excerpt": text[:EXCERPT_CHARS],
        }
    elif cls == "bounce":
        if prospect.email:
            await suppress_email(
                db, prospect.workspace_id, prospect.email, reason="bounce", source="reply"
            )
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = "email_bounce"
        record_event(
            db,
            workspace_id=event.workspace_id,
            event_type=RevenueEventType.EMAIL_BOUNCED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            payload={"reason": "bounce", "source": "reply"},
        )
        outcome.planned_action = "suppress"
    elif cls in ("unsubscribe", "not_interested"):
        if prospect.email:
            await suppress_email(
                db, prospect.workspace_id, prospect.email, reason="reply_opt_out", source="reply"
            )
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = f"reply_{cls}"
        if enrollment is not None:
            enrollment.status = SequenceEnrollmentStatus.OPTED_OUT
            enrollment.next_step_at = None
        record_event(
            db,
            workspace_id=event.workspace_id,
            event_type=(
                RevenueEventType.UNSUBSCRIBED
                if cls == "unsubscribe"
                else RevenueEventType.DISQUALIFIED
            ),
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            payload={"reason": cls, "reply_event_id": str(event.id)},
        )
        if cls == "unsubscribe":
            outcome.planned_action = "suppress"
        else:
            outcome.planned_action = "polite_close"
            action_type = ACTION_SEND_REPLY
            description = f"Polite close to {name}"
            action_payload = _reply_payload(
                event,
                prospect,
                f"Hi {_first_name(prospect)},\n\nUnderstood — thanks for letting me know. "
                "I won't follow up further. Wishing you and the team all the best.",
                kind="polite_close",
                final_close=True,
            )
    elif cls == "out_of_office":
        resume = None
        if result.return_date:
            try:
                resume = datetime.fromisoformat(result.return_date).replace(tzinfo=UTC) + timedelta(
                    days=1
                )
            except ValueError:
                resume = None
        if resume is None or resume <= now:
            resume = now + timedelta(days=OOO_DEFAULT_DAYS)
        if enrollment is not None:
            enrollment.status = SequenceEnrollmentStatus.ACTIVE
            enrollment.next_step_at = resume
            enrollment.last_outcome = "out_of_office"
        if prospect.status == ProspectStatus.REPLIED:
            prospect.status = ProspectStatus.CONTACTED
        outcome.planned_action = "resume_sequence"
        outcome.extra["resume_at"] = resume.isoformat()
    elif cls == "not_now":
        nudge = now + timedelta(days=NOT_NOW_DAYS)
        if enrollment is not None:
            enrollment.status = SequenceEnrollmentStatus.PAUSED
            enrollment.paused_until = nudge
            enrollment.next_step_at = nudge
            enrollment.last_outcome = "not_now"
        research["nudge_at"] = nudge.isoformat()
        prospect.research = research
        outcome.planned_action = "pause_and_nudge"
        outcome.extra["nudge_at"] = nudge.isoformat()
    elif cls == "referral":
        record_event(
            db,
            workspace_id=event.workspace_id,
            event_type=RevenueEventType.ESCALATED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            payload={
                "reason": "referral",
                "referral_name": result.referral_name,
                "referral_email": result.referral_email,
                "reply_event_id": str(event.id),
            },
        )
        action_type = ACTION_ESCALATION
        outcome.planned_action = "escalate_referral"
        referred = result.referral_name or result.referral_email or "the referred contact"
        description = f"Referral from {name}: follow up with {referred}"
        action_payload = {
            "prospect_id": str(prospect.id),
            "reply_event_id": str(event.id),
            "reason": "referral",
            "referral_name": result.referral_name,
            "referral_email": result.referral_email,
            "excerpt": text[:EXCERPT_CHARS],
        }
    elif cls == "question":
        offer = await offer_times(db, prospect.workspace_id, engine, now=now)
        research["booking_offer"] = offer
        prospect.research = research
        body, grounding = await draft_answer(
            db,
            prospect=prospect,
            question=result.question or text,
            icp=icp,
            offer=offer,
        )
        action_type = ACTION_SEND_REPLY
        outcome.planned_action = "answer_question"
        outcome.extra["grounding"] = grounding
        description = f"Answer question from {name}"
        action_payload = _reply_payload(event, prospect, body, kind="answer")
    elif cls == "interested":
        qualification = qualify(prospect, result, text)
        research["qualification"] = qualification
        prospect.qualification_score = int(qualification["score"])
        record_event(
            db,
            workspace_id=event.workspace_id,
            event_type=RevenueEventType.INTERESTED,
            icp_id=prospect.icp_id,
            prospect_id=prospect.id,
            payload={"reply_event_id": str(event.id), "confidence": result.confidence},
        )
        if qualification["qualified"]:
            record_event(
                db,
                workspace_id=event.workspace_id,
                event_type=RevenueEventType.QUALIFIED,
                icp_id=prospect.icp_id,
                prospect_id=prospect.id,
                payload={"score": qualification["score"]},
            )
        prospect.research = research
        if prospect.status != ProspectStatus.CONVERTED:
            prospect.status = ProspectStatus.QUALIFIED
        _, opportunity_id = await _promote_and_open(db, prospect, qualification, research=research)
        outcome.opportunity_id = opportunity_id
        slot = None
        if result.accepted_slot_iso:
            slot = next((s for s in offered if str(s.get("iso")) == result.accepted_slot_iso), None)
        if slot is not None:
            action_type = ACTION_BOOK_MEETING
            outcome.planned_action = "book_meeting"
            description = f"Book meeting with {name} — {slot.get('label')}"
            action_payload = {
                "prospect_id": str(prospect.id),
                "reply_event_id": str(event.id),
                "start_iso": slot.get("iso"),
                "date": slot.get("date"),
                "time": slot.get("time"),
                "label": slot.get("label"),
                "timezone": (research.get("booking_offer") or {}).get("timezone"),
                "email": prospect.email,
                "name": prospect.full_name or _first_name(prospect),
                "duration_minutes": engine.booking.meeting_length_minutes,
                "opportunity_id": str(opportunity_id) if opportunity_id else None,
            }
        else:
            offer = await offer_times(db, prospect.workspace_id, engine, now=now)
            research = dict(prospect.research or {})
            research["booking_offer"] = offer
            prospect.research = research
            body = (
                f"Hi {_first_name(prospect)},\n\nGreat to hear — thanks for getting back to me.\n\n"
                + booking_offer_text(offer)
            )
            action_type = ACTION_SEND_REPLY
            outcome.planned_action = "offer_times"
            description = f"Offer meeting times to {name}"
            action_payload = _reply_payload(event, prospect, body, kind="offer_times")

    # Mark processed before parking so a crash can't double-plan on retry.
    payload.update(
        {
            "processed": True,
            "classification": cls,
            "confidence": result.confidence,
            "model": model,
            "planned_action": outcome.planned_action,
            "suggested_action": description or outcome.planned_action,
            "pending_action_id": None,
            "opportunity_id": str(outcome.opportunity_id) if outcome.opportunity_id else None,
            "processed_at": now.isoformat(),
            **({k: v for k, v in outcome.extra.items() if k != "grounding"}),
        }
    )
    event.payload = payload
    await db.flush()

    if action_type is not None:
        decision, action, _exec = await park_or_run(
            db,
            workspace_id=event.workspace_id,
            engine=engine,
            action_type=action_type,
            action_payload=action_payload,
            description=description[:500],
            context={
                "prospect_id": str(prospect.id),
                "reply_event_id": str(event.id),
                "classification": cls,
            },
            urgency=urgency,
        )
        outcome.pending_action_id = action.id
        refreshed = await db.get(RevenueEngineEvent, event.id)
        if refreshed is not None:
            merged = dict(refreshed.payload or {})
            merged["pending_action_id"] = str(action.id)
            merged["action_decision"] = decision
            refreshed.payload = merged
    await db.commit()
    return outcome
