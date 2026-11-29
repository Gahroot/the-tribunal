"""Revenue engine core API: settings, ICPs, prospecting run, status."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import func, select

from app.api.deps import DB, CurrentUser, WorkspaceAccess, WorkspaceAdminAccess
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect
from app.models.outbound_mission import OutboundMission
from app.models.pending_action import PendingAction
from app.models.workspace import WorkspaceIntegration
from app.schemas.revenue_engine import (
    IcpCreate,
    IcpFromPreset,
    IcpPreset,
    IcpResponse,
    IcpUpdate,
    ProspectingRunResponse,
    RevenueEngineSettingsResponse,
    RevenueEngineStatusResponse,
    StageWorkerStatus,
)
from app.services.revenue_engine.apollo_client import (
    ApolloAuthError,
    ApolloError,
    ApolloNotConfiguredError,
    ApolloRateLimitError,
    resolve_apollo_client,
)
from app.services.revenue_engine.config import (
    RevenueEngineSettings,
    dump_settings,
    load_settings,
)
from app.services.revenue_engine.icp import PRESETS, preset
from app.services.revenue_engine.prospecting import run_icp_prospecting

router = APIRouter()

ENGINE_WORKERS = (
    "apollo_prospecting_worker",
    "prospect_research_worker",
    "revenue_outreach_worker",
    "revenue_reply_worker",
    "revenue_deal_worker",
    "revenue_optimization_worker",
    "enterprise_commission_worker",
)


def _settings_response(engine: RevenueEngineSettings) -> RevenueEngineSettingsResponse:
    return RevenueEngineSettingsResponse(**engine.model_dump(), autonomous_active=engine.autonomous)


@router.get("/settings", response_model=RevenueEngineSettingsResponse)
async def get_settings(workspace_id: uuid.UUID, workspace: WorkspaceAccess) -> Any:
    """Effective revenue-engine settings for the workspace."""
    return _settings_response(load_settings(workspace.settings))


@router.put("/settings", response_model=RevenueEngineSettingsResponse)
async def put_settings(
    workspace_id: uuid.UUID,
    body: RevenueEngineSettings,
    workspace: WorkspaceAdminAccess,
    db: DB,
) -> Any:
    """Replace revenue-engine settings (admin). Autonomy needs ``validated``."""
    workspace.settings = dump_settings(workspace.settings, body)
    await db.commit()
    return _settings_response(body)


@router.get("/icp-presets", response_model=list[IcpPreset])
async def list_presets(workspace_id: uuid.UUID, workspace: WorkspaceAccess) -> Any:
    return [
        IcpPreset(
            key=key,
            name=value["name"],
            description=value["description"],
            apollo_filters=value["apollo_filters"],
            min_fit_score=value["min_fit_score"],
        )
        for key, value in PRESETS.items()
    ]


async def _validate_mission(db: DB, workspace_id: uuid.UUID, mission_id: uuid.UUID | None) -> None:
    if mission_id is None:
        return
    mission = await db.get(OutboundMission, mission_id)
    if mission is None or mission.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mission not found")


async def _get_icp(db: DB, workspace_id: uuid.UUID, icp_id: uuid.UUID) -> IdealCustomerProfile:
    icp = await db.get(IdealCustomerProfile, icp_id)
    if icp is None or icp.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ICP not found")
    return icp


@router.get("/icps", response_model=list[IcpResponse])
async def list_icps(workspace_id: uuid.UUID, workspace: WorkspaceAccess, db: DB) -> Any:
    rows = await db.execute(
        select(IdealCustomerProfile)
        .where(IdealCustomerProfile.workspace_id == workspace.id)
        .order_by(IdealCustomerProfile.created_at)
    )
    return list(rows.scalars().all())


@router.post("/icps", response_model=IcpResponse, status_code=status.HTTP_201_CREATED)
async def create_icp(
    workspace_id: uuid.UUID, body: IcpCreate, workspace: WorkspaceAdminAccess, db: DB
) -> Any:
    await _validate_mission(db, workspace.id, body.mission_id)
    icp = IdealCustomerProfile(workspace_id=workspace.id, **body.model_dump())
    db.add(icp)
    await db.commit()
    await db.refresh(icp)
    return icp


@router.post("/icps/from-preset", response_model=IcpResponse, status_code=status.HTTP_201_CREATED)
async def create_icp_from_preset(
    workspace_id: uuid.UUID, body: IcpFromPreset, workspace: WorkspaceAdminAccess, db: DB
) -> Any:
    try:
        definition = preset(body.preset)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown preset {body.preset}") from exc
    await _validate_mission(db, workspace.id, body.mission_id)
    icp = IdealCustomerProfile(
        workspace_id=workspace.id,
        name=body.name or definition["name"],
        description=definition["description"],
        value_proposition=body.value_proposition,
        mission_id=body.mission_id,
        apollo_filters=definition["apollo_filters"],
        scoring_weights=definition["scoring_weights"],
        min_fit_score=definition["min_fit_score"],
        daily_prospect_cap=definition["daily_prospect_cap"],
    )
    db.add(icp)
    await db.commit()
    await db.refresh(icp)
    return icp


@router.patch("/icps/{icp_id}", response_model=IcpResponse)
async def update_icp(
    workspace_id: uuid.UUID,
    icp_id: uuid.UUID,
    body: IcpUpdate,
    workspace: WorkspaceAdminAccess,
    db: DB,
) -> Any:
    icp = await _get_icp(db, workspace.id, icp_id)
    data = body.model_dump(exclude_unset=True)
    reset = data.pop("reset_cursor", False)
    if "mission_id" in data:
        await _validate_mission(db, workspace.id, data["mission_id"])
    if "apollo_filters" in data:
        reset = True  # new filters = new result set
    for key, value in data.items():
        setattr(icp, key, value)
    if reset:
        icp.search_cursor = {}
    await db.commit()
    await db.refresh(icp)
    return icp


@router.delete("/icps/{icp_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_icp(
    workspace_id: uuid.UUID, icp_id: uuid.UUID, workspace: WorkspaceAdminAccess, db: DB
) -> None:
    icp = await _get_icp(db, workspace.id, icp_id)
    await db.delete(icp)
    await db.commit()


@router.post("/icps/{icp_id}/run", response_model=ProspectingRunResponse)
async def run_icp_now(
    workspace_id: uuid.UUID,
    icp_id: uuid.UUID,
    workspace: WorkspaceAdminAccess,
    current_user: CurrentUser,
    db: DB,
) -> Any:
    """Run one prospecting pass now (respects daily caps and credit budget)."""
    icp = await _get_icp(db, workspace.id, icp_id)
    engine = load_settings(workspace.settings)
    try:
        client = await resolve_apollo_client(db, workspace.id)
    except ApolloNotConfiguredError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    try:
        async with client:
            outcome = await run_icp_prospecting(db, icp, client, engine)
    except ApolloRateLimitError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=429, detail="Apollo rate limit reached; retry later"
        ) from exc
    except ApolloAuthError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Apollo rejected the key: {exc}") from exc
    except ApolloError as exc:
        await db.rollback()
        raise HTTPException(status_code=502, detail=f"Apollo error: {exc}") from exc
    await db.commit()
    return ProspectingRunResponse(
        icp_id=outcome.icp_id,
        searched=outcome.searched,
        already_known=outcome.already_known,
        skipped_low_fit=outcome.skipped_low_fit,
        enriched=outcome.enriched,
        created=outcome.created,
        merged=outcome.merged,
        suppressed=outcome.suppressed,
        credits_used=outcome.credits_used,
        exhausted=outcome.exhausted,
        budget=outcome.budget,
    )


@router.get("/status", response_model=RevenueEngineStatusResponse)
async def engine_status(workspace_id: uuid.UUID, workspace: WorkspaceAccess, db: DB) -> Any:
    """Readiness + live state of the engine for this workspace."""
    from app.core.config import settings as app_settings
    from app.workers import WORKER_SPECS

    engine = load_settings(workspace.settings)
    integ_rows = await db.execute(
        select(WorkspaceIntegration.integration_type).where(
            WorkspaceIntegration.workspace_id == workspace.id,
            WorkspaceIntegration.is_active.is_(True),
        )
    )
    integrations = set(integ_rows.scalars().all())
    active_icps = int(
        (
            await db.execute(
                select(func.count(IdealCustomerProfile.id)).where(
                    IdealCustomerProfile.workspace_id == workspace.id,
                    IdealCustomerProfile.is_active.is_(True),
                )
            )
        ).scalar_one()
    )
    pending = int(
        (
            await db.execute(
                select(func.count(PendingAction.id)).where(
                    PendingAction.workspace_id == workspace.id,
                    PendingAction.status == "pending",
                    PendingAction.action_type.like("revenue_engine.%"),
                )
            )
        ).scalar_one()
    )
    status_rows = await db.execute(
        select(LeadProspect.status, func.count(LeadProspect.id))
        .where(LeadProspect.workspace_id == workspace.id, LeadProspect.icp_id.is_not(None))
        .group_by(LeadProspect.status)
    )
    by_status = {str(getattr(s, "value", s)): int(c) for s, c in status_rows.all()}

    workers: list[StageWorkerStatus] = []
    for spec in WORKER_SPECS:
        if spec.name in ENGINE_WORKERS:
            instance = spec.registry.get()
            workers.append(
                StageWorkerStatus(
                    name=spec.name,
                    enabled=spec.is_enabled(app_settings),
                    running=bool(instance and getattr(instance, "running", False)),
                )
            )

    gaps: list[str] = []
    if "apollo" not in integrations:
        gaps.append("Connect Apollo (Settings → Integrations) to source leads.")
    if active_icps == 0:
        gaps.append("Create an ideal customer profile.")
    if not engine.sender.from_email and "resend" not in integrations:
        gaps.append("Connect Resend or set a sender email for outreach.")
    if not engine.physical_address:
        gaps.append("Add a postal address (required in every commercial email footer).")
    if not (engine.booking.calcom_event_type_id or engine.booking.booking_url):
        gaps.append("Set a Cal.com event type or booking link for partner meetings.")
    if not engine.enabled:
        gaps.append("Turn the engine on.")

    return RevenueEngineStatusResponse(
        enabled=engine.enabled,
        autonomous_active=engine.autonomous,
        apollo_connected="apollo" in integrations,
        resend_connected="resend" in integrations,
        calcom_connected="calcom" in integrations,
        active_icps=active_icps,
        pending_approvals=pending,
        prospects_by_status=by_status,
        workers=workers,
        setup_gaps=gaps,
    )
