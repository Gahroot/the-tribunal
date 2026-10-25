"""Outreach API + public unsubscribe (real DB, auth deps overridden)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.deps import get_workspace, get_workspace_admin
from app.api.v1.revenue_engine import outreach as outreach_api
from app.api.v1.revenue_engine import public as public_api
from app.db.session import AsyncSessionLocal
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.outbound_sequence import OutboundSequenceEnrollment, SequenceEnrollmentStatus
from app.models.revenue_engine_event import RevenueEngineEvent
from app.models.workspace import Workspace
from app.services.revenue_engine.outreach import ensure_default_sequence
from app.services.revenue_engine.suppression import is_email_suppressed
from app.services.revenue_engine.tokens import create_unsubscribe_token
from tests.services.revenue_engine.outreach_support import (
    RESEARCH,
    drop_workspace,
    make_icp,
    make_prospect,
    make_workspace,
)


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture
async def two_workspaces() -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    a, b = await make_workspace(), await make_workspace()
    try:
        yield a, b
    finally:
        await drop_workspace(a)
        await drop_workspace(b)


def _app(member_of: uuid.UUID) -> FastAPI:
    app = FastAPI()
    app.include_router(outreach_api.router, prefix="/ws/{workspace_id}/re")
    app.include_router(public_api.router, prefix="/api/v1/revenue-engine/public")

    async def fake_workspace(workspace_id: uuid.UUID) -> Workspace:
        if workspace_id != member_of:
            raise HTTPException(status_code=404)
        async with AsyncSessionLocal() as db:
            ws = await db.get(Workspace, workspace_id)
            assert ws is not None
            return ws

    app.dependency_overrides[get_workspace] = fake_workspace
    app.dependency_overrides[get_workspace_admin] = fake_workspace
    return app


@pytest.mark.integration
async def test_outreach_api_happy_path_and_cross_workspace(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, b = two_workspaces
    async with AsyncSessionLocal() as db:
        icp_a = make_icp(db, a)
        icp_b = make_icp(db, b)
        await db.flush()
        pa = make_prospect(db, a, icp_a, 1, research=RESEARCH)
        pb = make_prospect(db, b, icp_b, 2, research=RESEARCH)
        await db.commit()
    transport = ASGITransport(app=_app(a))
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.get(f"/ws/{a}/re/prospects", params={"min_fit": 50, "q": "Fund"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 1 and body["items"][0]["id"] == str(pa.id)
        assert body["items"][0]["research_summary"] == RESEARCH["summary"]

        assert (await client.get(f"/ws/{a}/re/prospects/{pb.id}")).status_code == 404
        assert (
            await client.post(f"/ws/{a}/re/prospects/{pb.id}/enroll", json={})
        ).status_code == 404
        assert (await client.get(f"/ws/{b}/re/prospects/{pb.id}")).status_code == 404

        seq = await client.post(f"/ws/{a}/re/sequences/default")
        assert seq.status_code == 200 and len(seq.json()["steps"]) == 3
        again = await client.post(f"/ws/{a}/re/sequences/default")
        assert again.json()["id"] == seq.json()["id"]

        enr = await client.post(f"/ws/{a}/re/prospects/{pa.id}/enroll", json={})
        assert enr.status_code == 200, enr.text
        assert enr.json()["sequence_id"] == seq.json()["id"]
        assert enr.json()["status"] == "active"

        detail = (await client.get(f"/ws/{a}/re/prospects/{pa.id}")).json()
        assert detail["enrollment_status"] == "active" and detail["current_step"] == 0
        assert detail["research"]["confidence"] == 70
        assert "enrolled" in [e["event_type"] for e in detail["events"]]

        r = await client.post(f"/ws/{a}/re/prospects/{pa.id}/suppress", json={"reason": "manual"})
        assert r.status_code == 204
        detail = (await client.get(f"/ws/{a}/re/prospects/{pa.id}")).json()
        assert detail["status"] == "suppressed" and detail["enrollment_status"] == "cancelled"
        conflict = await client.post(f"/ws/{a}/re/prospects/{pa.id}/enroll", json={})
        assert conflict.status_code == 409  # suppressed prospects cannot be enrolled


@pytest.mark.integration
async def test_unsubscribe_token_flow(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _b = two_workspaces
    async with AsyncSessionLocal() as db:
        icp = make_icp(db, a)
        await db.flush()
        p = make_prospect(db, a, icp, 1, research=RESEARCH)
        await db.flush()
        db.add(
            OutboundSequenceEnrollment(
                workspace_id=a,
                sequence_id=(await ensure_default_sequence(db, a)).id,
                prospect_id=p.id,
                status=SequenceEnrollmentStatus.ACTIVE,
            )
        )
        await db.commit()
    email = p.email or ""
    token = create_unsubscribe_token(workspace_id=a, email=email, prospect_id=p.id)
    url = "/api/v1/revenue-engine/public/unsubscribe"
    async with AsyncClient(transport=ASGITransport(app=_app(a)), base_url="http://t") as client:
        bad = await client.get(url, params={"token": "nope"})
        assert bad.status_code == 400 and "invalid" in bad.text.lower()
        assert (await client.post(url, params={"token": "nope"})).status_code == 400
        page = await client.get(url, params={"token": token})
        assert page.status_code == 200 and "<form" in page.text and email not in page.text
        done = await client.post(
            url,
            params={"token": token},
            content="List-Unsubscribe=One-Click",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert done.status_code == 200 and email not in done.text
        assert (await client.post(url, params={"token": token})).status_code == 200  # idempotent
    async with AsyncSessionLocal() as db:
        assert await is_email_suppressed(db, a, email)
        enr = (
            (
                await db.execute(
                    select(OutboundSequenceEnrollment).where(
                        OutboundSequenceEnrollment.prospect_id == p.id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert enr.status == SequenceEnrollmentStatus.OPTED_OUT
        events = (
            (
                await db.execute(
                    select(RevenueEngineEvent.event_type).where(
                        RevenueEngineEvent.workspace_id == a
                    )
                )
            )
            .scalars()
            .all()
        )
        assert events.count("unsubscribed") == 1
        row = await db.get(LeadProspect, p.id)
        assert row is not None and row.status == ProspectStatus.SUPPRESSED
