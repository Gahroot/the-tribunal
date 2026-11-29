"""EzcoderGoalExecutor against a stand-in runner (never real ezcoder / ~/.ezcoder/goals).

``node_binary=/bin/sh`` + a shell-script "runner" receive the same argv the real
``node ez-goal-run.mjs <goalDir> <maxRounds>`` would."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise.executor import (
    DONE_FILE,
    EXIT_FILE,
    GOAL_JSON,
    PID_FILE,
    BuildStatus,
    EzcoderGoalExecutor,
    GoalRecordError,
    base_slug,
    build_goal_record,
    validate_goal_record,
)
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings

FINISH = 'echo "runner $@"; echo done > "$1/DONE.md"; exit 0'


@pytest.fixture(autouse=True)
def _fork_for_runner_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fork integration has its own suite; these tests use a fake runner and kit.
    from app.services.revenue_engine.enterprise import fork

    def prepare(_commission, commission_dir, _cfg):
        (commission_dir / "repo").mkdir(parents=True, exist_ok=True)
        return {"kit_id": "runner-test"}

    monkeypatch.setattr(fork, "ensure_fork", prepare)


def _cfg(tmp: Path, runner_body: str = FINISH) -> EnterpriseAcquisitionSettings:
    runner = tmp / "fake-runner.sh"
    runner.write_text(runner_body + "\n")
    kit = tmp / "DEMO_QUALITY_BAR.md"
    kit.write_text("# bar")
    return EnterpriseAcquisitionSettings(
        build_root=str(tmp / "builds"),
        goals_root=str(tmp / "goals"),
        goal_runner_path=str(runner),
        node_binary="/bin/sh",
        context_files=[str(kit), str(tmp / "missing.md")],
        reference_folders=[str(tmp), str(tmp / "nope")],
        goal_max_rounds_v1=3,
        goal_max_rounds_v2=2,
    )


def _commission() -> DemoCommission:
    return DemoCommission(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        idempotency_key="k",
        state="building",
        attempts=1,
        goal="Build a demo that lets the credit team answer brokers in minutes.",
        brief={
            "company": "Granite Ridge Credit Partners",
            "markdown": "# PRD",
            "v2_goal": "Refine it.",
            "instructions": {"v1": "Write DONE.md.", "v2": "Refine; write DONE.md."},
        },
        artifacts={},
        timeout_seconds=60,
        started_at=datetime.now(UTC),
    )


def _wait(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met")


def _commission_dir(tmp: Path, c: DemoCommission) -> Path:
    return tmp / "builds" / str(c.id)


# --- goal.json -----------------------------------------------------------------


def test_goal_record_shape_and_limits() -> None:
    now = datetime(2026, 11, 27, 22, 0, tzinfo=UTC)
    ctx = [{"path": "/tmp/x", "kind": "folder"}]
    rec = build_goal_record(slug="demo-granite", goal="g", instructions="i", context=ctx, now=now)
    assert rec["schemaVersion"] == 1 and rec["id"] == rec["name"] == "demo-granite"
    assert rec["startedAt"] == rec["createdAt"] == "2026-11-27T22:00:00Z"
    bad = [
        {**rec, "name": "x" * 16, "id": "x" * 16},
        {**rec, "goal": "g" * 2001},
        {**rec, "instructions": "i" * 4001},
        {**rec, "startedAt": None},
        {**rec, "context": [{"path": "relative", "kind": "folder"}]},
        {**rec, "context": [{"path": "/a", "kind": "url"}]},
    ]
    for record in bad:
        with pytest.raises(GoalRecordError):
            validate_goal_record(record)


def test_base_slug_leaves_room_for_v2() -> None:
    slug = base_slug("Granite Ridge Credit Partners")
    assert slug.startswith("demo-") and len(slug) <= 12 and len(f"{slug}-v2") <= 15


# --- layout, idempotency ---------------------------------------------------------


def test_start_lays_out_goal_folder_and_is_idempotent(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "sleep 30")
    ex = EzcoderGoalExecutor()
    c = _commission()
    cdir = _commission_dir(tmp_path, c)
    handle = ex.start(c, cdir, cfg=cfg)
    try:
        assert handle.build_dir == str(cdir / "repo")
        goal_dir = Path(c.artifacts["goal_dirs"]["v1"])
        assert goal_dir.parent == tmp_path / "goals" and goal_dir.name == "demo-granite"
        record = json.loads((goal_dir / GOAL_JSON).read_text())
        validate_goal_record(record)
        assert record["goal"] == c.goal and record["instructions"] == "Write DONE.md."
        paths = {item["path"]: item["kind"] for item in record["context"]}
        assert paths[str((cdir / "repo").resolve())] == "folder"
        assert paths[str((cdir / "PRD.md").resolve())] == "file"
        assert paths[str((cdir / "DEMO_QUALITY_BAR.md").resolve())] == "file"
        assert paths[str(tmp_path)] == "folder"
        assert not any("missing" in p or "nope" in p for p in paths)
        assert (cdir / "PRD.md").read_text() == "# PRD"
        assert int((goal_dir / PID_FILE).read_text()) == handle.pid
        # Same commission+phase never gets a second goal folder.
        again = ex.ensure_goal_dir(c, "v1", cdir, cfg)
        c.artifacts = {**c.artifacts, "goal_dirs": {}}  # lost record (crash before commit)
        recovered = ex.ensure_goal_dir(c, "v1", cdir, cfg)
        assert again == recovered == goal_dir
        assert sorted(p.name for p in (tmp_path / "goals").iterdir()) == ["demo-granite"]
    finally:
        ex.cancel(c)


def test_other_commission_gets_a_unique_slug(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ex = EzcoderGoalExecutor()
    a, b = _commission(), _commission()
    da = ex.ensure_goal_dir(a, "v1", _commission_dir(tmp_path, a), cfg)
    db = ex.ensure_goal_dir(b, "v1", _commission_dir(tmp_path, b), cfg)
    assert da != db and len(db.name) <= 12
    v2 = ex.ensure_goal_dir(b, "v2", _commission_dir(tmp_path, b), cfg)
    assert v2.name == f"{db.name}-v2" and len(v2.name) <= 15


# --- phases ------------------------------------------------------------------------


def test_v1_done_launches_v2_then_succeeds(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ex = EzcoderGoalExecutor()
    c = _commission()
    ex.start(c, _commission_dir(tmp_path, c), cfg=cfg)
    v1 = Path(c.artifacts["goal_dirs"]["v1"])
    _wait(lambda: (v1 / EXIT_FILE).exists())
    poll = ex.poll(c, cfg=cfg)
    assert poll.status == BuildStatus.RUNNING and c.artifacts["phase"] == "v2"
    v2 = Path(c.artifacts["goal_dirs"]["v2"])
    assert v2.name == "demo-granite-v2"
    assert json.loads((v2 / GOAL_JSON).read_text())["goal"] == "Refine it."
    _wait(lambda: (v2 / EXIT_FILE).exists())
    poll = ex.poll(c, cfg=cfg)
    assert poll.status == BuildStatus.SUCCEEDED
    assert c.artifacts["done_md"] == {"v1": str(v1 / DONE_FILE), "v2": str(v2 / DONE_FILE)}
    log = Path(c.artifacts["log"]).read_text()
    assert f"runner {v2} 2" in log  # <goalDir> <maxRounds>


def test_exit_zero_without_done_md_fails(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "exit 0")
    ex = EzcoderGoalExecutor()
    c = _commission()
    ex.start(c, _commission_dir(tmp_path, c), cfg=cfg)
    _wait(lambda: (Path(c.artifacts["goal_dirs"]["v1"]) / EXIT_FILE).exists())
    poll = ex.poll(c, cfg=cfg)
    assert poll.status == BuildStatus.FAILED and "DONE.md" in (poll.detail or "")


def test_retry_after_all_phases_reruns_v2_with_remediation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "exit 0")
    ex = EzcoderGoalExecutor()
    c = _commission()
    cdir = _commission_dir(tmp_path, c)
    for phase in ("v1", "v2"):
        d = ex.ensure_goal_dir(c, phase, cdir, cfg)
        (d / DONE_FILE).write_text("done")
    c.attempts = 2
    c.failure_reason = "verification failed: visual/5.2"
    ex.start(c, cdir, cfg=cfg)
    v2 = Path(c.artifacts["goal_dirs"]["v2"])
    assert c.artifacts["phase"] == "v2"
    assert (v2 / "DONE.attempt-1.md").exists() and not (v2 / DONE_FILE).exists()
    assert "visual/5.2" in (cdir / "repo" / "REMEDIATION.md").read_text()
    assert len(list((tmp_path / "goals").iterdir())) == 2


# --- process control ------------------------------------------------------------------


def test_stale_pid_is_lost(tmp_path: Path) -> None:
    """Crash recovery: pid file points at an unrelated live process (pid reuse) -> LOST."""
    cfg = _cfg(tmp_path)
    ex = EzcoderGoalExecutor()
    c = _commission()
    cdir = _commission_dir(tmp_path, c)
    goal_dir = ex.ensure_goal_dir(c, "v1", cdir, cfg)
    c.artifacts = {**c.artifacts, "phase": "v1", "commission_dir": str(cdir)}
    (goal_dir / PID_FILE).write_text(str(os.getpid()))
    assert ex.poll(c, cfg=cfg).status == BuildStatus.LOST
    (goal_dir / PID_FILE).write_text("999999")
    assert EzcoderGoalExecutor().poll(c, cfg=cfg).status == BuildStatus.LOST


def test_no_goal_folder_is_lost(tmp_path: Path) -> None:
    assert EzcoderGoalExecutor().poll(_commission(), cfg=_cfg(tmp_path)).status == "lost"


def test_cancel_kills_process_group(tmp_path: Path) -> None:
    # The runner spawns a grandchild, like node -> ezcoder acp; both must die.
    cfg = _cfg(tmp_path, 'sleep 30 & echo $! > "$1/child_pid"; wait')
    ex = EzcoderGoalExecutor()
    c = _commission()
    ex.start(c, _commission_dir(tmp_path, c), cfg=cfg)
    goal_dir = Path(c.artifacts["goal_dirs"]["v1"])
    _wait(lambda: (goal_dir / "child_pid").exists())
    child = int((goal_dir / "child_pid").read_text())
    assert ex.poll(c, cfg=cfg).status == BuildStatus.RUNNING
    ex.cancel(c)

    def gone() -> bool:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return True
        return False

    _wait(gone)
    _wait(lambda: ex.poll(c, cfg=cfg).status != BuildStatus.RUNNING)
    ex.cancel(c)  # idempotent


def test_timeout_kills(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "sleep 30")
    ex = EzcoderGoalExecutor()
    c = _commission()
    ex.start(c, _commission_dir(tmp_path, c), cfg=cfg)
    marker = f"commission={c.id}:v1"
    _wait(lambda: EzcoderGoalExecutor.pid_alive(c.pid, marker))
    later = datetime.now(UTC) + timedelta(seconds=120)
    assert ex.poll(c, cfg=cfg, now=later).status == BuildStatus.TIMED_OUT
    _wait(lambda: not EzcoderGoalExecutor.pid_alive(c.pid, marker))
