"""Shared fixtures/builders for stage 2+3 (research + outreach) tests."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete

from app.core.encryption import hash_value
from app.db.session import AsyncSessionLocal
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.models.workspace import Workspace
from app.services.lead_discovery.providers.apollo import person_to_raw_lead
from app.services.revenue_engine.config import RevenueEngineSettings, dump_settings
from app.services.revenue_engine.icp import INVESTMENT_FUND_MANAGERS_KEY, preset
from app.services.revenue_engine.prospecting import _apollo_provenance
from tests.services.revenue_engine.fakes import apollo_person


class FakeEmailProvider:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    async def send_email(
        self, params: dict[str, Any], *, idempotency_key: uuid.UUID | None = None
    ) -> dict[str, Any] | None:
        self.sent.append({**params, "idempotency_key": idempotency_key})
        return None if self.fail else {"id": f"re_{len(self.sent)}"}


def engine_settings(**kw: Any) -> RevenueEngineSettings:
    base: dict[str, Any] = {
        "enabled": True,
        "physical_address": "1 Main St, New York, NY 10001",
        "company_name": "Tribunal Capital Partners",
        "sender": {
            "from_email": "alex@tribunal.test",
            "from_name": "Alex",
            "reply_to": "replies@tribunal.test",
        },
    }
    base.update(kw)
    return RevenueEngineSettings.model_validate(base)


async def make_workspace(engine: RevenueEngineSettings | None = None) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        ws = Workspace(id=uuid.uuid4(), name="RE3", slug=f"re3-{uuid.uuid4().hex[:8]}")
        ws.settings = dump_settings({}, engine or engine_settings())
        db.add(ws)
        await db.commit()
        return ws.id


async def drop_workspace(ws_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Workspace).where(Workspace.id == ws_id))
        await db.commit()


async def workspace_ctx(engine: RevenueEngineSettings | None = None) -> AsyncIterator[uuid.UUID]:
    ws_id = await make_workspace(engine)
    try:
        yield ws_id
    finally:
        await drop_workspace(ws_id)


def make_icp(db: Any, ws_id: uuid.UUID, **kw: Any) -> IdealCustomerProfile:
    d = preset(INVESTMENT_FUND_MANAGERS_KEY)
    icp = IdealCustomerProfile(
        workspace_id=ws_id,
        name=d["name"],
        apollo_filters=d["apollo_filters"],
        scoring_weights=d["scoring_weights"],
        min_fit_score=kw.pop("min_fit_score", 50),
        value_proposition=kw.pop(
            "value_proposition", "We source vetted co-investment deals for lean fund teams."
        ),
        **kw,
    )
    db.add(icp)
    return icp


def make_prospect(
    db: Any,
    ws_id: uuid.UUID,
    icp: IdealCustomerProfile,
    idx: int,
    *,
    fit: int = 80,
    status: ProspectStatus = ProspectStatus.ENRICHED,
    research: dict[str, Any] | None = None,
    person_overrides: dict[str, Any] | None = None,
    email: str | None = "default",
) -> LeadProspect:
    person = apollo_person(idx)
    for key, value in (person_overrides or {}).items():
        if key == "organization":
            person["organization"].update(value)
        else:
            person[key] = value
    lead = person_to_raw_lead(person)
    addr = person["email"] if email == "default" else email
    prospect = LeadProspect(
        workspace_id=ws_id,
        icp_id=icp.id,
        identity_kind=ProspectIdentityKind.EMAIL,
        first_name=person["first_name"],
        last_name=person["last_name"],
        full_name=person["name"],
        title=person["title"],
        email=addr,
        email_hash=hash_value(addr) if addr else None,
        company_name=person["organization"]["name"],
        source_type="apollo",
        source_external_id=person["id"],
        provenance={"source": "apollo", "apollo": _apollo_provenance(person, lead, ["title"])},
        fit_score=fit,
        lead_score=fit,
        status=status,
        research=research or {},
        researched_at=datetime.now(UTC) if research else None,
    )
    db.add(prospect)
    return prospect


RESEARCH = {
    "summary": "First1 Last1 is Portfolio Manager at Fund 1 Capital.",
    "business_needs": ["Deploying freshly raised capital efficiently"],
    "buying_signals": [{"type": "funding", "detail": "Raised Series B", "strength": 80}],
    "personalization_angles": [
        "Reference: Fund 1 Capital's recent Series B raise",
        "Their focus on hedge fund, alternative investments",
    ],
    "pain_hypotheses": ["Partner time goes to manual sourcing"],
    "recommended_offer_angle": "Vetted co-investment deal flow for lean teams",
    "talking_points": ["Deal flow"],
    "risk_flags": [],
    "confidence": 70,
    "model": "heuristic",
    "generated_at": "2026-10-25T00:00:00+00:00",
}
