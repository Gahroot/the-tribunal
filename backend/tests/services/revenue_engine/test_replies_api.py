"""Replies API: list + reprocess, workspace-scoped (real DB, auth overridden)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_current_user, get_db, get_workspace
from app.api.v1.revenue_engine import replies as replies_api
from app.db.session import AsyncSessionLocal
from app.models.workspace import Workspace
from tests.services.revenue_engine.test_replies import _ingest, _setup


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.ai.openai_credentials as creds

    monkeypatch.setattr(creds, "is_openai_configured", lambda: False)


def _app(allowed: uuid.UUID) -> FastAPI:
    app = FastAPI()

    async def override_db() -> AsyncIterator[object]:
        async with AsyncSessionLocal() as db:
            yield db

    async def override_workspace(workspace_id: uuid.UUID) -> Workspace:
        from fastapi import HTTPException

        if workspace_id != allowed:
            raise HTTPException(status_code=404, detail="Workspace not found or access denied")
        async with AsyncSessionLocal() as db:
            ws = await db.get(Workspace, workspace_id)
            assert ws is not None
            return ws

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_workspace] = override_workspace
    app.dependency_overrides[get_current_user] = lambda: object()
    app.include_router(
        replies_api.router, prefix="/api/v1/workspaces/{workspace_id}/revenue-engine"
    )
    return app


@pytest.mark.integration
@pytest.mark.asyncio
async def test_replies_list_reprocess_and_cross_workspace_404() -> None:
    async with AsyncSessionLocal() as db:
        a = await _setup(db)
        b = await _setup(db)
        await db.commit()
        event_a = await _ingest(db, a, "Please unsubscribe me")
        event_b = await _ingest(db, b, "Not interested")
        ws_a = a["ws"].id

    transport = ASGITransport(app=_app(ws_a))
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        base = f"/api/v1/workspaces/{ws_a}/revenue-engine"
        listed = await client.get(f"{base}/replies")
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 1 and body["page"] == 1
        item = body["items"][0]
        assert item["id"] == str(event_a.id) and item["classification"] is None
        assert item["prospect_name"] == "Pat Manager" and item["meeting_booked"] is False

        re = await client.post(f"{base}/replies/{event_a.id}/reprocess")
        assert re.status_code == 200, re.text
        assert re.json()["classification"] == "unsubscribe"

        filtered = await client.get(f"{base}/replies", params={"classification": "unsubscribe"})
        assert filtered.json()["total"] == 1
        empty = await client.get(f"{base}/replies", params={"classification": "interested"})
        assert empty.json()["total"] == 0

        # Another workspace's reply is invisible from workspace A.
        cross = await client.post(f"{base}/replies/{event_b.id}/reprocess")
        assert cross.status_code == 404
        other = await client.get(f"/api/v1/workspaces/{b['ws'].id}/revenue-engine/replies")
        assert other.status_code == 404
