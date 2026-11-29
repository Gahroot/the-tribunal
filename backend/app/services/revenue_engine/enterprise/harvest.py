"""Stage post-verification module candidates. Never mutate a shared kit in a worker.

A candidate is an ID and a reference to the checked build, not copied prospect
code, assets, secrets or data. Promotion requires a human-owned kit checkout,
review for prospect-specific material, and the full kit suites with the module
both enabled and disabled before versioning the kit.
"""

from __future__ import annotations

import re

from app.models.enterprise_acquisition import CommissionState, DemoCommission
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.verification import commission_gate

_MODULE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


def stage_harvest(commission: DemoCommission, cfg: EnterpriseAcquisitionSettings) -> None:
    if not cfg.harvest_enabled or commission.state != CommissionState.VERIFIED.value:
        return
    artifacts = commission.artifacts or {}
    kit = artifacts.get("kit") or {}
    if not kit.get("kit_id") or artifacts.get("harvest") or not commission_gate(commission).passed:
        return
    metrics = artifacts.get("metrics") or {}
    measured = metrics.get("new_modules")
    if not isinstance(measured, list):
        return  # absence of build measurement is not evidence of no candidates
    composition = (commission.brief or {}).get("composition") or {}
    base_ids = set(composition.get("kit_module_ids") or ())
    candidates = sorted(
        {m for m in measured if isinstance(m, str) and _MODULE.fullmatch(m)} - base_ids
    )
    commission.artifacts = {
        **artifacts,
        "harvest": {
            "status": "awaiting_review" if candidates else "nothing_to_harvest",
            "kit_id": kit["kit_id"],
            "kit_version": kit.get("kit_version"),
            "attempt": commission.attempts,
            "module_candidates": candidates,
            "review_limits": {
                "max_rounds": cfg.goal_max_rounds_harvest,
                "timeout_minutes": cfg.harvest_timeout_minutes,
            },
        },
    }
