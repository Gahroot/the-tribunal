"""Per-commission build metrics + demo economics trend (KIT_CONTRACT "Measures").

Per commission (``artifacts['metrics']``, finalised when the last build phase
finishes; :func:`commission_metrics` also works mid-build from artifacts):
kit id/version, modules reused, new modules built (``repo/blocks.json`` modules
the kit did not have; planned unique features until then), files changed vs
the fork baseline (``fork.files_changed``), wall-clock seconds per phase,
build attempts and verification attempts.

:func:`demo_economics` aggregates them for the funnel: cost per demo, kit
reuse share and a monthly trend, so "each demo gets cheaper" is measurable.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise.composition import has_kit
from app.services.revenue_engine.enterprise.fork import files_changed, load_baseline
from app.services.revenue_engine.enterprise.kits import MANIFEST

BUILT_STATES = frozenset({"verifying", "verified", "deployed", "expired", "revoked"})


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def phase_seconds(artifacts: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for phase, t in (artifacts.get("phase_timing") or {}).items():
        if isinstance(t, dict) and t.get("seconds") is not None:
            out[phase] = float(t["seconds"])
    return out


def repo_new_modules(repo: Path, kit_module_ids: list[str]) -> list[str] | None:
    try:
        manifest = json.loads((repo / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ids = [m.get("id") for m in manifest.get("modules") or [] if isinstance(m, dict)]
    return [i for i in ids if i and i not in set(kit_module_ids)]


def _verification_attempts(commission: DemoCommission) -> int:
    return sum(1 for h in commission.history or [] if h.get("to") == "verifying")


def commission_metrics(commission: DemoCommission) -> dict[str, Any]:
    """Cheap metrics from stored artifacts (no filesystem access)."""
    art = commission.artifacts or {}
    brief = commission.brief or {}
    comp = brief.get("composition") or {}
    kit = art.get("kit") or {}
    stored = art.get("metrics") or {}
    phases = phase_seconds(art)
    build_phases = {p: s for p, s in phases.items() if p != "harvest"}
    planned = len(comp.get("unique_features") or [])
    return {
        "mode": "kit" if has_kit(comp) else "scratch",
        "kit_id": kit.get("kit_id") or (comp.get("kit_id") if has_kit(comp) else None),
        "kit_version": kit.get("kit_version") or comp.get("kit_version"),
        "modules_reused_count": int(
            kit.get("modules_reused_count") or len(comp.get("modules_reused") or [])
        ),
        "new_modules_count": stored.get("new_modules_count", planned),
        "new_modules": stored.get("new_modules"),
        "files_changed": stored.get("files_changed"),
        "phase_seconds": phases,
        "build_seconds": round(sum(build_phases.values()), 2) if build_phases else None,
        "fork_seconds": kit.get("fork_seconds"),
        "build_attempts": commission.attempts,
        "verification_attempts": _verification_attempts(commission),
        "cost_cents": commission.cost_cents,
        "harvest_status": (art.get("harvest") or {}).get("status"),
        "finalized": bool(stored),
    }


def finalize_metrics(commission: DemoCommission) -> dict[str, Any]:
    """Filesystem metrics once the build finished (files changed, real new modules)."""
    art = commission.artifacts or {}
    comp = (commission.brief or {}).get("composition") or {}
    out: dict[str, Any] = {"at": datetime.now(UTC).isoformat()}
    commission_dir = art.get("commission_dir")
    repo = Path(str(art.get("repo_dir") or "")) if art.get("repo_dir") else None
    if repo is not None and has_kit(comp):
        new = repo_new_modules(repo, list(comp.get("kit_module_ids") or []))
        if new is not None:
            out["new_modules"] = new
            out["new_modules_count"] = len(new)
        if commission_dir:
            out["files_changed"] = files_changed(repo, load_baseline(Path(commission_dir)))
    return out


def _avg(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def _rollup(rows: list[tuple[DemoCommission, dict[str, Any]]]) -> dict[str, Any]:
    built = [m for c, m in rows if c.state in BUILT_STATES]
    spend = sum(c.cost_cents or 0 for c, _ in rows)
    kit_rows = [m for _, m in rows if m["mode"] == "kit"]
    changed = [
        float(m["files_changed"]["changed"])
        for m in kit_rows
        if isinstance(m.get("files_changed"), dict)
    ]
    return {
        "commissions": len(rows),
        "demos_built": len(built),
        "spend_cents": spend,
        "cost_per_demo_cents": round(spend / len(built), 2) if built else None,
        "kit_reuse_rate": round(len(kit_rows) / len(rows), 4) if rows else None,
        "avg_modules_reused": _avg([float(m["modules_reused_count"]) for m in kit_rows]),
        "avg_new_modules": _avg([float(m["new_modules_count"] or 0) for m in kit_rows]),
        "avg_files_changed": _avg(changed),
        "avg_build_seconds": _avg([m["build_seconds"] for m in built if m["build_seconds"]]),
    }


async def demo_economics(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    allowed_accounts: set[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """Cost per demo + kit reuse, overall, per kit version and per month."""
    stmt = select(DemoCommission).where(DemoCommission.workspace_id == workspace_id)
    if since is not None:
        stmt = stmt.where(DemoCommission.created_at >= since)
    if until is not None:
        stmt = stmt.where(DemoCommission.created_at < until)
    rows = [
        (c, commission_metrics(c))
        for c in (await db.execute(stmt.order_by(DemoCommission.created_at))).scalars().all()
        if allowed_accounts is None or str(c.account_id) in allowed_accounts
    ]
    by_kit: dict[tuple[str, str], list[tuple[DemoCommission, dict[str, Any]]]] = defaultdict(list)
    by_month: dict[str, list[tuple[DemoCommission, dict[str, Any]]]] = defaultdict(list)
    for c, m in rows:
        by_kit[(m["kit_id"] or "none", m["kit_version"] or "")].append((c, m))
        by_month[_aware(c.created_at).astimezone(UTC).strftime("%Y-%m")].append((c, m))
    return {
        **_rollup(rows),
        "by_kit": [
            {"kit_id": kid, "kit_version": ver or None, **_rollup(group)}
            for (kid, ver), group in by_kit.items()
        ],
        "trend": [{"month": month, **_rollup(group)} for month, group in sorted(by_month.items())],
    }
