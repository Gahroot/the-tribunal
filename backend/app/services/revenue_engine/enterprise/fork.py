"""Deterministic kit fork before goal v1 (KIT_CONTRACT "Demo build" step 1).

``ensure_fork`` writes ``<commission>/brand.json`` and runs, in the kit dir::

    npx tsx scripts/new-demo.ts --brand <brand.json> --modules a,b,c --out <commission>/repo

(subprocess with timeout, allowlisted env, no AI). It is idempotent: when
``repo/.kit-fork.json`` already records the same kit id, kit version and brand
hash, nothing runs. A non-empty ``repo/`` without a matching marker is moved
aside (``repo.stale-<ts>``), never deleted. After a fork a baseline of file
hashes (and the git HEAD when ``repo/`` is a git repo) is written to
``<commission>/fork-baseline.json`` so metrics can count files changed vs the fork.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise.composition import brand_hash, has_kit
from app.services.revenue_engine.enterprise.kits import FORK_SCRIPT
from app.services.revenue_engine.enterprise.settings import (
    REPO_SUBDIR,
    EnterpriseAcquisitionSettings,
)

FORK_MARKER = ".kit-fork.json"
BRAND_FILE = "brand.json"
BASELINE_FILE = "fork-baseline.json"
FORK_LOG = "fork.log"
SKIP_DIRS = frozenset(
    {".git", "node_modules", ".next", "dist", "build", "coverage", ".turbo", "test-results",
     "playwright-report", ".vercel", ".railway"}
)  # fmt: skip
MAX_HASH_BYTES = 5_000_000
_ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "SHELL", "TERM", "NVM_DIR",
)  # fmt: skip

Runner = Callable[..., subprocess.CompletedProcess[str]]


class ForkError(RuntimeError):
    pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def snapshot(repo: Path) -> dict[str, str]:
    """Relative path -> sha256 for every file (build/vendor dirs skipped)."""
    out: dict[str, str] = {}
    if not repo.is_dir():
        return out
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in files:
            path = Path(root) / name
            rel = str(path.relative_to(repo))
            if rel == FORK_MARKER:
                continue
            try:
                if path.is_symlink() or path.stat().st_size > MAX_HASH_BYTES:
                    out[rel] = f"size:{path.lstat().st_size}"
                    continue
                out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
    return out


def _git(repo: Path, *args: str) -> str | None:
    if not (repo / ".git").exists():
        return None
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["git", "-C", str(repo), *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def files_changed(repo: Path, baseline: dict[str, Any] | None) -> dict[str, Any] | None:
    """Files changed vs the fork baseline: ``git diff --stat`` when possible, else hashes."""
    if baseline is None:
        return None
    commit = baseline.get("git_head")
    if commit:
        stat = _git(repo, "diff", "--numstat", str(commit))
        untracked = _git(repo, "ls-files", "--others", "--exclude-standard")
        if stat is not None and untracked is not None:
            changed = [ln.split("\t")[-1] for ln in stat.splitlines() if ln.strip()]
            added = [ln for ln in untracked.splitlines() if ln.strip() and ln != FORK_MARKER]
            return {"method": "git", "changed": len(changed) + len(added), "added": len(added)}
    before: dict[str, str] = baseline.get("files") or {}
    after = snapshot(repo)
    added = [p for p in after if p not in before]
    removed = [p for p in before if p not in after]
    modified = [p for p in after if p in before and before[p] != after[p]]
    return {
        "method": "hash",
        "changed": len(added) + len(removed) + len(modified),
        "added": len(added),
        "removed": len(removed),
        "modified": len(modified),
    }


def _marker_matches(repo: Path, composition: dict[str, Any], digest: str) -> bool:
    marker = _read_json(repo / FORK_MARKER)
    return bool(
        marker
        and marker.get("kit_id") == composition.get("kit_id")
        and marker.get("kit_version") == composition.get("kit_version")
        and marker.get("brand_hash") == digest
    )


def fork_argv(
    cfg: EnterpriseAcquisitionSettings, brand: Path, modules: list[str], out: Path
) -> list[str]:
    return [
        cfg.npx_binary, "tsx", FORK_SCRIPT, "--brand", str(brand),
        "--modules", ",".join(modules), "--out", str(out),
    ]  # fmt: skip


def ensure_fork(
    commission: DemoCommission,
    commission_dir: Path,
    cfg: EnterpriseAcquisitionSettings,
    *,
    runner: Runner | None = None,
) -> dict[str, Any] | None:
    """Fork the kit into ``repo/`` once. Returns the ``artifacts['kit']`` record (None = no kit)."""
    brief = commission.brief or {}
    composition = brief.get("composition") or {}
    brand = brief.get("brand")
    if not has_kit(composition) or not isinstance(brand, dict):
        return None
    run = runner or subprocess.run
    kit_path = Path(str(composition.get("kit_path") or ""))
    repo = commission_dir / REPO_SUBDIR
    digest = brand_hash(brand)
    modules = list(composition.get("modules") or brand.get("modules") or [])
    record = {
        "kit_id": composition.get("kit_id"),
        "kit_version": composition.get("kit_version"),
        "kit_git_tag": composition.get("kit_git_tag"),
        "kit_path": str(kit_path),
        "modules": modules,
        "modules_reused": list(composition.get("modules_reused") or modules),
        "modules_reused_count": len(composition.get("modules_reused") or modules),
        "unique_features_planned": len(composition.get("unique_features") or []),
        "brand_hash": digest,
    }
    commission_dir.mkdir(parents=True, exist_ok=True)
    brand_path = commission_dir / BRAND_FILE
    brand_path.write_text(json.dumps(brand, indent=2), encoding="utf-8")
    if _marker_matches(repo, composition, digest):
        previous = (commission.artifacts or {}).get("kit") or {}
        kept = {k: previous[k] for k in ("forked_at", "fork_seconds") if k in previous}
        return {**record, **kept, "fork_skipped": True}
    if not (kit_path / FORK_SCRIPT).is_file():
        raise ForkError(f"kit fork script missing: {kit_path / FORK_SCRIPT}")
    if repo.exists():
        if repo.is_dir() and not any(repo.iterdir()):
            repo.rmdir()
        else:
            repo.rename(repo.with_name(f"{REPO_SUBDIR}.stale-{time.time_ns()}"))
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    started = time.monotonic()
    try:
        proc = run(
            fork_argv(cfg, brand_path.resolve(), modules, repo.resolve()),
            cwd=kit_path,
            capture_output=True,
            text=True,
            timeout=cfg.fork_timeout_seconds,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ForkError(f"kit fork timed out after {cfg.fork_timeout_seconds}s") from exc
    (commission_dir / FORK_LOG).write_text(
        (proc.stdout or "") + "\n--- stderr ---\n" + (proc.stderr or ""), encoding="utf-8"
    )
    if proc.returncode != 0 or not repo.is_dir():
        tail = (proc.stderr or proc.stdout or "")[-300:]
        raise ForkError(f"kit fork failed ({proc.returncode}): {tail}")
    seconds = round(time.monotonic() - started, 2)
    at = datetime.now(UTC).isoformat()
    head = (_git(repo, "rev-parse", "HEAD") or "").strip() or None
    baseline = {"git_head": head, "files": {} if head else snapshot(repo), "at": at}
    (commission_dir / BASELINE_FILE).write_text(json.dumps(baseline), encoding="utf-8")
    marker = {k: record[k] for k in ("kit_id", "kit_version", "brand_hash", "modules")}
    (repo / FORK_MARKER).write_text(json.dumps({**marker, "forked_at": at}), encoding="utf-8")
    return {**record, "forked_at": at, "fork_seconds": seconds, "fork_skipped": False}


def load_baseline(commission_dir: Path) -> dict[str, Any] | None:
    return _read_json(commission_dir / BASELINE_FILE)
