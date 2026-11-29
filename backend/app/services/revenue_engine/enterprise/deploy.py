"""Demo deployment, expiry and revocation (PRD §8).

``Deployer`` is the provider seam. ``VercelDeployer`` shells out to the
``vercel`` CLI inside the commission's build dir (random non-identifying
project slug, ``DEMO_PASSCODE`` runtime env). ``RailwayDeployer`` creates one Railway project
+ service per prospect (``railway init`` / ``add`` / ``variable set --stdin`` /
``up --ci`` / ``domain``) for kits that need a server (Postgres/PGlite +
Dockerfile). Both are adapters only and never run against the real CLIs in
tests (command construction is tested with a fake runner; ``FakeDeployer``
drives the lifecycle). ``MultiDeployer`` picks per commission: the kit's
``blocks.json`` ``deploy_target`` (recorded in the composition) wins over
``settings.deploy_target``.

Lifecycle: ``verified -> deployed`` (gate re-checked in
:func:`commissions.transition`), ``deployed -> expired`` once ``expires_at``
passes, ``deployed -> revoked`` on operator request. Expiry and revocation both
remove the deployment; the commission is marked even if removal fails (the
failure is kept in ``artifacts.removal_error`` for follow-up).

The plaintext passcode is returned once by :func:`deploy_commission` for the
operator / outreach draft; only a salted SHA-256 is stored.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    CommissionState,
    DemoCommission,
    EnterpriseAccount,
)
from app.services.revenue_engine.enterprise.commissions import (
    CommissionError,
    halt_reason,
    transition,
)
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.verification import commission_gate

S = CommissionState


@dataclass(frozen=True)
class DeployResult:
    url: str
    provider: str
    deployment_id: str | None = None
    project: str | None = None


class Deployer(Protocol):
    provider: str

    def deploy(self, build_dir: Path, *, passcode: str, slug: str) -> DeployResult: ...

    def remove(self, target: str) -> None: ...


def random_slug() -> str:
    """Non-identifying project slug (never contains the prospect's name)."""
    return f"demo-{secrets.token_hex(5)}"


def hash_passcode(passcode: str, nonce: str) -> str:
    return hashlib.sha256(f"{nonce}:{passcode}".encode()).hexdigest()


def verify_passcode(commission: DemoCommission, passcode: str) -> bool:
    if not commission.access_passcode_hash or not commission.passcode_nonce:
        return False
    return secrets.compare_digest(
        commission.access_passcode_hash, hash_passcode(passcode, commission.passcode_nonce)
    )


class FakeDeployer:
    provider = "fake"

    def __init__(self, *, fail_remove: bool = False) -> None:
        self.deployed: list[tuple[str, str]] = []
        self.removed: list[str] = []
        self.fail_remove = fail_remove

    def deploy(self, build_dir: Path, *, passcode: str, slug: str) -> DeployResult:
        url = f"https://{slug}.example-demo.test"
        self.deployed.append((str(build_dir), url))
        return DeployResult(url=url, provider=self.provider, deployment_id=slug, project=slug)

    def remove(self, target: str) -> None:
        if self.fail_remove:
            raise RuntimeError("remove failed")
        self.removed.append(target)


Runner = Callable[..., subprocess.CompletedProcess[str]]
_VERCEL_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9.-]*\.vercel\.app\b", re.IGNORECASE)


class VercelDeployer:
    """``vercel`` CLI adapter (uses the CLI's own login / ``VERCEL_TOKEN``)."""

    provider = "vercel"

    def __init__(
        self, *, binary: str = "vercel", scope: str | None = None, runner: Runner | None = None
    ) -> None:
        self.binary = binary
        self.scope = scope
        self.runner: Runner = runner or subprocess.run

    def _run(self, args: Sequence[str], cwd: Path | None = None) -> str:
        argv = [self.binary, *args]
        if self.scope:
            argv += ["--scope", self.scope]
        proc = self.runner(argv, cwd=cwd, capture_output=True, text=True, timeout=900, check=False)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-300:]
            raise RuntimeError(f"vercel {args[0]} failed ({proc.returncode}): {tail}")
        return proc.stdout or ""

    @staticmethod
    def parse_url(output: str) -> str:
        urls = _VERCEL_URL_RE.findall(output)
        if not urls:
            raise RuntimeError("no deployment URL in vercel output")
        return str(urls[-1])

    def deploy(self, build_dir: Path, *, passcode: str, slug: str) -> DeployResult:
        self._run(["link", "--yes", "--project", slug], cwd=build_dir)
        out = self._run(
            ["deploy", "--yes", "--prod", "--env", f"DEMO_PASSCODE={passcode}"], cwd=build_dir
        )
        url = self.parse_url(out)
        return DeployResult(url=url, provider=self.provider, deployment_id=url, project=slug)

    def remove(self, target: str) -> None:
        self._run(["remove", target, "--yes"])


_RAILWAY_URL_RE = re.compile(r"(?:https://)?([a-z0-9][a-z0-9.-]*\.up\.railway\.app)\b", re.I)


class RailwayDeployer:
    """``railway`` CLI adapter (uses the CLI's own login / ``RAILWAY_TOKEN``).

    One project per prospect (random slug), one service, secrets via stdin (never argv),
    a generated Railway domain. ``remove`` deletes the whole project.
    """

    provider = "railway"

    def __init__(
        self,
        *,
        binary: str = "railway",
        workspace: str | None = None,
        runner: Runner | None = None,
        timeout: int = 1800,
    ) -> None:
        self.binary = binary
        self.workspace = workspace
        self.runner: Runner = runner or subprocess.run
        self.timeout = timeout

    def _run(self, args: Sequence[str], cwd: Path | None = None, stdin: str | None = None) -> str:
        proc = self.runner(
            [self.binary, *args], cwd=cwd, input=stdin, capture_output=True, text=True,
            timeout=self.timeout, check=False,
        )  # fmt: skip
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-300:]
            raise RuntimeError(f"railway {args[0]} failed ({proc.returncode}): {tail}")
        return proc.stdout or ""

    @staticmethod
    def _json(output: str) -> Any:
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return None

    @classmethod
    def parse_project_id(cls, output: str) -> str | None:
        data = cls._json(output)
        if isinstance(data, dict):
            for key in ("projectId", "project_id", "id"):
                if isinstance(data.get(key), str):
                    return str(data[key])
            project = data.get("project")
            if isinstance(project, dict) and isinstance(project.get("id"), str):
                return str(project["id"])
        return None

    @staticmethod
    def parse_url(output: str) -> str:
        m = _RAILWAY_URL_RE.search(output)
        if m is None:
            raise RuntimeError("no railway domain in output")
        return f"https://{m.group(1).lower()}"

    def deploy(self, build_dir: Path, *, passcode: str, slug: str) -> DeployResult:
        init = ["init", "--name", slug, "--json"]
        if self.workspace:
            init += ["--workspace", self.workspace]
        project_id = self.parse_project_id(self._run(init, cwd=build_dir)) or slug
        self._run(["add", "--service", slug, "--json"], cwd=build_dir)
        for key, value in (("DEMO_PASSCODE", passcode), ("APP_SECRET", secrets.token_hex(32))):
            self._run(
                ["variable", "set", key, "--stdin", "--service", slug, "--skip-deploys", "--json"],
                cwd=build_dir,
                stdin=value,
            )
        self._run(["up", "--ci", "--service", slug], cwd=build_dir)
        url = self.parse_url(self._run(["domain", "--service", slug, "--json"], cwd=build_dir))
        return DeployResult(url=url, provider=self.provider, deployment_id=project_id, project=slug)

    def remove(self, target: str) -> None:
        self._run(["delete", "--project", target, "--yes", "--json"])


DEPLOY_TARGETS = ("vercel", "railway")


def deploy_target(commission: DemoCommission, cfg: EnterpriseAcquisitionSettings) -> str:
    """Kit-level ``deploy_target`` (from blocks.json, via the composition) over settings."""
    comp = (commission.brief or {}).get("composition") or {}
    kit_target = comp.get("deploy_target")
    return str(kit_target) if kit_target in DEPLOY_TARGETS else cfg.deploy_target


class MultiDeployer:
    """Routes each commission to the deployer for its target (see :func:`deploy_target`)."""

    provider = "multi"

    def __init__(self, deployers: dict[str, Deployer]) -> None:
        self.deployers = deployers

    def select(self, target: str) -> Deployer:
        if target not in self.deployers:
            raise CommissionError(f"no deployer configured for target {target!r}")
        return self.deployers[target]

    def deploy(self, build_dir: Path, *, passcode: str, slug: str) -> DeployResult:
        raise CommissionError("MultiDeployer.deploy needs a target; use select()")

    def remove(self, target: str) -> None:
        raise CommissionError("MultiDeployer.remove needs a provider; use select()")


def default_deployer(cfg: EnterpriseAcquisitionSettings | None = None) -> MultiDeployer:
    workspace = cfg.railway_workspace if cfg is not None else None
    return MultiDeployer(
        {"vercel": VercelDeployer(), "railway": RailwayDeployer(workspace=workspace)}
    )


def _resolve(deployer: Deployer, target: str) -> Deployer:
    return deployer.select(target) if isinstance(deployer, MultiDeployer) else deployer


def deploy_commission(
    db: AsyncSession | None,
    commission: DemoCommission,
    *,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    deployer: Deployer,
    now: datetime | None = None,
    actor: str = "system",
) -> str:
    """Deploy a verified commission. Returns the plaintext passcode (shown once)."""
    at = now or datetime.now(UTC)
    if commission.state != S.VERIFIED.value:
        raise CommissionError(f"only verified commissions deploy (state={commission.state})")
    halted = halt_reason(account, cfg)
    if halted or cfg.paused or account.paused:
        raise CommissionError(f"deploy blocked: {halted or 'paused'}")
    if not commission.build_dir:
        raise CommissionError("no build dir recorded")
    # Gate is re-checked inside transition(); check first so nothing is deployed on failure.
    gate = commission_gate(commission)
    if not gate.passed:
        raise CommissionError(f"verification gate not passed: {gate.failures + gate.missing}")
    passcode = secrets.token_urlsafe(9)
    nonce = secrets.token_hex(16)
    slug = random_slug()
    chosen = _resolve(deployer, deploy_target(commission, cfg))
    result = chosen.deploy(Path(commission.build_dir), passcode=passcode, slug=slug)
    commission.deployment_provider = result.provider
    commission.deployed_url = result.url
    commission.passcode_nonce = nonce
    commission.access_passcode_hash = hash_passcode(passcode, nonce)
    commission.expires_at = at + timedelta(days=cfg.demo_ttl_days)
    commission.url_verified_at = None
    commission.artifacts = {
        **(commission.artifacts or {}),
        "deployment_id": result.deployment_id,
        "project": result.project,
    }
    transition(
        db, commission, S.DEPLOYED, reason=f"deployed via {result.provider}", actor=actor, now=at
    )
    if account.status == AccountStatus.COMMISSIONED.value:
        account.status = AccountStatus.DEMO_READY.value
    return passcode


def _take_down(commission: DemoCommission, deployer: Deployer | None) -> None:
    target = (commission.artifacts or {}).get("deployment_id") or commission.deployed_url
    if deployer is None or not target:
        return
    try:
        if isinstance(deployer, MultiDeployer):
            deployer = deployer.select(commission.deployment_provider or "vercel")
        deployer.remove(str(target))
    except Exception as exc:  # noqa: BLE001 - commission is still marked; error kept
        commission.artifacts = {
            **(commission.artifacts or {}),
            "removal_error": f"{type(exc).__name__}: {exc}"[:300],
        }


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def expire_if_due(
    db: AsyncSession | None,
    commission: DemoCommission,
    *,
    deployer: Deployer | None,
    now: datetime | None = None,
) -> bool:
    at = now or datetime.now(UTC)
    if commission.state != S.DEPLOYED.value or commission.expires_at is None:
        return False
    if _aware(commission.expires_at) > at:
        return False
    _take_down(commission, deployer)
    transition(db, commission, S.EXPIRED, reason="demo TTL elapsed", now=at)
    return True


def revoke_commission(
    db: AsyncSession | None,
    commission: DemoCommission,
    *,
    reason: str,
    deployer: Deployer | None,
    actor: str = "operator",
    now: datetime | None = None,
) -> None:
    at = now or datetime.now(UTC)
    transition(db, commission, S.REVOKED, reason=reason, actor=actor, now=at)
    commission.revoked_at = at
    commission.revoke_reason = reason[:255]
    _take_down(commission, deployer)


def is_link_live(commission: DemoCommission, *, now: datetime | None = None) -> bool:
    """True only for a deployed, unexpired, unrevoked, URL-verified demo (outreach guard)."""
    at = now or datetime.now(UTC)
    return bool(
        commission.state == S.DEPLOYED.value
        and commission.deployed_url
        and commission.url_verified_at is not None
        and commission.revoked_at is None
        and (commission.expires_at is None or _aware(commission.expires_at) > at)
    )
