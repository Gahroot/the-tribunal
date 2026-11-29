"""Pure scorecard / use-case math (no DB)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.models.enterprise_acquisition import EnterpriseAccount, EnterpriseEvidence
from app.services.revenue_engine.enterprise.qualification import DIMENSIONS, compute_scorecard
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.use_cases import build_candidates

NOW = datetime(2026, 11, 27, tzinfo=UTC)
CFG = EnterpriseAcquisitionSettings()


def _account(**kw: object) -> EnterpriseAccount:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "name": "Acme Credit",
        "normalized_name": "acme credit",
        "segment": "private_credit",
        "domain": "acme.com",
        "profile": {"ciks": ["0000000001", "0000000002"]},
        "is_current_client": False,
        "is_restricted": False,
        "is_suppressed": False,
    }
    base.update(kw)
    return EnterpriseAccount(**base)


def _fact(
    claim: str, *, kind: str = "verified_fact", category: str = "other", days: int = 10
) -> EnterpriseEvidence:
    return EnterpriseEvidence(
        id=uuid.uuid4(),
        kind=kind,
        category=category,
        claim=claim,
        retrieved_at=NOW - timedelta(days=days),
        confidence=0.9,
    )


def test_aum_alone_caps_budget_at_three() -> None:
    acct = _account()
    ev = [
        _fact(f"Form D reports ${n}00,000,000 sold in the offering", category="budget")
        for n in range(1, 6)
    ]
    card = compute_scorecard(acct, ev, [], None, CFG, now=NOW)
    assert card.dimensions["budget_evidence"]["score"] == 3.0
    ev.append(_fact("Hired an SVP to launch a new credit platform", category="urgency"))
    card2 = compute_scorecard(acct, ev, [], None, CFG, now=NOW)
    assert card2.dimensions["budget_evidence"]["score"] > 3.0
    assert card2.dimensions["urgency"]["score"] > card.dimensions["urgency"]["score"]


def test_hypotheses_do_not_count_as_evidence() -> None:
    acct = _account()
    hyp = [_fact("Probably hiring and launching a platform", kind="hypothesis")]
    card = compute_scorecard(acct, hyp, [], None, CFG, now=NOW)
    assert card.dimensions["budget_evidence"]["score"] == 0.5
    assert card.dimensions["urgency"]["score"] == 1.5


def test_stale_signals_do_not_drive_urgency() -> None:
    card = compute_scorecard(
        _account(), [_fact("Launched a fund", days=400)], [], None, CFG, now=NOW
    )
    assert card.dimensions["urgency"]["score"] == 1.5


def test_scorecard_has_all_dimensions_and_contribution_formula() -> None:
    acct = _account(
        profile={
            "pilot": {"value_range": {"engagement_usd_low": 60000, "engagement_usd_high": 100000}}
        }
    )
    uc = build_candidates(acct, [_fact("Senior bridge loans and note purchases")])[0]
    card = compute_scorecard(acct, [], [], uc, CFG, now=NOW)
    assert set(card.dimensions) == set(DIMENSIONS)
    assert (card.contract_low, card.contract_high) == (60000, 100000)
    acq = CFG.estimated_acquisition_cost_cents + CFG.estimated_build_cost_cents
    expected = int(card.win_probability * (8_000_000 - CFG.estimated_delivery_cost_cents) - acq)
    assert card.expected_contribution_cents == expected
    assert 0 < card.win_probability <= 0.25
    assert 0 <= card.composite <= 100


def test_excluded_account_is_disqualified() -> None:
    card = compute_scorecard(
        _account(is_current_client=True, exclusion_reason="client"), [], [], None, CFG, now=NOW
    )
    assert card.decision == "disqualified" and "excluded" in card.reasons[0]


def test_weights_are_operator_adjustable() -> None:
    acct = _account()
    base = compute_scorecard(acct, [], [], None, CFG, now=NOW).composite
    heavy = EnterpriseAcquisitionSettings(scoring_weights={"procurement_friction": 20})
    assert compute_scorecard(acct, [], [], None, heavy, now=NOW).composite > base


def test_use_case_selection_prefers_evidence_fit() -> None:
    acct = _account(segment="cre")
    cands = build_candidates(
        acct, [_fact("Launched bridge, mezz and note purchase credit platform")]
    )
    assert cands[0].key == "credit_screening_ic_memo"
    top = cands[0]
    assert top.annual_value_low < top.annual_value_high
    assert all(a["kind"] == "industry_assumption" for a in top.assumptions)
    ve = top.value_equation
    assert ve["score"] == round(
        ve["dream_outcome"] * ve["likelihood"] / (ve["time_delay_weeks"] * ve["effort"]), 4
    )
    pe = build_candidates(
        _account(segment="private_equity"), [_fact("buyout diligence on acquisitions")]
    )
    assert pe[0].key == "diligence_workspace"
