"""First-touch outreach for deployed enterprise demos (PRD §9).

:func:`queue_first_touch` drafts one personalized email for a stakeholder of an
account whose demo commission is DEPLOYED (live, URL-verified, unexpired,
unrevoked) and parks it as a ``PendingAction`` through the existing
revenue-engine :func:`~app.services.revenue_engine.approvals.park_or_run`.
First touches **always** need a human approval (the engine settings passed to
``park_or_run`` are the non-autonomous defaults). ``outreach_handlers``
executes the approved action and re-runs :func:`check_send_guards`, so every
hard guard is enforced at send time, not only at draft time:

* ``outreach_live`` false -> only ``test_recipient_allowlist`` recipients;
* no ``postal_address`` -> no non-allowlisted send;
* suppression list / prospect suppressed / bounced;
* one first touch per (commission, stakeholder) — the idempotency key;
* stop conditions: reply (from any stakeholder on the account), opt-out,
  complaint, bounce, account paused/excluded/lost, demo expired/revoked;
* workspace ``daily_send_cap`` (ea_email_sent since UTC midnight).

The AI (``ai.generate_or_fallback``) may only write the subject, the sourced
observation (citing ``verified_fact`` evidence ids), a one-sentence demo
explanation and the CTA; the demo link, passcode note, synthetic-data
disclosure, signature and CAN-SPAM footer are always appended verbatim.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import formataddr
from html import escape
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseStakeholder,
    EnterpriseUseCase,
    EvidenceKind,
)
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.revenue_engine.approvals import park_or_run
from app.services.revenue_engine.config import RevenueEngineSettings
from app.services.revenue_engine.enterprise.ai import generate_or_fallback
from app.services.revenue_engine.enterprise.commissions import halt_reason
from app.services.revenue_engine.enterprise.deploy import is_link_live
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.settings import (
    EnterpriseAcquisitionSettings,
    load_settings,
)
from app.services.revenue_engine.enterprise.untrusted import scrub
from app.services.revenue_engine.outreach import (
    REPLIED_STATUSES,
    list_unsubscribe_headers,
    unsubscribe_url,
    valid_email,
)
from app.services.revenue_engine.suppression import is_email_suppressed

ACTION_SEND_FIRST_TOUCH = "enterprise_acquisition.send_first_touch"
TOUCH_FIRST = "first_touch"
OPEN_ACTION_STATUSES = ("pending", "approved")
STOP_ACCOUNT_STATUSES = frozenset(
    {
        AccountStatus.DISQUALIFIED.value,
        AccountStatus.EXCLUDED.value,
        AccountStatus.ENGAGED.value,
        AccountStatus.WON.value,
        AccountStatus.LOST.value,
    }
)
STOP_ACCOUNT_EVENTS = (EAEvent.POSITIVE_REPLY.value, EAEvent.LOST.value)

# Rejected in any AI-written field (deceptive subjects, invented familiarity, ROI claims).
_BANNED = [
    (re.compile(r"\bguarantee", re.I), "guarantee"),
    (re.compile(r"\b(roi|return on investment|risk[- ]free|payback)\b", re.I), "roi_claim"),
    (re.compile(r"\b\d+(\.\d+)?\s*(%|x\b|percent)", re.I), "unsupported_metric"),
    (
        re.compile(
            r"\b(as (we )?(discussed|promised|requested)|per our|following up|our (last |recent )?"
            r"(call|chat|conversation|meeting)|great (to|speaking|chatting|meeting)|"
            r"you asked|last time we|circling back|we spoke)\b",
            re.I,
        ),
        "invented_familiarity",
    ),
    (re.compile(r"\b(urgent|act now|last chance|final notice)\b", re.I), "pressure"),
]
_SUBJECT_PREFIX = re.compile(r"^\s*(re|fw|fwd|aw)\s*:", re.I)
_DIGITS = re.compile(r"\d[\d,.]*")


class OutreachError(Exception):
    """Draft cannot be produced (missing data); not a guard block."""


class FirstTouchDraft(BaseModel):
    """The only parts of the email the AI may write."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=3, max_length=120)
    observation: str = Field(min_length=10, max_length=500)
    observation_evidence_ids: list[str] = Field(min_length=1, max_length=3)
    demo_explanation: str = Field(min_length=10, max_length=400)
    cta: str = Field(min_length=5, max_length=300)


@dataclass
class FirstTouchResult:
    status: str  # "pending" | "executed" | "failed" | "blocked"
    reason: str | None = None
    action_id: uuid.UUID | None = None
    source: str | None = None  # "ai" | "fallback"
    subject: str | None = None
    body_text: str | None = None


@dataclass
class OutreachContext:
    account: EnterpriseAccount
    commission: DemoCommission
    stakeholder: EnterpriseStakeholder
    prospect: LeadProspect | None
    use_case: EnterpriseUseCase | None
    facts: list[EnterpriseEvidence]


def idempotency_key(commission_id: uuid.UUID, stakeholder_id: uuid.UUID) -> str:
    return f"ea:{TOUCH_FIRST}:{commission_id}:{stakeholder_id}"


def is_allowlisted(cfg: EnterpriseAcquisitionSettings, email: str | None) -> bool:
    allowed = {a.strip().lower() for a in cfg.test_recipient_allowlist if a and a.strip()}
    return email is not None and email.strip().lower() in allowed


def postal_address_configured(value: str | None) -> bool:
    address = (value or "").strip().lower()
    return bool(
        address
        and not any(
            marker in address
            for marker in ("[", "]", "placeholder", "not configured", "todo", "tbd")
        )
    )


def _start_of_day(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def sends_today(db: AsyncSession, workspace_id: uuid.UUID, now: datetime) -> int:
    stmt = select(func.count(RevenueEngineEvent.id)).where(
        RevenueEngineEvent.workspace_id == workspace_id,
        RevenueEngineEvent.event_type == EAEvent.EMAIL_SENT.value,
        RevenueEngineEvent.occurred_at >= _start_of_day(now),
    )
    return int((await db.execute(stmt)).scalar_one())


async def _already_sent(db: AsyncSession, workspace_id: uuid.UUID, key: str) -> bool:
    stmt = (
        select(RevenueEngineEvent.id)
        .where(
            RevenueEngineEvent.workspace_id == workspace_id,
            RevenueEngineEvent.event_type == EAEvent.EMAIL_SENT.value,
            RevenueEngineEvent.payload["idempotency_key"].astext == key,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).first() is not None


async def _open_action(
    db: AsyncSession, workspace_id: uuid.UUID, key: str, exclude: uuid.UUID | None
) -> bool:
    stmt = select(PendingAction.id).where(
        PendingAction.workspace_id == workspace_id,
        PendingAction.action_type == ACTION_SEND_FIRST_TOUCH,
        PendingAction.status.in_(OPEN_ACTION_STATUSES),
        PendingAction.action_payload["idempotency_key"].astext == key,
    )
    if exclude is not None:
        stmt = stmt.where(PendingAction.id != exclude)
    return (await db.execute(stmt.limit(1))).first() is not None


async def _account_stopped(db: AsyncSession, account: EnterpriseAccount) -> str | None:
    replied = (
        await db.execute(
            select(LeadProspect.id)
            .join(EnterpriseStakeholder, EnterpriseStakeholder.prospect_id == LeadProspect.id)
            .where(
                EnterpriseStakeholder.account_id == account.id,
                (LeadProspect.last_replied_at.is_not(None))
                | (LeadProspect.status.in_(REPLIED_STATUSES)),
            )
            .limit(1)
        )
    ).first()
    if replied is not None:
        return "account_replied"
    event = (
        await db.execute(
            select(RevenueEngineEvent.event_type)
            .where(
                RevenueEngineEvent.workspace_id == account.workspace_id,
                RevenueEngineEvent.event_type.in_(STOP_ACCOUNT_EVENTS),
                RevenueEngineEvent.payload["account_id"].astext == str(account.id),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if event == EAEvent.POSITIVE_REPLY.value:
        return "account_replied"
    if event == EAEvent.LOST.value:
        return "account_lost"
    return None


def _demo_block(commission: DemoCommission, now: datetime) -> str | None:
    if commission.state == CommissionState.REVOKED.value or commission.revoked_at is not None:
        return "demo_revoked"
    if commission.state == CommissionState.EXPIRED.value:
        return "demo_expired"
    if commission.state == CommissionState.DEPLOYED.value and commission.expires_at is not None:
        exp = commission.expires_at
        if (exp if exp.tzinfo else exp.replace(tzinfo=UTC)) <= now:
            return "demo_expired"
    if not is_link_live(commission, now=now):
        return "demo_not_live"
    return None


async def check_send_guards(  # noqa: PLR0911, PLR0912
    db: AsyncSession,
    *,
    cfg: EnterpriseAcquisitionSettings,
    ctx: OutreachContext,
    to: str | None,
    now: datetime,
    stage: str,
    exclude_action_id: uuid.UUID | None = None,
) -> str | None:
    """Return the first block reason, or None when the send may proceed."""
    account, commission, prospect = ctx.account, ctx.commission, ctx.prospect
    if not cfg.enabled:
        return "disabled"
    halted = halt_reason(account, cfg)
    if halted:
        return halted
    if cfg.paused or account.paused:
        return "account_paused"
    if account.excluded or account.status in STOP_ACCOUNT_STATUSES:
        return "account_excluded" if account.status != AccountStatus.LOST.value else "account_lost"
    if (
        commission.account_id != account.id
        or ctx.stakeholder.account_id != account.id
        or commission.workspace_id != account.workspace_id
    ):
        return "account_mismatch"
    demo = _demo_block(commission, now)
    if demo:
        return demo
    if prospect is None or not valid_email(to):
        return "invalid_recipient"
    if not is_allowlisted(cfg, to):
        if not cfg.outreach_live:
            return "not_on_test_allowlist"
        if not postal_address_configured(cfg.postal_address):
            return "missing_postal_address"
    if prospect.status == ProspectStatus.SUPPRESSED or await is_email_suppressed(
        db, account.workspace_id, to
    ):
        return "suppressed"
    if (prospect.bounce_count or 0) > 0:
        return "bounced"
    if prospect.last_replied_at is not None or prospect.status in REPLIED_STATUSES:
        return "replied"
    stopped = await _account_stopped(db, account)
    if stopped:
        return stopped
    key = idempotency_key(commission.id, ctx.stakeholder.id)
    if await _already_sent(db, account.workspace_id, key):
        return "duplicate"
    if stage == "draft" and await _open_action(db, account.workspace_id, key, exclude_action_id):
        return "duplicate"
    if stage == "send" and await sends_today(db, account.workspace_id, now) >= cfg.daily_send_cap:
        return "daily_cap_reached"
    return None


def record_block(
    db: AsyncSession,
    ctx: OutreachContext,
    reason: str,
    *,
    stage: str,
    now: datetime,
    pending_action_id: uuid.UUID | None = None,
) -> None:
    record(
        db,
        workspace_id=ctx.account.workspace_id,
        event=EAEvent.EMAIL_BLOCKED,
        account_id=ctx.account.id,
        commission_id=ctx.commission.id,
        prospect_id=ctx.prospect.id if ctx.prospect else None,
        pending_action_id=pending_action_id,
        payload={
            "reason": reason,
            "stage": stage,
            "stakeholder_id": str(ctx.stakeholder.id),
            "idempotency_key": idempotency_key(ctx.commission.id, ctx.stakeholder.id),
        },
        occurred_at=now,
    )


# --------------------------------------------------------------------------- drafting


def _clean_claim(claim: str) -> str:
    text = scrub(claim, max_chars=280).text.strip()
    return text.rstrip(".")


def make_validator(ctx: OutreachContext) -> Any:
    fact_ids = {str(e.id): e for e in ctx.facts}

    def check(d: FirstTouchDraft) -> None:
        bad = [i for i in d.observation_evidence_ids if i not in fact_ids]
        if bad:
            raise ValueError(f"observation cites unknown or non-fact evidence ids {bad[:3]}")
        if _SUBJECT_PREFIX.search(d.subject):
            raise ValueError("subject must not imply a prior thread (Re:/Fwd:)")
        for field in ("subject", "observation", "demo_explanation", "cta"):
            for rx, label in _BANNED:
                if rx.search(getattr(d, field)):
                    raise ValueError(f"{field} contains disallowed content: {label}")
        cited = " ".join(fact_ids[i].claim for i in d.observation_evidence_ids)
        for number in _DIGITS.findall(d.observation):
            if number.strip(".,") not in cited:
                raise ValueError(f"observation states number {number!r} not in cited evidence")

    return check


def fallback_draft(ctx: OutreachContext) -> FirstTouchDraft:
    fact = next((f for f in ctx.facts if _clean_claim(f.claim)), None)
    if fact is None:
        raise OutreachError("no_verified_fact")
    name = ctx.account.name
    uc = ctx.use_case
    title = uc.title if uc else "an operations workflow"
    flow = (uc.workflows or [{}])[0] if uc else {}
    if isinstance(flow, dict) and flow.get("trigger") and flow.get("outcome"):
        how = f"taking {flow['trigger']} through to {flow['outcome']} in one guided flow"
    else:
        how = "running that workflow end to end in one guided flow"
    return FirstTouchDraft(
        subject=f"Concept demo for {name}: {title}"[:120],
        observation=(
            f"Public materials on {name} note: {_clean_claim(fact.claim)}."
            " That prompted me to sketch how it might be supported operationally."
        )[:500],
        observation_evidence_ids=[str(fact.id)],
        demo_explanation=f"I built a short concept demo of {title.lower()}, {how}."[:400],
        cta=(
            "If it's relevant, would a 15-minute walkthrough be useful? Reply with a time "
            "that suits you, or let me know it's not a priority."
        ),
    )


def _prompt(ctx: OutreachContext) -> str:
    import json

    facts = [{"evidence_id": str(f.id), "claim": _clean_claim(f.claim)} for f in ctx.facts]
    uc = ctx.use_case
    data = {
        "account": {"name": ctx.account.name, "segment": ctx.account.segment},
        "recipient": {"name": ctx.stakeholder.name, "title": ctx.stakeholder.title},
        "verified_facts": facts,
        "demo_use_case": (
            {"title": uc.title, "problem": uc.problem, "workflows": uc.workflows[:2]}
            if uc
            else None
        ),
    }
    return (
        "Write a first-touch cold email to someone we have never contacted. Fields: subject "
        "(plain, descriptive, no Re:/Fwd:, no hype), observation (one or two sentences stating "
        "ONLY claims from verified_facts, citing their ids in observation_evidence_ids), "
        "demo_explanation (one sentence: what the concept demo shows and the outcome), cta "
        "(a low-friction offer of a 15-minute walkthrough). Never imply prior contact, never "
        "promise ROI, savings, percentages or results, and do not include links or a "
        "signature — they are appended for you.\n\n" + json.dumps(data, default=str)
    )


def _first_name(ctx: OutreachContext) -> str:
    if ctx.prospect is not None and ctx.prospect.first_name:
        return ctx.prospect.first_name
    return (ctx.stakeholder.name or "there").split()[0]


def render_email(
    ctx: OutreachContext, draft: FirstTouchDraft, cfg: EnterpriseAcquisitionSettings, unsub: str
) -> tuple[str, str]:
    """(text, html): AI-written parts + fixed demo link, disclosure, signature, footer."""
    sender = cfg.sender
    link = ctx.commission.deployed_url or ""
    paragraphs = [
        f"Hi {_first_name(ctx)},",
        draft.observation,
        draft.demo_explanation,
        f"Demo: {link}\nThe demo is passcode-protected; reply to this email and I'll send "
        "the passcode separately.",
        draft.cta,
        f"To be clear: this is an independent concept demo built by {sender.company_name} "
        f"using synthetic data only. It does not use any {ctx.account.name} data or systems "
        f"and is not affiliated with or endorsed by {ctx.account.name}.",
        f"{sender.from_name}\n{sender.company_name}\n{sender.website}",
    ]
    address = (cfg.postal_address or "").strip() or "[postal address not configured: test send]"
    footer = [sender.company_name, address]
    text = (
        "\n\n".join(paragraphs)
        + "\n\n--\n"
        + "\n".join(footer)
        + f"\nDon't want these emails? Unsubscribe: {unsub}"
    )
    body_html = "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)
    html = (
        '<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5;color:#222">'
        f"{body_html}"
        '<p style="margin-top:24px;font-size:12px;color:#888">'
        f"{'<br>'.join(escape(x) for x in footer)}<br>"
        f'<a href="{escape(unsub, quote=True)}" style="color:#888">Unsubscribe</a></p></div>'
    )
    return text, html


def sender_address(cfg: EnterpriseAcquisitionSettings) -> str:
    return formataddr((cfg.sender.from_name, cfg.sender.from_email))


def headers_for(unsub: str) -> dict[str, str]:
    return list_unsubscribe_headers(unsub)


# --------------------------------------------------------------------------- loading


async def load_context(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    stakeholder_id: uuid.UUID,
    lock: bool = False,
) -> OutreachContext:
    stmt = select(EnterpriseStakeholder).where(
        EnterpriseStakeholder.id == stakeholder_id,
        EnterpriseStakeholder.workspace_id == workspace_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    stakeholder = (await db.execute(stmt)).scalar_one_or_none()
    commission = await db.get(DemoCommission, commission_id)
    if stakeholder is None or commission is None or commission.workspace_id != workspace_id:
        raise OutreachError("not_found")
    account = await db.get(EnterpriseAccount, commission.account_id)
    if account is None or account.workspace_id != workspace_id:
        raise OutreachError("not_found")
    prospect = (
        await db.get(LeadProspect, stakeholder.prospect_id) if stakeholder.prospect_id else None
    )
    if prospect is not None and prospect.workspace_id != workspace_id:
        prospect = None
    use_case = (
        await db.get(EnterpriseUseCase, commission.use_case_id) if commission.use_case_id else None
    )
    facts = list(
        (
            await db.execute(
                select(EnterpriseEvidence)
                .where(
                    EnterpriseEvidence.account_id == account.id,
                    EnterpriseEvidence.kind == EvidenceKind.VERIFIED_FACT.value,
                )
                .order_by(EnterpriseEvidence.confidence.desc(), EnterpriseEvidence.created_at)
            )
        )
        .scalars()
        .all()
    )
    return OutreachContext(account, commission, stakeholder, prospect, use_case, facts)


async def workspace_settings(
    db: AsyncSession, workspace_id: uuid.UUID
) -> EnterpriseAcquisitionSettings:
    ws = await db.get(Workspace, workspace_id)
    return load_settings(ws.settings if ws else None)


# --------------------------------------------------------------------------- queue


async def queue_first_touch(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    stakeholder_id: uuid.UUID,
    use_ai: bool = True,
    now: datetime | None = None,
) -> FirstTouchResult:
    """Draft + park one first-touch email for human approval. Commits.

    Raises :class:`OutreachError` for missing records / no verified fact; guard
    failures return ``status="blocked"`` with an ``ea_email_blocked`` event.
    """
    at = now or datetime.now(UTC)
    cfg = await workspace_settings(db, workspace_id)
    ctx = await load_context(
        db,
        workspace_id=workspace_id,
        commission_id=commission_id,
        stakeholder_id=stakeholder_id,
        lock=True,
    )
    to = ctx.prospect.email if ctx.prospect else None
    reason = await check_send_guards(db, cfg=cfg, ctx=ctx, to=to, now=at, stage="draft")
    if reason:
        record_block(db, ctx, reason, stage="draft", now=at)
        await db.commit()
        return FirstTouchResult(status="blocked", reason=reason)
    if not ctx.facts:
        raise OutreachError("no_verified_fact")

    result = await generate_or_fallback(
        schema=FirstTouchDraft,
        task="First-touch email for an independent concept demo. Facts only from verified_facts.",
        user_prompt=_prompt(ctx),
        fallback=lambda: fallback_draft(ctx),
        validate=make_validator(ctx),
        use_ai=use_ai,
    )
    draft = result.output
    assert ctx.prospect is not None and to is not None
    unsub = unsubscribe_url(workspace_id, to, ctx.prospect.id)
    body_text, body_html = render_email(ctx, draft, cfg, unsub)
    key = idempotency_key(ctx.commission.id, ctx.stakeholder.id)
    drafted = record(
        db,
        workspace_id=workspace_id,
        event=EAEvent.OUTREACH_DRAFTED,
        account_id=ctx.account.id,
        commission_id=ctx.commission.id,
        prospect_id=ctx.prospect.id,
        cost_cents=result.cost_cents,
        payload={
            "stakeholder_id": str(ctx.stakeholder.id),
            "idempotency_key": key,
            "source": result.source,
            "evidence_ids": draft.observation_evidence_ids,
            "test_send": is_allowlisted(cfg, to),
        },
        occurred_at=at,
    )
    payload: dict[str, Any] = {
        "idempotency_key": key,
        "touch": TOUCH_FIRST,
        "account_id": str(ctx.account.id),
        "commission_id": str(ctx.commission.id),
        "stakeholder_id": str(ctx.stakeholder.id),
        "prospect_id": str(ctx.prospect.id),
        "to": to,
        "approval_snapshot": {
            "sender": cfg.sender.model_dump(mode="json"),
            "postal_address": cfg.postal_address,
            "demo_url": ctx.commission.deployed_url,
            "test_send": is_allowlisted(cfg, to),
        },
        "subject": draft.subject,
        "body_text": body_text,
        "body_html": body_html,
        "evidence_ids": draft.observation_evidence_ids,
        "draft_source": result.source,
    }
    # Default engine settings are approval_required: first touches always wait for a human.
    decision, action, _ = await park_or_run(
        db,
        workspace_id=workspace_id,
        engine=RevenueEngineSettings(),
        action_type=ACTION_SEND_FIRST_TOUCH,
        action_payload=payload,
        description=(
            f"Send demo first-touch to {ctx.stakeholder.name} at {ctx.account.name}: "
            f"{draft.subject}"
        )[:500],
        context={
            "account_id": str(ctx.account.id),
            "commission_id": str(ctx.commission.id),
            "draft_source": result.source,
            "test_send": is_allowlisted(cfg, to),
        },
    )
    drafted.pending_action_id = action.id
    await db.commit()
    return FirstTouchResult(
        status=decision,
        action_id=action.id,
        source=result.source,
        subject=draft.subject,
        body_text=body_text,
    )
