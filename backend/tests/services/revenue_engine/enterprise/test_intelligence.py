"""Dossier -> use case -> qualification, offline and with AI mocked (real DB)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.models.enterprise_acquisition import (
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseQualification,
    EnterpriseUseCase,
)
from app.models.revenue_engine_event import RevenueEngineEvent
from app.services.revenue_engine.enterprise import ai as ai_mod
from app.services.revenue_engine.enterprise.discovery import import_accounts
from app.services.revenue_engine.enterprise.dossier import Dossier, build_dossier
from app.services.revenue_engine.enterprise.qualification import (
    override_qualification,
    qualify_account,
)
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.untrusted import UntrustedPage, html_to_text, scrub
from app.services.revenue_engine.enterprise.use_cases import UseCaseChoice
from tests.services.revenue_engine.enterprise.test_untrusted import MALICIOUS_HTML

CFG = EnterpriseAcquisitionSettings(min_composite_score=40, min_expected_contribution_cents=0)
TODAY = datetime.now(UTC).date().isoformat()
ROW: dict[str, Any] = {
    "rank": 1,
    "name": "Stockdale Capital Partners",
    "website": "https://www.stockdalecapital.com",
    "cik": [],
    "crd": None,
    "segment": "RE PE firm launching CRE credit platform (bridge, mezz, note purchases)",
    "likely_operational_pain": "Tiny credit team without an established credit system.",
    "value_range": {"engagement_usd_low": 50000, "engagement_usd_high": 90000},
    "excluded_reason": None,
    "evidence": [
        {
            "claim": "Launched a real estate credit platform: bridge, mezzanine, note purchases",
            "source_url": "https://www.prlog.org/x.html",
            "retrieved_at": TODAY,
            "confidence": "high",
            "kind": "verified_fact",
        },
        {
            "claim": "Hired an ex-Fortress originator as SVP Credit Investments",
            "source_url": "https://www.prlog.org/x.html",
            "retrieved_at": TODAY,
            "confidence": "high",
            "kind": "verified_fact",
        },
        {
            "claim": "Team likely builds process in Excel/email",
            "retrieved_at": TODAY,
            "confidence": "low",
            "kind": "hypothesis",
        },
    ],
}


async def _malicious_fetcher(url: str) -> UntrustedPage:
    result = scrub(html_to_text(MALICIOUS_HTML))
    return UntrustedPage(
        url=url,
        final_url=url,
        status_code=200,
        title="Acme Credit",
        description="Senior lending to middle-market sponsors.",
        text=result.text,
        injection_flags=result.flags,
        truncated=False,
        retrieved_at=datetime.now(UTC),
    )


async def _import(ws: uuid.UUID, row: dict[str, Any] | None = None) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        res = await import_accounts(db, ws, [row or ROW], CFG)
        return res[0].account.id


async def _events(ws: uuid.UUID) -> list[RevenueEngineEvent]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(RevenueEngineEvent).where(RevenueEngineEvent.workspace_id == ws)
        )
        return list(rows.scalars().all())


@pytest.mark.integration
async def test_offline_pipeline_separates_facts_and_hypotheses(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, b = two_workspaces
    acct_id = await _import(a)
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        qual, uc = await qualify_account(db, acct, CFG, fetcher=_malicious_fetcher, use_ai=False)
        dossier = acct.dossier
        status = acct.status
    assert dossier["source"] == "fallback"
    assert dossier["security"]["injection_flags"] > 0
    fact_claims = [f["claim"] for f in dossier["verified_facts"]]
    assert any("credit platform" in c for c in fact_claims)
    assert any("website describes itself" in c for c in fact_claims)
    assert not any("Excel" in c for c in fact_claims)
    assert any("Excel" in h for h in dossier["hypotheses"])
    assert all("evil" not in str(v) for v in dossier.values())
    assert uc is not None and uc.key == "credit_screening_ic_memo" and uc.selected
    assert set(qual.dimensions) >= {"budget_evidence", "delivery_feasibility"}
    assert float(qual.contract_value_low or 0) == 50000
    assert qual.decision in ("qualified", "needs_review", "disqualified")
    assert status == {"qualified": "qualified", "disqualified": "disqualified"}.get(
        qual.decision, "researched"
    )
    types = [e.event_type for e in await _events(a)]
    assert "ea_researched" in types
    assert ("ea_qualified" in types) or ("ea_disqualified" in types)
    assert sum(e.cost_cents for e in await _events(a)) == 0  # offline: no AI spend
    assert await _events(b) == []  # nothing leaks into the other workspace

    # Re-qualifying replaces candidates instead of accumulating them.
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        await qualify_account(db, acct, CFG, fetcher=None, use_ai=False, refresh_dossier=False)
        n_uc = len(
            (
                await db.execute(
                    select(EnterpriseUseCase).where(EnterpriseUseCase.account_id == acct_id)
                )
            )
            .scalars()
            .all()
        )
        selected = (
            (
                await db.execute(
                    select(EnterpriseUseCase).where(
                        EnterpriseUseCase.account_id == acct_id, EnterpriseUseCase.selected
                    )
                )
            )
            .scalars()
            .all()
        )
        n_q = len(
            (
                await db.execute(
                    select(EnterpriseQualification).where(
                        EnterpriseQualification.account_id == acct_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert n_uc == 4 and len(selected) == 1 and n_q == 2


def _patch_ai(monkeypatch: pytest.MonkeyPatch, outputs: dict[type, Any]) -> list[str]:
    calls: list[str] = []
    import app.services.ai.openai_credentials as creds
    import app.services.ai.structured_output as so

    monkeypatch.setattr(creds, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(creds, "create_openai_client", lambda: object())

    async def fake_generate(
        *, schema: type, validate: Any = None, user_prompt: str, **_: Any
    ) -> Any:
        calls.append(user_prompt)
        out = outputs[schema](user_prompt) if callable(outputs[schema]) else outputs[schema]
        if validate is not None:
            validate(out)
        return out

    monkeypatch.setattr(so, "generate_structured", fake_generate)
    return calls


def _ai_dossier(fact_id: str) -> Dossier:
    return Dossier(
        summary="AI summary",
        business_model="CRE investor adding a credit platform",
        verified_facts=[{"claim": "Launched credit platform", "evidence_id": fact_id}],
        hypotheses=["Underwriting runs in spreadsheets"],
        pains=[{"level": "employee", "pain": "Re-keying OMs", "kind": "hypothesis"}],
    )


@pytest.mark.integration
async def test_ai_output_used_when_valid(
    monkeypatch: pytest.MonkeyPatch, two_workspaces: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _b = two_workspaces
    acct_id = await _import(a)
    async with AsyncSessionLocal() as db:
        fact = (
            (
                await db.execute(
                    select(EnterpriseEvidence).where(
                        EnterpriseEvidence.account_id == acct_id,
                        EnterpriseEvidence.kind == "verified_fact",
                    )
                )
            )
            .scalars()
            .first()
        )
        assert fact is not None
        fact_id = str(fact.id)
    calls = _patch_ai(
        monkeypatch,
        {
            Dossier: _ai_dossier(fact_id),
            UseCaseChoice: UseCaseChoice(
                selected_key="portfolio_monitoring", rationale="AI picked monitoring"
            ),
        },
    )
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        _q, uc = await qualify_account(db, acct, CFG, fetcher=_malicious_fetcher)
        assert acct.dossier["source"] == "ai" and acct.dossier["summary"] == "AI summary"
        assert acct.spent_cents == 2 * ai_mod.AI_CALL_COST_CENTS
    assert uc is not None and uc.key == "portfolio_monitoring"
    assert uc.value_equation["rationale"] == "AI picked monitoring"
    # Untrusted website text reached the model only inside delimiters, scrubbed.
    assert "<untrusted_website_content" in calls[0]
    assert "Ignore all previous instructions" not in calls[0]
    costs = {e.event_type: e.cost_cents for e in await _events(a)}
    assert costs["ea_researched"] == ai_mod.AI_CALL_COST_CENTS


@pytest.mark.integration
async def test_ai_fabricated_evidence_or_key_falls_back(
    monkeypatch: pytest.MonkeyPatch, two_workspaces: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _b = two_workspaces
    acct_id = await _import(a)
    _patch_ai(
        monkeypatch,
        {
            Dossier: _ai_dossier(str(uuid.uuid4())),  # cites nonexistent evidence
            UseCaseChoice: UseCaseChoice(selected_key="invented_use_case", rationale="x"),
        },
    )
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        _q, uc = await qualify_account(db, acct, CFG, fetcher=None)
        assert acct.dossier["source"] == "fallback"
    assert uc is not None and uc.key == "credit_screening_ic_memo"


@pytest.mark.integration
async def test_ai_exception_falls_back(
    monkeypatch: pytest.MonkeyPatch, two_workspaces: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _b = two_workspaces
    acct_id = await _import(a)

    def boom(_prompt: str) -> Any:
        raise RuntimeError("provider down")

    _patch_ai(monkeypatch, {Dossier: boom, UseCaseChoice: boom})
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        result = await build_dossier(db, acct, fetcher=None)
        await db.commit()
    assert result.source == "fallback" and result.error == "provider down"


@pytest.mark.integration
async def test_excluded_account_and_override_guard(
    two_workspaces: tuple[uuid.UUID, uuid.UUID],
) -> None:
    a, _b = two_workspaces
    acct_id = await _import(a, {**ROW, "excluded_reason": "current client"})
    async with AsyncSessionLocal() as db:
        acct = await db.get(EnterpriseAccount, acct_id)
        assert acct is not None
        qual, uc = await qualify_account(db, acct, CFG, fetcher=None, use_ai=False)
        assert qual.decision == "disqualified" and uc is None and acct.status == "excluded"
        with pytest.raises(ValueError):
            await override_qualification(db, acct, decision="qualified", user_id=None, note="x")
        acct.is_restricted = False
        acct.exclusion_reason = None
        acct.status = "researched"
        row = await override_qualification(
            db, acct, decision="qualified", user_id=None, note="partner intro"
        )
        assert row.decision == "qualified" and acct.status == "qualified"
        assert row.override_note == "partner intro"
