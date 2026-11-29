"""Sourced account dossier: verified facts vs industry assumptions vs hypotheses.

Inputs are the account's stored evidence plus (optionally) one untrusted
website fetch. Website text is scrubbed (``untrusted``), stored only as a
low-confidence evidence row ("the website states ..."), and handed to the
model inside ``<untrusted_website_content>`` delimiters. Model output is
schema-validated and every ``verified_facts`` entry must cite an existing
``verified_fact`` evidence id — otherwise the deterministic dossier is used.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    AccountStatus,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseStakeholder,
    EvidenceKind,
)
from app.services.revenue_engine.enterprise.ai import AIResult, generate_or_fallback
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.playbooks import SEGMENT_CONTEXT
from app.services.revenue_engine.enterprise.untrusted import (
    UntrustedPage,
    fetch_untrusted_page,
    wrap_for_prompt,
)

PageFetcher = Callable[[str], Awaitable[UntrustedPage]]
_EXEC_RELATIONSHIPS = ("Executive Officer", "Director", "Promoter")


class SourcedFact(BaseModel):
    claim: str = Field(max_length=600)
    evidence_id: str


class PainPoint(BaseModel):
    level: Literal["employee", "manager", "executive"]
    pain: str = Field(max_length=400)
    kind: Literal["industry_assumption", "hypothesis"]


class Leader(BaseModel):
    name: str = Field(max_length=200)
    role: str = Field(max_length=200)
    source_url: str | None = None


class Dossier(BaseModel):
    summary: str = Field(max_length=1200)
    business_model: str = Field(max_length=800)
    revenue_drivers: list[str] = Field(default_factory=list, max_length=8)
    operational_workflows: list[str] = Field(default_factory=list, max_length=10)
    industry_constraints: list[str] = Field(default_factory=list, max_length=8)
    technology_signals: list[str] = Field(default_factory=list, max_length=8)
    verified_facts: list[SourcedFact] = Field(default_factory=list, max_length=30)
    industry_assumptions: list[str] = Field(default_factory=list, max_length=15)
    hypotheses: list[str] = Field(default_factory=list, max_length=15)
    pains: list[PainPoint] = Field(default_factory=list, max_length=12)
    leadership: list[Leader] = Field(default_factory=list, max_length=15)
    open_questions: list[str] = Field(default_factory=list, max_length=12)


async def load_evidence(db: AsyncSession, account: EnterpriseAccount) -> list[EnterpriseEvidence]:
    rows = await db.execute(
        select(EnterpriseEvidence)
        .where(
            EnterpriseEvidence.account_id == account.id,
            EnterpriseEvidence.workspace_id == account.workspace_id,
        )
        .order_by(EnterpriseEvidence.created_at)
    )
    return list(rows.scalars().all())


def _leaders(account: EnterpriseAccount) -> list[Leader]:
    out: list[Leader] = []
    refs = account.source_refs or []
    form_d_url = next((r.get("url") for r in refs if r.get("type") == "form_d"), None)
    for person in (account.profile or {}).get("form_d_related_persons") or []:
        rels = person.get("relationships") or []
        out.append(
            Leader(
                name=str(person.get("name"))[:200],
                role=", ".join(rels)[:200] or "Related person (Form D)",
                source_url=form_d_url,
            )
        )
    return out[:15]


def fallback_dossier(account: EnterpriseAccount, evidence: list[EnterpriseEvidence]) -> Dossier:
    ctx = SEGMENT_CONTEXT.get(account.segment, SEGMENT_CONTEXT["other"])
    facts = [
        SourcedFact(claim=e.claim[:600], evidence_id=str(e.id))
        for e in evidence
        if e.kind == EvidenceKind.VERIFIED_FACT.value
    ][:30]
    hypotheses = [e.claim[:400] for e in evidence if e.kind == EvidenceKind.HYPOTHESIS.value][:15]
    assumptions = [
        e.claim[:400] for e in evidence if e.kind == EvidenceKind.INDUSTRY_ASSUMPTION.value
    ]
    assumptions += [
        f"Typical {account.segment.replace('_', ' ')} business model: {ctx['business_model']}"
    ]
    tech = [e.claim[:300] for e in evidence if e.category == "technology"][:8]
    pains = [
        PainPoint(
            level="employee",
            pain=f"Manual effort in: {ctx['workflows'][0].lower()}",
            kind="industry_assumption",
        ),
        PainPoint(
            level="manager",
            pain=f"Limited visibility and consistency across {ctx['workflows'][1].lower()}",
            kind="industry_assumption",
        ),
        PainPoint(
            level="executive",
            pain="Deal throughput and reporting quality constrained by team size",
            kind="hypothesis",
        ),
    ]
    summary = (
        f"{account.name} ({account.segment.replace('_', ' ')}). "
        f"{len(facts)} sourced facts, {len(hypotheses)} hypotheses on file. "
        "Internal systems, metrics and budget are unknown until discovery."
    )
    return Dossier(
        summary=summary[:1200],
        business_model=ctx["business_model"],
        revenue_drivers=list(ctx["revenue_drivers"]),
        operational_workflows=list(ctx["workflows"]),
        industry_constraints=list(ctx["constraints"]),
        technology_signals=tech or ["No public technology signals found"],
        verified_facts=facts,
        industry_assumptions=assumptions[:15],
        hypotheses=hypotheses,
        pains=pains,
        leadership=_leaders(account),
        open_questions=[
            "Which systems hold deal and portfolio data today?",
            "Who owns the workflow and who signs off on new tooling?",
            "Is there budget this year for workflow software or services?",
            "What security/procurement review applies to a pilot?",
        ],
    )


def make_validator(evidence: list[EnterpriseEvidence]) -> Callable[[Dossier], None]:
    fact_ids = {str(e.id) for e in evidence if e.kind == EvidenceKind.VERIFIED_FACT.value}

    def check(d: Dossier) -> None:
        bad = [f.evidence_id for f in d.verified_facts if f.evidence_id not in fact_ids]
        if bad:
            raise ValueError(
                f"verified_facts cite unknown or non-fact evidence ids {bad[:3]}; "
                "move unsupported claims to hypotheses"
            )

    return check


async def _website_evidence(
    db: AsyncSession, account: EnterpriseAccount, fetcher: PageFetcher | None
) -> tuple[UntrustedPage | None, dict[str, Any]]:
    url = account.website_url or (f"https://{account.domain}" if account.domain else None)
    if not url or fetcher is None:
        return None, {"website": "not_fetched"}
    try:
        page = await fetcher(url)
    except Exception as exc:  # noqa: BLE001 - website is optional
        return None, {"website": "fetch_failed", "error": str(exc)[:200]}
    statement = page.description or page.title
    if statement:
        db.add(
            EnterpriseEvidence(
                workspace_id=account.workspace_id,
                account_id=account.id,
                kind=EvidenceKind.VERIFIED_FACT.value,
                category="business_model",
                claim=f"Company website describes itself as: {statement[:300]}",
                source_url=page.final_url,
                retrieved_at=page.retrieved_at,
                confidence=0.6,
            )
        )
        await db.flush()
    return page, {
        "website": "fetched",
        "url": page.final_url,
        "injection_flags": len(page.injection_flags),
        "injection_samples": [f["patterns"] for f in page.injection_flags[:5]],
        "truncated": page.truncated,
    }


async def sync_stakeholders(db: AsyncSession, account: EnterpriseAccount, dossier: Dossier) -> int:
    existing = set(
        (
            await db.execute(
                select(EnterpriseStakeholder.name).where(
                    EnterpriseStakeholder.account_id == account.id
                )
            )
        )
        .scalars()
        .all()
    )
    added = 0
    for leader in dossier.leadership:
        if leader.name in existing:
            continue
        is_exec = any(r in leader.role for r in _EXEC_RELATIONSHIPS)
        db.add(
            EnterpriseStakeholder(
                workspace_id=account.workspace_id,
                account_id=account.id,
                name=leader.name,
                title=leader.role,
                role="executive" if is_exec else "unknown",
                source_url=leader.source_url,
                confidence=0.8 if leader.source_url else 0.4,
                likely_objections=["Unproven vendor", "Data security for a pilot"],
            )
        )
        existing.add(leader.name)
        added += 1
    return added


async def build_dossier(
    db: AsyncSession,
    account: EnterpriseAccount,
    *,
    fetcher: PageFetcher | None = fetch_untrusted_page,
    use_ai: bool = True,
) -> AIResult[Dossier]:
    """Fetch website (untrusted), build + store the dossier. Flushes; caller commits."""
    page, web_meta = await _website_evidence(db, account, fetcher)
    evidence = await load_evidence(db, account)
    facts_json = {
        "account": {"name": account.name, "segment": account.segment, "domain": account.domain},
        "public_profile": {
            k: v
            for k, v in (account.profile or {}).items()
            if k not in ("pilot", "identifier_conflicts")
        },
        "evidence": [
            {
                "id": str(e.id),
                "kind": e.kind,
                "category": e.category,
                "claim": e.claim,
                "source_url": e.source_url,
            }
            for e in evidence
        ],
    }
    prompt = (
        "Build the account dossier. Facts JSON:\n" + json.dumps(facts_json, default=str)[:20000]
    )
    if page is not None and page.text:
        prompt += "\n\n" + wrap_for_prompt(page.text[:6000], source_url=page.final_url)
    result = await generate_or_fallback(
        schema=Dossier,
        task="Account dossier. verified_facts must cite evidence ids of kind verified_fact.",
        user_prompt=prompt,
        fallback=lambda: fallback_dossier(account, evidence),
        validate=make_validator(evidence),
        use_ai=use_ai,
    )
    dossier = result.output
    if not dossier.leadership:
        dossier.leadership = _leaders(account)
    now = datetime.now(UTC)
    account.dossier = {
        **dossier.model_dump(mode="json"),
        "source": result.source,
        "generated_at": now.isoformat(),
        "evidence_count": len(evidence),
        "security": web_meta,
    }
    account.dossier_generated_at = now
    account.dossier_model = result.model or "deterministic"
    account.spent_cents = (account.spent_cents or 0) + result.cost_cents
    if account.status == AccountStatus.DISCOVERED.value:
        account.status = AccountStatus.RESEARCHED.value
    await sync_stakeholders(db, account, dossier)
    record(
        db,
        workspace_id=account.workspace_id,
        event=EAEvent.RESEARCHED,
        account_id=account.id,
        cost_cents=result.cost_cents,
        payload={"source": result.source, "injection_flags": web_meta.get("injection_flags", 0)},
    )
    await db.flush()
    return result


def dossier_evidence_ids(account: EnterpriseAccount) -> set[uuid.UUID]:
    return {
        uuid.UUID(f["evidence_id"])
        for f in (account.dossier or {}).get("verified_facts", [])
        if f.get("evidence_id")
    }
