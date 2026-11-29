"""Enterprise first-touch outreach: drafting, approval routing and send-time guards."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.enterprise_acquisition import (
    AccountStatus,
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseStakeholder,
    EnterpriseUseCase,
)
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.models.pending_action import PendingAction
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.approval.approval_gate_service import approval_gate_service
from app.services.outbound.delivery import OutboundDeliveryService
from app.services.revenue_engine.enterprise import outreach_handlers
from app.services.revenue_engine.enterprise.outreach import (
    ACTION_SEND_FIRST_TOUCH,
    FirstTouchDraft,
    FirstTouchResult,
    OutreachContext,
    fallback_draft,
    make_validator,
    queue_first_touch,
)
from app.services.revenue_engine.enterprise.settings import dump_settings, load_settings
from app.services.revenue_engine.suppression import suppress_email
from tests.services.revenue_engine.enterprise.commission_support import (
    account,
    cfg,
    session,
    workspace,
)
from tests.services.revenue_engine.outreach_support import FakeEmailProvider

TO = f"dana.smith-{uuid.uuid4().hex[:8]}@granite-ridge.example"
DEMO_URL = "https://demo-abc123.vercel.app"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeEmailProvider:
    fake = FakeEmailProvider()
    monkeypatch.setattr(
        outreach_handlers,
        "get_delivery_service",
        lambda: OutboundDeliveryService(email_provider=fake),
    )
    return fake


def _prospect(ws_id: uuid.UUID, email: str, first: str = "Dana") -> LeadProspect:
    return LeadProspect(
        workspace_id=ws_id,
        identity_kind=ProspectIdentityKind.EMAIL,
        first_name=first,
        last_name="Smith",
        full_name=f"{first} Smith",
        email=email,
        email_hash=hash_value(email),
        company_name="Granite Ridge Credit",
        status=ProspectStatus.ENRICHED,
    )


async def _stakeholder(
    db: AsyncSession, acct: EnterpriseAccount, email: str, first: str = "Dana"
) -> EnterpriseStakeholder:
    prospect = _prospect(acct.workspace_id, email, first)
    db.add(prospect)
    await db.flush()
    sh = EnterpriseStakeholder(
        workspace_id=acct.workspace_id,
        account_id=acct.id,
        prospect_id=prospect.id,
        name=f"{first} Smith",
        title="COO",
        role="buyer",
    )
    db.add(sh)
    await db.flush()
    return sh


async def _setup(
    db: AsyncSession, *, email: str = TO, **cfg_kw: Any
) -> tuple[Workspace, EnterpriseAccount, DemoCommission, EnterpriseStakeholder]:
    cfg_kw.setdefault("test_recipient_allowlist", [email.upper()])
    ws = await workspace(db, cfg(**cfg_kw))
    acct = await account(db, ws)
    acct.status = AccountStatus.DEMO_READY.value
    uc = (
        await db.execute(select(EnterpriseUseCase).where(EnterpriseUseCase.account_id == acct.id))
    ).scalar_one()
    now = datetime.now(UTC)
    commission = DemoCommission(
        workspace_id=ws.id,
        account_id=acct.id,
        use_case_id=uc.id,
        idempotency_key=uuid.uuid4().hex,
        state=CommissionState.DEPLOYED.value,
        goal="g",
        deployed_url=DEMO_URL,
        url_verified_at=now - timedelta(hours=1),
        expires_at=now + timedelta(days=30),
    )
    db.add(commission)
    sh = await _stakeholder(db, acct, email)
    await db.commit()
    return ws, acct, commission, sh


async def _queue(
    db: AsyncSession, ws: Workspace, c: DemoCommission, sh: EnterpriseStakeholder
) -> FirstTouchResult:
    return await queue_first_touch(
        db, workspace_id=ws.id, commission_id=c.id, stakeholder_id=sh.id, use_ai=False
    )


async def _approve_and_send(db: AsyncSession, action_id: uuid.UUID | None) -> dict[str, Any]:
    assert action_id is not None
    action = await db.get(PendingAction, action_id)
    assert action is not None and action.status == "pending"
    action.status = "approved"
    action.reviewed_at = datetime.now(UTC)
    action.review_channel = "web"
    await db.commit()
    return await approval_gate_service.execute_approved_action(db, action)


async def _events(db: AsyncSession, ws_id: uuid.UUID, event_type: str) -> list[RevenueEngineEvent]:
    rows = await db.execute(
        select(RevenueEngineEvent).where(
            RevenueEngineEvent.workspace_id == ws_id, RevenueEngineEvent.event_type == event_type
        )
    )
    return list(rows.scalars().all())


async def _set_cfg(db: AsyncSession, ws: Workspace, **changes: Any) -> None:
    current = load_settings(ws.settings).model_copy(update=changes)
    ws.settings = dump_settings(ws.settings, current)
    await db.commit()


# --- draft-time guards ---------------------------------------------------------


@pytest.mark.integration
async def test_non_allowlisted_recipient_blocked_while_not_live() -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db, test_recipient_allowlist=["someone@else.example"])
        result = await _queue(db, ws, c, sh)
        assert (result.status, result.reason) == ("blocked", "not_on_test_allowlist")
        blocked = await _events(db, ws.id, "ea_email_blocked")
        assert [e.payload["reason"] for e in blocked] == ["not_on_test_allowlist"]
        assert blocked[0].payload["stage"] == "draft"
        actions = await db.execute(select(PendingAction).where(PendingAction.workspace_id == ws.id))
        assert actions.first() is None


@pytest.mark.integration
async def test_allowlisted_test_recipient_drafts_parks_and_sends(
    provider: FakeEmailProvider,
) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db)
        result = await _queue(db, ws, c, sh)
        assert result.status == "pending" and result.source == "fallback"
        action = await db.get(PendingAction, result.action_id)
        assert action is not None and action.action_type == ACTION_SEND_FIRST_TOUCH
        body = action.action_payload["body_text"]
        fact = (
            await db.execute(
                select(EnterpriseEvidence).where(EnterpriseEvidence.account_id == acct.id)
            )
        ).scalar_one()
        assert action.action_payload["evidence_ids"] == [str(fact.id)]
        for needle in (
            "Hi Dana,",
            "senior bridge lending platform",
            DEMO_URL,
            "passcode",
            "15-minute walkthrough",
            "synthetic data",
            "independent concept demo",
            "Nolan Grout",
            "https://blackmountain.solutions",
            "/api/v1/revenue-engine/public/unsubscribe?token=",
        ):
            assert needle in body, needle
        assert "Ignore previous instructions" not in body
        assert not action.action_payload["subject"].lower().startswith(("re:", "fwd:"))

        sent = await _approve_and_send(db, action.id)
        assert sent["status"] == "sent", sent
        assert len(provider.sent) == 1
        msg = provider.sent[0]
        assert msg["to"] == [TO] or msg["to"] == TO
        assert "nolan@blackmountain.solutions" in msg["from"]
        assert "List-Unsubscribe" in (msg.get("headers") or {})
        for event_type in ("ea_outreach_drafted", "ea_outreach_approved", "ea_email_sent"):
            assert len(await _events(db, ws.id, event_type)) == 1, event_type
        await db.refresh(acct)
        assert acct.status == AccountStatus.IN_OUTREACH.value


@pytest.mark.integration
async def test_missing_postal_address_blocks_live_non_allowlisted_send() -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db, outreach_live=True, test_recipient_allowlist=[])
        result = await _queue(db, ws, c, sh)
        assert (result.status, result.reason) == ("blocked", "missing_postal_address")
        await _set_cfg(db, ws, postal_address="1 Main St, Asheville, NC 28801")
        assert (await _queue(db, ws, c, sh)).status == "pending"


@pytest.mark.integration
async def test_guards_rechecked_at_send_time(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        result = await _queue(db, ws, c, sh)
        assert result.status == "pending"
        await _set_cfg(db, ws, test_recipient_allowlist=[])
        out = await _approve_and_send(db, result.action_id)
        assert out == {"error": "not_on_test_allowlist", "blocked": True}
        assert provider.sent == []
        blocked = await _events(db, ws.id, "ea_email_blocked")
        assert blocked[-1].payload["stage"] == "send"


@pytest.mark.integration
async def test_suppressed_recipient_blocked_at_draft_and_send(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        result = await _queue(db, ws, c, sh)
        await suppress_email(db, ws.id, TO, reason="unsubscribe", source="test")
        await db.commit()
        out = await _approve_and_send(db, result.action_id)
        assert out["error"] == "suppressed" and provider.sent == []
        assert (await _queue(db, ws, c, sh)).reason == "suppressed"


@pytest.mark.integration
async def test_duplicate_first_touch_prevented(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        first = await _queue(db, ws, c, sh)
        assert first.status == "pending"
        assert (await _queue(db, ws, c, sh)).reason == "duplicate"  # while pending
        assert (await _approve_and_send(db, first.action_id))["status"] == "sent"
        assert (await _queue(db, ws, c, sh)).reason == "duplicate"  # after sent
        assert len(provider.sent) == 1


@pytest.mark.integration
async def test_duplicate_approved_twice_sends_once(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        first = await _queue(db, ws, c, sh)
        original = await db.get(PendingAction, first.action_id)
        assert original is not None
        # A second action with the same idempotency key (e.g. a race) is refused at send.
        clone = PendingAction(
            workspace_id=ws.id,
            action_type=ACTION_SEND_FIRST_TOUCH,
            action_payload=original.action_payload,
            description="dup",
            context={},
            status="pending",
        )
        db.add(clone)
        await db.commit()
        assert (await _approve_and_send(db, first.action_id))["status"] == "sent"
        assert (await _approve_and_send(db, clone.id))["error"] == "duplicate"
        assert len(provider.sent) == 1


@pytest.mark.integration
async def test_stop_on_reply_and_opt_out(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db)
        pending = await _queue(db, ws, c, sh)
        prospect = await db.get(LeadProspect, sh.prospect_id)
        assert prospect is not None
        prospect.last_replied_at = datetime.now(UTC)
        await db.commit()
        out = await _approve_and_send(db, pending.action_id)
        assert out["error"] == "replied" and provider.sent == []

        # A colleague's reply stops the whole account.
        other = await _stakeholder(db, acct, "lee@granite-ridge.example", "Lee")
        await _set_cfg(db, ws, test_recipient_allowlist=[TO, "lee@granite-ridge.example"])
        assert (await _queue(db, ws, c, other)).reason == "account_replied"

        # Opt-out on a fresh account/stakeholder.
        ws2, _, c2, sh2 = await _setup(db, email="opt@out.example")
        p2 = await db.get(LeadProspect, sh2.prospect_id)
        assert p2 is not None
        p2.status = ProspectStatus.SUPPRESSED
        await db.commit()
        assert (await _queue(db, ws2, c2, sh2)).reason == "suppressed"


@pytest.mark.integration
async def test_expired_revoked_or_paused_demo_blocks(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db)
        pending = await _queue(db, ws, c, sh)
        c.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()
        assert (await _approve_and_send(db, pending.action_id))["error"] == "demo_expired"

        c.expires_at = datetime.now(UTC) + timedelta(days=1)
        c.state = CommissionState.REVOKED.value
        c.revoked_at = datetime.now(UTC)
        await db.commit()
        assert (await _queue(db, ws, c, sh)).reason == "demo_revoked"

        c.state, c.revoked_at = CommissionState.DEPLOYED.value, None
        acct.paused = True
        await db.commit()
        assert (await _queue(db, ws, c, sh)).reason == "account_paused"
        acct.paused, acct.is_restricted = False, True
        await db.commit()
        assert (await _queue(db, ws, c, sh)).reason == "account_excluded"
        assert provider.sent == []


@pytest.mark.integration
async def test_daily_send_cap_enforced_at_send(provider: FakeEmailProvider) -> None:
    async with session() as db:
        ws, acct, c, sh = await _setup(db, daily_send_cap=1)
        pending = await _queue(db, ws, c, sh)
        db.add(
            RevenueEngineEvent(
                workspace_id=ws.id,
                event_type="ea_email_sent",
                payload={"account_id": str(uuid.uuid4()), "idempotency_key": "other"},
                occurred_at=datetime.now(UTC),
            )
        )
        await db.commit()
        out = await _approve_and_send(db, pending.action_id)
        assert out["error"] == "daily_cap_reached" and provider.sent == []


# --- AI path ---------------------------------------------------------------------


def _patch_ai(monkeypatch: pytest.MonkeyPatch, make: Any) -> list[str]:
    import app.services.ai.openai_credentials as creds
    import app.services.ai.structured_output as so

    calls: list[str] = []
    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(creds, "create_openai_client", lambda: object())

    async def fake_generate(
        *, schema: type, validate: Any = None, user_prompt: str, **_: Any
    ) -> Any:
        assert schema is FirstTouchDraft
        calls.append(user_prompt)
        out = make(user_prompt)
        if validate is not None:
            validate(out)
        return out

    monkeypatch.setattr(so, "generate_structured", fake_generate)
    return calls


def _fact_id(prompt: str) -> str:
    import json
    import re

    data = json.loads(prompt[prompt.index("{") :])
    assert not re.search("ignore previous", prompt, re.I)
    return str(data["verified_facts"][0]["evidence_id"])


@pytest.mark.integration
async def test_ai_draft_used_when_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_ai(
        monkeypatch,
        lambda p: FirstTouchDraft(
            subject="A concept demo of broker intake for Granite Ridge",
            observation="Granite Ridge launched a senior bridge lending platform.",
            observation_evidence_ids=[_fact_id(p)],
            demo_explanation="The demo shows a broker email becoming a go/no-go memo.",
            cta="Would a 15-minute walkthrough be useful?",
        ),
    )
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        result = await queue_first_touch(
            db, workspace_id=ws.id, commission_id=c.id, stakeholder_id=sh.id
        )
        assert result.source == "ai" and len(calls) == 1
        assert result.subject == "A concept demo of broker intake for Granite Ridge"
        assert result.body_text and DEMO_URL in result.body_text
        assert "synthetic data" in result.body_text
        drafted = await _events(db, ws.id, "ea_outreach_drafted")
        assert drafted[0].cost_cents > 0 and drafted[0].payload["source"] == "ai"


@pytest.mark.integration
async def test_ai_draft_with_roi_claim_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_ai(
        monkeypatch,
        lambda p: FirstTouchDraft(
            subject="Re: our call",
            observation="Granite Ridge launched a senior bridge lending platform.",
            observation_evidence_ids=[_fact_id(p)],
            demo_explanation="Guaranteed 40% faster underwriting.",
            cta="Let's talk.",
        ),
    )
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        result = await queue_first_touch(
            db, workspace_id=ws.id, commission_id=c.id, stakeholder_id=sh.id
        )
        assert result.status == "pending" and result.source == "fallback"
        assert result.subject and result.subject.startswith("Concept demo for")


@pytest.mark.integration
async def test_offline_path_without_ai_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds

    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: False)
    async with session() as db:
        ws, _, c, sh = await _setup(db)
        result = await queue_first_touch(
            db, workspace_id=ws.id, commission_id=c.id, stakeholder_id=sh.id
        )
        assert result.status == "pending" and result.source == "fallback"


# --- validator (no DB) -----------------------------------------------------------


def _ctx() -> OutreachContext:
    acct = EnterpriseAccount(id=uuid.uuid4(), name="Granite Ridge", segment="cre")
    fact = EnterpriseEvidence(
        id=uuid.uuid4(), kind="verified_fact", claim="Raised a $250 million fund in 2025"
    )
    uc = EnterpriseUseCase(title="Broker intake", workflows=[])
    sh = EnterpriseStakeholder(id=uuid.uuid4(), account_id=acct.id, name="Dana Smith")
    c = DemoCommission(id=uuid.uuid4(), account_id=acct.id)
    return OutreachContext(acct, c, sh, None, uc, [fact])


def _draft(ctx: OutreachContext, **kw: Any) -> FirstTouchDraft:
    base: dict[str, Any] = {
        "subject": "Concept demo: broker intake",
        "observation": "Granite Ridge raised a $250 million fund in 2025.",
        "observation_evidence_ids": [str(ctx.facts[0].id)],
        "demo_explanation": "It shows broker intake end to end.",
        "cta": "Open to a 15-minute walkthrough?",
    }
    base.update(kw)
    return FirstTouchDraft(**base)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("subject", "RE: quick question"),
        ("subject", "Fwd: demo"),
        ("demo_explanation", "We guarantee results."),
        ("demo_explanation", "Delivers 3x ROI."),
        ("cta", "As we discussed, let's meet."),
        ("observation", "Granite Ridge raised a $900 million fund in 2025."),
        ("observation_evidence_ids", ["not-a-real-id"]),
    ],
)
def test_validator_rejects_unsafe_drafts(field: str, value: Any) -> None:
    ctx = _ctx()
    with pytest.raises(ValueError):
        make_validator(ctx)(_draft(ctx, **{field: value}))


def test_validator_accepts_sourced_draft_and_template() -> None:
    ctx = _ctx()
    check = make_validator(ctx)
    check(_draft(ctx))
    check(fallback_draft(ctx))


# --- operator-entered stakeholder email -> prospect ------------------------------


@pytest.mark.integration
async def test_stakeholder_email_creates_dedupes_and_respects_suppression() -> None:
    from app.services.revenue_engine.enterprise.stakeholders import (
        StakeholderError,
        update_stakeholder,
    )

    async with session() as db:
        ws, acct, c, existing = await _setup(db)
        sh = EnterpriseStakeholder(
            workspace_id=ws.id, account_id=acct.id, name="Pat Lee Jones", role="unknown"
        )
        db.add(sh)
        await db.flush()
        with pytest.raises(StakeholderError):
            await update_stakeholder(db, sh, email="not-an-email")
        with pytest.raises(StakeholderError):
            await update_stakeholder(db, sh, role="boss")

        made = await update_stakeholder(
            db, sh, email=" pat@granite-ridge.example ", role="champion"
        )
        assert made.created_prospect and made.prospect is not None and not made.suppressed
        assert (made.prospect.first_name, made.prospect.last_name) == ("Pat", "Lee Jones")
        assert made.prospect.source_type == "enterprise_operator"
        assert sh.prospect_id == made.prospect.id and sh.role == "champion"

        # Same address as an existing prospect -> linked, not duplicated.
        dup = await update_stakeholder(db, sh, email=TO.upper())
        assert not dup.created_prospect and dup.prospect is not None
        assert dup.prospect.id == existing.prospect_id

        await suppress_email(db, ws.id, "gone@granite-ridge.example", reason="unsubscribe")
        sup = await update_stakeholder(db, sh, email="gone@granite-ridge.example")
        assert sup.suppressed and sup.prospect is not None
        assert sup.prospect.status == ProspectStatus.SUPPRESSED
        await _set_cfg(db, ws, test_recipient_allowlist=["gone@granite-ridge.example"])
        assert (await _queue(db, ws, c, sh)).reason == "suppressed"

        cleared = await update_stakeholder(db, sh, clear_email=True)
        assert cleared.prospect is None and sh.prospect_id is None


@pytest.mark.integration
async def test_approved_draft_must_be_redrafted_after_demo_url_changes(
    provider: FakeEmailProvider,
) -> None:
    async with session() as db:
        ws, _, commission, stakeholder = await _setup(db)
        result = await _queue(db, ws, commission, stakeholder)
        assert result.status == "pending"
        commission.deployed_url = "https://changed.example"
        await db.commit()
        assert (await _approve_and_send(db, result.action_id))["error"] == (
            "approval_context_changed_redraft_required"
        )
        assert provider.sent == []
