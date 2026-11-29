"""Enterprise demo-led acquisition API.

Mounted under ``/workspaces/{workspace_id}/revenue-engine/enterprise``. Reads need
workspace membership; every mutation needs an owner/admin (operator) membership.
All lookups are workspace-scoped: rows of other workspaces return 404. Demo
passcode hashes are never returned; the plaintext passcode is returned once, by
``deploy``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DB, CurrentUser, WorkspaceAccess, WorkspaceAdminAccess
from app.models.enterprise_acquisition import (
    AccountStatus,
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
    EnterpriseQualification,
    EnterpriseStakeholder,
    EnterpriseUseCase,
    EvidenceKind,
)
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.schemas.enterprise_acquisition import (
    AccountSort,
    AccountUpdate,
    CommissionCreate,
    CommissionMetrics,
    CommissionReason,
    CommissionResponse,
    DeployResponse,
    DiscoveryRunRequest,
    DiscoveryRunResponse,
    EnterpriseAccountDetail,
    EnterpriseAccountListResponse,
    EnterpriseAccountSummary,
    EnterpriseSettingsResponse,
    EnterpriseSettingsUpdate,
    EvidenceItem,
    FirstTouchRequest,
    FirstTouchResponse,
    FunnelEventResponse,
    FunnelResponse,
    GateStatus,
    HostedVerificationRequest,
    ImportAccountsRequest,
    ImportAccountsResponse,
    ImportedAccount,
    LossRequest,
    QualificationOverride,
    QualificationResponse,
    QualifyRequest,
    ResearchRequest,
    SalesStageRequest,
    SelectUseCaseRequest,
    StakeholderItem,
    StakeholderUpdate,
    StakeholderUpdateResponse,
    TimelineEvent,
    UseCaseItem,
    VerificationCheckRequest,
)
from app.services.revenue_engine.enterprise import events as ea_events
from app.services.revenue_engine.enterprise import metrics
from app.services.revenue_engine.enterprise.commissions import (
    CommissionError,
    cancel_commission,
    create_commission,
    get_commission,
    halt_reason,
)
from app.services.revenue_engine.enterprise.deploy import (
    Deployer,
    default_deployer,
    deploy_commission,
    revoke_commission,
)
from app.services.revenue_engine.enterprise.discovery import (
    UpsertResult,
    apply_exclusions,
    discover_from_sec,
    import_accounts,
)
from app.services.revenue_engine.enterprise.dossier import (
    PageFetcher,
    build_dossier,
    load_evidence,
)
from app.services.revenue_engine.enterprise.executor import Executor, EzcoderGoalExecutor
from app.services.revenue_engine.enterprise.funnel import (
    DEFAULT_MIN_SAMPLE,
    FunnelError,
    funnel_report,
    record_loss,
    record_sales_stage,
)
from app.services.revenue_engine.enterprise.outreach import OutreachError, queue_first_touch
from app.services.revenue_engine.enterprise.qualification import (
    override_qualification,
    qualify_account,
)
from app.services.revenue_engine.enterprise.sec_client import SecClient, SecError
from app.services.revenue_engine.enterprise.settings import (
    EnterpriseAcquisitionSettings,
    dump_settings,
    global_kill_switch,
    load_settings,
)
from app.services.revenue_engine.enterprise.stakeholders import (
    StakeholderError,
    get_stakeholder,
    update_stakeholder,
)
from app.services.revenue_engine.enterprise.untrusted import fetch_untrusted_page
from app.services.revenue_engine.enterprise.use_cases import select_use_case
from app.services.revenue_engine.enterprise.verification import (
    VerificationError,
    check_url,
    commission_gate,
    record_check,
    record_url_check,
)

router = APIRouter(prefix="/enterprise")

A = EnterpriseAccount
Q = EnterpriseQualification


# --- injectable adapters (overridden in tests) -------------------------------


async def get_sec_client() -> AsyncIterator[SecClient]:
    async with SecClient() as client:
        yield client


def get_page_fetcher() -> PageFetcher | None:
    return fetch_untrusted_page


def get_executor() -> Executor:
    return EzcoderGoalExecutor()


def get_deployer() -> Deployer:
    # Routes per commission: kit blocks.json deploy_target, else settings.deploy_target.
    return default_deployer()


Sec = Annotated[SecClient, Depends(get_sec_client)]
Fetcher = Annotated[PageFetcher | None, Depends(get_page_fetcher)]
Exec = Annotated[Executor, Depends(get_executor)]
Deploy = Annotated[Deployer, Depends(get_deployer)]


# --- helpers -----------------------------------------------------------------


def _conflict(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


async def _account(db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID) -> A:
    account = await db.get(A, account_id)
    if account is None or account.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account


async def _commission(
    db: AsyncSession, workspace_id: uuid.UUID, commission_id: uuid.UUID
) -> DemoCommission:
    commission = await get_commission(db, workspace_id, commission_id)
    if commission is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Commission not found")
    return commission


def _excluded_expr() -> Any:
    return or_(A.is_current_client, A.is_restricted, A.is_suppressed)


def _summary(account: A, latest: Q | None) -> dict[str, Any]:
    return {
        "id": account.id,
        "name": account.name,
        "domain": account.domain,
        "website_url": account.website_url,
        "cik": account.cik,
        "crd": account.crd,
        "segment": account.segment,
        "status": account.status,
        "source": account.source,
        "excluded": account.excluded,
        "exclusion_reason": account.exclusion_reason,
        "paused": account.paused,
        "kill_switch": account.kill_switch,
        "spent_cents": account.spent_cents or 0,
        "composite_score": latest.composite_score if latest else None,
        "expected_contribution_cents": latest.expected_contribution_cents if latest else None,
        "decision": latest.decision if latest else None,
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }


def _commission_out(c: DemoCommission) -> CommissionResponse:
    gate = commission_gate(c)
    return CommissionResponse(
        metrics=CommissionMetrics.model_validate(metrics.commission_metrics(c)),
        id=c.id,
        account_id=c.account_id,
        use_case_id=c.use_case_id,
        idempotency_key=c.idempotency_key,
        state=c.state,
        attempts=c.attempts,
        max_attempts=c.max_attempts,
        budget_cents=c.budget_cents,
        cost_cents=c.cost_cents,
        goal=c.goal,
        brief=c.brief or {},
        build_dir=c.build_dir,
        log_path=c.log_path,
        exit_code=c.exit_code,
        cancel_requested=c.cancel_requested,
        blocked_reason=c.blocked_reason,
        failure_reason=c.failure_reason,
        artifacts=c.artifacts or {},
        verification=c.verification or {},
        gate=GateStatus(
            passed=gate.passed, complete=gate.complete, failures=gate.failures, missing=gate.missing
        ),
        history=c.history or [],
        deployment_provider=c.deployment_provider,
        deployed_url=c.deployed_url,
        url_verified_at=c.url_verified_at,
        verified_at=c.verified_at,
        expires_at=c.expires_at,
        revoked_at=c.revoked_at,
        revoke_reason=c.revoke_reason,
        started_at=c.started_at,
        finished_at=c.finished_at,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


async def _qualifications(db: AsyncSession, account: A) -> list[QualificationResponse]:
    """All scorecard versions, oldest first (version 1 = first)."""
    rows = (
        (await db.execute(select(Q).where(Q.account_id == account.id).order_by(Q.created_at)))
        .scalars()
        .all()
    )
    out: list[QualificationResponse] = []
    for i, row in enumerate(rows, start=1):
        item = QualificationResponse.model_validate(row)
        item.version = i
        out.append(item)
    return out


async def _detail(db: AsyncSession, account: A) -> EnterpriseAccountDetail:
    evidence = await load_evidence(db, account)
    grouped: dict[str, list[EvidenceItem]] = {k.value: [] for k in EvidenceKind}
    for ev in evidence:
        grouped.setdefault(ev.kind, []).append(EvidenceItem.model_validate(ev))
    quals = await _qualifications(db, account)
    use_cases = (
        (
            await db.execute(
                select(EnterpriseUseCase)
                .where(EnterpriseUseCase.account_id == account.id)
                .order_by(EnterpriseUseCase.selected.desc(), EnterpriseUseCase.score.desc())
            )
        )
        .scalars()
        .all()
    )
    stakeholders = (
        (
            await db.execute(
                select(EnterpriseStakeholder)
                .where(EnterpriseStakeholder.account_id == account.id)
                .order_by(EnterpriseStakeholder.confidence.desc())
            )
        )
        .scalars()
        .all()
    )
    commissions = (
        (
            await db.execute(
                select(DemoCommission)
                .where(
                    DemoCommission.account_id == account.id,
                    DemoCommission.workspace_id == account.workspace_id,
                )
                .order_by(DemoCommission.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    events = (
        (
            await db.execute(
                select(RevenueEngineEvent)
                .where(
                    RevenueEngineEvent.workspace_id == account.workspace_id,
                    RevenueEngineEvent.event_type.like("ea\\_%"),
                    RevenueEngineEvent.payload["account_id"].astext == str(account.id),
                )
                .order_by(RevenueEngineEvent.occurred_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    timeline = []
    for e in events:
        cid = (e.payload or {}).get("commission_id")
        timeline.append(
            TimelineEvent(
                id=e.id,
                event_type=e.event_type,
                occurred_at=e.occurred_at,
                cost_cents=e.cost_cents or 0,
                amount=float(e.amount) if e.amount is not None else None,
                commission_id=uuid.UUID(cid) if cid else None,
                payload=e.payload or {},
            )
        )
    latest = quals[-1] if quals else None
    base = _summary(account, None)
    if latest is not None:
        base.update(
            composite_score=latest.composite_score,
            expected_contribution_cents=latest.expected_contribution_cents,
            decision=latest.decision,
        )
    return EnterpriseAccountDetail(
        **base,
        parent_account_id=account.parent_account_id,
        contact_id=account.contact_id,
        opportunity_id=account.opportunity_id,
        is_current_client=account.is_current_client,
        is_restricted=account.is_restricted,
        is_suppressed=account.is_suppressed,
        source_refs=account.source_refs or [],
        profile=account.profile or {},
        notes=account.notes,
        dossier=account.dossier or {},
        dossier_generated_at=account.dossier_generated_at,
        dossier_model=account.dossier_model,
        evidence=grouped,
        qualification=latest,
        qualification_history=quals,
        use_cases=[UseCaseItem.model_validate(u) for u in use_cases],
        stakeholders=[StakeholderItem.model_validate(s) for s in stakeholders],
        commissions=[_commission_out(c) for c in commissions],
        timeline=timeline,
    )


def _counts(results: list[UpsertResult]) -> dict[str, int]:
    return {
        "total": len(results),
        "created": sum(1 for r in results if r.created),
        "matched": sum(1 for r in results if not r.created),
        "excluded": sum(1 for r in results if r.account.excluded),
        "evidence_added": sum(r.evidence_added for r in results),
    }


def _settings_out(cfg: EnterpriseAcquisitionSettings) -> EnterpriseSettingsResponse:
    return EnterpriseSettingsResponse(**cfg.model_dump(), global_kill_switch=global_kill_switch())


def _ensure_not_halted(account: A, cfg: EnterpriseAcquisitionSettings) -> None:
    halted = halt_reason(account, cfg)
    if halted:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"Kill switch active: {halted}"
        )


# --- settings ----------------------------------------------------------------


@router.get("/settings", response_model=EnterpriseSettingsResponse)
async def get_enterprise_settings(workspace_id: uuid.UUID, workspace: WorkspaceAccess) -> Any:
    """Effective enterprise-acquisition settings (contains no secrets)."""
    return _settings_out(load_settings(workspace.settings))


@router.patch("/settings", response_model=EnterpriseSettingsResponse)
async def patch_enterprise_settings(
    workspace_id: uuid.UUID,
    body: EnterpriseSettingsUpdate,
    workspace: WorkspaceAdminAccess,
    db: DB,
) -> Any:
    """Partial update of caps, kill switch, allowlist, sender identity, postal address."""
    current = load_settings(workspace.settings).model_dump()
    changes = body.model_dump(exclude_unset=True)
    sender = changes.pop("sender", None)
    if sender:
        current["sender"] = {**current["sender"], **sender}
    current.update(changes)
    try:
        cfg = EnterpriseAcquisitionSettings.model_validate(current)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc
    ws = await db.get(Workspace, workspace.id)
    assert ws is not None
    ws.settings = dump_settings(ws.settings, cfg)
    await db.commit()
    return _settings_out(cfg)


# --- accounts ----------------------------------------------------------------


@router.get("/accounts", response_model=EnterpriseAccountListResponse)
async def list_accounts(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    q: str | None = Query(default=None, max_length=200),
    segment: str | None = Query(default=None, max_length=50),
    status_filter: str | None = Query(default=None, alias="status", max_length=30),
    excluded: bool | None = None,
    sort: AccountSort = "expected_contribution",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> Any:
    conds: list[Any] = [A.workspace_id == workspace.id]
    if q:
        like = f"%{q.strip()}%"
        conds.append(or_(A.name.ilike(like), A.domain.ilike(like)))
    if segment:
        conds.append(A.segment == segment)
    if status_filter:
        conds.append(A.status == status_filter)
    if excluded is not None:
        conds.append(_excluded_expr() if excluded else ~_excluded_expr())
    total = int((await db.execute(select(func.count(A.id)).where(*conds))).scalar_one())

    rn = func.row_number().over(partition_by=Q.account_id, order_by=Q.created_at.desc())
    ranked = select(Q.id, Q.account_id, rn.label("rn")).where(Q.workspace_id == workspace.id)
    ranked_sq = ranked.subquery()
    latest_ids = select(ranked_sq.c.id).where(ranked_sq.c.rn == 1)
    lq = select(A, Q).outerjoin(Q, and_(Q.account_id == A.id, Q.id.in_(latest_ids))).where(*conds)
    order: Any = {
        "expected_contribution": Q.expected_contribution_cents.desc().nulls_last(),
        "composite_score": Q.composite_score.desc().nulls_last(),
        "name": A.normalized_name.asc(),
        "created_at": A.created_at.desc(),
    }[sort]
    rows = (
        await db.execute(
            lq.order_by(order, A.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
        )
    ).all()
    return EnterpriseAccountListResponse(
        items=[EnterpriseAccountSummary(**_summary(a, qual)) for a, qual in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/accounts/import", response_model=ImportAccountsResponse)
async def import_pilot_accounts(
    workspace_id: uuid.UUID, body: ImportAccountsRequest, workspace: WorkspaceAdminAccess, db: DB
) -> Any:
    """Upsert accounts from the ``pilot_accounts.json`` shape (deduped by domain/CIK/CRD)."""
    rows = [r.model_dump(mode="json") for r in body.accounts]
    results = await import_accounts(db, workspace.id, rows, load_settings(workspace.settings))
    return ImportAccountsResponse(
        **_counts(results),
        accounts=[
            ImportedAccount(
                id=r.account.id,
                name=r.account.name,
                created=r.created,
                matched_by=r.matched_by,
                evidence_added=r.evidence_added,
                status=r.account.status,
                excluded=r.account.excluded,
            )
            for r in results
        ],
    )


@router.post("/discovery/run", response_model=DiscoveryRunResponse)
async def run_discovery(
    workspace_id: uuid.UUID,
    body: DiscoveryRunRequest,
    workspace: WorkspaceAdminAccess,
    db: DB,
    client: Sec,
) -> Any:
    """SEC EDGAR Form D full-text query -> deduped account upsert."""
    try:
        results = await discover_from_sec(
            db,
            workspace.id,
            load_settings(workspace.settings),
            client,
            queries=body.queries,
            start_date=body.start_date,
            end_date=body.end_date,
            fetch_form_d=body.fetch_form_d,
            limit=body.limit,
        )
    except SecError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return DiscoveryRunResponse(**_counts(results))


@router.get("/accounts/{account_id}", response_model=EnterpriseAccountDetail)
async def get_account(
    workspace_id: uuid.UUID, account_id: uuid.UUID, workspace: WorkspaceAccess, db: DB
) -> Any:
    return await _detail(db, await _account(db, workspace.id, account_id))


@router.patch("/accounts/{account_id}", response_model=EnterpriseAccountDetail)
async def update_account(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    body: AccountUpdate,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Pause/resume, account kill switch, exclude/un-exclude, notes."""
    account = await _account(db, workspace.id, account_id)
    changes = body.model_dump(exclude_unset=True)
    if body.paused is not None:
        account.paused = body.paused
    if body.kill_switch is not None:
        account.kill_switch = body.kill_switch
    if "notes" in changes:
        account.notes = body.notes
    if body.excluded is True:
        account.is_suppressed = True
        account.exclusion_reason = (body.exclusion_reason or "excluded by operator")[:255]
        account.status = AccountStatus.EXCLUDED.value
    elif body.excluded is False:
        account.is_current_client = account.is_restricted = account.is_suppressed = False
        account.exclusion_reason = None
        if account.status == AccountStatus.EXCLUDED.value:
            account.status = AccountStatus.DISCOVERED.value
        # Settings-driven exclusions (client/restricted/suppressed domains) still apply.
        await apply_exclusions(db, account, load_settings(workspace.settings))
    if changes:
        ea_events.record(
            db,
            workspace_id=workspace.id,
            event=ea_events.EAEvent.CONTROL,
            account_id=account.id,
            payload={"changes": changes, "actor": f"user:{user.id}"},
        )
    await db.commit()
    return await _detail(db, account)


@router.post("/accounts/{account_id}/research", response_model=EnterpriseAccountDetail)
async def research_account(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    workspace: WorkspaceAdminAccess,
    db: DB,
    fetcher: Fetcher,
    body: ResearchRequest | None = None,
) -> Any:
    """(Re)build the sourced dossier (website fetched as untrusted content)."""
    account = await _account(db, workspace.id, account_id)
    await build_dossier(db, account, fetcher=fetcher, use_ai=(body or ResearchRequest()).use_ai)
    await db.commit()
    return await _detail(db, account)


@router.post("/accounts/{account_id}/qualify", response_model=QualificationResponse)
async def qualify(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    workspace: WorkspaceAdminAccess,
    db: DB,
    fetcher: Fetcher,
    body: QualifyRequest | None = None,
) -> Any:
    """Dossier -> use case -> scorecard -> decision (new scorecard version)."""
    opts = body or QualifyRequest()
    account = await _account(db, workspace.id, account_id)
    await qualify_account(
        db,
        account,
        load_settings(workspace.settings),
        fetcher=fetcher,
        use_ai=opts.use_ai,
        refresh_dossier=opts.refresh_dossier,
    )
    return (await _qualifications(db, account))[-1]


@router.patch("/accounts/{account_id}/qualification", response_model=QualificationResponse)
async def override_account_qualification(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    body: QualificationOverride,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Human override: appends a new scorecard version carrying the reason."""
    account = await _account(db, workspace.id, account_id)
    try:
        await override_qualification(
            db, account, decision=body.decision, user_id=user.id, note=body.reason
        )
    except ValueError as exc:
        raise _conflict(exc) from exc
    return (await _qualifications(db, account))[-1]


@router.post("/accounts/{account_id}/select-use-case", response_model=UseCaseItem)
async def select_account_use_case(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    workspace: WorkspaceAdminAccess,
    db: DB,
    body: SelectUseCaseRequest | None = None,
) -> Any:
    """Pin an existing candidate (``use_case_id``) or (re)run the selector."""
    opts = body or SelectUseCaseRequest()
    account = await _account(db, workspace.id, account_id)
    if opts.use_case_id is not None:
        chosen = await db.get(EnterpriseUseCase, opts.use_case_id)
        if chosen is None or chosen.account_id != account.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Use case not found")
        await db.execute(
            update(EnterpriseUseCase)
            .where(EnterpriseUseCase.account_id == account.id)
            .values(selected=False)
        )
        chosen.selected = True
    else:
        evidence = await load_evidence(db, account)
        chosen, result = await select_use_case(db, account, evidence, use_ai=opts.use_ai)
        account.spent_cents = (account.spent_cents or 0) + result.cost_cents
    await db.commit()
    await db.refresh(chosen)
    return UseCaseItem.model_validate(chosen)


# --- commissions -------------------------------------------------------------


@router.post("/accounts/{account_id}/commissions", response_model=CommissionResponse)
async def create_account_commission(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    response: Response,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
    body: CommissionCreate | None = None,
) -> Any:
    """Queue an EZCODER demo build. Idempotent: 201 when created, 200 on replay."""
    opts = body or CommissionCreate()
    account = await _account(db, workspace.id, account_id)
    cfg = load_settings(workspace.settings)
    _ensure_not_halted(account, cfg)
    try:
        commission, created = await create_commission(
            db,
            workspace_id=workspace.id,
            account_id=account.id,
            cfg=cfg,
            use_case_id=opts.use_case_id,
            idempotency_key=opts.idempotency_key,
            actor=f"user:{user.id}",
        )
    except CommissionError as exc:
        raise _conflict(exc) from exc
    await db.commit()
    await db.refresh(commission)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return _commission_out(commission)


@router.get("/commissions/{commission_id}", response_model=CommissionResponse)
async def get_demo_commission(
    workspace_id: uuid.UUID, commission_id: uuid.UUID, workspace: WorkspaceAccess, db: DB
) -> Any:
    return _commission_out(await _commission(db, workspace.id, commission_id))


@router.post("/commissions/{commission_id}/cancel", response_model=CommissionResponse)
async def cancel_demo_commission(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    body: CommissionReason,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
    executor: Exec,
) -> Any:
    commission = await _commission(db, workspace.id, commission_id)
    try:
        cancel_commission(
            db, commission, reason=body.reason, executor=executor, actor=f"user:{user.id}"
        )
    except CommissionError as exc:
        raise _conflict(exc) from exc
    await db.commit()
    await db.refresh(commission)
    return _commission_out(commission)


@router.post("/commissions/{commission_id}/retry", response_model=CommissionResponse)
async def retry_demo_commission(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    response: Response,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Queued/remediation: clear the block (and grant one more attempt if exhausted).
    Rejected/cancelled: queue a fresh commission (idempotent per original, 201)."""
    commission = await _commission(db, workspace.id, commission_id)
    account = await _account(db, workspace.id, commission.account_id)
    cfg = load_settings(workspace.settings)
    _ensure_not_halted(account, cfg)
    state = CommissionState(commission.state)
    actor = f"user:{user.id}"
    if state in (CommissionState.QUEUED, CommissionState.REMEDIATION):
        if commission.attempts >= commission.max_attempts:
            commission.max_attempts = commission.attempts + 1
        commission.blocked_reason = None
        commission.history = [
            *(commission.history or []),
            {"reason": "operator retry", "actor": actor, "attempt": commission.attempts},
        ]
        target = commission
        response.status_code = status.HTTP_200_OK
    elif state in (CommissionState.REJECTED, CommissionState.CANCELLED):
        try:
            target, created = await create_commission(
                db,
                workspace_id=workspace.id,
                account_id=account.id,
                cfg=cfg,
                use_case_id=commission.use_case_id,
                idempotency_key=f"retry:{commission.id}",
                actor=actor,
            )
        except CommissionError as exc:
            raise _conflict(exc) from exc
        response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"commission in state {state.value} cannot be retried",
        )
    await db.commit()
    await db.refresh(target)
    return _commission_out(target)


@router.post("/commissions/{commission_id}/verification", response_model=CommissionResponse)
async def record_verification_check(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    body: VerificationCheckRequest,
    workspace: WorkspaceAdminAccess,
    db: DB,
) -> Any:
    """Record one independent verification gate item (the worker applies the gate)."""
    commission = await _commission(db, workspace.id, commission_id)
    if commission.state != CommissionState.VERIFYING.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"checks are recorded while verifying (state={commission.state})",
        )
    try:
        record_check(
            commission,
            category=body.category,
            item=body.item,
            passed=body.passed,
            verifier=body.verifier,
            artifacts=body.artifacts,
            note=body.note,
        )
    except VerificationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    await db.commit()
    await db.refresh(commission)
    return _commission_out(commission)


@router.post("/commissions/{commission_id}/verify-hosted", response_model=CommissionResponse)
async def verify_hosted_commission(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    body: HostedVerificationRequest,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Pair an independent clean-browser evidence reference with a fresh anonymous check."""
    from urllib.parse import urlsplit

    commission = await _commission(db, workspace.id, commission_id)
    url = commission.deployed_url
    if commission.state != CommissionState.DEPLOYED.value or not url:
        raise HTTPException(status_code=409, detail="Deploy the verified build first")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.netloc != parsed.hostname
        or not (parsed.hostname or "").endswith((".vercel.app", ".up.railway.app"))
    ):
        raise HTTPException(status_code=409, detail="Unrecognized hosted demo URL")
    result = await check_url(url)
    record_url_check(commission, result)
    commission.verification = {
        **commission.verification,
        "hosted_browser_evidence": {"ref": body.evidence, "operator": str(user.id)},
    }
    await db.commit()
    await db.refresh(commission)
    return _commission_out(commission)


@router.post("/commissions/{commission_id}/deploy", response_model=DeployResponse)
async def deploy_demo_commission(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
    deployer: Deploy,
) -> Any:
    """Deploy a verified demo. Returns the access passcode once."""
    commission = await _commission(db, workspace.id, commission_id)
    account = await _account(db, workspace.id, commission.account_id)
    try:
        passcode = await run_in_threadpool(
            deploy_commission,
            db,
            commission,
            account=account,
            cfg=load_settings(workspace.settings),
            deployer=deployer,
            actor=f"user:{user.id}",
        )
    except CommissionError as exc:
        raise _conflict(exc) from exc
    except RuntimeError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    await db.commit()
    await db.refresh(commission)
    return DeployResponse(commission=_commission_out(commission), passcode=passcode)


@router.post("/commissions/{commission_id}/revoke", response_model=CommissionResponse)
async def revoke_demo_commission(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    body: CommissionReason,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
    deployer: Deploy,
) -> Any:
    """Revoke a deployed demo and take the deployment down."""
    commission = await _commission(db, workspace.id, commission_id)
    try:
        await run_in_threadpool(
            revoke_commission,
            db,
            commission,
            reason=body.reason,
            deployer=deployer,
            actor=f"user:{user.id}",
        )
    except CommissionError as exc:
        raise _conflict(exc) from exc
    await db.commit()
    await db.refresh(commission)
    return _commission_out(commission)


# --- outreach, stakeholders, funnel -----------------------------------------


@router.post("/commissions/{commission_id}/outreach", response_model=FirstTouchResponse)
async def queue_commission_outreach(
    workspace_id: uuid.UUID,
    commission_id: uuid.UUID,
    body: FirstTouchRequest,
    workspace: WorkspaceAdminAccess,
    db: DB,
) -> Any:
    """Draft a first-touch email for a stakeholder and park it for approval.

    Guard failures return ``status="blocked"`` with the reason (200); unknown
    commission/stakeholder -> 404; no verified fact to cite -> 409.
    """
    commission = await _commission(db, workspace.id, commission_id)
    if await get_stakeholder(db, workspace.id, commission.account_id, body.stakeholder_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stakeholder not found")
    try:
        result = await queue_first_touch(
            db,
            workspace_id=workspace.id,
            commission_id=commission.id,
            stakeholder_id=body.stakeholder_id,
            use_ai=body.use_ai,
        )
    except OutreachError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return FirstTouchResponse(
        status=result.status,
        reason=result.reason,
        pending_action_id=result.action_id,
        draft_source=result.source,
        subject=result.subject,
        body_text=result.body_text,
    )


@router.patch(
    "/accounts/{account_id}/stakeholders/{stakeholder_id}",
    response_model=StakeholderUpdateResponse,
)
async def patch_stakeholder(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    stakeholder_id: uuid.UUID,
    body: StakeholderUpdate,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Set an operator-entered email (creates/links a deduped prospect) and/or role."""
    await _account(db, workspace.id, account_id)
    stakeholder = await get_stakeholder(db, workspace.id, account_id, stakeholder_id)
    if stakeholder is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stakeholder not found")
    fields = body.model_dump(exclude_unset=True)
    try:
        updated = await update_stakeholder(
            db,
            stakeholder,
            email=body.email,
            clear_email="email" in fields and body.email is None,
            role=body.role,
            actor=f"user:{user.id}",
        )
    except StakeholderError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    await db.commit()
    await db.refresh(stakeholder)
    return StakeholderUpdateResponse(
        **StakeholderItem.model_validate(stakeholder).model_dump(),
        created_prospect=updated.created_prospect,
        suppressed=updated.suppressed,
    )


@router.get("/funnel", response_model=FunnelResponse)
async def get_enterprise_funnel(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    segment: str | None = Query(default=None, max_length=50),
    use_case: str | None = Query(default=None, max_length=80),
    cohort: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    since: datetime | None = None,
    until: datetime | None = None,
    min_sample: int = Query(default=DEFAULT_MIN_SAMPLE, ge=1, le=10_000),
) -> Any:
    """Attributable funnel with explicit denominators and the largest bottleneck."""
    return await funnel_report(
        db,
        workspace.id,
        segment=segment,
        use_case_key=use_case,
        cohort=cohort,
        since=since,
        until=until,
        min_sample=min_sample,
    )


def _funnel_event_out(row: RevenueEngineEvent, account: A) -> FunnelEventResponse:
    return FunnelEventResponse(
        id=row.id,
        event_type=row.event_type,
        account_id=account.id,
        amount=float(row.amount) if row.amount is not None else None,
        occurred_at=row.occurred_at,
        account_status=account.status,
    )


@router.post("/accounts/{account_id}/sales-stage", response_model=FunnelEventResponse)
async def mark_sales_stage(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    body: SalesStageRequest,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Human mark of a sales stage (meeting held, proposal, signed/invoiced/collected + amount)."""
    account = await _account(db, workspace.id, account_id)
    try:
        row = await record_sales_stage(
            db,
            workspace_id=workspace.id,
            account_id=account.id,
            stage=body.stage,
            amount=body.amount,
            note=body.note,
            actor_user_id=user.id,
            opportunity_id=body.opportunity_id,
            occurred_at=body.occurred_at,
        )
    except FunnelError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    await db.commit()
    await db.refresh(row)
    return _funnel_event_out(row, account)


@router.post("/accounts/{account_id}/loss", response_model=FunnelEventResponse)
async def mark_account_lost(
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    body: LossRequest,
    workspace: WorkspaceAdminAccess,
    user: CurrentUser,
    db: DB,
) -> Any:
    """Mark the account lost with a reason from ``LOSS_REASONS`` (stops outreach)."""
    account = await _account(db, workspace.id, account_id)
    try:
        row = await record_loss(
            db,
            workspace_id=workspace.id,
            account_id=account.id,
            reason=body.reason,
            stage=body.stage,
            note=body.note,
            actor_user_id=user.id,
        )
    except FunnelError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    await db.commit()
    await db.refresh(row)
    return _funnel_event_out(row, account)
