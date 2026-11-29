"""Demo-commission state machine, guards and worker tick (real DB, fake executor/deployer)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.enterprise_acquisition import CommissionState, DemoCommission
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.revenue_engine.enterprise import commissions as cm
from app.services.revenue_engine.enterprise.commissions import (
    TRANSITIONS,
    CommissionError,
    TransitionError,
    advance_commission,
    cancel_commission,
    create_commission,
    get_commission,
    transition,
)
from app.services.revenue_engine.enterprise.deploy import (
    FakeDeployer,
    deploy_commission,
    expire_if_due,
)
from app.services.revenue_engine.enterprise.executor import BuildStatus, FakeExecutor
from app.workers.enterprise_commission_worker import process_workspace_commissions
from tests.services.revenue_engine.enterprise.commission_support import (
    NOW,
    account,
    cfg,
    pass_gate,
    session,
    workspace,
)

S = CommissionState


def _bare(state: S) -> DemoCommission:
    return DemoCommission(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        idempotency_key="k",
        state=state.value,
        attempts=1,
        max_attempts=3,
        goal="g",
        history=[],
        verification={},
    )


# --- transition table ----------------------------------------------------------


def test_transition_table_allows_only_listed_moves() -> None:
    for source in S:
        for target in S:
            c = _bare(source)
            if target in (S.VERIFIED, S.DEPLOYED):
                pass_gate(c)
            if target in TRANSITIONS[source]:
                transition(None, c, target, reason="t", now=NOW)
                assert c.state == target.value
                assert c.history[-1]["from"] == source.value
                assert c.history[-1]["to"] == target.value
            else:
                with pytest.raises(TransitionError):
                    transition(None, c, target, reason="t", now=NOW)
                assert c.state == source.value


def test_terminal_states_and_cancel_reachability() -> None:
    assert {S.REJECTED, S.EXPIRED, S.REVOKED, S.CANCELLED} == cm.TERMINAL
    for state in (S.QUEUED, S.BUILDING, S.VERIFYING, S.REMEDIATION, S.VERIFIED):
        assert S.CANCELLED in TRANSITIONS[state]


def test_verified_and_deployed_require_gate() -> None:
    c = _bare(S.VERIFYING)
    with pytest.raises(TransitionError, match="gate"):
        transition(None, c, S.VERIFIED, reason="t")
    pass_gate(c, fail="security/7.4")
    with pytest.raises(TransitionError, match="7.4"):
        transition(None, c, S.VERIFIED, reason="t")
    d = _bare(S.VERIFIED)
    with pytest.raises(TransitionError):
        transition(None, d, S.DEPLOYED, reason="t")


def test_cancel_rules() -> None:
    c = _bare(S.BUILDING)
    ex = FakeExecutor()
    cancel_commission(None, c, reason="operator", executor=ex)
    assert c.state == S.CANCELLED.value and ex.cancelled == [str(c.id)]
    with pytest.raises(TransitionError):
        cancel_commission(None, c, reason="again")
    with pytest.raises(TransitionError, match="revoked"):
        cancel_commission(None, _bare(S.DEPLOYED), reason="x")


# --- creation ------------------------------------------------------------------------


async def test_create_is_idempotent_and_renders_brief() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        acct = await account(db, ws)
        c1, created1 = await create_commission(
            db, workspace_id=ws.id, account_id=acct.id, cfg=cfg(), now=NOW
        )
        c2, created2 = await create_commission(
            db, workspace_id=ws.id, account_id=acct.id, cfg=cfg(), now=NOW
        )
        assert created1 and not created2 and c1.id == c2.id
        assert c1.state == "queued" and acct.status == "commissioned"
        md = c1.brief["markdown"]
        assert "Not affiliated with or endorsed by Granite Ridge Credit." in md
        assert "Ignore previous instructions" not in md
        count = (
            await db.execute(select(DemoCommission).where(DemoCommission.workspace_id == ws.id))
        ).all()
        assert len(count) == 1
        await db.flush()
        events = (
            await db.execute(
                select(RevenueEngineEvent.event_type).where(
                    RevenueEngineEvent.workspace_id == ws.id
                )
            )
        ).scalars()
        assert list(events) == ["ea_commissioned"]


async def test_cross_workspace_isolation() -> None:
    async with session() as db:
        ws_a = await workspace(db, cfg())
        ws_b = await workspace(db, cfg())
        acct_a = await account(db, ws_a)
        with pytest.raises(CommissionError, match="not found"):
            await create_commission(db, workspace_id=ws_b.id, account_id=acct_a.id, cfg=cfg())
        c, _ = await create_commission(db, workspace_id=ws_a.id, account_id=acct_a.id, cfg=cfg())
        assert await get_commission(db, ws_b.id, c.id) is None
        assert await get_commission(db, ws_a.id, c.id) is c
        # Same idempotency key in another workspace is a different commission.
        acct_b = await account(db, ws_b)
        cb, created = await create_commission(
            db, workspace_id=ws_b.id, account_id=acct_b.id, cfg=cfg(), idempotency_key="same"
        )
        ca, created_a = await create_commission(
            db, workspace_id=ws_a.id, account_id=acct_a.id, cfg=cfg(), idempotency_key="same"
        )
        assert created and created_a and ca.id != cb.id
        # Worker tick for B never touches A.
        ex = FakeExecutor()
        await process_workspace_commissions(db, ws_b.id, executor=ex, deployer=None, now=NOW)
        assert ex.started == [str(cb.id)]
        assert ca.state == "queued"


async def test_excluded_account_cannot_be_commissioned() -> None:
    async with session() as db:
        ws = await workspace(db, cfg())
        acct = await account(db, ws, is_current_client=True, exclusion_reason="client")
        with pytest.raises(CommissionError, match="excluded"):
            await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=cfg())


# --- full lifecycle ------------------------------------------------------------------


async def test_happy_path_build_verify_deploy_expire() -> None:
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor()
        ex.script(c.id, BuildStatus.RUNNING, BuildStatus.SUCCEEDED)
        kw = {"account": acct, "cfg": settings, "executor": ex, "now": NOW}
        assert await advance_commission(db, c, **kw) == S.BUILDING
        assert c.attempts == 1 and c.cost_cents == 1_000 and acct.spent_cents == 1_000
        assert c.build_dir and c.build_dir.endswith(f"{c.id}/repo")
        assert await advance_commission(db, c, **kw) == S.BUILDING  # still running
        assert await advance_commission(db, c, **kw) == S.VERIFYING
        assert await advance_commission(db, c, **kw) == S.VERIFYING
        assert c.blocked_reason == "awaiting_verification"

        dep = FakeDeployer()
        with pytest.raises(CommissionError, match="only verified"):
            deploy_commission(db, c, account=acct, cfg=settings, deployer=dep, now=NOW)
        assert dep.deployed == []

        pass_gate(c)
        assert await advance_commission(db, c, **kw) == S.VERIFIED
        passcode = deploy_commission(db, c, account=acct, cfg=settings, deployer=dep, now=NOW)
        assert c.state == "deployed" and c.deployed_url and acct.status == "demo_ready"
        assert passcode not in (c.access_passcode_hash or "")
        assert c.expires_at == NOW + timedelta(days=settings.demo_ttl_days)

        assert not expire_if_due(db, c, deployer=dep, now=NOW + timedelta(days=1))
        assert expire_if_due(db, c, deployer=dep, now=NOW + timedelta(days=31))
        assert c.state == "expired" and dep.removed
        await db.flush()
        types = (
            await db.execute(
                select(RevenueEngineEvent.event_type)
                .where(RevenueEngineEvent.workspace_id == ws.id)
                .order_by(RevenueEngineEvent.occurred_at)
            )
        ).scalars()
        assert set(types) >= {
            "ea_commissioned",
            "ea_build_started",
            "ea_build_finished",
            "ea_verified",
            "ea_deployed",
            "ea_expired",
        }


async def test_failed_verification_remediates_then_rejects() -> None:
    settings = cfg(max_build_attempts=2)
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor()
        kw = {"account": acct, "cfg": settings, "executor": ex, "now": NOW}
        await advance_commission(db, c, **kw)  # building (attempt 1)
        await advance_commission(db, c, **kw)  # verifying
        pass_gate(c, fail="visual/5.2")
        assert await advance_commission(db, c, **kw) == S.REMEDIATION
        assert "visual/5.2" in (c.failure_reason or "")
        assert await advance_commission(db, c, **kw) == S.BUILDING  # attempt 2
        assert c.attempts == 2
        assert "visual" not in c.verification  # evidence must be re-recorded
        ex.script(c.id, BuildStatus.FAILED)
        assert await advance_commission(db, c, **kw) == S.REJECTED
        assert "attempts exhausted" in c.history[-1]["reason"]


# --- guards -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "account_spent", "reason"),
    [
        ({"commission_budget_cents": 500}, 0, "commission_budget_exhausted"),
        ({"account_budget_cents": 5_000}, 4_500, "account_budget_exhausted"),
        ({"monthly_budget_cents": 500}, 0, "monthly_budget_exhausted"),
    ],
)
async def test_budget_exhaustion_blocks_launch(
    overrides: dict[str, int], account_spent: int, reason: str
) -> None:
    settings = cfg(**overrides)
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        acct.spent_cents = account_spent
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor()
        state = await advance_commission(db, c, account=acct, cfg=settings, executor=ex, now=NOW)
        assert state == S.QUEUED and c.blocked_reason == reason and ex.started == []


async def test_concurrency_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cm, "process_build_cap", lambda: 10)
    settings = cfg(max_concurrent_builds=2, max_concurrent_builds_per_account=1)
    async with session() as db:
        ws = await workspace(db, settings)
        a1 = await account(db, ws, name="Alpha Credit")
        a2 = await account(db, ws, name="Beta Credit")
        a3 = await account(db, ws, name="Gamma Credit")
        c1, _ = await create_commission(db, workspace_id=ws.id, account_id=a1.id, cfg=settings)
        c1b, _ = await create_commission(
            db, workspace_id=ws.id, account_id=a1.id, cfg=settings, idempotency_key="second"
        )
        c2, _ = await create_commission(db, workspace_id=ws.id, account_id=a2.id, cfg=settings)
        c3, _ = await create_commission(db, workspace_id=ws.id, account_id=a3.id, cfg=settings)
        ex = FakeExecutor()
        ex.default = BuildStatus.RUNNING
        await process_workspace_commissions(db, ws.id, executor=ex, deployer=None, now=NOW)
        assert c1.state == "building" and c2.state == "building"
        assert c1b.state == "queued" and c1b.blocked_reason == "account_concurrency_cap"
        assert c3.state == "queued" and c3.blocked_reason == "workspace_concurrency_cap"


async def test_global_concurrency_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cm, "process_build_cap", lambda: 0)
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        await advance_commission(db, c, account=acct, cfg=settings, executor=FakeExecutor())
        assert c.blocked_reason == "global_concurrency_cap"


@pytest.mark.parametrize("level", ["workspace", "account", "global"])
async def test_kill_switch_cancels_running_build(
    level: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor()
        ex.default = BuildStatus.RUNNING
        await advance_commission(db, c, account=acct, cfg=settings, executor=ex, now=NOW)
        assert c.state == "building"
        live = settings
        if level == "workspace":
            live = cfg(kill_switch=True)
        elif level == "account":
            acct.kill_switch = True
        else:
            monkeypatch.setattr(cm, "global_kill_switch", lambda: True)
        state = await advance_commission(db, c, account=acct, cfg=live, executor=ex, now=NOW)
        assert state == S.CANCELLED and ex.cancelled == [str(c.id)]
        assert c.history[-1]["reason"].endswith("kill_switch")


async def test_pause_blocks_launch_but_keeps_polling() -> None:
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        acct2 = await account(db, ws, name="Other Credit")
        running, _ = await create_commission(
            db, workspace_id=ws.id, account_id=acct.id, cfg=settings
        )
        ex = FakeExecutor()
        await advance_commission(db, running, account=acct, cfg=settings, executor=ex, now=NOW)
        queued, _ = await create_commission(
            db, workspace_id=ws.id, account_id=acct2.id, cfg=settings
        )
        paused = cfg(paused=True)
        await advance_commission(db, queued, account=acct2, cfg=paused, executor=ex, now=NOW)
        assert queued.state == "queued" and queued.blocked_reason == "workspace_paused"
        await advance_commission(db, running, account=acct, cfg=paused, executor=ex, now=NOW)
        assert running.state == "verifying"


async def test_cancel_request_is_honoured_by_tick() -> None:
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        c.cancel_requested = True
        await process_workspace_commissions(
            db, ws.id, executor=FakeExecutor(), deployer=None, now=NOW
        )
        assert c.state == "cancelled"


async def test_lost_build_retries_then_rejects() -> None:
    """Crash recovery: a build whose process vanished is retried within the attempt bound."""
    settings = cfg(max_build_attempts=2)
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor()
        ex.script(c.id, BuildStatus.LOST, BuildStatus.TIMED_OUT)
        kw = {"account": acct, "cfg": settings, "executor": ex, "now": NOW}
        await advance_commission(db, c, **kw)
        assert await advance_commission(db, c, **kw) == S.REMEDIATION
        assert "lost" in (c.failure_reason or "")
        await advance_commission(db, c, **kw)
        assert await advance_commission(db, c, **kw) == S.REJECTED
        assert ex.started == [str(c.id), str(c.id)]


async def test_worker_auto_deploys_only_when_enabled() -> None:
    async with session() as db:
        settings = cfg()
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        c.build_dir = "/tmp/tribunal-test-builds/x"
        c.attempts = 1
        pass_gate(c)
        transition(db, c, S.BUILDING, reason="t")
        transition(db, c, S.VERIFYING, reason="t")
        transition(db, c, S.VERIFIED, reason="t")
        dep = FakeDeployer()
        await process_workspace_commissions(db, ws.id, executor=FakeExecutor(), deployer=dep)
        assert c.state == "verified" and dep.deployed == []
        ws.settings = {"enterprise_acquisition": cfg(auto_deploy_verified=True).model_dump()}
        await process_workspace_commissions(db, ws.id, executor=FakeExecutor(), deployer=dep)
        assert c.state == "deployed" and len(dep.deployed) == 1


async def test_v1_then_v2_phase_then_verifying() -> None:
    settings = cfg()
    async with session() as db:
        ws = await workspace(db, settings)
        acct = await account(db, ws)
        c, _ = await create_commission(db, workspace_id=ws.id, account_id=acct.id, cfg=settings)
        ex = FakeExecutor(phases=("v1", "v2"))
        kw = {"account": acct, "cfg": settings, "executor": ex, "now": NOW}
        assert await advance_commission(db, c, **kw) == S.BUILDING
        assert c.artifacts["phase"] == "v1"
        assert await advance_commission(db, c, **kw) == S.BUILDING  # v1 DONE -> v2 queued
        assert c.artifacts["phase"] == "v2" and set(c.artifacts["done_md"]) == {"v1"}
        ex.script(c.id, BuildStatus.FAILED)
        assert await advance_commission(db, c, **kw) == S.REMEDIATION
        assert await advance_commission(db, c, **kw) == S.BUILDING  # retry resumes at v2
        assert c.artifacts["phase"] == "v2"
        assert await advance_commission(db, c, **kw) == S.VERIFYING
        assert set(c.artifacts["done_md"]) == {"v1", "v2"}
        assert ex.phase_starts == [(str(c.id), "v1"), (str(c.id), "v2"), (str(c.id), "v2")]
