"""Stage 3 — personalized, approval-gated email sequences for engine prospects.

Two loops, both driven by :mod:`app.workers.revenue_outreach_worker`:

* :func:`auto_enroll` — researched, contactable prospects (email, not
  suppressed, fit at/above the ICP bar) are enrolled in the ICP mission's
  default sequence, else ``engine.default_sequence_id``, else a built-in
  3-step fund-manager email sequence created per workspace on demand.
* :func:`process_due_enrollments` — for each due ACTIVE enrollment: stop on
  reply/suppression, respect the sending window and ``daily_email_cap``,
  personalize the step from the research brief (LLM, template fallback), run
  compliance (suppression, CAN-SPAM postal address, valid recipient), write an
  ``OutboundSequenceStepAttempt`` and hand the send to
  :func:`approvals.park_or_run`. The enrollment only advances once the email
  actually sends (see ``outreach_handlers.SendEmailHandler``); a rejected or
  expired approval cancels the attempt and pauses the enrollment
  (:func:`reconcile_rejected_attempts`).
"""

from __future__ import annotations

import contextlib
import json
import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from email.utils import formataddr
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_mission import OutboundMission
from app.models.outbound_sequence import (
    OutboundSequence,
    OutboundSequenceEnrollment,
    OutboundSequenceStatus,
    OutboundSequenceStepAttempt,
    SequenceEnrollmentStatus,
    SequenceStepAttemptStatus,
    SequenceStepChannel,
)
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent, RevenueEventType
from app.services.revenue_engine.approvals import park_or_run
from app.services.revenue_engine.config import ACTION_SEND_EMAIL, RevenueEngineSettings
from app.services.revenue_engine.events import record_event
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.revenue_engine.tokens import create_unsubscribe_token

logger = structlog.get_logger()

DEFAULT_SEQUENCE_NAME = "Revenue engine — fund manager email (3 steps)"
DEFAULT_SEQUENCE_KEY = "revenue_engine_default_fund_manager"
LLM_MODEL = "gpt-4o-mini"
ENROLLABLE_STATUSES = (ProspectStatus.NEW, ProspectStatus.ENRICHED)
REPLIED_STATUSES = (ProspectStatus.REPLIED, ProspectStatus.QUALIFIED, ProspectStatus.CONVERTED)
_EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[A-Za-z]{2,}$")

DEFAULT_STEPS: list[dict[str, Any]] = [
    {
        "order": 0,
        "channel": "email",
        "delay_days": 0,
        "purpose": "intro",
        "ai_personalize": True,
        "stop_on_reply": True,
        "subject": "Quick idea for {company}",
        "template": (
            "Hi {first_name},\n\n{opener}\n\n{value_prop}\n\n"
            "Would a 15-minute call be worthwhile to see whether this fits {company}?\n\n"
            "Best,\n{sender_name}"
        ),
    },
    {
        "order": 1,
        "channel": "email",
        "delay_days": 3,
        "purpose": "follow_up",
        "ai_personalize": True,
        "stop_on_reply": True,
        "subject": "Re: {previous_subject}",
        "template": (
            "Hi {first_name},\n\nFollowing up on my note from a few days ago. "
            "A different angle: {angle}.\n\n{pain}\n\n"
            "Open to a short call next week?\n\nBest,\n{sender_name}"
        ),
    },
    {
        "order": 2,
        "channel": "email",
        "delay_days": 7,
        "purpose": "break_up",
        "ai_personalize": True,
        "stop_on_reply": True,
        "subject": "Closing the loop, {first_name}",
        "template": (
            "Hi {first_name},\n\nI haven't heard back on my earlier emails, so I'll assume the "
            "timing isn't right and close the loop. If {value_prop_short} becomes a priority "
            "for {company}, just reply and I'll send details.\n\nBest,\n{sender_name}"
        ),
    },
]


class OutreachError(Exception):
    """Prospect can't be enrolled/contacted; ``reason`` is operator-facing."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- sequences


async def ensure_default_sequence(db: AsyncSession, workspace_id: uuid.UUID) -> OutboundSequence:
    """Return (creating on first use) the built-in 3-step email sequence."""
    existing = (
        await db.execute(
            select(OutboundSequence)
            .where(
                OutboundSequence.workspace_id == workspace_id,
                OutboundSequence.name == DEFAULT_SEQUENCE_NAME,
                OutboundSequence.status != OutboundSequenceStatus.ARCHIVED,
            )
            .order_by(OutboundSequence.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    sequence = OutboundSequence(
        workspace_id=workspace_id,
        name=DEFAULT_SEQUENCE_NAME,
        description=f"{DEFAULT_SEQUENCE_KEY}: intro (day 0), follow-up (day 3), break-up (day 7)",
        status=OutboundSequenceStatus.ACTIVE,
        steps=[dict(s) for s in DEFAULT_STEPS],
        channel_priority=["email"],
        max_attempts_per_step=2,
        sending_hours_start=time(8, 0),
        sending_hours_end=time(18, 0),
        sending_days=[0, 1, 2, 3, 4],
        timezone="America/New_York",
    )
    db.add(sequence)
    await db.flush()
    return sequence


async def resolve_sequence(
    db: AsyncSession, prospect: LeadProspect, engine: RevenueEngineSettings
) -> OutboundSequence:
    """ICP mission default -> engine default -> built-in default."""
    candidates: list[uuid.UUID] = []
    mission_id = prospect.mission_id
    if mission_id is None and prospect.icp_id is not None:
        icp = await db.get(IdealCustomerProfile, prospect.icp_id)
        mission_id = icp.mission_id if icp else None
    if mission_id is not None:
        mission = await db.get(OutboundMission, mission_id)
        if mission is not None and mission.default_sequence_id is not None:
            candidates.append(mission.default_sequence_id)
    if engine.default_sequence_id:
        with contextlib.suppress(ValueError):
            candidates.append(uuid.UUID(engine.default_sequence_id))
    for seq_id in candidates:
        seq = await db.get(OutboundSequence, seq_id)
        if (
            seq is not None
            and seq.workspace_id == prospect.workspace_id
            and seq.status == OutboundSequenceStatus.ACTIVE
            and seq.steps
        ):
            return seq
    return await ensure_default_sequence(db, prospect.workspace_id)


def step_delay_days(step: dict[str, Any]) -> float:
    if step.get("delay_days") is not None:
        return float(step["delay_days"])
    return float(step.get("delay_hours") or 0) / 24


def in_sending_window(sequence: OutboundSequence, now: datetime) -> bool:
    local = now.astimezone(_tz(sequence.timezone))
    if sequence.sending_days and local.weekday() not in sequence.sending_days:
        return False
    start, end = sequence.sending_hours_start, sequence.sending_hours_end
    if start and end:
        return start <= local.time() < end
    return True


def next_window_start(sequence: OutboundSequence, now: datetime) -> datetime:
    tz = _tz(sequence.timezone)
    local = now.astimezone(tz)
    start = sequence.sending_hours_start or time(0, 0)
    for offset in range(0, 9):
        day = (local + timedelta(days=offset)).date()
        candidate = datetime.combine(day, start, tzinfo=tz)
        if candidate <= local:
            continue
        if sequence.sending_days and candidate.weekday() not in sequence.sending_days:
            continue
        return candidate.astimezone(UTC)
    return now + timedelta(hours=1)


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


# --------------------------------------------------------------------------- enrollment


def valid_email(email: str | None) -> bool:
    return bool(email and _EMAIL_RE.match(email.strip()))


async def emails_used_today(db: AsyncSession, workspace_id: uuid.UUID, now: datetime) -> int:
    """Emails drafted or sent today (one per pending action, never double-counted)."""
    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    key = func.coalesce(RevenueEngineEvent.pending_action_id, RevenueEngineEvent.id)
    stmt = select(func.count(func.distinct(key))).where(
        RevenueEngineEvent.workspace_id == workspace_id,
        RevenueEngineEvent.event_type.in_(
            [RevenueEventType.EMAIL_DRAFTED.value, RevenueEventType.EMAIL_SENT.value]
        ),
        RevenueEngineEvent.occurred_at >= day_start,
    )
    return int((await db.execute(stmt)).scalar_one())


async def enroll_prospect(
    db: AsyncSession,
    prospect: LeadProspect,
    engine: RevenueEngineSettings,
    *,
    sequence: OutboundSequence | None = None,
    now: datetime | None = None,
) -> OutboundSequenceEnrollment:
    """Enroll ``prospect`` (idempotent per sequence). Raises :class:`OutreachError`."""
    now = now or datetime.now(UTC)
    if not valid_email(prospect.email):
        raise OutreachError("prospect has no valid email address")
    if prospect.status == ProspectStatus.SUPPRESSED or await is_email_suppressed(
        db, prospect.workspace_id, prospect.email
    ):
        raise OutreachError("prospect email is suppressed")
    if prospect.status in REPLIED_STATUSES:
        raise OutreachError(f"prospect already {prospect.status.value}")
    sequence = sequence or await resolve_sequence(db, prospect, engine)
    existing = (
        await db.execute(
            select(OutboundSequenceEnrollment).where(
                OutboundSequenceEnrollment.sequence_id == sequence.id,
                OutboundSequenceEnrollment.prospect_id == prospect.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    first = sequence.steps[0] if sequence.steps else {}
    enrollment = OutboundSequenceEnrollment(
        workspace_id=prospect.workspace_id,
        mission_id=prospect.mission_id,
        sequence_id=sequence.id,
        prospect_id=prospect.id,
        status=SequenceEnrollmentStatus.ACTIVE,
        current_step=0,
        next_step_at=now + timedelta(days=step_delay_days(first)),
        enrolled_at=now,
    )
    db.add(enrollment)
    sequence.total_enrollments = (sequence.total_enrollments or 0) + 1
    if prospect.status in ENROLLABLE_STATUSES:
        prospect.status = ProspectStatus.QUEUED
    await db.flush()
    record_event(
        db,
        workspace_id=prospect.workspace_id,
        event_type=RevenueEventType.ENROLLED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        sequence_id=sequence.id,
        payload={"enrollment_id": str(enrollment.id), "sequence_name": sequence.name},
        occurred_at=now,
    )
    await db.flush()
    return enrollment


async def auto_enroll(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
    limit: int = 25,
) -> int:
    """Enroll researched, contactable engine prospects (bounded by today's cap)."""
    now = now or datetime.now(UTC)
    remaining = engine.daily_email_cap - await emails_used_today(db, workspace_id, now)
    limit = min(limit, remaining)
    if limit <= 0:
        return 0
    has_enrollment = (
        select(OutboundSequenceEnrollment.id)
        .where(OutboundSequenceEnrollment.prospect_id == LeadProspect.id)
        .exists()
    )
    rows = await db.execute(
        select(LeadProspect)
        .join(IdealCustomerProfile, IdealCustomerProfile.id == LeadProspect.icp_id)
        .where(
            LeadProspect.workspace_id == workspace_id,
            LeadProspect.researched_at.is_not(None),
            LeadProspect.email_hash.is_not(None),
            LeadProspect.status.in_(ENROLLABLE_STATUSES),
            LeadProspect.fit_score >= IdealCustomerProfile.min_fit_score,
            ~has_enrollment,
        )
        .order_by(LeadProspect.lead_score.desc())
        .limit(limit)
        .with_for_update(of=LeadProspect, skip_locked=True)
    )
    enrolled = 0
    for prospect in rows.scalars().all():
        try:
            await enroll_prospect(db, prospect, engine, now=now)
            enrolled += 1
        except OutreachError as exc:
            if "suppressed" in exc.reason:
                prospect.status = ProspectStatus.SUPPRESSED
                prospect.suppression_reason = "email_suppressed"
    await db.commit()
    return enrolled


# --------------------------------------------------------------------------- rendering


class EmailDraft(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1)


def _angles(research: dict[str, Any]) -> list[str]:
    angles = [
        str(a).removeprefix("Reference: ").strip()
        for a in research.get("personalization_angles") or []
        if a
    ]
    return [a for a in angles if a]


def heuristic_email(
    prospect: LeadProspect,
    step: dict[str, Any],
    step_index: int,
    *,
    engine: RevenueEngineSettings,
    previous_subject: str | None,
    value_proposition: str | None,
) -> EmailDraft:
    """Fill the step template from research + Apollo facts only."""
    research = prospect.research or {}
    angles = _angles(research)
    pains = [str(p) for p in research.get("pain_hypotheses") or [] if p]
    value_prop = (
        research.get("recommended_offer_angle")
        or value_proposition
        or "We help investment teams spend less partner time on sourcing and follow-up."
    )
    company = prospect.company_name or "your firm"
    angle = angles[step_index % len(angles)] if angles else f"your work at {company}"
    opener = (
        f"I came across {_lower_first(angle)} and wanted to reach out."
        if angles
        else f"I came across your work as {prospect.title or 'a leader'} at {company}."
    )
    values: dict[str, str] = defaultdict(
        str,
        first_name=prospect.first_name or (prospect.full_name or "there").split()[0],
        company=company,
        title=prospect.title or "",
        opener=opener,
        angle=_lower_first(angle),
        pain=(pains[step_index % len(pains)] + ".").replace("..", ".") if pains else "",
        value_prop=str(value_prop).rstrip(".") + ".",
        value_prop_short=_short(str(value_prop)),
        sender_name=engine.sender.from_name or engine.company_name or "",
        previous_subject=previous_subject or f"Quick idea for {company}",
    )
    subject = str(step.get("subject") or "Quick idea for {company}").format_map(values)
    body = str(step.get("template") or step.get("body") or "").format_map(values)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return EmailDraft(subject=subject[:200], body=body)


def _lower_first(text: str) -> str:
    """Lowercase a leading common word ("Their focus") but keep proper nouns."""
    head = text.split(" ", 1)[0]
    if head.lower() in {"their", "the", "your", "a", "an", "recent", "his", "her"}:
        return text[0].lower() + text[1:]
    return text


def _short(text: str) -> str:
    first = re.split(r"[.;—(]", text, maxsplit=1)[0].strip()
    return (first[0].lower() + first[1:]) if first else "this"


_EMAIL_SYSTEM_PROMPT = (
    "You write short, plain-text B2B cold emails to investment fund managers. Use ONLY facts "
    "present in the supplied research brief and Apollo data; never invent numbers, deals, news, "
    "mutual connections or claims. Under 120 words, no links, no footer, no unsubscribe text "
    "(added automatically), sign off with the sender name if given. Follow-up steps must "
    "reference the earlier email and use a DIFFERENT angle than previous emails."
)


async def llm_email(
    prospect: LeadProspect,
    step: dict[str, Any],
    step_index: int,
    *,
    engine: RevenueEngineSettings,
    previous: list[dict[str, str]],
    value_proposition: str | None,
) -> EmailDraft | None:
    from app.services.ai.openai_credentials import create_openai_client, is_text_ai_configured
    from app.services.ai.structured_output import generate_structured

    if not is_text_ai_configured():
        return None
    apollo = (prospect.provenance or {}).get("apollo") or {}
    facts = {
        "step_index": step_index,
        "step_purpose": step.get("purpose") or ("intro" if step_index == 0 else "follow_up"),
        "template_hint": {"subject": step.get("subject"), "body": step.get("template")},
        "previous_emails": previous,
        "prospect": {
            "first_name": prospect.first_name,
            "title": prospect.title,
            "company": prospect.company_name,
        },
        "organization": apollo.get("organization") or {},
        "research": prospect.research or {},
        "value_proposition": value_proposition,
        "sender_name": engine.sender.from_name or engine.company_name,
    }
    return await generate_structured(
        client=create_openai_client(),
        model=LLM_MODEL,
        schema=EmailDraft,
        system_prompt=_EMAIL_SYSTEM_PROMPT,
        user_prompt="Write this sequence step. Facts JSON:\n" + json.dumps(facts, default=str),
        temperature=0.4,
    )


async def personalize_step(
    db: AsyncSession,
    prospect: LeadProspect,
    enrollment: OutboundSequenceEnrollment,
    step: dict[str, Any],
    step_index: int,
    engine: RevenueEngineSettings,
) -> tuple[EmailDraft, str]:
    """(draft, model) — LLM when enabled for the step, template fallback."""
    prior = (
        (
            await db.execute(
                select(OutboundSequenceStepAttempt)
                .where(
                    OutboundSequenceStepAttempt.enrollment_id == enrollment.id,
                    OutboundSequenceStepAttempt.status == SequenceStepAttemptStatus.SUCCEEDED,
                )
                .order_by(OutboundSequenceStepAttempt.step_index)
            )
        )
        .scalars()
        .all()
    )
    previous = [
        {"subject": a.rendered_subject or "", "body": (a.rendered_body or "")[:600]} for a in prior
    ]
    icp = await db.get(IdealCustomerProfile, prospect.icp_id) if prospect.icp_id else None
    value_prop = icp.value_proposition if icp else None
    if step.get("ai_personalize", True):
        try:
            draft = await llm_email(
                prospect,
                step,
                step_index,
                engine=engine,
                previous=previous,
                value_proposition=value_prop,
            )
            if draft is not None:
                return draft, LLM_MODEL
        except Exception as exc:  # noqa: BLE001 - template fallback
            logger.warning("outreach_llm_failed", prospect_id=str(prospect.id), error=str(exc))
    previous_subject = previous[0]["subject"] if previous else None
    draft = heuristic_email(
        prospect,
        step,
        step_index,
        engine=engine,
        previous_subject=previous_subject,
        value_proposition=value_prop,
    )
    return draft, "template"


def public_base_url() -> str:
    return (settings.api_base_url or settings.public_base_url).rstrip("/")


def unsubscribe_url(workspace_id: uuid.UUID, email: str, prospect_id: uuid.UUID) -> str:
    token = create_unsubscribe_token(
        workspace_id=workspace_id, email=email, prospect_id=prospect_id
    )
    return f"{public_base_url()}/api/v1/revenue-engine/public/unsubscribe?token={token}"


def list_unsubscribe_headers(url: str) -> dict[str, str]:
    """RFC 8058 one-click unsubscribe headers."""
    return {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


def build_email_bodies(
    body: str, engine: RevenueEngineSettings, unsubscribe: str
) -> tuple[str, str]:
    """(text, html) with the CAN-SPAM footer appended."""
    footer_lines = [x for x in (engine.company_name, engine.physical_address) if x]
    text = (
        f"{body}\n\n--\n"
        + "\n".join(footer_lines)
        + f"\nDon't want these emails? Unsubscribe: {unsubscribe}"
    )
    paragraphs = "".join(
        f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in body.split("\n\n") if p.strip()
    )
    footer_html = "<br>".join(escape(x) for x in footer_lines)
    html = (
        '<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5;color:#222">'
        f"{paragraphs}"
        '<p style="margin-top:24px;font-size:12px;color:#888">'
        f"{footer_html}<br>"
        f'<a href="{escape(unsubscribe, quote=True)}" style="color:#888">Unsubscribe</a></p></div>'
    )
    return text, html


def sender_address(engine: RevenueEngineSettings) -> str | None:
    if not engine.sender.from_email:
        return None
    return formataddr((engine.sender.from_name or "", engine.sender.from_email))


# --------------------------------------------------------------------------- step execution


def _block(
    db: AsyncSession,
    prospect: LeadProspect,
    enrollment: OutboundSequenceEnrollment,
    reason: str,
    detail: str,
    now: datetime,
) -> str:
    record_event(
        db,
        workspace_id=prospect.workspace_id,
        event_type=RevenueEventType.EMAIL_BLOCKED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        sequence_id=enrollment.sequence_id,
        step_index=enrollment.current_step,
        payload={"reason": reason, "detail": detail, "enrollment_id": str(enrollment.id)},
        occurred_at=now,
    )
    enrollment.last_outcome = "blocked"
    enrollment.cancel_reason = f"{reason}: {detail}"[:255]
    return f"blocked:{reason}"


async def prepare_due_step(
    db: AsyncSession,
    enrollment_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> str:
    """Draft + park (or autonomously send) the current step. Commits."""
    now = now or datetime.now(UTC)
    enrollment = (
        await db.execute(
            select(OutboundSequenceEnrollment)
            .where(
                OutboundSequenceEnrollment.id == enrollment_id,
                OutboundSequenceEnrollment.status == SequenceEnrollmentStatus.ACTIVE,
                OutboundSequenceEnrollment.next_step_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if enrollment is None:
        return "skipped"
    outcome = await _prepare_locked(db, enrollment, engine, now)
    await db.commit()
    return outcome


async def _prepare_locked(  # noqa: PLR0911
    db: AsyncSession,
    enrollment: OutboundSequenceEnrollment,
    engine: RevenueEngineSettings,
    now: datetime,
) -> str:
    prospect = await db.get(LeadProspect, enrollment.prospect_id)
    sequence = await db.get(OutboundSequence, enrollment.sequence_id)
    if prospect is None or sequence is None:
        enrollment.status = SequenceEnrollmentStatus.FAILED
        return "missing"
    if prospect.status in REPLIED_STATUSES or prospect.last_replied_at is not None:
        enrollment.status = SequenceEnrollmentStatus.REPLIED
        enrollment.next_step_at = None
        return "replied"
    steps = sequence.steps or []
    idx = enrollment.current_step
    if idx >= len(steps):
        enrollment.status = SequenceEnrollmentStatus.COMPLETED
        enrollment.completed_at = now
        enrollment.next_step_at = None
        return "completed"
    step = steps[idx]
    if str(step.get("channel") or "email") != SequenceStepChannel.EMAIL.value:
        # Engine sequences are email-only; non-email steps are skipped.
        _advance(enrollment, sequence, now)
        return "skipped_non_email"

    # Compliance gates.
    if prospect.status == ProspectStatus.SUPPRESSED or await is_email_suppressed(
        db, prospect.workspace_id, prospect.email
    ):
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = prospect.suppression_reason or "email_suppressed"
        enrollment.status = SequenceEnrollmentStatus.OPTED_OUT
        enrollment.next_step_at = None
        return _block(db, prospect, enrollment, "suppressed", "recipient is suppressed", now)
    if not valid_email(prospect.email):
        enrollment.status = SequenceEnrollmentStatus.FAILED
        enrollment.next_step_at = None
        return _block(db, prospect, enrollment, "invalid_recipient", "no valid email", now)
    if not (engine.physical_address or "").strip():
        enrollment.status = SequenceEnrollmentStatus.PAUSED
        enrollment.next_step_at = None
        return _block(
            db,
            prospect,
            enrollment,
            "missing_physical_address",
            "set revenue_engine.physical_address (CAN-SPAM) before outreach can send",
            now,
        )

    if not in_sending_window(sequence, now):
        enrollment.next_step_at = next_window_start(sequence, now)
        return "outside_window"
    if await emails_used_today(db, prospect.workspace_id, now) >= engine.daily_email_cap:
        return "cap_reached"

    pending = (
        await db.execute(
            select(OutboundSequenceStepAttempt.id).where(
                OutboundSequenceStepAttempt.enrollment_id == enrollment.id,
                OutboundSequenceStepAttempt.step_index == idx,
                OutboundSequenceStepAttempt.status == SequenceStepAttemptStatus.PENDING,
            )
        )
    ).first()
    if pending is not None:
        enrollment.next_step_at = None
        return "awaiting_approval"

    attempt_count = int(
        (
            await db.execute(
                select(func.count(OutboundSequenceStepAttempt.id)).where(
                    OutboundSequenceStepAttempt.enrollment_id == enrollment.id,
                    OutboundSequenceStepAttempt.step_index == idx,
                )
            )
        ).scalar_one()
    )
    draft, model = await personalize_step(db, prospect, enrollment, step, idx, engine)
    assert prospect.email is not None
    unsub = unsubscribe_url(prospect.workspace_id, prospect.email, prospect.id)
    body_text, body_html = build_email_bodies(draft.body, engine, unsub)
    attempt = OutboundSequenceStepAttempt(
        workspace_id=prospect.workspace_id,
        enrollment_id=enrollment.id,
        prospect_id=prospect.id,
        step_index=idx,
        attempt_number=attempt_count + 1,
        channel=SequenceStepChannel.EMAIL,
        status=SequenceStepAttemptStatus.PENDING,
        scheduled_at=now,
        template_snapshot=str(step.get("template") or "")[:10000],
        rendered_subject=draft.subject[:255],
        rendered_body=body_text,
        outcome_detail={"model": model},
    )
    db.add(attempt)
    enrollment.next_step_at = None  # resumes only after send / retry scheduling
    enrollment.last_attempt_at = now
    await db.flush()
    drafted = record_event(
        db,
        workspace_id=prospect.workspace_id,
        event_type=RevenueEventType.EMAIL_DRAFTED,
        icp_id=prospect.icp_id,
        prospect_id=prospect.id,
        sequence_id=sequence.id,
        step_index=idx,
        cost_cents=engine.llm_call_cost_cents if model != "template" else 0,
        payload={"model": model, "attempt_id": str(attempt.id)},
        occurred_at=now,
    )
    payload = {
        "prospect_id": str(prospect.id),
        "enrollment_id": str(enrollment.id),
        "step_index": idx,
        "to": prospect.email,
        "subject": attempt.rendered_subject,
        "body_text": body_text,
        "body_html": body_html,
    }
    decision, action, _result = await park_or_run(
        db,
        workspace_id=prospect.workspace_id,
        engine=engine,
        action_type=ACTION_SEND_EMAIL,
        action_payload=payload,
        description=(
            f"Send step {idx + 1}/{len(steps)} email to {prospect.full_name or 'prospect'}"
            f"{' at ' + prospect.company_name if prospect.company_name else ''}: "
            f"{attempt.rendered_subject}"
        )[:500],
        context={
            "prospect_id": str(prospect.id),
            "sequence_id": str(sequence.id),
            "attempt_id": str(attempt.id),
            "personalization_model": model,
        },
    )
    attempt.pending_action_id = action.id
    drafted.pending_action_id = action.id
    return decision


async def process_due_enrollments(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
    limit: int = 25,
) -> dict[str, int]:
    """Run due steps for engine enrollments in one workspace."""
    now = now or datetime.now(UTC)
    ids = (
        (
            await db.execute(
                select(OutboundSequenceEnrollment.id)
                .join(LeadProspect, LeadProspect.id == OutboundSequenceEnrollment.prospect_id)
                .where(
                    OutboundSequenceEnrollment.workspace_id == workspace_id,
                    OutboundSequenceEnrollment.status == SequenceEnrollmentStatus.ACTIVE,
                    OutboundSequenceEnrollment.next_step_at.is_not(None),
                    OutboundSequenceEnrollment.next_step_at <= now,
                    LeadProspect.icp_id.is_not(None),
                )
                .order_by(OutboundSequenceEnrollment.next_step_at)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    await db.commit()
    counts: dict[str, int] = defaultdict(int)
    for enrollment_id in ids:
        outcome = await prepare_due_step(db, enrollment_id, engine, now=now)
        counts[outcome.split(":", 1)[0]] += 1
        if outcome == "cap_reached":
            break
    return dict(counts)


async def reconcile_rejected_attempts(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Rejected/expired approvals cancel their attempt and pause the enrollment."""
    rows = await db.execute(
        select(OutboundSequenceStepAttempt, PendingAction.status)
        .join(PendingAction, PendingAction.id == OutboundSequenceStepAttempt.pending_action_id)
        .where(
            OutboundSequenceStepAttempt.workspace_id == workspace_id,
            OutboundSequenceStepAttempt.status == SequenceStepAttemptStatus.PENDING,
            PendingAction.action_type == ACTION_SEND_EMAIL,
            PendingAction.status.in_(("rejected", "expired")),
        )
        .with_for_update(of=OutboundSequenceStepAttempt, skip_locked=True)
    )
    changed = 0
    now = datetime.now(UTC)
    for attempt, action_status in rows.all():
        attempt.status = SequenceStepAttemptStatus.CANCELLED
        attempt.outcome = f"approval_{action_status}"
        attempt.completed_at = now
        enrollment = await db.get(OutboundSequenceEnrollment, attempt.enrollment_id)
        if enrollment is not None and enrollment.status == SequenceEnrollmentStatus.ACTIVE:
            enrollment.status = SequenceEnrollmentStatus.PAUSED
            enrollment.next_step_at = None
            enrollment.last_outcome = f"approval_{action_status}"
            enrollment.cancel_reason = f"step {attempt.step_index} email {action_status}"
        changed += 1
    await db.commit()
    return changed


def _advance(
    enrollment: OutboundSequenceEnrollment, sequence: OutboundSequence, now: datetime
) -> None:
    """Move to the next step (or COMPLETED after the last)."""
    steps = sequence.steps or []
    current = enrollment.current_step
    nxt = current + 1
    enrollment.current_step = nxt
    if nxt >= len(steps):
        enrollment.status = SequenceEnrollmentStatus.COMPLETED
        enrollment.completed_at = now
        enrollment.next_step_at = None
        sequence.total_completed = (sequence.total_completed or 0) + 1
        return
    gap = step_delay_days(steps[nxt]) - (
        step_delay_days(steps[current]) if current < len(steps) else 0
    )
    enrollment.next_step_at = now + timedelta(days=max(gap, 0))


advance_enrollment = _advance
