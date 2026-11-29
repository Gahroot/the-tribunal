"""RailwayDeployer command construction (fake runner) + per-commission deploy target routing."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise.deploy import (
    FakeDeployer,
    MultiDeployer,
    RailwayDeployer,
    _take_down,
    deploy_target,
)
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings


class Recorder:
    def __init__(self, outputs: dict[str, str] | None = None, fail: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.outputs = outputs or {}
        self.fail = fail

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"argv": argv, **kw})
        code = 1 if self.fail and argv[1] == self.fail else 0
        out = self.outputs.get(argv[1], "")
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="nope" if code else "")


def test_railway_deploy_commands(tmp_path: Path) -> None:
    rec = Recorder(
        {
            "init": '{"projectId": "proj-123", "name": "demo-abc"}',
            "domain": '{"domain": "https://demo-abc-production.up.railway.app"}',
        }
    )
    dep = RailwayDeployer(runner=rec, workspace="bm")
    result = dep.deploy(tmp_path, passcode="s3cret", slug="demo-abc")
    argvs = [c["argv"] for c in rec.calls]
    assert argvs == [
        ["railway", "init", "--name", "demo-abc", "--json", "--workspace", "bm"],
        ["railway", "add", "--service", "demo-abc", "--json"],
        ["railway", "variable", "set", "DEMO_PASSCODE", "--stdin", "--service", "demo-abc",
         "--skip-deploys", "--json"],
        ["railway", "variable", "set", "APP_SECRET", "--stdin", "--service", "demo-abc",
         "--skip-deploys", "--json"],
        ["railway", "up", "--ci", "--service", "demo-abc"],
        ["railway", "domain", "--service", "demo-abc", "--json"],
    ]  # fmt: skip
    assert all(c["cwd"] == tmp_path for c in rec.calls)
    # Secrets go over stdin, never argv.
    assert rec.calls[2]["input"] == "s3cret"
    assert len(rec.calls[3]["input"]) == 64
    assert not any("s3cret" in a for argv in argvs for a in argv)
    assert result.url == "https://demo-abc-production.up.railway.app"
    assert result.provider == "railway" and result.deployment_id == "proj-123"
    dep.remove("proj-123")
    delete = ["railway", "delete", "--project", "proj-123", "--yes", "--json"]
    assert rec.calls[-1]["argv"] == delete


def test_railway_failure_and_missing_domain(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="railway up failed"):
        RailwayDeployer(runner=Recorder(fail="up")).deploy(tmp_path, passcode="p", slug="d")
    with pytest.raises(RuntimeError, match="no railway domain"):
        RailwayDeployer(runner=Recorder()).deploy(tmp_path, passcode="p", slug="d")


def _commission(target: str | None) -> DemoCommission:
    comp = {"kit_id": "credit-platform", "deploy_target": target} if target else {}
    return DemoCommission(id=uuid.uuid4(), brief={"composition": comp}, artifacts={})


def test_kit_deploy_target_overrides_settings() -> None:
    cfg = EnterpriseAcquisitionSettings()
    assert deploy_target(_commission(None), cfg) == "vercel"
    assert deploy_target(_commission("railway"), cfg) == "railway"
    assert deploy_target(_commission(None), cfg.model_copy(update={"deploy_target": "railway"}))
    assert deploy_target(_commission("bogus"), cfg) == "vercel"


def test_multi_deployer_routes_deploy_and_removal() -> None:
    vercel, railway = FakeDeployer(), FakeDeployer()
    multi = MultiDeployer({"vercel": vercel, "railway": railway})
    assert multi.select("railway") is railway
    c = _commission("railway")
    c.deployment_provider = "railway"
    c.artifacts = {"deployment_id": "proj-1"}
    _take_down(c, multi)
    assert railway.removed == ["proj-1"] and vercel.removed == []
