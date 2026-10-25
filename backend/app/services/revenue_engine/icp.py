"""ICP presets and deterministic fit scoring.

The fit score (0-100) is explainable on purpose: every point comes from a named
weight in ``IdealCustomerProfile.scoring_weights`` so the optimizer can tune
weights from conversion data and operators can read why a lead ranked high.
Scoring tolerates both Apollo search rows (sparse) and enriched people.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# Apollo seniority values: owner, founder, c_suite, partner, vp, head,
# director, manager, senior, entry, intern.
DEFAULT_SENIORITY_WEIGHTS: dict[str, int] = {
    "owner": 30,
    "founder": 30,
    "c_suite": 28,
    "partner": 30,
    "vp": 20,
    "head": 18,
    "director": 15,
    "manager": 6,
    "senior": 3,
}

INVESTMENT_FUND_MANAGERS_KEY = "investment_fund_managers"

PRESETS: dict[str, dict[str, Any]] = {
    INVESTMENT_FUND_MANAGERS_KEY: {
        "name": "Investment Fund Managers",
        "description": (
            "Decision-makers at hedge funds, private equity, venture capital, asset "
            "managers and family offices (small-to-mid firms, US)."
        ),
        "apollo_filters": {
            "person_titles": [
                "Fund Manager",
                "Portfolio Manager",
                "Managing Partner",
                "General Partner",
                "Founding Partner",
                "Chief Investment Officer",
                "Managing Director",
                "Principal",
            ],
            "include_similar_titles": True,
            "person_seniorities": ["owner", "founder", "c_suite", "partner", "vp", "director"],
            "q_organization_keyword_tags": [
                "investment management",
                "hedge fund",
                "private equity",
                "venture capital",
                "asset management",
                "family office",
            ],
            "organization_num_employees_ranges": ["1,10", "11,50", "51,200"],
            "person_locations": ["United States"],
            "contact_email_status": ["verified"],
        },
        "scoring_weights": {
            "title_keywords": {
                "fund manager": 30,
                "portfolio manager": 28,
                "chief investment officer": 30,
                "cio": 25,
                "managing partner": 30,
                "general partner": 28,
                "founding partner": 28,
                "managing director": 22,
                "principal": 15,
                "partner": 15,
                "founder": 15,
            },
            "seniority": DEFAULT_SENIORITY_WEIGHTS,
            "industry_keywords": {
                "investment management": 20,
                "hedge fund": 20,
                "private equity": 20,
                "venture capital": 20,
                "asset management": 18,
                "family office": 20,
                "financial services": 8,
                "capital markets": 10,
            },
            "employee_ranges": {"1,10": 8, "11,50": 10, "51,200": 8, "201,500": 3},
            "verified_email": 10,
            "recent_funding": 5,
            "max_total": 100,
        },
        "min_fit_score": 55,
        "daily_prospect_cap": 25,
    }
}


@dataclass(slots=True)
class FitScore:
    score: int
    reasons: list[str] = field(default_factory=list)
    components: dict[str, int] = field(default_factory=dict)


def _lower(value: Any) -> str:
    return value.lower().strip() if isinstance(value, str) else ""


def _employee_range_bucket(count: int | None, ranges: dict[str, int]) -> tuple[str, int] | None:
    if count is None:
        return None
    for label, points in ranges.items():
        try:
            low_s, high_s = label.split(",", 1)
            low, high = int(low_s), int(high_s)
        except ValueError:
            continue
        if low <= count <= high:
            return label, int(points)
    return None


def _org(person: dict[str, Any]) -> dict[str, Any]:
    org = person.get("organization")
    return org if isinstance(org, dict) else {}


def _org_text(org: dict[str, Any]) -> str:
    parts: list[str] = [_lower(org.get("industry")), _lower(org.get("short_description"))]
    for key in ("keywords", "industries", "secondary_industries"):
        values = org.get(key)
        if isinstance(values, list):
            parts.extend(_lower(v) for v in values)
    return " | ".join(p for p in parts if p)


def _best_keyword(text: str, weights: dict[str, Any]) -> tuple[str, int] | None:
    best: tuple[str, int] | None = None
    for keyword, points in weights.items():
        if keyword and keyword.lower() in text:
            pts = int(points)
            if best is None or pts > best[1]:
                best = (keyword, pts)
    return best


def score_person(
    person: dict[str, Any],
    scoring_weights: dict[str, Any] | None,
    *,
    now: datetime | None = None,
) -> FitScore:
    """Score an Apollo person dict against ICP weights (0-100)."""
    weights = scoring_weights or {}
    components: dict[str, int] = {}
    reasons: list[str] = []

    title = _lower(person.get("title")) or _lower(person.get("headline"))
    match = _best_keyword(title, weights.get("title_keywords") or {})
    if match:
        components["title"] = match[1]
        reasons.append(f"title matches '{match[0]}'")

    seniority = _lower(person.get("seniority"))
    seniority_weights = weights.get("seniority") or DEFAULT_SENIORITY_WEIGHTS
    if seniority and seniority in seniority_weights:
        components["seniority"] = int(seniority_weights[seniority])
        reasons.append(f"seniority {seniority}")

    org = _org(person)
    org_match = _best_keyword(_org_text(org), weights.get("industry_keywords") or {})
    if org_match:
        components["industry"] = org_match[1]
        reasons.append(f"firm matches '{org_match[0]}'")

    employees = org.get("estimated_num_employees")
    bucket = _employee_range_bucket(
        int(employees) if isinstance(employees, int | float) else None,
        weights.get("employee_ranges") or {},
    )
    if bucket:
        components["size"] = bucket[1]
        reasons.append(f"firm size {bucket[0]}")

    if _lower(person.get("email_status")) == "verified" and person.get("email"):
        components["verified_email"] = int(weights.get("verified_email", 10))
        reasons.append("verified email")

    funding_date = org.get("latest_funding_round_date")
    if isinstance(funding_date, str) and weights.get("recent_funding"):
        try:
            dt = datetime.fromisoformat(funding_date.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            if ((now or datetime.now(UTC)) - dt).days <= 365:
                components["recent_funding"] = int(weights["recent_funding"])
                reasons.append("raised capital in the last year")
        except ValueError:
            pass

    # Signal boosts folded in by the research stage: {"signals": {"hiring": 5}}.
    signal_weights = weights.get("signals") or {}
    for signal_type in person.get("_signal_types") or []:
        if signal_type in signal_weights:
            components[f"signal:{signal_type}"] = int(signal_weights[signal_type])
            reasons.append(f"signal {signal_type}")

    max_total = int(weights.get("max_total", 100)) or 100
    raw = sum(components.values())
    score = max(0, min(100, round(raw * 100 / max_total)))
    return FitScore(score=score, reasons=reasons, components=components)


def preset(key: str) -> dict[str, Any]:
    """Return a deep-ish copy of a preset definition."""
    import copy

    if key not in PRESETS:
        raise KeyError(key)
    return copy.deepcopy(PRESETS[key])
