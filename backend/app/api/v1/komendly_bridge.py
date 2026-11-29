"""Komendly voice bridge: Kly hands leads to Tribunal and reads call outcomes.

Bearer-token auth (``KOMENDLY_BRIDGE_TOKEN``, constant-time compare). The
workspace is always ``KOMENDLY_WORKSPACE_ID``; it is never read from a request.
"""

import secrets
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import get_db
from app.schemas.komendly_bridge import (
    KomendlyEventOut,
    KomendlyEventsResponse,
    KomendlyLeadResult,
    KomendlyLeadsRequest,
    KomendlyLeadsResponse,
    KomendlyOkResponse,
    KomendlySmsError,
    KomendlySmsRequest,
    KomendlySmsResponse,
    KomendlySuppressRequest,
)
from app.services.komendly import bridge

router = APIRouter()


def require_bridge_token(
    authorization: Annotated[str | None, Header()] = None,
) -> uuid.UUID:
    """Authenticate Kly and return the configured Komendly workspace id."""
    expected = settings.komendly_bridge_token
    workspace_id = bridge.komendly_workspace_id()
    if not expected or workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Komendly bridge is not configured",
        )
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")
    return workspace_id


WorkspaceId = Annotated[uuid.UUID, Depends(require_bridge_token)]
Db = Annotated[AsyncSession, Depends(get_db)]


@router.post("/leads", response_model=KomendlyLeadsResponse)
async def post_leads(
    body: KomendlyLeadsRequest, workspace_id: WorkspaceId, db: Db
) -> KomendlyLeadsResponse:
    """Gate and queue leads for Komendly AI voice calls (idempotent on external_id)."""
    results: list[KomendlyLeadResult] = []
    for lead in body.leads:
        decision = await bridge.process_lead(
            db,
            workspace_id,
            bridge.LeadInput(**lead.model_dump()),
        )
        results.append(
            KomendlyLeadResult(
                external_id=decision.external_id,
                accepted=decision.accepted,
                reason=decision.reason,
            )
        )
    return KomendlyLeadsResponse(results=results)


@router.get("/events", response_model=KomendlyEventsResponse)
async def get_events(
    workspace_id: WorkspaceId,
    db: Db,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> KomendlyEventsResponse:
    """Bridge events after a monotonic id cursor."""
    events = await bridge.list_events(db, workspace_id, after, limit)
    return KomendlyEventsResponse(
        events=[
            KomendlyEventOut(
                id=e.id,
                external_id=e.external_id or None,
                type=e.type,
                email=e.email,
                detail=e.detail,
                call_id=e.call_id,
                delivery=getattr(e, "delivery", None),
                sms_phone=getattr(e, "sms_phone", None),
                at=e.created_at,
            )
            for e in events
        ],
        next=events[-1].id if events else after,
    )


@router.post("/suppress", response_model=KomendlyOkResponse)
async def post_suppress(
    body: KomendlySuppressRequest, workspace_id: WorkspaceId, db: Db
) -> KomendlyOkResponse:
    """Opt the phone out globally and stop any pending call for the external_id."""
    await bridge.suppress(
        db, workspace_id, phone=body.phone, external_id=body.external_id, reason=body.reason
    )
    return KomendlyOkResponse()


@router.post(
    "/sms",
    response_model=KomendlySmsResponse,
    responses={409: {"model": KomendlySmsError}, 502: {"model": KomendlySmsError}},
)
async def post_sms(
    body: KomendlySmsRequest, workspace_id: WorkspaceId, db: Db
) -> KomendlySmsResponse | JSONResponse:
    """Text the gift link to the number the recipient asked for on the call (v1.1)."""
    result = await bridge.send_sms(
        db, workspace_id, external_id=body.external_id, to=body.to, body=body.body
    )
    if result.ok:
        return KomendlySmsResponse(message_id=result.message_id)
    code = 502 if result.reason == "send_failed" else 409
    return JSONResponse(status_code=code, content={"reason": result.reason})
