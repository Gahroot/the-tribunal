"""ICP fit scoring and approval policy."""

from __future__ import annotations

from app.services.revenue_engine.config import (
    ACTION_SEND_EMAIL,
    ACTION_SEND_PROPOSAL,
    RevenueEngineSettings,
    dump_settings,
    load_settings,
    requires_approval,
)
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset, score_person
from tests.services.revenue_engine.fakes import apollo_person, search_row

WEIGHTS = preset(INVESTMENT_FUND_MANAGERS_KEY)["scoring_weights"]


def test_fund_manager_scores_high_and_explains() -> None:
    fit = score_person(apollo_person(1), WEIGHTS)
    assert fit.score >= 75
    assert any("portfolio manager" in r for r in fit.reasons)
    assert "verified email" in fit.reasons


def test_misfit_scores_low() -> None:
    person = apollo_person(
        2,
        title="Software Engineer",
        seniority="entry",
        industry="computer software",
        employees=5000,
        email_status="guessed",
    )
    person["organization"]["keywords"] = ["saas"]
    person["organization"]["short_description"] = "Developer tools."
    assert score_person(person, WEIGHTS).score < 20


def test_search_row_prescore_is_partial_but_positive() -> None:
    assert 30 <= score_person(search_row(apollo_person(3)), WEIGHTS).score < 100


def test_settings_roundtrip_and_defaults_are_safe() -> None:
    engine = load_settings({})
    assert engine.enabled is False and engine.autonomous is False
    blob = dump_settings({"timezone": "UTC"}, engine.model_copy(update={"enabled": True}))
    assert blob["timezone"] == "UTC" and load_settings(blob).enabled is True


def test_outreach_stays_gated_until_validated() -> None:
    gated = RevenueEngineSettings(outreach_mode="autonomous", validated=False)
    assert requires_approval(gated, ACTION_SEND_EMAIL)
    live = RevenueEngineSettings(outreach_mode="autonomous", validated=True)
    assert not requires_approval(live, ACTION_SEND_EMAIL)
    # High-value decisions always go to a human.
    assert requires_approval(live, ACTION_SEND_PROPOSAL)
    assert requires_approval(live, ACTION_SEND_EMAIL, deal_amount=1_000_000)
