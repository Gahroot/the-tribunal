"""Building-block kit catalog (``/Users/groot/blocks/KIT_CONTRACT.md``).

A kit is a working, tested app under ``<kits_root>/<kit-id>/`` with a
``blocks.json`` manifest (kit id, version, segment tags, modules). Each demo is
a fork of one kit + a brand + a module selection + only the firm's unique
features. This module only *reads* kits: it validates every manifest with
pydantic, resolves the kit version (``blocks.json`` version, plus the git tag
from ``git -C <kit> describe --tags`` when the kit is a tagged git repo) and
computes dependency-closed module selections. Invalid manifests are reported
in :attr:`KitCatalog.errors` and skipped, never fatal.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.services.revenue_engine.enterprise.settings import (
    EnterpriseAcquisitionSettings,
    kits_root,
)

MANIFEST = "blocks.json"
BRAND_FILE = "brand/brand.json"
FORK_SCRIPT = "scripts/new-demo.ts"
# Always on and may be depended upon without being declared.
IMPLICIT_MODULES: tuple[str, ...] = ("core",)
_SLUG = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class KitError(ValueError):
    pass


class KitModule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(pattern=_SLUG)
    title: str = Field(min_length=1, max_length=200)
    outcomes: list[str] = Field(default_factory=list)
    personas: list[str] = Field(default_factory=list)
    routes: list[str] = Field(default_factory=list)
    nav: bool = True
    depends_on: list[str] = Field(default_factory=list)
    default_on: bool = False
    tags: list[str] = Field(default_factory=list)
    origin: str | None = None


class KitManifest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kit_id: str = Field(pattern=_SLUG)
    version: str = Field(min_length=1, max_length=64)
    segment_tags: list[str] = Field(default_factory=list)
    modules: list[KitModule] = Field(min_length=1)
    brand_schema: str | None = None
    # Kit-level deploy override (e.g. Postgres + Dockerfile kits need Railway).
    deploy_target: Literal["vercel", "railway"] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> KitManifest:
        ids = [m.id for m in self.modules]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate module ids {dupes}")
        known = set(ids) | set(IMPLICIT_MODULES)
        for m in self.modules:
            missing = [d for d in m.depends_on if d not in known]
            if missing:
                raise ValueError(f"module {m.id!r} depends on unknown modules {missing}")
        return self

    def module(self, module_id: str) -> KitModule | None:
        return next((m for m in self.modules if m.id == module_id), None)


@dataclass(frozen=True)
class Kit:
    manifest: KitManifest
    path: Path
    git_tag: str | None = None

    @property
    def kit_id(self) -> str:
        return self.manifest.kit_id

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def fork_script(self) -> Path:
        return self.path / FORK_SCRIPT

    def module_ids(self) -> list[str]:
        return [m.id for m in self.manifest.modules]


@dataclass
class KitCatalog:
    root: Path
    kits: list[Kit] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    def get(self, kit_id: str) -> Kit | None:
        return next((k for k in self.kits if k.kit_id == kit_id), None)


def git_tag(path: Path, *, timeout: float = 5.0) -> str | None:
    """``git -C <kit> describe --tags`` (optional: None when untagged / not a repo)."""
    if not (path / ".git").exists():
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv
            ["git", "-C", str(path), "describe", "--tags"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    tag = out.stdout.strip()
    return tag if out.returncode == 0 and tag else None


def read_manifest(path: Path) -> KitManifest:
    try:
        raw = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise KitError(f"{path / MANIFEST}: {exc}") from exc
    try:
        return KitManifest.model_validate(raw)
    except ValidationError as exc:
        raise KitError(f"{path / MANIFEST}: {exc.errors(include_url=False)}") from exc


def load_kit(path: Path, *, with_git: bool = True) -> Kit:
    manifest = read_manifest(path)
    if manifest.deploy_target is None and (path / "railway.toml").is_file():
        manifest = manifest.model_copy(update={"deploy_target": "railway"})
    return Kit(manifest=manifest, path=path.resolve(), git_tag=git_tag(path) if with_git else None)


def load_catalog(root: Path, *, with_git: bool = True) -> KitCatalog:
    catalog = KitCatalog(root=root)
    if not root.is_dir():
        return catalog
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not (child / MANIFEST).is_file():
            continue
        try:
            catalog.kits.append(load_kit(child, with_git=with_git))
        except KitError as exc:
            catalog.errors[str(child)] = str(exc)[:1000]
    return catalog


def catalog_for(cfg: EnterpriseAcquisitionSettings) -> KitCatalog:
    return load_catalog(kits_root(cfg))


def dependency_closure(manifest: KitManifest, selected: list[str]) -> list[str]:
    """``selected`` + implicit modules + every transitive dependency, in manifest order.

    Unknown ids are dropped (an AI or operator can't select a module the kit lacks).
    """
    known = {m.id: m for m in manifest.modules}
    chosen: set[str] = set()
    stack = [*IMPLICIT_MODULES, *selected]
    while stack:
        mid = stack.pop()
        if mid in chosen or (mid not in known and mid not in IMPLICIT_MODULES):
            continue
        chosen.add(mid)
        if mid in known:
            stack.extend(known[mid].depends_on)
    ordered = [i for i in IMPLICIT_MODULES if i in chosen and i not in known]
    return ordered + [m.id for m in manifest.modules if m.id in chosen]
