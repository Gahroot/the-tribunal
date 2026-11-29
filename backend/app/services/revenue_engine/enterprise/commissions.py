"""Durable demo-commission state machine (PRD §6, §12).

States and the only allowed moves (:data:`TRANSITIONS`)::

    queued      -> building | cancelled
    building    -> verifying | remediation | rejected | cancelled
    verifying   -> verified | remediation | rejected | cancelled
    remediation -> building | rejected | cancelled
    verified    -> deployed | cancelled
    deployed    -> expired | revoked
    rejected, expired, revoked, cancelled: terminal

``building -> remediation/rejected`` covers failed / lost / timed-out builds;
``rejected`` is used once ``attempts`` reaches ``max_attempts``. Every move
appends a history entry and a funnel event. ``verified`` and ``deployed``
additionally require the independent verification gate to pass.

Launch guards (checked each time a queued/remediation job would start): global,
workspace and account kill switch + pause, exclusions, attempt bound,
per-commission / per-account / monthly budget, and process-wide / workspace /
per-account concurrency caps. A blocked job stays put with ``blocked_reason``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseStakeholder,
    EnterpriseUseCase,
)
from app.services.revenue_engine.enterprise import events
from app.services.revenue_engine.enterprise.events import EAEvent
from app.services.revenue_engine.enterprise.executor import BuildStatus, Executor
from app.services.revenue_engine.enterprise.prd_author import author_brief
from app.services.revenue_engine.enterprise.settings import (
    EnterpriseAcquisitionSettings,
    build_root,
    global_kill_switch,
    process_build_cap,
)
from app.services.revenue_engine.enterprise.verification import (
    clear_for_new_attempt,
    commission_gate,
)

S = CommissionState

TRANSITIONS: dict[CommissionState, frozenset[CommissionState]] = {
    S.QUEUED: frozenset({S.BUILDING, S.CANCELLED}),
    S.BUILDING: frozenset({S.VERIFYING, S.REMEDIATION, S.REJECTED, S.CANCELLED}),
    S.VERIFYING: frozenset({S.VERIFIED, S.REMEDIATION, S.REJECTED, S.CANCELLED}),
    S.REMEDIATION: frozenset({S.BUILDING, S.REJECTED, S.CANCELLED}),
    S.VERIFIED: frozenset({S.DEPLOYED, S.CANCELLED}),
    S.DEPLOYED: frozenset({S.EXPIRED, S.REVOKED}),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
    S.REVOKED: frozenset(),
    S.CANCELLED: frozenset(),
}
TERMINAL = frozenset(s for s, nxt in TRANSITIONS.items() if not nxt)
LAUNCHABLE = frozenset({S.QUEUED, S.REMEDIATION})
ACTIVE = frozenset({S.BUILDING})

_EVENT_FOR: dict[CommissionState, EAEvent] = {
    S.BUILDING: EAEvent.BUILD_STARTED,
    S.VERIFYING: EAEvent.BUILD_FINISHED,
    S.VERIFIED: EAEvent.VERIFIED,
    S.DEPLOYED: EAEvent.DEPLOYED,
    S.EXPIRED: EAEvent.EXPIRED,
    S.REVOKED: EAEvent.REVOKED,
    S.CANCELLED: EAEvent.CANCELLED,
}


class CommissionError(ValueError):
    pass


class TransitionError(CommissionError):
    pass


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def can_transition(current: str, target: str) -> bool:
    try:
        return S(target) in TRANSITIONS[S(current)]
    except ValueError:
        return False


def transition(
    db: AsyncSession | None,
    commission: DemoCommission,
    target: CommissionState,
    *,
    reason: str,
    actor: str = "system",
    now: datetime | None = None,
    cost_cents: int = 0,
) -> None:
    """Move ``commission`` to ``target`` or raise :class:`TransitionError`."""
    current = S(commission.state)
    if target not in TRANSITIONS[current]:
        raise TransitionError(f"{current.value} -> {target.value} is not allowed")
    if target in (S.VERIFIED, S.DEPLOYED):
        gate = commission_gate(commission)
        if not gate.passed:
            raise TransitionError(
                f"verification gate not passed (failed={gate.failures}, missing={gate.missing})"
            )
    at = _now(now)
    commission.state = target.value
    commission.history = [
        *(commission.history or []),
        {
            "at": at.isoformat(),
            "from": current.value,
            "to": target.value,
            "reason": reason,
            "actor": actor,
            "attempt": commission.attempts,
        },
    ]
    if target in TERMINAL:
        commission.finished_at = commission.finished_at or at
    if db is None:
        return
    event = _EVENT_FOR.get(target)
    if target in (S.REMEDIATION, S.REJECTED):
        event = EAEvent.BUILD_FAILED if current == S.BUILDING else EAEvent.VERIFICATION_FAILED
    if event is not None:
        events.record(
            db,
            workspace_id=commission.workspace_id,
            event=event,
            account_id=commission.account_id,
            commission_id=commission.id,
            cost_cents=cost_cents,
            payload={"from": current.value, "to": target.value, "reason": reason},
            occurred_at=at,
        )


# --- creation ----------------------------------------------------------------


async def get_commission(
    db: AsyncSession, workspace_id: uuid.UUID, commission_id: uuid.UUID
) -> DemoCommission | None:
    row = await db.execute(
        select(DemoCommission).where(
            DemoCommission.id == commission_id, DemoCommission.workspace_id == workspace_id
        )
    )
    return row.scalar_one_or_none()


async def _by_key(db: AsyncSession, workspace_id: uuid.UUID, key: str) -> DemoCommission | None:
    row = await db.execute(
        select(DemoCommission).where(
            DemoCommission.workspace_id == workspace_id, DemoCommission.idempotency_key == key
        )
    )
    return row.scalar_one_or_none()


async def create_commission(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    cfg: EnterpriseAcquisitionSettings,
    use_case_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    actor: str = "system",
    now: datetime | None = None,
    use_ai: bool = True,
) -> tuple[DemoCommission, bool]:
    """Create (or return the existing) commission. Returns ``(commission, created)``."""
    at = _now(now)
    account = (
        await db.execute(
            select(EnterpriseAccount).where(
                EnterpriseAccount.id == account_id, EnterpriseAccount.workspace_id == workspace_id
            )
        )
    ).scalar_one_or_none()
    if account is None:
        raise CommissionError("account not found in this workspace")
    key = idempotency_key or f"account:{account.id}:use_case:{use_case_id or 'selected'}"
    existing = await _by_key(db, workspace_id, key)
    if existing is not None:
        return existing, False
    if account.excluded:
        raise CommissionError(f"account is excluded: {account.exclusion_reason or 'excluded'}")

    uc_query = select(EnterpriseUseCase).where(
        EnterpriseUseCase.workspace_id == workspace_id,
        EnterpriseUseCase.account_id == account.id,
    )
    if use_case_id is not None:
        uc_query = uc_query.where(EnterpriseUseCase.id == use_case_id)
    else:
        uc_query = uc_query.order_by(
            EnterpriseUseCase.selected.desc(), EnterpriseUseCase.score.desc()
        ).limit(1)
    use_case = (await db.execute(uc_query)).scalars().first()
    if use_case_id is not None and use_case is None:
        raise CommissionError("use case not found for this account")
    evidence = (
        (
            await db.execute(
                select(EnterpriseEvidence).where(
                    EnterpriseEvidence.workspace_id == workspace_id,
                    EnterpriseEvidence.account_id == account.id,
                )
            )
        )
        .scalars()
        .all()
    )
    stakeholders = (
        (
            await db.execute(
                select(EnterpriseStakeholder).where(
                    EnterpriseStakeholder.workspace_id == workspace_id,
                    EnterpriseStakeholder.account_id == account.id,
                )
            )
        )
        .scalars()
        .all()
    )
    commission_id = uuid.uuid4()
    rendered = await author_brief(
        account=account,
        evidence=evidence,
        use_case=use_case,
        cfg=cfg,
        commission_id=str(commission_id),
        stakeholders=stakeholders,
        now=at,
        use_ai=use_ai,
    )
    commission = DemoCommission(
        id=commission_id,
        workspace_id=workspace_id,
        account_id=account.id,
        use_case_id=use_case.id if use_case else None,
        idempotency_key=key,
        state=S.QUEUED.value,
        attempts=0,
        max_attempts=cfg.max_build_attempts,
        budget_cents=cfg.commission_budget_cents,
        cost_cents=0,
        goal=rendered.goal,
        brief=rendered.data,
        timeout_seconds=cfg.build_timeout_minutes * 60,
        history=[
            {
                "at": at.isoformat(),
                "from": None,
                "to": "queued",
                "reason": "created",
                "actor": actor,
                "attempt": 0,
            }
        ],
        verification={},
        artifacts={},
    )
    try:
        async with db.begin_nested():
            db.add(commission)
            await db.flush()
    except IntegrityError:
        # Lost a race with a concurrent create for the same key.
        raced = await _by_key(db, workspace_id, key)
        if raced is None:
            raise
        return raced, False
    if account.status in (
        AccountStatus.DISCOVERED.value,
        AccountStatus.RESEARCHED.value,
        AccountStatus.QUALIFIED.value,
    ):
        account.status = AccountStatus.COMMISSIONED.value
    events.record(
        db,
        workspace_id=workspace_id,
        event=EAEvent.COMMISSIONED,
        account_id=account.id,
        commission_id=commission.id,
        payload={"use_case_id": str(use_case.id) if use_case else None, "actor": actor},
        occurred_at=at,
    )
    return commission, True


# --- guards --------------------------------------------------------------------


def halt_reason(account: EnterpriseAccount, cfg: EnterpriseAcquisitionSettings) -> str | None:
    """Kill switches: running work is cancelled, nothing launches."""
    if global_kill_switch():
        return "global_kill_switch"
    if cfg.kill_switch:
        return "workspace_kill_switch"
    if account.kill_switch:
        return "account_kill_switch"
    return None


async def _count_building(db: AsyncSession, *conds: Any) -> int:
    q = (
        select(func.count())
        .select_from(DemoCommission)
        .where(DemoCommission.state == S.BUILDING.value, *conds)
    )
    return int((await db.execute(q)).scalar_one())


async def launch_blocker(
    db: AsyncSession,
    commission: DemoCommission,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    *,
    now: datetime | None = None,
) -> str | None:
    """Why ``commission`` may not start a build right now (``None`` = go)."""
    est = cfg.estimated_build_cost_cents
    checks: list[tuple[bool, str]] = [
        (not cfg.enabled, "workspace_disabled"),
        (cfg.paused, "workspace_paused"),
        (account.paused, "account_paused"),
        (account.excluded, "account_excluded"),
        (commission.attempts >= commission.max_attempts, "attempts_exhausted"),
        (commission.cost_cents + est > commission.budget_cents, "commission_budget_exhausted"),
        (account.spent_cents + est > cfg.account_budget_cents, "account_budget_exhausted"),
    ]
    halted = halt_reason(account, cfg)
    if halted:
        return halted
    for failed, reason in checks:
        if failed:
            return reason
    at = _now(now)
    month_start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_spend = (
        await db.execute(
            select(func.coalesce(func.sum(DemoCommission.cost_cents), 0)).where(
                DemoCommission.workspace_id == commission.workspace_id,
                DemoCommission.created_at >= month_start,
            )
        )
    ).scalar_one()
    if int(month_spend) + est > cfg.monthly_budget_cents:
        return "monthly_budget_exhausted"
    caps = (
        ((), process_build_cap(), "global_concurrency_cap"),
        (
            (DemoCommission.workspace_id == commission.workspace_id,),
            cfg.max_concurrent_builds,
            "workspace_concurrency_cap",
        ),
        (
            (DemoCommission.account_id == commission.account_id,),
            cfg.max_concurrent_builds_per_account,
            "account_concurrency_cap",
        ),
    )
    for conds, cap, reason in caps:
        if await _count_building(db, *conds) >= cap:
            return reason
    return None


# --- actions -----------------------------------------------------------------


def cancel_commission(
    db: AsyncSession | None,
    commission: DemoCommission,
    *,
    reason: str,
    executor: Executor | None = None,
    actor: str = "operator",
    now: datetime | None = None,
) -> None:
    """Cancel from any pre-deployment non-terminal state (deployed demos are revoked)."""
    state = S(commission.state)
    if state in TERMINAL:
        raise TransitionError(f"commission already {state.value}")
    if state == S.DEPLOYED:
        raise TransitionError("deployed commissions are revoked, not cancelled")
    if state == S.BUILDING and executor is not None:
        executor.cancel(commission)
    commission.cancel_requested = True
    commission.blocked_reason = None
    transition(db, commission, S.CANCELLED, reason=reason, actor=actor, now=now)


def _fail(
    db: AsyncSession, commission: DemoCommission, reason: str, at: datetime
) -> CommissionState:
    commission.failure_reason = reason
    target = S.REMEDIATION if commission.attempts < commission.max_attempts else S.REJECTED
    if target == S.REJECTED:
        reason = f"{reason}; attempts exhausted ({commission.attempts}/{commission.max_attempts})"
    transition(db, commission, target, reason=reason, now=at)
    return target


def _launch(
    db: AsyncSession,
    commission: DemoCommission,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    executor: Executor,
    at: datetime,
) -> CommissionState:
    est = cfg.estimated_build_cost_cents
    commission.attempts += 1
    commission.blocked_reason = None
    commission.cost_cents += est
    account.spent_cents += est
    commission.timeout_seconds = cfg.build_timeout_minutes * 60
    commission.started_at = at
    commission.heartbeat_at = at
    commission.finished_at = None
    commission.exit_code = None
    commission.pid = None
    if commission.attempts > 1:
        clear_for_new_attempt(commission)
    transition(
        db, commission, S.BUILDING, reason=f"attempt {commission.attempts}", now=at, cost_cents=est
    )
    build_dir = build_root(cfg) / str(commission.id)
    commission.build_dir = str(build_dir)
    try:
        handle = executor.start(commission, build_dir, cfg=cfg)
    except Exception as exc:  # noqa: BLE001 - recorded as a failed attempt
        return _fail(db, commission, f"launch failed: {type(exc).__name__}: {exc}"[:500], at)
    commission.build_dir = handle.build_dir  # the repo dir (verified + deployed)
    commission.pid = handle.pid
    commission.log_path = handle.log_path
    return S.BUILDING


async def advance_commission(
    db: AsyncSession,
    commission: DemoCommission,
    *,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    executor: Executor,
    now: datetime | None = None,
) -> CommissionState:
    """One idempotent tick: launch, poll, or apply the verification gate.

    ``verified`` / ``deployed`` are advanced by :mod:`deploy` (deploy, expiry).
    Safe to call after a restart: building jobs are re-polled from pid/exit files.
    """
    at = _now(now)
    state = S(commission.state)
    if state in TERMINAL or state in (S.VERIFIED, S.DEPLOYED):
        return state

    halted = halt_reason(account, cfg)
    if halted or commission.cancel_requested:
        cancel_commission(
            db,
            commission,
            reason=halted or "cancel_requested",
            executor=executor,
            actor="system",
            now=at,
        )
        return S.CANCELLED

    if state in LAUNCHABLE:
        return await _advance_launchable(db, commission, account, cfg, executor, at)
    if state == S.BUILDING:
        return _advance_building(db, commission, cfg, executor, at)
    return _advance_verifying(db, commission, at)


async def _advance_launchable(
    db: AsyncSession,
    commission: DemoCommission,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    executor: Executor,
    at: datetime,
) -> CommissionState:
    state = S(commission.state)
    if state == S.REMEDIATION and commission.attempts >= commission.max_attempts:
        transition(db, commission, S.REJECTED, reason="attempts exhausted", now=at)
        return S.REJECTED
    blocker = await launch_blocker(db, commission, account, cfg, now=at)
    if blocker:
        commission.blocked_reason = blocker
        return state
    return _launch(db, commission, account, cfg, executor, at)


def _advance_building(
    db: AsyncSession,
    commission: DemoCommission,
    cfg: EnterpriseAcquisitionSettings,
    executor: Executor,
    at: datetime,
) -> CommissionState:
    poll = executor.poll(commission, cfg=cfg, now=at)
    if poll.artifacts:
        commission.artifacts = {**(commission.artifacts or {}), **poll.artifacts}
    if poll.status == BuildStatus.RUNNING:
        commission.heartbeat_at = at
        return S.BUILDING
    commission.exit_code = poll.exit_code
    commission.finished_at = at
    if poll.status == BuildStatus.SUCCEEDED:
        commission.failure_reason = None
        transition(db, commission, S.VERIFYING, reason="build finished", now=at)
        return S.VERIFYING
    return _fail(db, commission, f"build {poll.status.value}: {poll.detail or ''}".strip(), at)


def _advance_verifying(
    db: AsyncSession, commission: DemoCommission, at: datetime
) -> CommissionState:
    """Wait for independent evidence, then apply the gate."""
    gate = commission_gate(commission)
    if not gate.complete:
        commission.blocked_reason = "awaiting_verification"
        return S.VERIFYING
    commission.blocked_reason = None
    if gate.passed:
        commission.verified_at = at
        transition(db, commission, S.VERIFIED, reason="all gate items passed", now=at)
        return S.VERIFIED
    return _fail(db, commission, "verification failed: " + ", ".join(gate.failures), at)


def mark_verified(
    db: AsyncSession | None,
    commission: DemoCommission,
    *,
    user_id: int | None,
    now: datetime | None = None,
) -> None:
    """Operator sign-off: only succeeds when every gate item passes."""
    at = _now(now)
    transition(
        db, commission, S.VERIFIED, reason="operator sign-off", actor=f"user:{user_id}", now=at
    )
    commission.verified_at = at
    commission.verified_by_id = user_id
