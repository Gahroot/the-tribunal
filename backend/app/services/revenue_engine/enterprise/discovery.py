"""Account discovery: dedupe/upsert enterprise accounts from free public data.

Sources: SEC EDGAR Form D full-text search hits, IAPD (Form ADV) adviser
records, and an operator-curated JSON import (``pilot_accounts.json`` shape).

Dedupe order (all workspace-scoped): domain -> any CIK (primary column or
``profile.ciks``) -> CRD -> manager family key (``normalized_name``), so
parallel/feeder fund vehicles collapse onto one account. Identifiers already
owned by a *different* account are never copied (recorded under
``profile.identifier_conflicts`` for review instead).

Exclusions: domains listed as current clients / restricted / suppressed in
settings, accounts whose linked opportunity is ``won`` (current client), and
explicit ``excluded_reason`` in imports. Excluded accounts are kept (so they
keep deduping future discoveries) but get status ``excluded``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.contact import Contact
from app.models.enterprise_acquisition import (
    AccountStatus,
    EnterpriseAccount,
    EnterpriseEvidence,
    EvidenceKind,
)
from app.models.opportunity import Opportunity
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.enterprise.normalize import (
    clean_display_name,
    domain_matches,
    family_key,
    normalize_cik,
    normalize_crd,
    normalize_domain,
)
from app.services.revenue_engine.enterprise.sec_client import FormDHit, IapdFirm, SecClient
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings

CONFIDENCE_WORDS = {"high": 0.9, "medium": 0.6, "low": 0.3}
_SEGMENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cre", ("real estate", "cre ", "cre,", "property", "bridge", "construction", "reit")),
    ("private_credit", ("private credit", "direct lending", "credit fund", "mezz", "credit")),
    ("lender", ("lender", "lending", "loan", "mortgage", "finance company")),
    ("private_equity", ("private equity", "buyout", "growth equity", "capital partners")),
    ("investment_manager", ("asset management", "investment manager", "adviser", "advisor")),
)


@dataclass
class EvidenceInput:
    claim: str
    kind: str = EvidenceKind.VERIFIED_FACT.value
    category: str = "other"
    source_url: str | None = None
    retrieved_at: datetime | None = None
    confidence: float = 0.5
    excerpt: str | None = None


@dataclass
class AccountCandidate:
    name: str
    source: str
    domain: str | None = None
    website_url: str | None = None
    ciks: list[str] = field(default_factory=list)
    crd: str | None = None
    segment: str | None = None
    source_refs: list[dict[str, Any]] = field(default_factory=list)
    profile: dict[str, Any] = field(default_factory=dict)
    evidence: list[EvidenceInput] = field(default_factory=list)
    excluded_reason: str | None = None


@dataclass
class UpsertResult:
    account: EnterpriseAccount
    created: bool
    matched_by: str | None
    evidence_added: int


def classify_segment(*texts: str | None) -> str:
    blob = " ".join(t for t in texts if t).lower() + " "
    for segment, words in _SEGMENT_KEYWORDS:
        if any(w in blob for w in words):
            return segment
    return "other"


def parse_retrieved_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return None
    text = str(value)
    try:
        if len(text) == 10:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, tzinfo=UTC)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_confidence(value: Any) -> float:
    if isinstance(value, int | float):
        v = float(value)
        return max(0.0, min(1.0, v / 100 if v > 1 else v))
    return CONFIDENCE_WORDS.get(str(value or "").lower(), 0.5)


# --------------------------------------------------------------------- matching


async def _find_by(
    db: AsyncSession, workspace_id: uuid.UUID, cand: AccountCandidate
) -> tuple[EnterpriseAccount | None, str | None]:
    base = select(EnterpriseAccount).where(EnterpriseAccount.workspace_id == workspace_id)
    checks: list[tuple[str, Any]] = []
    if cand.domain:
        checks.append(("domain", EnterpriseAccount.domain == cand.domain))
    if cand.ciks:
        checks.append(
            (
                "cik",
                or_(
                    EnterpriseAccount.cik.in_(cand.ciks),
                    *(EnterpriseAccount.profile["ciks"].contains([c]) for c in cand.ciks),
                ),
            )
        )
    if cand.crd:
        checks.append(("crd", EnterpriseAccount.crd == cand.crd))
    key = family_key(cand.name)
    if key:
        checks.append(("family_key", EnterpriseAccount.normalized_name == key))
    for label, clause in checks:
        found = (
            (await db.execute(base.where(clause).order_by(EnterpriseAccount.created_at).limit(1)))
            .scalars()
            .first()
        )
        if found is not None:
            return found, label
    return None, None


async def _owned_elsewhere(
    db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID | None, column: Any, value: str
) -> bool:
    stmt = select(EnterpriseAccount.id).where(
        EnterpriseAccount.workspace_id == workspace_id, column == value
    )
    if account_id is not None:
        stmt = stmt.where(EnterpriseAccount.id != account_id)
    return (await db.execute(stmt.limit(1))).first() is not None


async def _link_contact(db: AsyncSession, account: EnterpriseAccount) -> None:
    """Link to an existing CRM contact at the same company domain (no new contacts)."""
    if account.contact_id is not None or not account.domain:
        return
    row = (
        await db.execute(
            select(Contact.id)
            .where(
                Contact.workspace_id == account.workspace_id,
                Contact.website_url.ilike(f"%{account.domain}%"),
            )
            .limit(1)
        )
    ).first()
    if row is not None:
        account.contact_id = int(row[0])


async def apply_exclusions(
    db: AsyncSession, account: EnterpriseAccount, cfg: EnterpriseAcquisitionSettings
) -> None:
    reasons: list[str] = []
    if domain_matches(account.domain, cfg.current_client_domains):
        account.is_current_client = True
        reasons.append("current client (settings)")
    if account.opportunity_id is not None:
        opp = await db.get(Opportunity, account.opportunity_id)
        if opp is not None and opp.workspace_id == account.workspace_id and opp.status == "won":
            account.is_current_client = True
            reasons.append("current client (won opportunity)")
    if domain_matches(account.domain, cfg.restricted_domains):
        account.is_restricted = True
        reasons.append("restricted domain")
    if domain_matches(account.domain, cfg.suppressed_domains):
        account.is_suppressed = True
        reasons.append("suppressed domain")
    if reasons:
        prior = [r for r in (account.exclusion_reason or "").split("; ") if r]
        account.exclusion_reason = "; ".join(dict.fromkeys([*prior, *reasons]))[:255]
    if account.excluded:
        account.status = AccountStatus.EXCLUDED.value


async def _add_evidence(
    db: AsyncSession, account: EnterpriseAccount, items: Iterable[EvidenceInput]
) -> int:
    existing = {
        (claim, url)
        for claim, url in (
            await db.execute(
                select(EnterpriseEvidence.claim, EnterpriseEvidence.source_url).where(
                    EnterpriseEvidence.account_id == account.id
                )
            )
        ).all()
    }
    added = 0
    for item in items:
        if item.kind not in {k.value for k in EvidenceKind} or not item.claim.strip():
            continue
        key = (item.claim.strip(), item.source_url)
        if key in existing:
            continue
        existing.add(key)
        db.add(
            EnterpriseEvidence(
                workspace_id=account.workspace_id,
                account_id=account.id,
                kind=item.kind,
                category=item.category,
                claim=item.claim.strip(),
                source_url=item.source_url,
                retrieved_at=item.retrieved_at,
                confidence=item.confidence,
                excerpt=item.excerpt,
            )
        )
        added += 1
    return added


async def upsert_account(  # noqa: PLR0912, PLR0915
    db: AsyncSession,
    workspace_id: uuid.UUID,
    cand: AccountCandidate,
    cfg: EnterpriseAcquisitionSettings,
) -> UpsertResult:
    """Create or merge one account (flushes; caller commits)."""
    cand.domain = normalize_domain(cand.domain or cand.website_url)
    cand.ciks = [c for c in dict.fromkeys(normalize_cik(x) for x in cand.ciks) if c]
    cand.crd = normalize_crd(cand.crd)
    account, matched_by = await _find_by(db, workspace_id, cand)
    created = account is None
    if account is None:
        account = EnterpriseAccount(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            name=clean_display_name(cand.name)[:255],
            normalized_name=family_key(cand.name),
            segment=cand.segment or classify_segment(cand.name),
            source=cand.source,
            source_refs=[],
            profile={},
            status=AccountStatus.DISCOVERED.value,
        )
        db.add(account)
    conflicts: list[dict[str, str]] = list((account.profile or {}).get("identifier_conflicts", []))
    if cand.domain and account.domain != cand.domain:
        if account.domain is None and not await _owned_elsewhere(
            db, workspace_id, account.id, EnterpriseAccount.domain, cand.domain
        ):
            account.domain = cand.domain
        elif account.domain is not None:
            conflicts.append({"field": "domain", "value": cand.domain})
    if cand.website_url and not account.website_url:
        account.website_url = cand.website_url[:1024]
    profile = dict(account.profile or {})
    all_ciks = list(dict.fromkeys([*(profile.get("ciks") or []), *cand.ciks]))
    if account.cik is None:
        for cik in cand.ciks:
            if not await _owned_elsewhere(db, workspace_id, account.id, EnterpriseAccount.cik, cik):
                account.cik = cik
                break
            conflicts.append({"field": "cik", "value": cik})
    if cand.crd and account.crd != cand.crd:
        if account.crd is None and not await _owned_elsewhere(
            db, workspace_id, account.id, EnterpriseAccount.crd, cand.crd
        ):
            account.crd = cand.crd
        elif account.crd is not None:
            conflicts.append({"field": "crd", "value": cand.crd})
    if cand.segment and (created or account.segment == "other"):
        account.segment = cand.segment
    for key, value in cand.profile.items():
        if value is not None and profile.get(key) in (None, "", [], {}):
            profile[key] = value
    profile["ciks"] = all_ciks
    if conflicts:
        profile["identifier_conflicts"] = conflicts[-20:]
    account.profile = profile
    refs = list(account.source_refs or [])
    for ref in cand.source_refs:
        if ref not in refs:
            refs.append(ref)
    account.source_refs = refs[-100:]
    if cand.excluded_reason:
        account.is_restricted = True
        account.exclusion_reason = cand.excluded_reason[:255]
    await db.flush()
    await _link_contact(db, account)
    await apply_exclusions(db, account, cfg)
    added = await _add_evidence(db, account, cand.evidence)
    if created:
        record(
            db,
            workspace_id=workspace_id,
            event=EAEvent.DISCOVERED,
            account_id=account.id,
            payload={"source": cand.source, "segment": account.segment},
        )
    await db.flush()
    return UpsertResult(account, created, matched_by, added)


# --------------------------------------------------------------------- adapters


def candidate_from_form_d(hit: FormDHit, form_d: dict[str, Any] | None = None) -> AccountCandidate:
    now = datetime.now(UTC)
    evidence = [
        EvidenceInput(
            claim=f"Filed SEC Form {hit.form} (Regulation D offering) on {hit.file_date}",
            category="budget",
            source_url=hit.filing_url,
            retrieved_at=now,
            confidence=0.95,
        )
    ]
    profile: dict[str, Any] = {
        "biz_states": hit.biz_states,
        "biz_locations": hit.biz_locations,
        "related_vehicle_names": hit.related_names[:20],
    }
    if form_d:
        sold = form_d.get("total_amount_sold")
        if sold:
            evidence.append(
                EvidenceInput(
                    claim=f"Form D reports ${sold:,.0f} sold in the offering "
                    "(fund capital, not a software budget)",
                    category="budget",
                    source_url=form_d.get("source_url"),
                    retrieved_at=now,
                    confidence=0.9,
                )
            )
        for person in (form_d.get("related_persons") or [])[:10]:
            evidence.append(
                EvidenceInput(
                    claim=f"{person['name']} listed as related person "
                    f"({', '.join(person.get('relationships') or []) or 'unspecified'})",
                    category="authority",
                    source_url=form_d.get("source_url"),
                    retrieved_at=now,
                    confidence=0.9,
                )
            )
        profile["form_d"] = {
            k: form_d.get(k)
            for k in ("entity_type", "industry_group", "fund_type", "total_amount_sold", "city")
        }
        profile["form_d_related_persons"] = (form_d.get("related_persons") or [])[:10]
    return AccountCandidate(
        name=hit.name,
        source="sec_form_d",
        ciks=[hit.cik, *hit.related_ciks],
        segment=classify_segment(hit.name, (form_d or {}).get("fund_type")),
        source_refs=[{"type": "form_d", "adsh": hit.adsh, "url": hit.filing_url}],
        profile=profile,
        evidence=evidence,
    )


def candidate_from_iapd(firm: IapdFirm) -> AccountCandidate:
    return AccountCandidate(
        name=firm.name,
        source="iapd",
        crd=firm.crd,
        segment=classify_segment(firm.name, " ".join(firm.other_names[:10])),
        source_refs=[{"type": "iapd", "crd": firm.crd, "url": firm.source_url}],
        profile={
            "iapd": {"sec_number": firm.sec_number, "scope": firm.scope, "address": firm.address}
        },  # noqa: E501
        evidence=[
            EvidenceInput(
                claim=f"SEC-registered investment adviser (IAPD scope {firm.scope or 'unknown'},"
                f" {firm.relying_adviser_count} relying advisers)",
                category="business_model",
                source_url=firm.source_url,
                retrieved_at=datetime.now(UTC),
                confidence=0.95,
            )
        ],
    )


def candidate_from_import(row: dict[str, Any]) -> AccountCandidate:
    """Map one ``pilot_accounts.json`` row. Narrative fields stay hypotheses."""
    ciks = row.get("cik") or []
    if isinstance(ciks, str | int):
        ciks = [ciks]
    evidence = [
        EvidenceInput(
            claim=str(e.get("claim") or ""),
            kind=str(e.get("kind") or EvidenceKind.HYPOTHESIS.value),
            category=str(e.get("category") or "other"),
            source_url=e.get("source_url"),
            retrieved_at=parse_retrieved_at(e.get("retrieved_at")),
            confidence=parse_confidence(e.get("confidence")),
        )
        for e in row.get("evidence") or []
        if isinstance(e, dict)
    ]
    if row.get("likely_operational_pain"):
        evidence.append(
            EvidenceInput(
                claim=str(row["likely_operational_pain"]),
                kind=EvidenceKind.HYPOTHESIS.value,
                category="pain",
                confidence=0.3,
            )
        )
    segment_text = str(row.get("segment") or "")
    return AccountCandidate(
        name=str(row["name"]),
        source="import",
        website_url=row.get("website"),
        ciks=[str(c) for c in ciks],
        crd=str(row["crd"]) if row.get("crd") else None,
        segment=classify_segment(segment_text, str(row.get("name"))),
        source_refs=[{"type": "import", "id": row.get("id"), "rank": row.get("rank")}],
        profile={
            "hq": row.get("hq"),
            "segment_description": segment_text or None,
            "pilot": {
                k: row.get(k)
                for k in (
                    "rank",
                    "verification_status",
                    "best_fit_demo_use_case",
                    "target_decision_maker_roles",
                    "value_range",
                    "risks",
                    "why_ranked",
                )
            },
        },
        evidence=evidence,
        excluded_reason=row.get("excluded_reason"),
    )


async def import_accounts(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    rows: list[dict[str, Any]],
    cfg: EnterpriseAcquisitionSettings,
) -> list[UpsertResult]:
    results = [
        await upsert_account(db, workspace_id, candidate_from_import(r), cfg)
        for r in rows
        if isinstance(r, dict) and r.get("name")
    ]
    await db.commit()
    return results


async def discover_from_sec(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    cfg: EnterpriseAcquisitionSettings,
    client: SecClient,
    *,
    queries: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    fetch_form_d: bool = True,
    limit: int = 25,
) -> list[UpsertResult]:
    """EDGAR Form D search -> (optional Form D detail) -> upsert. Commits."""
    results: list[UpsertResult] = []
    seen: set[str] = set()
    for query in queries:
        for hit in await client.search_form_d(query, start_date=start_date, end_date=end_date):
            if len(results) >= limit:
                break
            if hit.cik in seen:
                continue
            seen.add(hit.cik)
            detail = None
            if fetch_form_d:
                try:
                    detail = await client.form_d(hit.cik, hit.adsh)
                except Exception:  # noqa: BLE001 - detail is optional enrichment
                    detail = None
            results.append(
                await upsert_account(db, workspace_id, candidate_from_form_d(hit, detail), cfg)
            )  # noqa: E501
    await db.commit()
    return results


async def attach_iapd(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    cfg: EnterpriseAcquisitionSettings,
    client: SecClient,
    account: EnterpriseAccount,
) -> UpsertResult | None:
    """Look the account up on IAPD; merge the best-matching adviser (same family key)."""
    key = account.normalized_name
    for firm in await client.search_advisers(account.name, rows=5):
        if family_key(firm.name) == key:
            cand = candidate_from_iapd(firm)
            cand.name = account.name
            return await upsert_account(db, workspace_id, cand, cfg)
    return None
