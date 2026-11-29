"""Nine-dimension qualification scorecard -> risk-adjusted expected contribution.

Scores are deterministic and auditable (0-5 per dimension, each with a
rationale and the evidence ids it used). AUM / fund size is never treated as
proof of software budget: Form D / fundraise evidence caps ``budget_evidence``
at 3; only explicit spend/hiring/launch signals go higher.

    composite  = weighted mean(score/5) x 100
    p(win)     = 0.25 x (composite/100)^1.5            (pilot prior, <= 25%)
    contract   = pilot value_range, else max(floor, 15% of use-case value)
    E[contrib] = p(win) x (contract_mid - delivery_cost) - acquisition_cost - build_cost

Decision: excluded -> disqualified; composite >= min and E[contrib] >= min ->
qualified; within 10 points of the bar -> needs_review; else disqualified.
Operators can override (recorded with user + note, new scorecard version).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseQualification,
    EnterpriseStakeholder,
    EnterpriseUseCase,
    EvidenceKind,
)
from app.services.revenue_engine.enterprise.dossier import PageFetcher, build_dossier, load_evidence
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.untrusted import fetch_untrusted_page
from app.services.revenue_engine.enterprise.use_cases import select_use_case

DIMENSIONS = (
    "operational_complexity",
    "budget_evidence",
    "authority",
    "value",
    "urgency",
    "tech_fit",
    "procurement_friction",
    "reachability",
    "delivery_feasibility",
)
_FUNDING_WORDS = ("form d", "sold in the offering", "aum", "raised", "fund size", "capital")
_SPEND_WORDS = ("hiring", "hired", "launch", "technology budget", "rfp", "platform", "build-out")
_URGENCY_WORDS = ("launch", "new", "hired", "raise", "deploy", "expansion", "first close")
_SEGMENT_COMPLEXITY = {"private_credit": 4, "cre": 4, "lender": 4, "private_equity": 3}


@dataclass
class Scorecard:
    dimensions: dict[str, dict[str, Any]]
    composite: float
    win_probability: float
    contract_low: float
    contract_high: float
    acquisition_cost_cents: int
    delivery_cost_cents: int
    expected_contribution_cents: int
    decision: str
    reasons: list[str]


def _dim(
    score: float, rationale: str, ids: list[EnterpriseEvidence] | None = None
) -> dict[str, Any]:
    return {
        "score": max(0.0, min(5.0, round(score, 2))),
        "rationale": rationale,
        "evidence_ids": [str(e.id) for e in (ids or [])][:10],
    }


def _facts(evidence: list[EnterpriseEvidence], words: tuple[str, ...]) -> list[EnterpriseEvidence]:
    return [
        e
        for e in evidence
        if e.kind == EvidenceKind.VERIFIED_FACT.value and any(w in e.claim.lower() for w in words)
    ]


def score_dimensions(  # noqa: PLR0912
    account: EnterpriseAccount,
    evidence: list[EnterpriseEvidence],
    stakeholders: list[EnterpriseStakeholder],
    use_case: EnterpriseUseCase | None,
    cfg: EnterpriseAcquisitionSettings,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    profile = account.profile or {}
    vehicles = len(profile.get("ciks") or []) + len(profile.get("related_vehicle_names") or [])
    base = _SEGMENT_COMPLEXITY.get(account.segment, 2)
    d: dict[str, dict[str, Any]] = {}
    d["operational_complexity"] = _dim(
        base + min(1, vehicles / 4),
        f"Segment baseline {base}; {vehicles} public fund vehicles/entities on file.",
    )

    funding = _facts(evidence, _FUNDING_WORDS)
    spend = _facts(evidence, _SPEND_WORDS)
    budget = min(3.0, 1.0 + len(funding)) if funding else 0.5
    if spend:
        budget = min(5.0, max(budget, 3.0) + 0.5 * len(spend))
    d["budget_evidence"] = _dim(
        budget,
        "Fund-raise/AUM evidence alone is capped at 3 (not proof of software budget)"
        + ("; explicit build-out/hiring signals raise it." if spend else "."),
        funding + spend,
    )

    execs = [s for s in stakeholders if s.role in ("executive", "buyer", "champion")]
    authority_ev = [e for e in evidence if e.category == "authority"]
    d["authority"] = _dim(
        min(4.0, 1.0 + len(execs) * 0.75 + (0.5 if authority_ev else 0)),
        f"{len(execs)} named executives / buyers identified from public filings.",
        authority_ev,
    )

    if use_case is not None:
        mid = (float(use_case.annual_value_low) + float(use_case.annual_value_high)) / 2
        ratio = mid / max(cfg.target_contract_floor, 1)
        d["value"] = _dim(
            min(5.0, 1.0 + ratio * 1.5),
            f"Use case '{use_case.key}' assumption-based annual value midpoint ${mid:,.0f} "
            f"vs ${cfg.target_contract_floor:,.0f} engagement floor.",
        )
        d["delivery_feasibility"] = _dim(
            use_case.feasibility * 5, f"Template feasibility {use_case.feasibility:.2f}."
        )
    else:
        d["value"] = _dim(1.0, "No use case selected.")
        d["delivery_feasibility"] = _dim(1.0, "No use case selected.")

    recent = [
        e
        for e in _facts(evidence, _URGENCY_WORDS)
        if e.retrieved_at is not None and now - e.retrieved_at <= timedelta(days=180)
    ]
    d["urgency"] = _dim(
        min(5.0, 1.5 + len(recent)),
        f"{len(recent)} recent change signals (launch/hire/raise) in the last 180 days.",
        recent,
    )

    tech = [e for e in evidence if e.category == "technology"]
    d["tech_fit"] = _dim(
        3.0 + min(1.0, 0.5 * len(tech)),
        "Unknown stack defaults to neutral 3; public technology signals raise it.",
        tech,
    )

    relying = int(((profile.get("iapd") or {}).get("relying_adviser_count")) or 0)
    large = relying > 20 or bool(profile.get("tickers"))
    d["procurement_friction"] = _dim(
        2.0 if large else 4.0,
        "Higher score = less friction. Large/public organisations imply heavier procurement."
        if large
        else "Smaller manager: likely partner-level purchasing decision.",
    )

    reach = 0.5 + (1.5 if account.domain else 0) + min(2.0, 0.5 * len(stakeholders))
    d["reachability"] = _dim(
        reach,
        f"Domain {'known' if account.domain else 'unknown'}; {len(stakeholders)} named people.",
    )
    for name in DIMENSIONS:
        d.setdefault(name, _dim(0, "not scored"))
    return d


def contract_range(
    account: EnterpriseAccount,
    use_case: EnterpriseUseCase | None,
    cfg: EnterpriseAcquisitionSettings,
) -> tuple[float, float]:
    vr = ((account.profile or {}).get("pilot") or {}).get("value_range") or {}
    low, high = vr.get("engagement_usd_low"), vr.get("engagement_usd_high")
    if isinstance(low, int | float) and isinstance(high, int | float) and high >= low > 0:
        return float(low), float(high)
    if use_case is not None:
        est_low = max(cfg.target_contract_floor, 0.15 * float(use_case.annual_value_low))
        est_high = max(est_low, 0.15 * float(use_case.annual_value_high))
        return round(est_low, -3), round(est_high, -3)
    return cfg.target_contract_floor, cfg.target_contract_floor


def compute_scorecard(
    account: EnterpriseAccount,
    evidence: list[EnterpriseEvidence],
    stakeholders: list[EnterpriseStakeholder],
    use_case: EnterpriseUseCase | None,
    cfg: EnterpriseAcquisitionSettings,
    *,
    now: datetime | None = None,
) -> Scorecard:
    now = now or datetime.now(UTC)
    dims = score_dimensions(account, evidence, stakeholders, use_case, cfg, now)
    weights = cfg.scoring_weights.model_dump()
    total_w = sum(weights[n] for n in DIMENSIONS) or 1.0
    composite = round(sum(dims[n]["score"] / 5 * weights[n] for n in DIMENSIONS) / total_w * 100, 1)
    p_win = round(0.25 * (composite / 100) ** 1.5, 4)
    low, high = contract_range(account, use_case, cfg)
    acq = cfg.estimated_acquisition_cost_cents + cfg.estimated_build_cost_cents
    delivery = cfg.estimated_delivery_cost_cents
    mid_cents = int((low + high) / 2 * 100)
    expected = int(p_win * (mid_cents - delivery) - acq)
    reasons: list[str] = []
    if account.excluded:
        decision = "disqualified"
        reasons.append(f"excluded: {account.exclusion_reason or 'flagged'}")
    else:
        meets_score = composite >= cfg.min_composite_score
        meets_value = expected >= cfg.min_expected_contribution_cents
        if not meets_score:
            reasons.append(f"composite {composite} < {cfg.min_composite_score}")
        if not meets_value:
            reasons.append(
                f"expected contribution ${expected / 100:,.0f} < "
                f"${cfg.min_expected_contribution_cents / 100:,.0f}"
            )
        if high < cfg.target_contract_floor:
            reasons.append("contract range below engagement floor")
        if meets_score and meets_value and high >= cfg.target_contract_floor:
            decision = "qualified"
        elif composite >= cfg.min_composite_score - 10 and expected > 0:
            decision = "needs_review"
        else:
            decision = "disqualified"
    return Scorecard(dims, composite, p_win, low, high, acq, delivery, expected, decision, reasons)


async def _stakeholders(
    db: AsyncSession, account: EnterpriseAccount
) -> list[EnterpriseStakeholder]:
    rows = await db.execute(
        select(EnterpriseStakeholder).where(EnterpriseStakeholder.account_id == account.id)
    )
    return list(rows.scalars().all())


def _store(
    db: AsyncSession,
    account: EnterpriseAccount,
    card: Scorecard,
    cfg: EnterpriseAcquisitionSettings,
) -> EnterpriseQualification:
    row = EnterpriseQualification(
        workspace_id=account.workspace_id,
        account_id=account.id,
        dimensions=card.dimensions,
        composite_score=card.composite,
        win_probability=card.win_probability,
        contract_value_low=card.contract_low,
        contract_value_high=card.contract_high,
        acquisition_cost_cents=card.acquisition_cost_cents,
        delivery_cost_cents=card.delivery_cost_cents,
        expected_contribution_cents=card.expected_contribution_cents,
        decision=card.decision,
        reasons=card.reasons,
        criteria={
            "weights": cfg.scoring_weights.model_dump(),
            "min_composite_score": cfg.min_composite_score,
            "min_expected_contribution_cents": cfg.min_expected_contribution_cents,
            "target_contract_floor": cfg.target_contract_floor,
        },
    )
    db.add(row)
    return row


def _apply_decision(account: EnterpriseAccount, decision: str) -> None:
    if account.excluded:
        account.status = AccountStatus.EXCLUDED.value
    elif decision == "qualified":
        if account.status in (
            AccountStatus.DISCOVERED.value,
            AccountStatus.RESEARCHED.value,
            AccountStatus.DISQUALIFIED.value,
        ):
            account.status = AccountStatus.QUALIFIED.value
    elif decision == "disqualified" and account.status in (
        AccountStatus.DISCOVERED.value,
        AccountStatus.RESEARCHED.value,
        AccountStatus.QUALIFIED.value,
    ):
        account.status = AccountStatus.DISQUALIFIED.value


async def qualify_account(
    db: AsyncSession,
    account: EnterpriseAccount,
    cfg: EnterpriseAcquisitionSettings,
    *,
    fetcher: PageFetcher | None = fetch_untrusted_page,
    use_ai: bool = True,
    refresh_dossier: bool = True,
) -> tuple[EnterpriseQualification, EnterpriseUseCase | None]:
    """Dossier -> use case -> scorecard -> decision + ea_* events. Commits."""
    if account.excluded:
        card = compute_scorecard(account, [], [], None, cfg)
        row = _store(db, account, card, cfg)
        _apply_decision(account, card.decision)
        await db.commit()
        return row, None
    if refresh_dossier or not account.dossier:
        await build_dossier(db, account, fetcher=fetcher, use_ai=use_ai)
    evidence = await load_evidence(db, account)
    use_case, choice = await select_use_case(db, account, evidence, use_ai=use_ai)
    account.spent_cents = (account.spent_cents or 0) + choice.cost_cents
    card = compute_scorecard(account, evidence, await _stakeholders(db, account), use_case, cfg)
    row = _store(db, account, card, cfg)
    await db.flush()
    _apply_decision(account, card.decision)
    record(
        db,
        workspace_id=account.workspace_id,
        event=EAEvent.QUALIFIED if card.decision == "qualified" else EAEvent.DISQUALIFIED,
        account_id=account.id,
        cost_cents=choice.cost_cents,
        amount=card.expected_contribution_cents / 100,
        payload={
            "decision": card.decision,
            "composite": card.composite,
            "use_case": use_case.key,
            "qualification_id": str(row.id),
            "source": choice.source,
        },
    )
    await db.commit()
    return row, use_case


async def override_qualification(
    db: AsyncSession,
    account: EnterpriseAccount,
    *,
    decision: str,
    user_id: int | None,
    note: str,
) -> EnterpriseQualification:
    """Human override: copy the latest scorecard with a new decision. Commits."""
    if decision not in ("qualified", "disqualified", "needs_review"):
        raise ValueError("invalid decision")
    if decision == "qualified" and account.excluded:
        raise ValueError("excluded accounts cannot be qualified; clear the exclusion first")
    latest = await latest_qualification(db, account)
    row = EnterpriseQualification(
        workspace_id=account.workspace_id,
        account_id=account.id,
        dimensions=latest.dimensions if latest else {},
        composite_score=latest.composite_score if latest else 0,
        win_probability=latest.win_probability if latest else 0,
        contract_value_low=latest.contract_value_low if latest else None,
        contract_value_high=latest.contract_value_high if latest else None,
        acquisition_cost_cents=latest.acquisition_cost_cents if latest else 0,
        delivery_cost_cents=latest.delivery_cost_cents if latest else 0,
        expected_contribution_cents=latest.expected_contribution_cents if latest else 0,
        decision=decision,
        reasons=[f"human override: {note}"[:500]],
        criteria=latest.criteria if latest else {},
        overridden_by_id=user_id,
        override_note=note[:2000],
    )
    db.add(row)
    _apply_decision(account, decision)
    await db.flush()
    record(
        db,
        workspace_id=account.workspace_id,
        event=EAEvent.QUALIFIED if decision == "qualified" else EAEvent.DISQUALIFIED,
        account_id=account.id,
        payload={"decision": decision, "override": True, "qualification_id": str(row.id)},
    )
    await db.commit()
    return row


async def latest_qualification(
    db: AsyncSession, account: EnterpriseAccount
) -> EnterpriseQualification | None:
    return (
        await db.execute(
            select(EnterpriseQualification)
            .where(EnterpriseQualification.account_id == account.id)
            .order_by(EnterpriseQualification.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
