"""Improvement suggestions management endpoints."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import extract, func, select
from sqlalchemy.orm import selectinload

from app.api.crud import get_or_404
from app.api.deps import DB, CurrentUser, get_workspace
from app.db.pagination import paginate
from app.db.scope import apply_workspace_scope
from app.models.agent import Agent
from app.models.improvement_suggestion import ImprovementSuggestion
from app.models.prompt_version import PromptVersion
from app.models.workspace import Workspace
from app.schemas.improvement_suggestion import (
    ApproveResponse,
    GenerateSuggestionsRequest,
    ImprovementSuggestionListResponse,
    ImprovementSuggestionResponse,
    RejectSuggestionRequest,
)
from app.services.ai.openai_credentials import workspace_openai_scope
from app.services.ai.prompt_improvement_service import PromptImprovementService

router = APIRouter()

_SOURCE_PROMPT_NOT_PROVIDED = object()
_SOURCE_GREETING_NOT_PROVIDED = object()


def _suggestion_response(
    suggestion: ImprovementSuggestion,
    *,
    source_prompt: str | object = _SOURCE_PROMPT_NOT_PROVIDED,
    source_greeting: str | None | object = _SOURCE_GREETING_NOT_PROVIDED,
) -> ImprovementSuggestionResponse:
    """Build an improvement suggestion response with its source prompt included."""
    resolved_source_prompt = (
        suggestion.source_version.system_prompt
        if source_prompt is _SOURCE_PROMPT_NOT_PROVIDED
        else cast(str, source_prompt)
    )
    resolved_source_greeting = (
        suggestion.source_version.initial_greeting
        if source_greeting is _SOURCE_GREETING_NOT_PROVIDED
        else cast(str | None, source_greeting)
    )

    return ImprovementSuggestionResponse(
        id=suggestion.id,
        agent_id=suggestion.agent_id,
        source_version_id=suggestion.source_version_id,
        source_prompt=resolved_source_prompt,
        source_greeting=resolved_source_greeting,
        suggested_prompt=suggestion.suggested_prompt,
        suggested_greeting=suggestion.suggested_greeting,
        mutation_type=suggestion.mutation_type,
        analysis_summary=suggestion.analysis_summary,
        expected_improvement=suggestion.expected_improvement,
        status=suggestion.status,
        reviewed_at=suggestion.reviewed_at.isoformat() if suggestion.reviewed_at else None,
        reviewed_by_id=suggestion.reviewed_by_id,
        rejection_reason=suggestion.rejection_reason,
        created_version_id=suggestion.created_version_id,
        created_at=suggestion.created_at.isoformat(),
    )


@router.get("", response_model=ImprovementSuggestionListResponse)
async def list_suggestions(
    workspace_id: uuid.UUID,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
    agent_id: uuid.UUID | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ImprovementSuggestionListResponse:
    """List improvement suggestions for a workspace.

    Optionally filter by agent_id and/or status.
    """
    # Build query with workspace filter via agent
    query = apply_workspace_scope(
        select(ImprovementSuggestion)
        .options(selectinload(ImprovementSuggestion.source_version))
        .join(Agent, ImprovementSuggestion.agent_id == Agent.id),
        Agent,
        workspace_id,
    ).order_by(ImprovementSuggestion.created_at.desc())

    if agent_id:
        query = query.where(ImprovementSuggestion.agent_id == agent_id)

    if status_filter:
        query = query.where(ImprovementSuggestion.status == status_filter)

    result = await paginate(db, query, page=page, page_size=page_size)

    return ImprovementSuggestionListResponse(
        items=[_suggestion_response(s) for s in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        pages=result.pages,
    )


@router.get("/pending-count")
async def get_pending_count(
    workspace_id: uuid.UUID,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
) -> dict[str, int]:
    """Get count of pending suggestions for the workspace."""
    result = await db.execute(
        apply_workspace_scope(
            select(func.count(ImprovementSuggestion.id)).join(
                Agent, ImprovementSuggestion.agent_id == Agent.id
            ),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.status == "pending")
    )
    count = result.scalar() or 0

    return {"pending_count": count}


@router.get("/stats")
async def get_suggestion_stats(
    workspace_id: uuid.UUID,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
) -> dict[str, int]:
    """Get suggestion stats for the workspace.

    Returns approved_count, rejected_count, and auto_generated_count (current month).
    """
    # Approved count
    approved_result = await db.execute(
        apply_workspace_scope(
            select(func.count(ImprovementSuggestion.id)).join(
                Agent, ImprovementSuggestion.agent_id == Agent.id
            ),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.status == "approved")
    )
    approved_count = approved_result.scalar() or 0

    # Rejected count
    rejected_result = await db.execute(
        apply_workspace_scope(
            select(func.count(ImprovementSuggestion.id)).join(
                Agent, ImprovementSuggestion.agent_id == Agent.id
            ),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.status == "rejected")
    )
    rejected_count = rejected_result.scalar() or 0

    # Auto-generated count (current month)
    now = datetime.now(UTC)
    auto_generated_result = await db.execute(
        apply_workspace_scope(
            select(func.count(ImprovementSuggestion.id)).join(
                Agent, ImprovementSuggestion.agent_id == Agent.id
            ),
            Agent,
            workspace_id,
        ).where(
            extract("year", ImprovementSuggestion.created_at) == now.year,
            extract("month", ImprovementSuggestion.created_at) == now.month,
        )
    )
    auto_generated_count = auto_generated_result.scalar() or 0

    return {
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "auto_generated_count": auto_generated_count,
    }


@router.get("/{suggestion_id}", response_model=ImprovementSuggestionResponse)
async def get_suggestion(
    workspace_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
) -> ImprovementSuggestionResponse:
    """Get a specific improvement suggestion."""
    result = await db.execute(
        apply_workspace_scope(
            select(ImprovementSuggestion)
            .options(selectinload(ImprovementSuggestion.source_version))
            .join(Agent, ImprovementSuggestion.agent_id == Agent.id),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.id == suggestion_id)
    )
    suggestion = result.scalar_one_or_none()

    if not suggestion:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Suggestion not found",
        )

    return _suggestion_response(suggestion)


@router.post("/{suggestion_id}/approve", response_model=ApproveResponse)
async def approve_suggestion(
    workspace_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
    activate: bool = Query(True),
) -> ApproveResponse:
    """Approve a suggestion and create a new prompt version.

    If activate=True (default), the new version is activated for A/B testing.
    """
    # Verify suggestion belongs to workspace
    result = await db.execute(
        apply_workspace_scope(
            select(ImprovementSuggestion)
            .options(selectinload(ImprovementSuggestion.source_version))
            .join(Agent, ImprovementSuggestion.agent_id == Agent.id),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.id == suggestion_id)
    )
    suggestion = result.scalar_one_or_none()

    if not suggestion:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Suggestion not found",
        )

    source_prompt = suggestion.source_version.system_prompt
    source_greeting = suggestion.source_version.initial_greeting

    try:
        service = PromptImprovementService()
        updated_suggestion, new_version = await service.approve_suggestion(
            db=db,
            suggestion_id=suggestion_id,
            user_id=current_user.id,
            activate=activate,
        )

        return ApproveResponse(
            suggestion=_suggestion_response(
                updated_suggestion,
                source_prompt=source_prompt,
                source_greeting=source_greeting,
            ),
            created_version_id=new_version.id,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post("/{suggestion_id}/reject", response_model=ImprovementSuggestionResponse)
async def reject_suggestion(
    workspace_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    body: RejectSuggestionRequest,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
) -> ImprovementSuggestionResponse:
    """Reject a suggestion with optional reason."""
    # Verify suggestion belongs to workspace
    result = await db.execute(
        apply_workspace_scope(
            select(ImprovementSuggestion)
            .options(selectinload(ImprovementSuggestion.source_version))
            .join(Agent, ImprovementSuggestion.agent_id == Agent.id),
            Agent,
            workspace_id,
        ).where(ImprovementSuggestion.id == suggestion_id)
    )
    suggestion = result.scalar_one_or_none()

    if not suggestion:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Suggestion not found",
        )

    source_prompt = suggestion.source_version.system_prompt
    source_greeting = suggestion.source_version.initial_greeting

    try:
        service = PromptImprovementService()
        updated = await service.reject_suggestion(
            db=db,
            suggestion_id=suggestion_id,
            user_id=current_user.id,
            reason=body.reason,
        )

        return _suggestion_response(
            updated,
            source_prompt=source_prompt,
            source_greeting=source_greeting,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


# =============================================================================
# Agent-specific endpoints for generating suggestions
# =============================================================================


@router.post("/agents/{agent_id}/generate", response_model=list[ImprovementSuggestionResponse])
async def generate_suggestions_for_agent(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    body: GenerateSuggestionsRequest,
    current_user: CurrentUser,
    db: DB,
    workspace: Annotated[Workspace, Depends(get_workspace)],
) -> list[ImprovementSuggestionResponse]:
    """Generate improvement suggestions for an agent's active prompt.

    Analyzes recent call performance and generates AI-powered improvement suggestions.
    """
    # Verify agent exists and belongs to workspace
    agent = await get_or_404(db, Agent, agent_id, workspace_id=workspace_id)

    # Get active version
    result = await db.execute(
        select(PromptVersion).where(
            PromptVersion.agent_id == agent_id,
            PromptVersion.is_active.is_(True),
            PromptVersion.arm_status == "active",
        )
    )
    active_version = result.scalar_one_or_none()

    if not active_version:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active prompt version found for this agent",
        )

    # Check minimum calls
    if active_version.total_calls < agent.auto_improve_min_calls:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Need at least {agent.auto_improve_min_calls} calls "
            f"(current: {active_version.total_calls})",
        )

    service = PromptImprovementService()

    # Analyze and generate on the workspace's own OpenAI integration when present.
    selection = await service._selection(db, active_version)
    async with workspace_openai_scope(db, workspace_id):
        analysis = await service.analyze_performance(db, active_version)
        variations = await service.generate_variations(
            active_version,
            analysis,
            num_variations=body.num_suggestions,
            selection=selection,
        )

    # Create suggestions
    suggestions: list[ImprovementSuggestionResponse] = []
    for variation in variations:
        suggestion = await service.create_suggestion(
            db=db,
            version=active_version,
            variation=variation,
            analysis_summary=analysis.summary,
        )
        suggestions.append(
            _suggestion_response(
                suggestion,
                source_prompt=active_version.system_prompt,
                source_greeting=active_version.initial_greeting,
            )
        )

    await db.commit()

    return suggestions
