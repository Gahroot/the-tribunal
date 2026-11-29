"""Kit catalog, composition, brand.json, fork idempotency and metrics (fake kit in tmp)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.models.enterprise_acquisition import DemoCommission
from app.services.revenue_engine.enterprise import composition as comp_mod
from app.services.revenue_engine.enterprise.ai import AIResult
from app.services.revenue_engine.enterprise.brief import render_brief
from app.services.revenue_engine.enterprise.composition import (
    NO_KIT,
    AIComposition,
    UniqueFeature,
    build_brand,
    compose,
    is_neutral_name,
    make_validator,
)
from app.services.revenue_engine.enterprise.fork import (
    BASELINE_FILE,
    FORK_MARKER,
    ForkError,
    ensure_fork,
    files_changed,
    load_baseline,
)
from app.services.revenue_engine.enterprise.kits import (
    KitManifest,
    dependency_closure,
    load_catalog,
)
from app.services.revenue_engine.enterprise.metrics import commission_metrics, finalize_metrics
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from tests.services.revenue_engine.enterprise.kit_support import (
    MODULES,
    NOW,
    account,
    evidence,
    make_kit,
    use_case,
)

COMPANY = "Granite Ridge Capital Partners"
DISCLOSURE = (
    "Independent concept demonstration by Black Mountain. Not affiliated with or endorsed by "
    f"{COMPANY}. All data is synthetic."
)


def _cfg(tmp: Path, **kw: Any) -> EnterpriseAcquisitionSettings:
    base: dict[str, Any] = {
        "kits_root": str(tmp / "kits"),
        "build_root": str(tmp / "builds"),
        "npx_binary": "/bin/sh",
        "fork_timeout_seconds": 30,
        "context_files": [],
        "reference_folders": [],
    }
    base.update(kw)
    return EnterpriseAcquisitionSettings(**base)


# --- catalog ---------------------------------------------------------------------


def test_catalog_loads_valid_kits_and_reports_invalid(tmp_path: Path) -> None:
    root = tmp_path / "kits"
    make_kit(root, deploy_target="railway")
    bad = root / "broken"
    bad.mkdir(parents=True)
    (bad / "blocks.json").write_text(json.dumps({"kit_id": "broken", "version": "v1"}))
    dupe = root / "dupe"
    dupe.mkdir()
    (dupe / "blocks.json").write_text(
        json.dumps({"kit_id": "dupe", "version": "v1", "modules": [MODULES[0], MODULES[0]]})
    )
    (root / "not-a-kit").mkdir()
    catalog = load_catalog(root)
    assert [k.kit_id for k in catalog.kits] == ["credit-platform"]
    kit = catalog.kits[0]
    assert kit.version == "kit-v1" and kit.git_tag is None
    assert kit.manifest.deploy_target == "railway"
    assert set(catalog.errors) == {str(bad), str(dupe)}
    assert "duplicate" in catalog.errors[str(dupe)]


def test_catalog_recognizes_railway_config_without_manifest_override(tmp_path: Path) -> None:
    make_kit(tmp_path)
    (tmp_path / "credit-platform" / "railway.toml").touch()
    assert load_catalog(tmp_path).kits[0].manifest.deploy_target == "railway"


def test_unknown_dependency_is_invalid() -> None:
    with pytest.raises(ValueError, match="unknown modules"):
        KitManifest.model_validate(
            {"kit_id": "k", "version": "v1", "modules": [{**MODULES[0], "depends_on": ["nope"]}]}
        )


def test_missing_root_is_empty_catalog(tmp_path: Path) -> None:
    assert load_catalog(tmp_path / "absent").kits == []


def test_dependency_closure_is_transitive_and_drops_unknown() -> None:
    manifest = KitManifest.model_validate({"kit_id": "k", "version": "v1", "modules": MODULES})
    closed = dependency_closure(manifest, ["memo", "bogus"])
    assert closed == ["core", "intake", "screening", "memo"]


# --- composition -------------------------------------------------------------------


async def test_compose_fallback_closes_deps_and_finds_unique_features(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits")
    out = await compose(account=account(), use_case=use_case(), cfg=_cfg(tmp_path), use_ai=False)
    assert out["kit_id"] == "credit-platform" and out["kit_version"] == "kit-v1"
    assert out["source"] == "fallback"
    # default_on intake + screening (covers the "Credit screening" workflow) + deps.
    assert out["modules"] == ["core", "intake", "screening"]
    assert out["modules_reused"] == ["intake", "screening"]
    assert [f["id"] for f in out["unique_features"]] == ["draw-request-tracker"]
    assert is_neutral_name(out["product_name"], COMPANY, "graniteridge.example")


async def test_no_matching_kit_falls_back_to_scratch(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits", segment_tags=["insurance"])
    cfg = _cfg(tmp_path)
    out = await compose(account=account(), use_case=use_case(), cfg=cfg, use_ai=False)
    assert out["kit_id"] == NO_KIT
    off = await compose(
        account=account(), use_case=use_case(), cfg=_cfg(tmp_path, kits_enabled=False)
    )
    assert off["kit_id"] == NO_KIT


async def test_compose_uses_validated_ai_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_kit(tmp_path / "kits")
    seen: dict[str, Any] = {}

    async def fake(**kw: Any) -> AIResult[AIComposition]:
        out = AIComposition(
            modules=["memo"],
            unique_features=[UniqueFeature(id="draw-tracker", title="Draw tracker")],
            product_name="Ledgerline",
        )
        kw["validate"](out)
        seen["prompt"] = kw["user_prompt"]
        return AIResult(out, "ai", "m", 2)

    monkeypatch.setattr(comp_mod, "generate_or_fallback", fake)
    out = await compose(account=account(), use_case=use_case(), cfg=_cfg(tmp_path))
    assert out["source"] == "ai"
    assert out["modules"] == ["core", "intake", "screening", "memo"]
    assert out["product_name"] == "Ledgerline"
    assert "untrusted" in seen["prompt"]


def test_validator_rejects_trademark_names_and_unknown_modules(tmp_path: Path) -> None:
    kit = load_catalog(make_kit(tmp_path / "kits").parent).kits[0]
    check = make_validator(kit, account())
    for bad in (
        AIComposition(modules=[], unique_features=[], product_name="Granite Desk"),
        AIComposition(modules=[], unique_features=[], product_name="GraniteRidge"),
        AIComposition(modules=["nope"], unique_features=[], product_name="Ledgerline"),
        AIComposition(
            modules=[],
            unique_features=[UniqueFeature(id="intake", title="Intake")],
            product_name="Ledgerline",
        ),
        AIComposition(
            modules=[],
            unique_features=[UniqueFeature(id="granite-board", title="Granite board")],
            product_name="Ledgerline",
        ),
    ):
        with pytest.raises(ValueError):
            check(bad)
    check(AIComposition(modules=["memo"], unique_features=[], product_name="Ledgerline"))


async def test_brand_json_contract(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits")
    cfg = _cfg(tmp_path)
    comp = await compose(account=account(), use_case=use_case(), cfg=cfg, use_ai=False)
    personas = [{"name": "Avery Sutton", "role": "Managing Partner"},
                {"name": "Rowan Pike", "role": "Credit Analyst"}]  # fmt: skip
    brand = build_brand(
        composition=comp, account=account(), evidence=evidence(), personas=personas, cfg=cfg,
        now=NOW,
    )  # fmt: skip
    assert brand["disclosure"] == DISCLOSURE
    assert brand["logo"] == {"mode": "wordmark", "image": None}
    assert brand["prospect_short"] == "Granite Ridge"
    assert "granite" not in brand["product_name"].lower()
    assert [f["source_url"] for f in brand["public_facts"]] == ["https://example.com/press"]
    assert brand["seed"]["targets"] == {"deployment_goal": 300_000_000}
    assert comp["seed_provenance"]["deployment_goal"]["kind"] == "verified_fact"
    assert brand["seed"]["today"] == "2026-11-27"
    assert brand["modules"] == comp["modules"]
    assert [p["name"] for p in brand["personas"][:2]] == ["Avery Sutton", "Rowan Pike"]
    assert [p["seat"] for p in brand["personas"]] == ["md", "analyst", "cco"]
    assert brand["id"].startswith("demo-") and brand["engagement"] == "concept"
    assert all(p["module_home"] in comp["modules"] for p in brand["personas"])
    assert comp["palette_source"].startswith("neutral")
    assert set(brand["palette"]) == {"ink", "accent", "signal", "surface"}


async def test_brand_policy_logo_and_palette(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits")
    acct = account(dossier={"website_colors": ["#0A1A2F", "#D9462B", "#FFFFFF"]})
    cfg = _cfg(tmp_path, brand_policy="prospect_palette", allow_prospect_logo=True)
    comp = await compose(account=acct, use_case=use_case(), cfg=cfg, use_ai=False)
    brand = build_brand(composition=comp, account=acct, evidence=[], personas=[], cfg=cfg)
    assert brand["logo"]["mode"] == "image"
    assert brand["palette"]["ink"] == "#0A1A2F" and brand["palette"]["accent"] == "#D9462B"
    assert brand["seed"]["targets"] == {}  # no verified target -> illustrative only
    # prospect_palette without colours -> neutral
    comp2 = await compose(account=account(), use_case=use_case(), cfg=cfg, use_ai=False)
    build_brand(composition=comp2, account=account(), evidence=[], personas=[], cfg=cfg)
    assert comp2["palette_source"].startswith("neutral")


async def test_kit_mode_brief_builds_only_unique_features(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits")
    cfg = _cfg(tmp_path)
    acct, uc = account(), use_case()
    comp = await compose(account=acct, use_case=uc, cfg=cfg, use_ai=False)
    rendered = render_brief(
        account=acct, evidence=evidence(), use_case=uc, cfg=cfg, commission_id="c1", now=NOW,
        composition=comp,
    )  # fmt: skip
    data = rendered.data
    assert data["mode"] == "kit" and data["brand"]["disclosure"] == DISCLOSURE
    assert "already a working fork of credit-platform kit-v1" in rendered.goal
    assert "Never rewrite existing modules" in rendered.goal
    assert "Draw request tracker" in rendered.goal and len(rendered.goal) <= 2000
    assert "new module `draw-request-tracker`" in rendered.markdown
    assert "Credit screening" not in rendered.markdown.split("## 4.")[1].split("## 5.")[0]
    assert "kit test" in data["instructions"]["v1"]
    scratch = render_brief(
        account=acct, evidence=evidence(), use_case=uc, cfg=cfg, commission_id="c1", now=NOW,
        composition={"kit_id": NO_KIT},
    )  # fmt: skip
    assert scratch.data["mode"] == "scratch" and "brand" not in scratch.data
    assert scratch.goal.startswith("Build, validate, and polish")


# --- fork + metrics --------------------------------------------------------------


async def _commission(tmp_path: Path, cfg: EnterpriseAcquisitionSettings) -> DemoCommission:
    acct, uc = account(), use_case()
    comp = await compose(account=acct, use_case=uc, cfg=cfg, use_ai=False)
    rendered = render_brief(
        account=acct, evidence=evidence(), use_case=uc, cfg=cfg, commission_id="c", now=NOW,
        composition=comp,
    )  # fmt: skip
    return DemoCommission(
        id=uuid.uuid4(), workspace_id=acct.workspace_id, account_id=acct.id,
        idempotency_key="k", state="building", attempts=1, goal=rendered.goal,
        brief=rendered.data, artifacts={}, history=[], cost_cents=1000,
    )  # fmt: skip


async def test_fork_is_idempotent_and_moves_stale_repo(tmp_path: Path) -> None:
    kit = make_kit(tmp_path / "kits")
    cfg = _cfg(tmp_path)
    c = await _commission(tmp_path, cfg)
    cdir = tmp_path / "builds" / str(c.id)
    (cdir / "repo").mkdir(parents=True)
    (cdir / "repo" / "junk.txt").write_text("old")
    rec = ensure_fork(c, cdir, cfg)
    assert rec is not None and rec["fork_skipped"] is False
    assert rec["kit_version"] == "kit-v1" and rec["modules_reused_count"] == 2
    repo = cdir / "repo"
    assert (repo / "MODULES.txt").read_text().strip() == "core,intake,screening"
    assert json.loads((repo / "brand" / "brand.json").read_text())["disclosure"] == DISCLOSURE
    assert json.loads((repo / FORK_MARKER).read_text())["kit_version"] == "kit-v1"
    stale = [p for p in cdir.iterdir() if p.name.startswith("repo.stale-")]
    assert len(stale) == 1 and (stale[0] / "junk.txt").read_text() == "old"
    assert (cdir / BASELINE_FILE).is_file()
    c.artifacts = {"kit": rec}
    again = ensure_fork(c, cdir, cfg)
    assert again is not None and again["fork_skipped"] is True
    assert (kit / "fork-count.txt").read_text().count("forked") == 1
    # A brand change re-forks.
    c.brief = {**c.brief, "brand": {**c.brief["brand"], "product_name": "Changed Desk"}}
    assert ensure_fork(c, cdir, cfg)["fork_skipped"] is False  # type: ignore[index]
    assert len([p for p in cdir.iterdir() if p.name.startswith("repo.stale-")]) == 2
    assert (kit / "fork-count.txt").read_text().count("forked") == 2


async def test_fork_failure_and_missing_script(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits", fork_script="echo boom >&2; exit 3")
    cfg = _cfg(tmp_path)
    c = await _commission(tmp_path, cfg)
    with pytest.raises(ForkError, match="boom"):
        ensure_fork(c, tmp_path / "builds" / "x", cfg)
    make_kit(tmp_path / "kits2", fork_script=None)
    cfg2 = _cfg(tmp_path, kits_root=str(tmp_path / "kits2"))
    c2 = await _commission(tmp_path, cfg2)
    with pytest.raises(ForkError, match="missing"):
        ensure_fork(c2, tmp_path / "builds" / "y", cfg2)


async def test_scratch_commission_does_not_fork(tmp_path: Path) -> None:
    c = DemoCommission(id=uuid.uuid4(), brief={"composition": {"kit_id": NO_KIT}}, artifacts={})
    assert ensure_fork(c, tmp_path, _cfg(tmp_path)) is None


async def test_metrics_files_changed_and_new_modules(tmp_path: Path) -> None:
    make_kit(tmp_path / "kits")
    cfg = _cfg(tmp_path)
    c = await _commission(tmp_path, cfg)
    cdir = tmp_path / "builds" / str(c.id)
    rec = ensure_fork(c, cdir, cfg)
    repo = cdir / "repo"
    assert files_changed(repo, load_baseline(cdir))["changed"] == 0  # type: ignore[index]
    (repo / "src" / "app.ts").write_text("export const x = 2")
    (repo / "src" / "draws.ts").write_text("export const d = 1")
    manifest = json.loads((repo / "blocks.json").read_text())
    manifest["modules"].append({**MODULES[0], "id": "draw-request-tracker"})
    (repo / "blocks.json").write_text(json.dumps(manifest))
    c.artifacts = {
        "kit": rec, "commission_dir": str(cdir), "repo_dir": str(repo),
        "phase_timing": {"v1": {"seconds": 100.0}, "v2": {"seconds": 50.5}},
    }  # fmt: skip
    c.artifacts = {**c.artifacts, "metrics": finalize_metrics(c)}
    m = commission_metrics(c)
    assert m["mode"] == "kit" and m["kit_version"] == "kit-v1"
    assert m["modules_reused_count"] == 2
    assert m["new_modules"] == ["draw-request-tracker"] and m["new_modules_count"] == 1
    fc = m["files_changed"]
    assert fc["method"] == "hash" and fc["changed"] == 3 and fc["added"] == 1
    assert m["build_seconds"] == 150.5 and m["finalized"] is True
