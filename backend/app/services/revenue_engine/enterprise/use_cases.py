"""Opportunity candidates + narrow use-case selection (Hormozi value equation).

Candidates come from segment playbook templates; values are *computed* from
explicit assumption ranges (never from model output). Ranking:

    value_score = dream_outcome x likelihood / (time_to_value_weeks x effort)

where ``likelihood`` = template feasibility x evidence fit (keyword matches in
the account's sourced evidence). The AI step may only choose among candidate
keys and explain why; unknown keys fail validation -> deterministic pick.
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enterprise_acquisition import (
    DemoCommission,
    EnterpriseAccount,
    EnterpriseEvidence,
    EnterpriseUseCase,
)
from app.services.revenue_engine.enterprise.ai import AIResult, generate_or_fallback
from app.services.revenue_engine.enterprise.playbooks import (
    USE_CASE_TEMPLATES,
    template_assumptions,
    template_value_range,
)


class UseCaseChoice(BaseModel):
    selected_key: str = Field(max_length=80)
    rationale: str = Field(max_length=800)
    unknowns: list[str] = Field(default_factory=list, max_length=8)


def evidence_fit(
    template: dict[str, object], evidence: list[EnterpriseEvidence], segment: str
) -> float:
    blob = " ".join(e.claim.lower() for e in evidence)
    keywords = template["keywords"]
    assert isinstance(keywords, tuple)
    hits = sum(1 for k in keywords if k in blob)
    in_segment = segment in template["segments"]  # type: ignore[operator]
    return min(1.0, (0.5 if in_segment else 0.25) + 0.1 * hits)


def build_candidates(
    account: EnterpriseAccount, evidence: list[EnterpriseEvidence]
) -> list[EnterpriseUseCase]:
    out: list[EnterpriseUseCase] = []
    for tpl in USE_CASE_TEMPLATES:
        fit = evidence_fit(tpl, evidence, account.segment)
        likelihood = round(float(tpl["feasibility"]) * fit, 3)
        dream, weeks, effort = tpl["dream_outcome"], tpl["time_weeks"], tpl["effort"]
        score = round(dream * likelihood / (weeks * effort), 4)
        low, high = template_value_range(tpl)
        out.append(
            EnterpriseUseCase(
                workspace_id=account.workspace_id,
                account_id=account.id,
                key=tpl["key"],
                title=tpl["title"],
                problem=tpl["problem"],
                workflows=list(tpl["workflows"]),
                personas=list(tpl["personas"]),
                annual_value_low=low,
                annual_value_high=high,
                assumptions=template_assumptions(tpl),
                value_equation={
                    "dream_outcome": dream,
                    "likelihood": likelihood,
                    "time_delay_weeks": weeks,
                    "effort": effort,
                    "evidence_fit": fit,
                    "score": score,
                },
                unknowns=[
                    "Actual hours spent on this workflow today",
                    "Systems of record and integration constraints",
                    "Whether the buyer has budget this fiscal year",
                ],
                feasibility=float(tpl["feasibility"]),
                score=score,
                selected=False,
            )
        )
    out.sort(key=lambda u: u.score, reverse=True)
    return out


async def select_use_case(
    db: AsyncSession,
    account: EnterpriseAccount,
    evidence: list[EnterpriseEvidence],
    *,
    use_ai: bool = True,
) -> tuple[EnterpriseUseCase, AIResult[UseCaseChoice]]:
    """Replace the account's candidates and mark one selected. Flushes."""
    candidates = build_candidates(account, evidence)
    keys = {c.key for c in candidates}
    best = candidates[0]

    def fallback() -> UseCaseChoice:
        return UseCaseChoice(
            selected_key=best.key,
            rationale=(
                f"Highest value-equation score ({best.score}) for a "
                f"{account.segment.replace('_', ' ')} firm given the sourced evidence."
            ),
            unknowns=list(best.unknowns),
        )

    def validate(choice: UseCaseChoice) -> None:
        if choice.selected_key not in keys:
            raise ValueError(f"selected_key must be one of {sorted(keys)}")

    summary = [
        {"key": c.key, "title": c.title, "problem": c.problem, "value_equation": c.value_equation}
        for c in candidates
    ]
    result = await generate_or_fallback(
        schema=UseCaseChoice,
        task=(
            "Choose ONE narrow, defensible demo use case from the candidate keys. Do not "
            "invent numbers; explain the choice from the evidence."
        ),
        user_prompt=f"Account dossier: {account.dossier}\nCandidates: {summary}",
        fallback=fallback,
        validate=validate,
        use_ai=use_ai,
    )
    # Keep candidates a commission already references (history); replace the rest.
    referenced = select(DemoCommission.use_case_id).where(DemoCommission.use_case_id.is_not(None))
    await db.execute(
        delete(EnterpriseUseCase).where(
            EnterpriseUseCase.account_id == account.id, EnterpriseUseCase.id.not_in(referenced)
        )
    )
    await db.execute(
        update(EnterpriseUseCase)
        .where(EnterpriseUseCase.account_id == account.id)
        .values(selected=False)
    )
    chosen = next(c for c in candidates if c.key == result.output.selected_key)
    chosen.selected = True
    chosen.value_equation = {**chosen.value_equation, "rationale": result.output.rationale}
    chosen.unknowns = list(dict.fromkeys([*chosen.unknowns, *result.output.unknowns]))[:10]
    db.add_all(candidates)
    await db.flush()
    return chosen, result
