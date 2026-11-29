"""Enterprise acquisition API (real local DB; workspace deps overridden).

Integration-marked like the other revenue-engine API tests: run with
``pytest -m integration tests/api/test_enterprise_acquisition_api.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_current_user, get_workspace, get_workspace_admin
from app.api.v1.revenue_engine import enterprise as enterprise_api
from app.db.session import AsyncSessionLocal
from app.models.enterprise_acquisition import DemoCommission
from app.models.workspace import Workspace
from app.services.revenue_engine.enterprise.deploy import FakeDeployer
from app.services.revenue_engine.enterprise.executor import FakeExecutor
from tests.services.revenue_engine.outreach_support import drop_workspace, make_workspace

PILOT_ROW = {
    "rank": 1,
    "id": "acme-credit",
    "name": "Acme Credit Partners",
    "website": "https://www.acmecredit.example",
    "hq": "New York, NY",
    "cik": [],
    "crd": None,
    "segment": "Private credit manager (direct lending)",
    "verification_status": "spot-verified",
    "evidence": [
        {
            "claim": "Launched a $500M direct lending fund",
            "source_url": "https://www.acmecredit.example/news",
            "retrieved_at": "2026-11-27",
            "confidence": "high",
            "kind": "verified_fact",
        }
    ],
    "likely_operational_pain": "Manual covenant monitoring across a growing loan book",
    "best_fit_demo_use_case": "Covenant monitoring copilot",
}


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


def _app(member_of: uuid.UUID | None) -> FastAPI:
    app = FastAPI()
    app.include_router(enterprise_api.router, prefix="/ws/{workspace_id}/re")
    if member_of is None:
        return app  # real auth deps

    async def fake_workspace(workspace_id: uuid.UUID) -> Workspace:
        if workspace_id != member_of:
            raise HTTPException(status_code=404)
        async with AsyncSessionLocal() as db:
            ws = await db.get(Workspace, workspace_id)
            assert ws is not None
            return ws

    app.dependency_overrides[get_workspace] = fake_workspace
    app.dependency_overrides[get_workspace_admin] = fake_workspace
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=None)
    app.dependency_overrides[enterprise_api.get_executor] = lambda: FakeExecutor()
    app.dependency_overrides[enterprise_api.get_deployer] = FakeDeployer
    app.dependency_overrides[enterprise_api.get_page_fetcher] = lambda: None
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _import(client: AsyncClient, ws: uuid.UUID, **row: object) -> str:
    r = await client.post(
        f"/ws/{ws}/re/enterprise/accounts/import", json={"accounts": [{**PILOT_ROW, **row}]}
    )
    assert r.status_code == 200, r.text
    return str(r.json()["accounts"][0]["id"])


async def test_auth_required() -> None:
    ws = uuid.uuid4()
    async with _client(_app(None)) as client:
        assert (await client.get(f"/ws/{ws}/re/enterprise/accounts")).status_code == 401
        assert (await client.get(f"/ws/{ws}/re/enterprise/settings")).status_code == 401
        r = await client.post(
            f"/ws/{ws}/re/enterprise/accounts/{uuid.uuid4()}/commissions", json={}
        )
        assert r.status_code == 401


@pytest.mark.integration
async def test_import_list_detail_and_cross_workspace(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, b = two_workspaces
    async with _client(_app(b)) as client:
        other = await _import(client, b, name="Other Lender LLC", website="https://other.example")
    async with _client(_app(a)) as client:
        r = await client.post(
            f"/ws/{a}/re/enterprise/accounts/import", json={"accounts": [PILOT_ROW]}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] == 1 and body["evidence_added"] >= 2
        acc = body["accounts"][0]["id"]
        again = await client.post(
            f"/ws/{a}/re/enterprise/accounts/import", json={"accounts": [PILOT_ROW]}
        )
        assert again.json()["created"] == 0 and again.json()["accounts"][0]["id"] == acc

        lst = await client.get(
            f"/ws/{a}/re/enterprise/accounts", params={"q": "acme", "excluded": False}
        )
        assert lst.status_code == 200, lst.text
        assert lst.json()["total"] == 1 and lst.json()["items"][0]["id"] == acc

        detail = (await client.get(f"/ws/{a}/re/enterprise/accounts/{acc}")).json()
        assert len(detail["evidence"]["verified_fact"]) == 1
        assert len(detail["evidence"]["hypothesis"]) == 1

        # Cross-workspace: b's account is invisible from a; a cannot address b.
        assert (await client.get(f"/ws/{a}/re/enterprise/accounts/{other}")).status_code == 404
        r = await client.post(f"/ws/{a}/re/enterprise/accounts/{other}/commissions", json={})
        assert r.status_code == 404
        assert (
            await client.patch(f"/ws/{a}/re/enterprise/accounts/{other}", json={})
        ).status_code == 404
        assert (await client.get(f"/ws/{b}/re/enterprise/accounts")).status_code == 404
        assert (
            await client.get(f"/ws/{a}/re/enterprise/commissions/{uuid.uuid4()}")
        ).status_code == 404


@pytest.mark.integration
async def test_commission_idempotent_and_lifecycle(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, b = two_workspaces
    async with _client(_app(a)) as client:
        acc = await _import(client, a)
        r1 = await client.post(f"/ws/{a}/re/enterprise/accounts/{acc}/commissions", json={})
        assert r1.status_code == 201, r1.text
        r2 = await client.post(f"/ws/{a}/re/enterprise/accounts/{acc}/commissions", json={})
        assert r2.status_code == 200 and r2.json()["id"] == r1.json()["id"]
        cid = r1.json()["id"]
        assert r1.json()["state"] == "queued" and r1.json()["gate"]["passed"] is False
        assert "access_passcode_hash" not in r1.json()

        got = await client.get(f"/ws/{a}/re/enterprise/commissions/{cid}")
        assert got.status_code == 200 and got.json()["idempotency_key"]

        # Gate items only while verifying; deploy only when verified.
        check = {
            "category": "functional",
            "item": "2.1",
            "passed": True,
            "verifier": "qa-agent",
            "artifacts": ["evidence/signin.png"],
        }
        assert (
            await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/verification", json=check)
        ).status_code == 409
        assert (
            await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/deploy")
        ).status_code == 409
        async with AsyncSessionLocal() as db:
            row = await db.get(DemoCommission, uuid.UUID(cid))
            assert row is not None
            row.state = "verifying"
            row.attempts = 1
            await db.commit()
        ok = await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/verification", json=check)
        assert ok.status_code == 200, ok.text
        assert "functional/2.1" not in ok.json()["gate"]["missing"]
        bad = {**check, "verifier": "ezcoder"}
        r = await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/verification", json=bad)
        assert r.status_code == 422

        cancel = await client.post(
            f"/ws/{a}/re/enterprise/commissions/{cid}/cancel", json={"reason": "operator test"}
        )
        assert cancel.status_code == 200 and cancel.json()["state"] == "cancelled", cancel.text
        retry = await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/retry")
        assert retry.status_code == 201 and retry.json()["id"] != cid
        again = await client.post(f"/ws/{a}/re/enterprise/commissions/{cid}/retry")
        assert again.status_code == 200 and again.json()["id"] == retry.json()["id"]
        r = await client.post(
            f"/ws/{a}/re/enterprise/commissions/{cid}/revoke", json={"reason": "nope"}
        )
        assert r.status_code == 409

        timeline = (await client.get(f"/ws/{a}/re/enterprise/accounts/{acc}")).json()["timeline"]
        assert {"ea_commissioned", "ea_cancelled"} <= {e["event_type"] for e in timeline}

    async with _client(_app(b)) as client:
        assert (await client.get(f"/ws/{b}/re/enterprise/commissions/{cid}")).status_code == 404


@pytest.mark.integration
async def test_kill_switch_blocks_commission(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, _ = two_workspaces
    async with _client(_app(a)) as client:
        acc = await _import(client, a)
        r = await client.patch(f"/ws/{a}/re/enterprise/settings", json={"kill_switch": True})
        assert r.status_code == 200 and r.json()["kill_switch"] is True
        r = await client.post(f"/ws/{a}/re/enterprise/accounts/{acc}/commissions", json={})
        assert r.status_code == 409 and "kill switch" in r.json()["detail"].lower()
        await client.patch(f"/ws/{a}/re/enterprise/settings", json={"kill_switch": False})
        await client.patch(f"/ws/{a}/re/enterprise/accounts/{acc}", json={"kill_switch": True})
        r = await client.post(f"/ws/{a}/re/enterprise/accounts/{acc}/commissions", json={})
        assert r.status_code == 409
        detail = (await client.get(f"/ws/{a}/re/enterprise/accounts/{acc}")).json()
        assert detail["commissions"] == [] and detail["kill_switch"] is True


@pytest.mark.integration
async def test_validation_errors_and_overrides(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, _ = two_workspaces
    async with _client(_app(a)) as client:
        assert (
            await client.post(f"/ws/{a}/re/enterprise/accounts/import", json={"accounts": []})
        ).status_code == 422
        assert (
            await client.post(
                f"/ws/{a}/re/enterprise/accounts/import", json={"accounts": [{"rank": 1}]}
            )
        ).status_code == 422
        assert (
            await client.patch(f"/ws/{a}/re/enterprise/settings", json={"daily_send_cap": -1})
        ).status_code == 422
        assert (
            await client.patch(f"/ws/{a}/re/enterprise/settings", json={"api_key": "x"})
        ).status_code == 422
        assert (
            await client.post(f"/ws/{a}/re/enterprise/discovery/run", json={"queries": []})
        ).status_code == 422
        r = await client.get(f"/ws/{a}/re/enterprise/accounts", params={"sort": "bogus"})
        assert r.status_code == 422

        acc = await _import(client, a)
        r = await client.patch(
            f"/ws/{a}/re/enterprise/accounts/{acc}/qualification", json={"decision": "qualified"}
        )
        assert r.status_code == 422  # reason required
        v1 = await client.patch(
            f"/ws/{a}/re/enterprise/accounts/{acc}/qualification",
            json={"decision": "needs_review", "reason": "awaiting AUM check"},
        )
        assert v1.status_code == 200 and v1.json()["version"] == 1
        v2 = await client.patch(
            f"/ws/{a}/re/enterprise/accounts/{acc}/qualification",
            json={"decision": "qualified", "reason": "confirmed budget on call"},
        )
        assert v2.json()["version"] == 2 and v2.json()["override_note"]

        settings = await client.patch(
            f"/ws/{a}/re/enterprise/settings",
            json={
                "postal_address": "1 Main St, Denver CO",
                "test_recipient_allowlist": ["qa@example.com"],
                "sender": {"from_name": "Ops"},
            },
        )
        body = settings.json()
        assert body["sender"]["from_name"] == "Ops" and body["sender"]["from_email"]
        assert body["test_recipient_allowlist"] == ["qa@example.com"]

        kit = await client.patch(
            f"/ws/{a}/re/enterprise/settings",
            json={
                "brand_policy": "neutral",
                "allow_prospect_logo": False,
                "deploy_target": "railway",
                "kits_enabled": True,
                "harvest_enabled": False,
                "goal_max_rounds_harvest": 4,
            },
        )
        assert kit.status_code == 200, kit.text
        kb = kit.json()
        assert kb["brand_policy"] == "neutral" and kb["deploy_target"] == "railway"
        assert kb["harvest_enabled"] is False and kb["goal_max_rounds_harvest"] == 4
        assert kb["postal_address"] == "1 Main St, Denver CO"  # untouched by partial update
        for bad in (
            {"brand_policy": "full_logo"},
            {"deploy_target": "aws"},
            {"goal_max_rounds_harvest": 0},
            {"kits_root": "/etc"},
            {"npx_binary": "/bin/sh"},
        ):
            r = await client.patch(f"/ws/{a}/re/enterprise/settings", json=bad)
            assert r.status_code == 422, bad

        ex = await client.patch(
            f"/ws/{a}/re/enterprise/accounts/{acc}",
            json={"excluded": True, "exclusion_reason": "DNC"},
        )
        assert ex.json()["excluded"] is True and ex.json()["status"] == "excluded"
        r = await client.post(f"/ws/{a}/re/enterprise/accounts/{acc}/commissions", json={})
        assert r.status_code == 409
        lst = await client.get(f"/ws/{a}/re/enterprise/accounts", params={"excluded": True})
        assert lst.json()["total"] == 1


# --- outreach, stakeholders, funnel ----------------------------------------------


async def test_new_routes_require_auth() -> None:
    ws, oid = uuid.uuid4(), uuid.uuid4()
    async with _client(_app(None)) as client:
        assert (await client.get(f"/ws/{ws}/re/enterprise/funnel")).status_code == 401
        for path, body in (
            (f"commissions/{oid}/outreach", {"stakeholder_id": str(oid)}),
            (f"accounts/{oid}/sales-stage", {"stage": "proposal"}),
            (f"accounts/{oid}/loss", {"reason": "timing"}),
        ):
            r = await client.post(f"/ws/{ws}/re/enterprise/{path}", json=body)
            assert r.status_code == 401, path
        r = await client.patch(
            f"/ws/{ws}/re/enterprise/accounts/{oid}/stakeholders/{oid}", json={"role": "buyer"}
        )
        assert r.status_code == 401


async def _deployed_demo(ws_id: uuid.UUID, allow: str) -> tuple[str, str, str]:
    from datetime import UTC, datetime, timedelta

    from app.models.enterprise_acquisition import EnterpriseStakeholder
    from app.services.revenue_engine.enterprise.settings import dump_settings
    from tests.services.revenue_engine.enterprise.commission_support import account, cfg

    async with AsyncSessionLocal() as db:
        ws = await db.get(Workspace, ws_id)
        assert ws is not None
        ws.settings = dump_settings(ws.settings, cfg(test_recipient_allowlist=[allow]))
        acct = await account(db, ws)
        now = datetime.now(UTC)
        commission = DemoCommission(
            workspace_id=ws_id,
            account_id=acct.id,
            idempotency_key=uuid.uuid4().hex,
            state="deployed",
            goal="g",
            deployed_url="https://demo-x.vercel.app",
            url_verified_at=now,
            expires_at=now + timedelta(days=10),
        )
        sh = EnterpriseStakeholder(
            workspace_id=ws_id, account_id=acct.id, name="Dana Smith", title="COO"
        )
        db.add_all([commission, sh])
        await db.commit()
        return str(acct.id), str(commission.id), str(sh.id)


@pytest.mark.integration
async def test_stakeholder_outreach_sales_stages_and_funnel(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, b = two_workspaces
    email = f"dana-{uuid.uuid4().hex[:6]}@acme.example"
    acct, commission, sh = await _deployed_demo(a, email)
    base = f"/ws/{a}/re/enterprise"
    async with _client(_app(a)) as client:
        sh_url = f"{base}/accounts/{acct}/stakeholders/{sh}"
        assert (await client.patch(sh_url, json={"email": "nope"})).status_code == 422
        assert (await client.patch(sh_url, json={"role": "boss"})).status_code == 422
        r = await client.patch(sh_url, json={"email": email, "role": "buyer"})
        assert r.status_code == 200, r.text
        assert r.json()["created_prospect"] is True and r.json()["prospect_id"]
        assert r.json()["role"] == "buyer" and r.json()["suppressed"] is False

        out_url = f"{base}/commissions/{commission}/outreach"
        r = await client.post(out_url, json={"stakeholder_id": sh, "use_ai": False})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "pending" and r.json()["pending_action_id"]
        assert "https://demo-x.vercel.app" in r.json()["body_text"]
        r = await client.post(out_url, json={"stakeholder_id": sh, "use_ai": False})
        assert (r.json()["status"], r.json()["reason"]) == ("blocked", "duplicate")
        r = await client.post(out_url, json={"stakeholder_id": str(uuid.uuid4())})
        assert r.status_code == 404


@pytest.mark.integration
async def test_sales_stages_loss_and_funnel(two_workspaces: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_workspaces
    acct, commission, sh = await _deployed_demo(a, "x@acme.example")
    base = f"/ws/{a}/re/enterprise"
    async with _client(_app(a)) as client:
        stage_url = f"{base}/accounts/{acct}/sales-stage"
        assert (await client.post(stage_url, json={"stage": "meeting_held"})).status_code == 409
        for stage in ("meeting_booked", "meeting_held"):
            assert (await client.post(stage_url, json={"stage": stage})).status_code == 200
        assert (await client.post(stage_url, json={"stage": "signed"})).status_code == 409
        r = await client.post(stage_url, json={"stage": "signed", "amount": 75000})
        assert r.status_code == 200 and r.json()["account_status"] == "won"
        assert r.json()["amount"] == 75000
        assert (await client.post(stage_url, json={"stage": "deployed"})).status_code == 422

        r = await client.get(f"{base}/funnel", params={"min_sample": 1})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["meetings"] == {"booked": 1, "held": 1, "held_rate": 1.0}
        assert data["value"]["signed"] == 75000 and data["value"]["collected"] == 0
        held = next(s for s in data["stages"] if s["stage"] == "meeting_held")
        assert (held["numerator"], held["denominator"]) == (1, 1)
        assert (await client.get(f"{base}/funnel", params={"cohort": "2026"})).status_code == 422
        seg = await client.get(f"{base}/funnel", params={"segment": "cre"})
        assert seg.json()["meetings"]["booked"] == 0

        loss_url = f"{base}/accounts/{acct}/loss"
        assert (await client.post(loss_url, json={"reason": "vibes"})).status_code == 422
        r = await client.post(loss_url, json={"reason": "timing", "note": "next fiscal year"})
        assert r.status_code == 200 and r.json()["account_status"] == "lost"

    async with _client(_app(b)) as other:
        ob = f"/ws/{b}/re/enterprise"
        r = await other.post(f"{ob}/commissions/{commission}/outreach", json={"stakeholder_id": sh})
        assert r.status_code == 404
        r = await other.patch(f"{ob}/accounts/{acct}/stakeholders/{sh}", json={"role": "user"})
        assert r.status_code == 404
        r = await other.post(f"{ob}/accounts/{acct}/sales-stage", json={"stage": "proposal"})
        assert r.status_code == 404
        r = await other.get(f"{ob}/funnel")
        assert r.status_code == 200 and r.json()["meetings"]["booked"] == 0
    async with _client(_app(a)) as client:
        assert (await client.get(f"/ws/{b}/re/enterprise/funnel")).status_code == 404
