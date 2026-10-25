"""Stage 1 — Apollo prospecting for one ICP.

Flow per run (credit-aware, idempotent):

1. Work out today's budget: ICP ``daily_prospect_cap`` minus prospects already
   sourced today, capped by the workspace ``daily_enrich_credit_cap``.
2. Page through Apollo people search (free) from the ICP's cursor.
3. Drop people we already hold (Apollo id or person dedupe key) *before*
   enriching, so credits are never spent twice on the same person.
4. Pre-score on search data and skip clear misfits (saves credits).
5. Enrich survivors via ``bulk_match`` (10 per call), map to ``RawLead``,
   re-score with full data, and upsert ``LeadProspect`` rows (merging into a
   prospect another source already found).
6. Suppressed emails land as ``SUPPRESSED``; every new prospect gets
   ``sourced`` + ``enriched`` funnel events with credit cost attached.

Flushes, never commits — callers own the transaction.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.ideal_customer_profile import IdealCustomerProfile
from app.models.lead_prospect import (
    EnrichmentProvider,
    EnrichmentResultStatus,
    LeadEnrichmentResult,
    LeadProspect,
    ProspectIdentityKind,
    ProspectStatus,
)
from app.models.revenue_engine_event import RevenueEventType
from app.services.lead_discovery.providers.apollo import (
    SOURCE_TYPE,
    person_dedupe_key,
    person_to_raw_lead,
)
from app.services.lead_discovery.types import RawLead
from app.services.revenue_engine.apollo_client import BULK_MATCH_MAX, ApolloClient
from app.services.revenue_engine.config import RevenueEngineSettings
from app.services.revenue_engine.events import count_events_since, record_event
from app.services.revenue_engine.icp import score_person
from app.services.revenue_engine.suppression import is_email_suppressed

logger = structlog.get_logger()

MAX_SEARCH_PAGES_PER_RUN = 3
SEARCH_PAGE_SIZE = 50
# Skip enrichment when the search-only score is this far below the bar.
PRESCORE_MARGIN = 25


@dataclass(slots=True)
class ProspectingOutcome:
    icp_id: str
    searched: int = 0
    already_known: int = 0
    skipped_low_fit: int = 0
    enriched: int = 0
    created: int = 0
    merged: int = 0
    suppressed: int = 0
    credits_used: int = 0
    exhausted: bool = False
    budget: int = 0
    warnings: list[str] = field(default_factory=list)


def _day_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def _known_apollo_ids(db: AsyncSession, workspace_id: Any, apollo_ids: list[str]) -> set[str]:
    """Apollo person ids already held — as apollo rows or merged into others."""
    if not apollo_ids:
        return set()
    merged_id = LeadProspect.provenance["apollo"]["person_id"].astext
    rows = await db.execute(
        select(LeadProspect.source_type, LeadProspect.source_external_id, merged_id).where(
            LeadProspect.workspace_id == workspace_id,
            or_(
                and_(
                    LeadProspect.source_type == SOURCE_TYPE,
                    LeadProspect.source_external_id.in_(apollo_ids),
                ),
                merged_id.in_(apollo_ids),
            ),
        )
    )
    known: set[str] = set()
    for source_type, external_id, provenance_id in rows.all():
        if source_type == SOURCE_TYPE and external_id:
            known.add(external_id)
        if provenance_id:
            known.add(provenance_id)
    return known


async def _find_existing(db: AsyncSession, workspace_id: Any, lead: RawLead) -> LeadProspect | None:
    key = person_dedupe_key(lead)
    clauses = []
    if key:
        clauses.append(LeadProspect.dedupe_key == key)
    if lead.email:
        clauses.append(LeadProspect.email_hash == hash_value(lead.email))
    if not clauses:
        return None
    rows = await db.execute(
        select(LeadProspect)
        .where(LeadProspect.workspace_id == workspace_id, or_(*clauses))
        .limit(1)
    )
    return rows.scalar_one_or_none()


def _apollo_provenance(
    person: dict[str, Any], lead: RawLead, fit_reasons: list[str]
) -> dict[str, Any]:
    raw_org = person.get("organization")
    org: dict[str, Any] = raw_org if isinstance(raw_org, dict) else {}
    raw_history = person.get("employment_history")
    history: list[Any] = raw_history if isinstance(raw_history, list) else []
    return {
        "person_id": lead.source_external_id,
        "email_status": lead.source_metadata.get("email_status"),
        "seniority": lead.source_metadata.get("seniority"),
        "departments": lead.source_metadata.get("departments"),
        "headline": lead.source_metadata.get("headline"),
        "organization_phone": lead.source_metadata.get("organization_phone"),
        "fit_reasons": fit_reasons,
        "organization": {
            k: org.get(k)
            for k in (
                "id",
                "name",
                "website_url",
                "primary_domain",
                "industry",
                "keywords",
                "estimated_num_employees",
                "short_description",
                "founded_year",
                "annual_revenue",
                "latest_funding_stage",
                "latest_funding_round_date",
                "total_funding",
                "linkedin_url",
                "city",
                "state",
                "country",
            )
            if org.get(k) not in (None, "", [])
        },
        "employment_history": [
            {
                k: h.get(k)
                for k in ("title", "organization_name", "start_date", "end_date", "current")
            }
            for h in history[:5]
            if isinstance(h, dict)
        ],
    }


async def _collect_candidates(
    db: AsyncSession,
    icp: IdealCustomerProfile,
    client: ApolloClient,
    cursor: dict[str, Any],
    budget: int,
    outcome: ProspectingOutcome,
    now: datetime,
) -> list[dict[str, Any]]:
    """Page Apollo search from the cursor; drop known people and clear misfits."""
    candidates: list[dict[str, Any]] = []
    page = int(cursor.get("page") or 1)
    for _ in range(MAX_SEARCH_PAGES_PER_RUN):
        result = await client.search_people(
            icp.apollo_filters, page=page, per_page=SEARCH_PAGE_SIZE
        )
        outcome.searched += len(result.people)
        ids = [str(p["id"]) for p in result.people if p.get("id")]
        known = await _known_apollo_ids(db, icp.workspace_id, ids)
        for person in result.people:
            pid = str(person.get("id") or "")
            if not pid or pid in known:
                outcome.already_known += 1
                continue
            prescore = score_person(person, icp.scoring_weights, now=now).score
            if prescore < icp.min_fit_score - PRESCORE_MARGIN:
                outcome.skipped_low_fit += 1
                continue
            candidates.append(person)
            if len(candidates) >= budget:
                break
        cursor["total_entries"] = result.total_entries
        if len(candidates) >= budget:
            # Re-read this page next run: we may have stopped mid-page.
            break
        if result.exhausted:
            cursor["exhausted"] = True
            break
        page += 1
    cursor["page"] = page
    icp.search_cursor = cursor
    outcome.exhausted = bool(cursor.get("exhausted"))
    return candidates


async def run_icp_prospecting(
    db: AsyncSession,
    icp: IdealCustomerProfile,
    client: ApolloClient,
    engine: RevenueEngineSettings,
    *,
    now: datetime | None = None,
) -> ProspectingOutcome:
    """Source, dedupe, enrich and score new Apollo prospects for ``icp``."""
    now = now or datetime.now(UTC)
    log = logger.bind(component="apollo_prospecting", icp_id=str(icp.id))
    outcome = ProspectingOutcome(icp_id=str(icp.id))
    day_start = _day_start(now)

    sourced_today = await count_events_since(
        db,
        workspace_id=icp.workspace_id,
        event_type=RevenueEventType.SOURCED,
        since=day_start,
        icp_id=icp.id,
    )
    enriched_today = await count_events_since(
        db,
        workspace_id=icp.workspace_id,
        event_type=RevenueEventType.ENRICHED,
        since=day_start,
    )
    budget = min(
        icp.daily_prospect_cap - sourced_today,
        engine.daily_enrich_credit_cap - enriched_today,
    )
    outcome.budget = max(budget, 0)
    cursor = dict(icp.search_cursor or {})
    if budget <= 0 or cursor.get("exhausted"):
        outcome.exhausted = bool(cursor.get("exhausted"))
        icp.last_run_at = now
        return outcome

    # 1-4: search pages, drop known people, pre-score.
    candidates = await _collect_candidates(db, icp, client, cursor, budget, outcome, now)

    # 5: enrich + persist.
    for start in range(0, len(candidates), BULK_MATCH_MAX):
        chunk = candidates[start : start + BULK_MATCH_MAX]
        started = time.monotonic()
        match = await client.bulk_enrich_people([{"id": p["id"]} for p in chunk])
        duration_ms = int((time.monotonic() - started) * 1000)
        outcome.credits_used += match.credits_consumed
        per_person_cost = engine.apollo_credit_cost_cents
        by_id = {str(m.get("id")): m for m in match.matches if m.get("id")}
        for searched in chunk:
            person = by_id.get(str(searched["id"])) or searched
            enriched = person is not searched
            await _persist_person(
                db,
                icp,
                person,
                enriched=enriched,
                cost_cents=per_person_cost if enriched else 0,
                duration_ms=duration_ms,
                outcome=outcome,
                now=now,
            )

    icp.last_run_at = now
    await db.flush()
    log.info(
        "apollo_prospecting_complete",
        searched=outcome.searched,
        created=outcome.created,
        merged=outcome.merged,
        credits=outcome.credits_used,
        exhausted=outcome.exhausted,
    )
    return outcome


async def _persist_person(
    db: AsyncSession,
    icp: IdealCustomerProfile,
    person: dict[str, Any],
    *,
    enriched: bool,
    cost_cents: int,
    duration_ms: int,
    outcome: ProspectingOutcome,
    now: datetime,
) -> None:
    lead = person_to_raw_lead(person)
    fit = score_person(person, icp.scoring_weights, now=now)
    provenance = _apollo_provenance(person, lead, fit.reasons)
    if enriched:
        outcome.enriched += 1

    existing = await _find_existing(db, icp.workspace_id, lead)
    if existing is not None:
        merged = dict(existing.provenance or {})
        merged["apollo"] = provenance
        existing.provenance = merged
        existing.icp_id = existing.icp_id or icp.id
        existing.mission_id = existing.mission_id or icp.mission_id
        existing.title = existing.title or lead.title
        existing.linkedin_url = existing.linkedin_url or lead.linkedin_url
        if lead.email and not existing.email_hash:
            existing.email = lead.email
            existing.email_hash = hash_value(lead.email)
        existing.fit_score = max(existing.fit_score or 0, fit.score)
        existing.lead_score = max(existing.lead_score or 0, fit.score)
        prospect = existing
        outcome.merged += 1
    else:
        status = ProspectStatus.ENRICHED if (enriched and lead.email) else ProspectStatus.NEW
        prospect = LeadProspect(
            workspace_id=icp.workspace_id,
            mission_id=icp.mission_id,
            icp_id=icp.id,
            identity_kind=(
                ProspectIdentityKind.EMAIL if lead.email else ProspectIdentityKind.OWNER_NAME
            ),
            first_name=lead.first_name,
            last_name=lead.last_name,
            full_name=lead.full_name,
            title=lead.title,
            email=lead.email,
            email_hash=hash_value(lead.email) if lead.email else None,
            company_name=lead.name if lead.name != lead.full_name else None,
            website_url=lead.website,
            website_host=lead.website_host,
            website_host_hash=hash_value(lead.website_host) if lead.website_host else None,
            linkedin_url=lead.linkedin_url,
            owner_name_hash=hash_value(lead.full_name.lower()) if lead.full_name else None,
            region=lead.region,
            city=lead.city,
            location_label=lead.location_label,
            source_type=SOURCE_TYPE,
            source_external_id=lead.source_external_id,
            source_query=icp.name,
            dedupe_key=person_dedupe_key(lead),
            provenance={"source": SOURCE_TYPE, "apollo": provenance, "icp_id": str(icp.id)},
            evidence=[
                {
                    "type": "icp_fit",
                    "source": SOURCE_TYPE,
                    "score": fit.score,
                    "reasons": fit.reasons,
                }
            ],
            fit_score=fit.score,
            lead_score=fit.score,
            status=status,
            enrichment_attempts=1 if enriched else 0,
            last_enriched_at=now if enriched else None,
        )
        db.add(prospect)
        outcome.created += 1

    if lead.email and await is_email_suppressed(db, icp.workspace_id, lead.email):
        prospect.status = ProspectStatus.SUPPRESSED
        prospect.suppression_reason = "email_suppressed"
        outcome.suppressed += 1

    await db.flush()
    db.add(
        LeadEnrichmentResult(
            workspace_id=icp.workspace_id,
            prospect_id=prospect.id,
            mission_id=prospect.mission_id,
            provider=EnrichmentProvider.APOLLO,
            status=(
                EnrichmentResultStatus.SUCCESS
                if enriched and lead.email
                else EnrichmentResultStatus.PARTIAL
                if enriched
                else EnrichmentResultStatus.FAILED
            ),
            request_payload={"apollo_person_id": lead.source_external_id},
            extracted={
                "has_email": bool(lead.email),
                "email_status": lead.source_metadata.get("email_status"),
                "fit_score": fit.score,
            },
            score_delta=fit.score,
            cost_cents=cost_cents,
            duration_ms=duration_ms,
        )
    )
    record_event(
        db,
        workspace_id=icp.workspace_id,
        event_type=RevenueEventType.SOURCED,
        icp_id=icp.id,
        prospect_id=prospect.id,
        payload={"apollo_person_id": lead.source_external_id, "fit_score": fit.score},
        occurred_at=now,
    )
    if enriched:
        record_event(
            db,
            workspace_id=icp.workspace_id,
            event_type=RevenueEventType.ENRICHED,
            icp_id=icp.id,
            prospect_id=prospect.id,
            cost_cents=cost_cents,
            payload={"has_email": bool(lead.email)},
            occurred_at=now,
        )


def due_for_run(icp: IdealCustomerProfile, engine: RevenueEngineSettings, now: datetime) -> bool:
    """Whether the ICP's prospecting interval has elapsed."""
    if icp.last_run_at is None:
        return True
    return now - icp.last_run_at >= timedelta(minutes=engine.prospecting_interval_minutes)
