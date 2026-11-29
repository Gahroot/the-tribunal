"""Shared DB fixtures for enterprise-acquisition tests (real local Postgres)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from tests.services.revenue_engine.outreach_support import drop_workspace, make_workspace


@pytest.fixture(autouse=True)
async def _isolate_engine_pool() -> AsyncIterator[None]:
    from app.db.session import engine

    await engine.dispose(close=False)
    yield
    await engine.dispose(close=False)


@pytest.fixture(autouse=True)
def _no_real_kits(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never read the operator's real kits (/Users/groot/blocks) in tests."""
    from app.services.revenue_engine.enterprise import settings as ea_settings

    empty = tmp_path_factory.mktemp("no-kits")
    monkeypatch.setattr(ea_settings, "DEFAULT_KITS_ROOT", str(empty))


@pytest.fixture
async def two_workspaces() -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    a, b = await make_workspace(), await make_workspace()
    try:
        yield a, b
    finally:
        await drop_workspace(a)
        await drop_workspace(b)
