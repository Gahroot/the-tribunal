"""Revenue engine deals API (stage 5).

Mounted under ``/workspaces/{workspace_id}/revenue-engine``. Opportunities
outside the workspace's engine scope return 404.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import DB, WorkspaceAccess
from app.schemas.revenue_engine_deals import DealItem, ProposalDraftResponse
from app.services.revenue_engine.config import load_settings
from app.services.revenue_engine.deals import (
    deal_item,
    draft_proposal,
    evaluate_deal,
    get_engine_opportunity,
    list_engine_opportunities,
    recommend_next_action,
)

router = APIRouter()


async def _opportunity_or_404(db: DB, workspace_id: uuid.UUID, opportunity_id: uuid.UUID) -> Any:
    opp = await get_engine_opportunity(db, workspace_id, opportunity_id)
    if opp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal not found")
    return opp


@router.get("/deals", response_model=list[DealItem])
async def list_deals(
    workspace_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
    stalled_only: bool = Query(default=False),
) -> Any:
    """Engine-sourced deals with health, stall state, next action and proposal status."""
    engine = load_settings(workspace.settings)
    items: list[dict[str, Any]] = []
    for opp in await list_engine_opportunities(db, workspace.id):
        state = await evaluate_deal(db, opp, engine)
        if stalled_only and not state.stalled:
            continue
        items.append(await deal_item(db, state))
    return items


@router.post("/deals/{opportunity_id}/proposal", response_model=ProposalDraftResponse)
async def create_proposal(
    workspace_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
) -> Any:
    """Draft a proposal and park it for approval (never sent without a human)."""
    opp = await _opportunity_or_404(db, workspace.id, opportunity_id)
    action, proposal = await draft_proposal(db, opp, load_settings(workspace.settings))
    await db.commit()
    return {"pending_action_id": action.id, "proposal": proposal}


@router.post("/deals/{opportunity_id}/next-action", response_model=DealItem)
async def next_action(
    workspace_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    workspace: WorkspaceAccess,
    db: DB,
) -> Any:
    """Recompute and park the recommended next step for one deal."""
    opp = await _opportunity_or_404(db, workspace.id, opportunity_id)
    engine = load_settings(workspace.settings)
    state = await evaluate_deal(db, opp, engine)
    if opp.status == "open":
        await recommend_next_action(db, state, engine)
    await db.commit()
    return await deal_item(db, state)
