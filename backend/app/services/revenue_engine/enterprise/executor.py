"""Build executors for demo commissions: EZ Coder GOAL MODE (PRD §6, §12).

``Executor`` is the seam the commission state machine drives:

* ``start``  — prepare the commission dir and launch the current phase.
* ``poll``   — RUNNING / SUCCEEDED / FAILED / TIMED_OUT / LOST.
* ``cancel`` — stop the running phase (idempotent).

``EzcoderGoalExecutor`` lays out one commission dir per commission::

    <build_root>/<commission_id>/
        PRD.md, GOAL.txt, GOAL-v2.txt, DEMO_QUALITY_BAR.md, DOMAIN_KIT_*.md
        repo/                       # the demo the goal builds (deployed later)
        runner-v1.log, runner-v2.log

and one EZ Coder goal folder per phase under ``goals_root`` (``demo-<slug>``
for v1, ``demo-<slug>-v2`` for the refinement pass), each holding
``goal.json`` (``startedAt`` set, so it is active with no start card), a
``.tribunal-commission`` ownership marker, ``pid`` / ``exit_code`` files and,
when the goal finishes, ``DONE.md``. Each phase runs
``node ez-goal-run.mjs <goalDir> <maxRounds>`` detached (own process group);
a ``sh`` wrapper writes the exit code so outcomes survive restarts.

Phase ``v1`` done (DONE.md + exit 0) -> ``v2`` is launched automatically on
the same repo; ``v2`` done -> SUCCEEDED (the state machine moves to
verifying). In kit mode (``brief['composition']`` names a kit) ``start``
first forks the kit into ``repo/`` deterministically (``fork.ensure_fork``,
idempotent via ``repo/.kit-fork.json``) and records ``artifacts['kit']``.
Each phase's wall-clock lands in ``artifacts['phase_timing']`` and the final
build metrics in ``artifacts['metrics']``. Goal folders are never created
twice for the same commission phase: the recorded path, then an owned folder
found by its marker, is reused.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise.settings import (
    REPO_SUBDIR,
    EnterpriseAcquisitionSettings,
    goal_runner_path,
    goals_root,
)

PHASES: tuple[str, ...] = ("v1", "v2")
PID_FILE = "pid"
EXIT_FILE = "exit_code"
DONE_FILE = "DONE.md"
GOAL_JSON = "goal.json"
MARKER_FILE = ".tribunal-commission"
PRD_FILE = "PRD.md"
REMEDIATION_FILE = "REMEDIATION.md"
MAX_NAME_CHARS = 15
_BASE_SLUG_CHARS = MAX_NAME_CHARS - len("-v2")

# Only these variables are passed to the build agent (no DB URL, keys, provider secrets).
_ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "SHELL", "TERM", "NVM_DIR",
)  # fmt: skip

# $1 node, $2 runner, $3 goal dir, $4 max rounds, $5 exit file, $6 marker (for pid checks).
_WRAPPER = '"$1" "$2" "$3" "$4"; echo $? > "$5"'


class BuildStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    LOST = "lost"


@dataclass(frozen=True)
class BuildHandle:
    build_dir: str  # the repo dir (what gets verified and deployed)
    pid: int | None
    log_path: str | None


@dataclass(frozen=True)
class BuildPoll:
    status: BuildStatus
    exit_code: int | None = None
    detail: str | None = None
    artifacts: dict[str, Any] = field(default_factory=dict)


class Executor(Protocol):
    def start(
        self, commission: DemoCommission, build_dir: Path, *, cfg: EnterpriseAcquisitionSettings
    ) -> BuildHandle: ...

    def poll(
        self,
        commission: DemoCommission,
        *,
        cfg: EnterpriseAcquisitionSettings,
        now: datetime | None = None,
    ) -> BuildPoll: ...

    def cancel(self, commission: DemoCommission) -> None: ...


class GoalRecordError(ValueError):
    pass


def current_phase(commission: DemoCommission) -> str:
    return str((commission.artifacts or {}).get("phase") or PHASES[0])


def _set_artifacts(commission: DemoCommission, **updates: Any) -> None:
    commission.artifacts = {**(commission.artifacts or {}), **updates}  # reassign: JSONB tracking


def _mark_phase(commission: DemoCommission, phase: str, *, started: bool) -> None:
    """Wall-clock per phase: ``artifacts['phase_timing'][phase]`` (started/finished/seconds)."""
    at = datetime.now(UTC)
    timing = dict((commission.artifacts or {}).get("phase_timing") or {})
    row = dict(timing.get(phase) or {})
    if started:
        row = {"started_at": at.isoformat()}
    elif row.get("started_at"):
        row["finished_at"] = at.isoformat()
        row["seconds"] = round((at - datetime.fromisoformat(row["started_at"])).total_seconds(), 2)
    timing[phase] = row
    _set_artifacts(commission, phase_timing=timing)


def _elapsed_seconds(commission: DemoCommission, now: datetime) -> float:
    if commission.started_at is None:
        return 0.0
    started = commission.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (now - started).total_seconds()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def base_slug(company: str) -> str:
    """``demo-<company>`` clipped so ``<slug>-v2`` still fits the 15-char name limit."""
    return ("demo-" + slugify(company))[:_BASE_SLUG_CHARS].rstrip("-") or "demo"


def build_goal_record(
    *,
    slug: str,
    goal: str,
    instructions: str,
    context: list[dict[str, str]],
    now: datetime,
) -> dict[str, Any]:
    stamp = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
    record = {
        "schemaVersion": 1,
        "id": slug,
        "name": slug,
        "goal": goal,
        "context": context,
        "createdAt": stamp,
        "startedAt": stamp,
        "instructions": instructions,
    }
    validate_goal_record(record)
    return record


def validate_goal_record(record: dict[str, Any]) -> None:
    """Shape of an EZ Coder goal.json that starts active (no start card)."""
    required = ("schemaVersion", "id", "name", "goal", "context", "createdAt", "startedAt")
    missing = [k for k in required if not record.get(k)]
    if missing:
        raise GoalRecordError(f"goal.json missing {missing}")
    if record["schemaVersion"] != 1:
        raise GoalRecordError("schemaVersion must be 1")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,14}", str(record["name"])):
        raise GoalRecordError("name must be a slug of at most 15 chars")
    if record["id"] != record["name"]:
        raise GoalRecordError("id must equal name")
    if len(record["goal"]) > 2000:
        raise GoalRecordError("goal exceeds 2000 chars")
    if len(record.get("instructions") or "") > 4000:
        raise GoalRecordError("instructions exceed 4000 chars")
    for item in record["context"]:
        if set(item) != {"path", "kind"} or item["kind"] not in ("file", "folder"):
            raise GoalRecordError(f"bad context entry {item!r}")
        if not os.path.isabs(item["path"]):
            raise GoalRecordError("context paths must be absolute")


class EzcoderGoalExecutor:
    """Detached ``node ez-goal-run.mjs`` per commission phase."""

    # -- layout --------------------------------------------------------------
    @staticmethod
    def write_inputs(
        commission: DemoCommission, commission_dir: Path, cfg: EnterpriseAcquisitionSettings
    ) -> list[Path]:
        """Write PRD/GOAL files and copy context files. Returns copied context file paths."""
        brief = commission.brief or {}
        (commission_dir / REPO_SUBDIR).mkdir(parents=True, exist_ok=True)
        (commission_dir / PRD_FILE).write_text(str(brief.get("markdown") or ""), encoding="utf-8")
        (commission_dir / "GOAL.txt").write_text(commission.goal + "\n", encoding="utf-8")
        v2 = str(brief.get("v2_goal") or "")
        if v2:
            (commission_dir / "GOAL-v2.txt").write_text(v2 + "\n", encoding="utf-8")
        copied: list[Path] = []
        for src in brief.get("context_files") or cfg.context_files:
            source = Path(src).expanduser()
            if source.is_file():
                dest = commission_dir / source.name
                shutil.copyfile(source, dest)
                copied.append(dest)
        return copied

    @staticmethod
    def _owned(goal_dir: Path, owner: str) -> bool:
        marker = goal_dir / MARKER_FILE
        return marker.is_file() and marker.read_text(encoding="utf-8").strip() == owner

    def ensure_goal_dir(
        self,
        commission: DemoCommission,
        phase: str,
        commission_dir: Path,
        cfg: EnterpriseAcquisitionSettings,
        *,
        now: datetime | None = None,
    ) -> Path:
        """Create (once) the goal folder for ``phase``; reuse it on every later call."""
        owner = f"{commission.id}:{phase}"
        recorded = ((commission.artifacts or {}).get("goal_dirs") or {}).get(phase)
        if recorded and self._owned(Path(recorded), owner):
            return Path(recorded)
        root = goals_root(cfg)
        root.mkdir(parents=True, exist_ok=True)
        goal_dir = self._claim(commission, phase, root, owner)
        if not (goal_dir / GOAL_JSON).exists():
            self._write_goal_json(commission, phase, goal_dir, commission_dir, cfg, now=now)
        dirs = dict((commission.artifacts or {}).get("goal_dirs") or {})
        dirs[phase] = str(goal_dir)
        _set_artifacts(commission, goal_dirs=dirs)
        return goal_dir

    def _claim(self, commission: DemoCommission, phase: str, root: Path, owner: str) -> Path:
        if phase != PHASES[0]:
            v1 = ((commission.artifacts or {}).get("goal_dirs") or {}).get(PHASES[0])
            base = Path(v1).name if v1 else base_slug(str((commission.brief or {}).get("company")))
            candidates = [f"{base}-{phase}"[:MAX_NAME_CHARS]]
        else:
            base = base_slug(str((commission.brief or {}).get("company") or "demo"))
            stem = base[: _BASE_SLUG_CHARS - 3].rstrip("-")
            candidates = [base] + [f"{stem}-{n:02d}" for n in range(2, 100)]
        for name in candidates:
            path = root / name
            if path.exists():
                if self._owned(path, owner):
                    return path
                continue
            try:
                path.mkdir()  # atomic claim
            except FileExistsError:
                continue
            (path / MARKER_FILE).write_text(owner, encoding="utf-8")
            return path
        raise GoalRecordError(f"no free goal folder name for {owner}")

    def _write_goal_json(
        self,
        commission: DemoCommission,
        phase: str,
        goal_dir: Path,
        commission_dir: Path,
        cfg: EnterpriseAcquisitionSettings,
        *,
        now: datetime | None = None,
    ) -> None:
        brief = commission.brief or {}
        copied = self.write_inputs(commission, commission_dir, cfg)
        context = [
            {"path": str((commission_dir / REPO_SUBDIR).resolve()), "kind": "folder"},
            {"path": str((commission_dir / PRD_FILE).resolve()), "kind": "file"},
            *({"path": str(p.resolve()), "kind": "file"} for p in copied),
            *(
                {"path": str(Path(f).expanduser()), "kind": "folder"}
                for f in brief.get("reference_folders") or cfg.reference_folders
                if Path(f).expanduser().is_dir()
            ),
        ]
        goal = commission.goal if phase == PHASES[0] else str(brief.get("v2_goal") or "")
        instructions = str((brief.get("instructions") or {}).get(phase) or "")
        record = build_goal_record(
            slug=goal_dir.name,
            goal=goal,
            instructions=instructions,
            context=context,
            now=now or datetime.now(UTC),
        )
        tmp = goal_dir / f"{GOAL_JSON}.tmp"
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        tmp.replace(goal_dir / GOAL_JSON)

    # -- process -------------------------------------------------------------
    @staticmethod
    def _read_int(path: Path) -> int | None:
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def _marker(commission: DemoCommission, phase: str) -> str:
        return f"commission={commission.id}:{phase}"

    def _launch_phase(
        self,
        commission: DemoCommission,
        phase: str,
        commission_dir: Path,
        cfg: EnterpriseAcquisitionSettings,
    ) -> BuildHandle:
        goal_dir = self.ensure_goal_dir(commission, phase, commission_dir, cfg)
        (goal_dir / EXIT_FILE).unlink(missing_ok=True)
        log_path = commission_dir / f"runner-{phase}.log"
        rounds = cfg.goal_max_rounds_v1 if phase == PHASES[0] else cfg.goal_max_rounds_v2
        env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
        with open(log_path, "ab") as log:
            log.write(
                f"\n=== {phase} attempt {commission.attempts} {datetime.now(UTC)} ===\n".encode()
            )
            log.flush()
            proc = subprocess.Popen(  # noqa: S603 - fixed argv, inputs passed as args not code
                [
                    "/bin/sh",
                    "-c",
                    _WRAPPER,
                    "sh",
                    cfg.node_binary,
                    str(goal_runner_path(cfg)),
                    str(goal_dir),
                    str(rounds),
                    str(goal_dir / EXIT_FILE),
                    self._marker(commission, phase),
                ],
                cwd=goal_dir,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
        (goal_dir / PID_FILE).write_text(str(proc.pid), encoding="utf-8")
        _mark_phase(commission, phase, started=True)
        commission.pid = proc.pid
        commission.log_path = str(log_path)
        _set_artifacts(
            commission,
            phase=phase,
            commission_dir=str(commission_dir),
            repo_dir=str(commission_dir / REPO_SUBDIR),
            log=str(log_path),
        )
        return BuildHandle(
            build_dir=str(commission_dir / REPO_SUBDIR), pid=proc.pid, log_path=str(log_path)
        )

    def _done(self, commission: DemoCommission, phase: str) -> Path | None:
        goal_dir = ((commission.artifacts or {}).get("goal_dirs") or {}).get(phase)
        done = Path(goal_dir) / DONE_FILE if goal_dir else None
        return done if done and done.is_file() else None

    def start(
        self, commission: DemoCommission, build_dir: Path, *, cfg: EnterpriseAcquisitionSettings
    ) -> BuildHandle:
        """Launch the first unfinished phase (a retry resumes where the last attempt stopped)."""
        from app.services.revenue_engine.enterprise.fork import ForkError, ensure_fork

        commission_dir = build_dir
        kit = ensure_fork(commission, commission_dir, cfg)
        if kit is None:
            raise ForkError("No compatible kit. Select a kit and create a fresh commission.")
        _set_artifacts(commission, kit=kit)
        self.write_inputs(commission, commission_dir, cfg)
        pending = [p for p in PHASES if self._done(commission, p) is None]
        if pending:
            phase = pending[0]
        else:
            # Every phase finished but verification failed: rerun the last phase on the
            # findings. Archive its DONE.md so completion means *this* attempt finished.
            phase = PHASES[-1]
            done = self._done(commission, phase)
            if done is not None:
                done.rename(done.with_name(f"DONE.attempt-{commission.attempts - 1}.md"))
            (commission_dir / REPO_SUBDIR / REMEDIATION_FILE).write_text(
                "# Remediation required\n\n"
                + (commission.failure_reason or "Independent verification failed.")
                + "\n",
                encoding="utf-8",
            )
        return self._launch_phase(commission, phase, commission_dir, cfg)

    def _pid(self, commission: DemoCommission, phase: str) -> int | None:
        goal_dir = ((commission.artifacts or {}).get("goal_dirs") or {}).get(phase)
        if goal_dir:
            pid = self._read_int(Path(goal_dir) / PID_FILE)
            if pid:
                return pid
        return commission.pid

    @staticmethod
    def pid_alive(pid: int | None, marker: str) -> bool:
        """True only if ``pid`` is running *and* its command line carries ``marker``."""
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        try:
            out = subprocess.run(  # noqa: S603
                ["ps", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return marker in out.stdout

    def _finished(
        self,
        commission: DemoCommission,
        phase: str,
        code: int,
        commission_dir: Path,
        cfg: EnterpriseAcquisitionSettings,
    ) -> BuildPoll:
        done = self._done(commission, phase)
        if code != 0:
            return BuildPoll(BuildStatus.FAILED, exit_code=code, detail=f"{phase} exit {code}")
        if done is None:
            return BuildPoll(
                BuildStatus.FAILED,
                exit_code=code,
                detail=f"{phase} runner stopped without DONE.md (max rounds reached)",
            )
        done_md = dict((commission.artifacts or {}).get("done_md") or {})
        done_md[phase] = str(done)
        _set_artifacts(commission, done_md=done_md)
        _mark_phase(commission, phase, started=False)
        index = PHASES.index(phase)
        if index + 1 < len(PHASES):
            self._launch_phase(commission, PHASES[index + 1], commission_dir, cfg)
            return BuildPoll(BuildStatus.RUNNING, detail=f"{phase} done; {PHASES[index + 1]}")
        from app.services.revenue_engine.enterprise.metrics import finalize_metrics

        _set_artifacts(commission, metrics=finalize_metrics(commission))
        return BuildPoll(
            BuildStatus.SUCCEEDED, exit_code=0, detail="all phases done",
            artifacts={"done_md": done_md},
        )  # fmt: skip

    def poll(
        self,
        commission: DemoCommission,
        *,
        cfg: EnterpriseAcquisitionSettings,
        now: datetime | None = None,
    ) -> BuildPoll:
        now = now or datetime.now(UTC)
        phase = current_phase(commission)
        goal_dir_s = ((commission.artifacts or {}).get("goal_dirs") or {}).get(phase)
        commission_dir_s = (commission.artifacts or {}).get("commission_dir")
        if not goal_dir_s or not commission_dir_s:
            return BuildPoll(BuildStatus.LOST, detail="no goal folder recorded")
        goal_dir = Path(goal_dir_s)
        code = self._read_int(goal_dir / EXIT_FILE)
        if code is not None:
            return self._finished(commission, phase, code, Path(commission_dir_s), cfg)
        if self.pid_alive(self._pid(commission, phase), self._marker(commission, phase)):
            if _elapsed_seconds(commission, now) > commission.timeout_seconds:
                self.cancel(commission, sig=signal.SIGKILL)
                return BuildPoll(BuildStatus.TIMED_OUT, detail=f"{phase} timed out; killed")
            return BuildPoll(BuildStatus.RUNNING)
        return BuildPoll(
            BuildStatus.LOST, detail=f"{phase} process gone without exit code (crash/restart)"
        )

    def cancel(self, commission: DemoCommission, *, sig: int = signal.SIGTERM) -> None:
        """Signal the phase's whole process group (wrapper, node runner, ezcoder acp)."""
        phase = current_phase(commission)
        pid = self._pid(commission, phase)
        if pid is None or not self.pid_alive(pid, self._marker(commission, phase)):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)


class FakeExecutor:
    """In-memory executor for tests. ``script`` queues poll statuses per commission.

    With ``phases=("v1", "v2")`` a SUCCEEDED poll in v1 starts v2 (returns RUNNING),
    mirroring :class:`EzcoderGoalExecutor`.
    """

    def __init__(self, *, phases: tuple[str, ...] = ("v1",)) -> None:
        self.phases = phases
        self.started: list[str] = []
        self.phase_starts: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.outcomes: dict[str, list[BuildStatus]] = {}
        self.default = BuildStatus.SUCCEEDED
        self._next_pid = 40_000

    def script(self, commission_id: object, *statuses: BuildStatus) -> None:
        self.outcomes[str(commission_id)] = list(statuses)

    def _begin(self, commission: DemoCommission, phase: str) -> None:
        self._next_pid += 1
        commission.pid = self._next_pid
        self.phase_starts.append((str(commission.id), phase))
        _set_artifacts(commission, phase=phase)

    def start(
        self, commission: DemoCommission, build_dir: Path, *, cfg: EnterpriseAcquisitionSettings
    ) -> BuildHandle:
        self.started.append(str(commission.id))
        done = (commission.artifacts or {}).get("done_md") or {}
        pending = [p for p in self.phases if p not in done] or [self.phases[-1]]
        self._begin(commission, pending[0])
        repo = build_dir / REPO_SUBDIR
        return BuildHandle(build_dir=str(repo), pid=commission.pid, log_path=str(build_dir / "log"))

    def poll(
        self,
        commission: DemoCommission,
        *,
        cfg: EnterpriseAcquisitionSettings,
        now: datetime | None = None,
    ) -> BuildPoll:
        queue = self.outcomes.get(str(commission.id))
        status = queue.pop(0) if queue else self.default
        if status == BuildStatus.SUCCEEDED:
            phase = current_phase(commission)
            done = dict((commission.artifacts or {}).get("done_md") or {})
            done[phase] = f"/fake/{commission.id}/{phase}/DONE.md"
            _set_artifacts(commission, done_md=done)
            index = self.phases.index(phase)
            if index + 1 < len(self.phases):
                self._begin(commission, self.phases[index + 1])
                return BuildPoll(BuildStatus.RUNNING, detail=f"{phase} done")
        code = {BuildStatus.SUCCEEDED: 0, BuildStatus.FAILED: 1}.get(status)
        return BuildPoll(status, exit_code=code, detail=status.value)

    def cancel(self, commission: DemoCommission) -> None:
        self.cancelled.append(str(commission.id))
