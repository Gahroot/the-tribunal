"""Independent verification evidence + clean-session URL check (PRD §7, §8).

Evidence lives on ``DemoCommission.verification``::

    {
        "functional": {"6.1": {"passed": true, "artifacts": [...], "verifier": ..., "at": ...}},
        "visual": {...},
        "domain": {...},
        "security": {...},
        "url_check": {...},
    }

Gate items mirror the [GATE] rows of ``playbook/DEMO_QUALITY_BAR.md`` that can
be checked on the build before deployment. Post-deploy gates (7.1 passcode,
7.2 noindex header, 7.7 clean session) are covered by :func:`check_url`.

A commission may only enter ``verified`` when every gate item is recorded and
passing (enforced in :func:`commissions.transition`). The builder itself can
never be the verifier.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from app.models.enterprise_acquisition import DemoCommission

CATEGORIES = ("functional", "visual", "domain", "security")

GATE_ITEMS: dict[str, dict[str, str]] = {
    "functional": {
        "2.1": "Persona sign-in",
        "2.2": "Guided tour",
        "2.5": "No dead controls",
        "3.5": "Offline fallback (AI_DISABLED=1)",
        "6.1": "E2E golden path on production build",
        "6.2": "typecheck / lint / unit tests exit 0",
        "6.4": "evidence/ folder complete",
    },
    "visual": {
        "4.1": "Loading / empty / error states",
        "5.1": "Accessibility (axe, zero serious/critical)",
        "5.2": "Responsive 390x844 and 1440x900",
    },
    "domain": {
        "1.3": "No real data",
        "1.4": "No fabricated proof",
        "3.1": "Deterministic numbers",
        "3.3": "AI / Offline provenance labels",
    },
    "security": {
        "1.1": "Independent-concept disclosure visible",
        "1.2": "Synthetic-data label",
        "7.2": "noindex meta + robots.txt configured",
        "7.3": "Non-identifying slug",
        "7.4": "Isolation, no secrets in repo/bundle/logs",
    },
}

FORBIDDEN_VERIFIERS = frozenset({"", "builder", "ezcoder", "executor", "system"})


class VerificationError(ValueError):
    pass


@dataclass
class GateResult:
    passed: bool
    complete: bool
    failures: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def record_check(
    commission: DemoCommission,
    *,
    category: str,
    item: str,
    passed: bool,
    verifier: str,
    artifacts: list[str] | None = None,
    note: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record one gate item (pass/fail + artifact paths) from an independent verifier."""
    if category not in CATEGORIES:
        raise VerificationError(f"unknown category {category!r}")
    if item not in GATE_ITEMS[category]:
        raise VerificationError(f"unknown gate item {category}/{item}")
    if verifier.strip().lower() in FORBIDDEN_VERIFIERS:
        raise VerificationError("verification must come from an independent verifier")
    if passed and not artifacts:
        raise VerificationError("a passing check needs at least one evidence artifact")
    entry = {
        "label": GATE_ITEMS[category][item],
        "passed": bool(passed),
        "artifacts": list(artifacts or []),
        "verifier": verifier,
        "note": note,
        "at": (now or datetime.now(UTC)).isoformat(),
        "attempt": commission.attempts,
    }
    data = dict(commission.verification or {})
    section = dict(data.get(category) or {})
    section[item] = entry
    data[category] = section
    commission.verification = data  # reassign so JSONB change is tracked
    return entry


def gate_status(verification: dict[str, Any] | None, *, attempt: int | None = None) -> GateResult:
    """Evaluate gate items. With ``attempt``, only entries for that build attempt count."""
    data = verification or {}
    failures: list[str] = []
    missing: list[str] = []
    for category, items in GATE_ITEMS.items():
        section = data.get(category) or {}
        for item in items:
            entry = section.get(item)
            if not isinstance(entry, dict) or (
                attempt is not None and entry.get("attempt") != attempt
            ):
                missing.append(f"{category}/{item}")
            elif not entry.get("passed"):
                failures.append(f"{category}/{item}")
    complete = not missing
    return GateResult(
        passed=complete and not failures, complete=complete, failures=failures, missing=missing
    )


def commission_gate(commission: DemoCommission) -> GateResult:
    return gate_status(commission.verification, attempt=commission.attempts)


def clear_for_new_attempt(commission: DemoCommission) -> None:
    """Drop prior-attempt evidence so a rebuilt demo is verified afresh (keeps history)."""
    data = dict(commission.verification or {})
    previous = list(data.get("previous_attempts") or [])
    snapshot = {k: v for k, v in data.items() if k in CATEGORIES}
    if snapshot:
        previous.append({"attempt": commission.attempts, **snapshot})
    commission.verification = {"previous_attempts": previous[-5:]}


# --- clean-session URL check -------------------------------------------------

_PASSCODE_RE = re.compile(r"<input\b[^>]*\btype=[\"']password[\"']", re.IGNORECASE)


@dataclass
class UrlCheckResult:
    url: str
    passed: bool
    status_code: int | None
    final_url: str | None
    noindex_header: bool
    passcode_wall: bool
    robots_disallow: bool
    errors: list[str]
    checked_at: str

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


async def check_url(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 15.0,
    now: datetime | None = None,
) -> UrlCheckResult:
    """Fetch ``url`` from a clean session (no cookies, no auth) and check exposure.

    Pass = 200 after redirects, a passcode wall is shown (not the app), the
    response carries ``X-Robots-Tag: noindex`` and ``robots.txt`` disallows all.
    """
    errors: list[str] = []
    status: int | None = None
    final_url: str | None = None
    noindex = passcode = robots = False
    async with httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
        cookies=None,
        headers={"User-Agent": "BlackMountain-DemoVerifier/1.0"},
    ) as client:
        try:
            root = httpx.URL(url)
            resp = await client.get(root)
            location = resp.headers.get("location", "")
            # An app page mentioning a passcode is not a wall. Only follow the
            # provider site's own dedicated challenge; never an arbitrary redirect.
            challenge = root.join(location) if location else None
            if resp.is_redirect and challenge == root.join("/passcode"):
                resp = await client.get(challenge)
                passcode = bool(_PASSCODE_RE.search(resp.text))
            status = resp.status_code
            final_url = str(resp.url)
            noindex = "noindex" in resp.headers.get("x-robots-tag", "").lower()
            if status != 200:
                errors.append(f"status {status}")
            if not noindex:
                errors.append("missing X-Robots-Tag noindex")
            if not passcode:
                errors.append("no passcode wall in clean session")
        except httpx.HTTPError as exc:
            errors.append(f"request failed: {type(exc).__name__}")
        try:
            robots_resp = await client.get(str(httpx.URL(url).join("/robots.txt")))
            robots = robots_resp.status_code == 200 and bool(
                re.search(r"^\s*disallow:\s*/\s*$", robots_resp.text, re.IGNORECASE | re.M)
            )
            if not robots:
                errors.append("robots.txt does not disallow /")
        except httpx.HTTPError as exc:
            errors.append(f"robots.txt failed: {type(exc).__name__}")
    return UrlCheckResult(
        url=url,
        passed=not errors,
        status_code=status,
        final_url=final_url,
        noindex_header=noindex,
        passcode_wall=passcode,
        robots_disallow=robots,
        errors=errors,
        checked_at=(now or datetime.now(UTC)).isoformat(),
    )


def record_url_check(
    commission: DemoCommission, result: UrlCheckResult, *, now: datetime | None = None
) -> None:
    data = dict(commission.verification or {})
    data["url_check"] = result.as_dict()
    commission.verification = data
    commission.url_verified_at = (now or datetime.now(UTC)) if result.passed else None
