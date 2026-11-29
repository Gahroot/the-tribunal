"""A tiny fake building-block kit in a temp dir (KIT_CONTRACT shape)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models.enterprise_acquisition import (
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseUseCase,
)

NOW = datetime(2026, 11, 27, tzinfo=UTC)

MODULES: list[dict[str, Any]] = [
    {"id": "intake", "title": "Deal intake & extraction", "outcomes": ["broker email to deal"],
     "personas": ["analyst"], "routes": ["/intake"], "depends_on": ["core"], "default_on": True,
     "tags": ["origination"], "origin": "argosy-credit"},
    {"id": "screening", "title": "Credit screening", "outcomes": ["go/no-go screen"],
     "personas": ["credit officer"], "routes": ["/screening"], "depends_on": ["intake"],
     "default_on": False, "tags": ["underwriting"], "origin": "argosy-credit"},
    {"id": "memo", "title": "IC memo", "outcomes": ["committee memo drafted"],
     "personas": ["managing partner"], "routes": ["/memo"], "depends_on": ["screening"],
     "default_on": False, "tags": ["committee"], "origin": "argosy-credit"},
    {"id": "servicing", "title": "Loan servicing", "outcomes": ["covenant monitoring"],
     "personas": ["asset manager"], "routes": ["/servicing"], "depends_on": ["core"],
     "default_on": False, "tags": ["portfolio"], "origin": "argosy-credit"},
]  # fmt: skip

# Fake new-demo.ts: invoked as `<npx> tsx scripts/new-demo.ts --brand B --modules M --out O`.
# With npx_binary=/bin/sh, $0 = "tsx" is skipped: $1 = script path... we use a sh script
# named tsx in the kit that sh runs, receiving the remaining args.
FAKE_FORK = """#!/bin/sh
# args: scripts/new-demo.ts --brand B --modules M --out O
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --brand) BRAND="$2"; shift 2;;
    --modules) MODULES="$2"; shift 2;;
    --out) OUT="$2"; shift 2;;
    *) shift;;
  esac
done
mkdir -p "$OUT/brand" "$OUT/src"
cp blocks.json "$OUT/blocks.json"
cp "$BRAND" "$OUT/brand/brand.json"
echo "$MODULES" > "$OUT/MODULES.txt"
echo "export const x = 1" > "$OUT/src/app.ts"
echo forked >> "$PWD/fork-count.txt"
echo "forked to $OUT"
"""


def make_kit(
    root: Path,
    kit_id: str = "credit-platform",
    *,
    version: str = "kit-v1",
    segment_tags: list[str] | None = None,
    modules: list[dict[str, Any]] | None = None,
    deploy_target: str | None = None,
    fork_script: str | None = FAKE_FORK,
) -> Path:
    kit = root / kit_id
    (kit / "scripts").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "kit_id": kit_id,
        "version": version,
        "segment_tags": segment_tags or ["private_credit", "cre_debt", "lender"],
        "modules": modules or MODULES,
        "brand_schema": "brand/brand.schema.json",
    }
    if deploy_target:
        manifest["deploy_target"] = deploy_target
    (kit / "blocks.json").write_text(json.dumps(manifest))
    if fork_script is not None:
        (kit / "scripts" / "new-demo.ts").write_text("// fake")
        (kit / "tsx").write_text(fork_script)
    return kit


def account(**kw: Any) -> EnterpriseAccount:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "name": "Granite Ridge Capital Partners",
        "normalized_name": "granite ridge capital partners",
        "domain": "graniteridge.example",
        "segment": "private_credit",
        "dossier": {},
    }
    base.update(kw)
    return EnterpriseAccount(**base)


def use_case(workflows: list[dict[str, Any]] | None = None) -> EnterpriseUseCase:
    return EnterpriseUseCase(
        id=uuid.uuid4(),
        key="intake",
        title="Broker intake to IC memo",
        problem="Small credit team screens deals by hand.",
        workflows=workflows
        if workflows is not None
        else [
            {"name": "Credit screening", "trigger": "a broker email", "outcome": "go/no-go screen"},
            {"name": "Draw request tracker", "outcome": "construction draws reconciled"},
        ],
        personas=[{"role": "Managing Partner"}, {"role": "Credit Analyst"}],
        unknowns=["Their credit box"],
        selected=True,
        score=80,
    )


def evidence() -> list[EnterpriseEvidence]:
    return [
        EnterpriseEvidence(
            id=uuid.uuid4(),
            kind="verified_fact",
            claim="Targets $300 million of bridge loan originations in 2027.",
            source_url="https://example.com/press",
            retrieved_at=NOW,
            confidence=0.9,
        ),
        EnterpriseEvidence(
            id=uuid.uuid4(),
            kind="hypothesis",
            claim="Plans to deploy $900 million (hypothesis).",
            source_url="https://example.com/guess",
            retrieved_at=NOW,
            confidence=0.3,
        ),
    ]
