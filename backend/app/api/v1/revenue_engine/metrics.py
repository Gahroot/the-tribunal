"""Revenue engine metrics + optimizations API (stage 6).

Mounted under ``/workspaces/{workspace_id}/revenue-engine``.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select

from app.api.deps import DB, WorkspaceAccess, WorkspaceAdminAccess
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.schemas.revenue_engine_metrics import MetricsResponse, OptimizationItem
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.metrics import compute_metrics
from app.services.revenue_engine.optimizer import list_optimizations, run_optimizer

router = APIRouter()


@router.get("/metrics", response_model=MetricsResponse)
async def get_metrics(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    days: int = Query(default=30, ge=1, le=365),
    icp_id: uuid.UUID | None = Query(default=None),
) -> Any:
    """Funnel, conversion rates, pipeline/revenue, cost and ROI from the event ledger."""
    if icp_id is not None:
        found = await db.execute(
            select(IdealCustomerProfile.id).where(
                IdealCustomerProfile.id == icp_id,
                IdealCustomerProfile.workspace_id == workspace.id,
            )
        )
        if found.scalar_one_or_none() is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ICP not found")
    return await compute_metrics(db, workspace.id, days=days, icp_id=icp_id)


@router.get("/optimizations", response_model=list[OptimizationItem])
async def get_optimizations(workspace_id: uuid.UUID, workspace: WorkspaceAccess, db: DB) -> Any:
    return await list_optimizations(db, workspace.id)


@router.post("/optimizations/run", response_model=list[OptimizationItem])
async def run_optimizations(
    workspace_id: uuid.UUID, workspace: WorkspaceAdminAccess, db: DB
) -> Any:
    """Run the optimizer now; returns all optimizations (new ones included)."""
    await run_optimizer(db, workspace.id, load_settings(workspace.settings))
    await db.commit()
    return await list_optimizations(db, workspace.id)
