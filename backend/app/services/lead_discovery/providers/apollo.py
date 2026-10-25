"""Apollo people-search discovery provider.

Implements the shared :class:`LeadDiscoveryProvider` protocol over Apollo's
``mixed_people/api_search`` + ``people/bulk_match`` so Apollo output flows
through the same ``RawLead`` normalization and dedupe as every other source.

``request.params`` carries Apollo search filters (see
``apollo_client.SEARCH_FILTER_KEYS``) plus optional ``page`` and
``enrich`` (default True — False returns un-enriched search rows, no credits).
"""

from __future__ import annotations

from typing import Any, ClassVar

from app.services.lead_discovery.dedupe import dedupe_key_for_person, extract_host
from app.services.lead_discovery.protocol import BaseLeadDiscoveryProvider
from app.services.lead_discovery.types import (
    DiscoveryWarning,
    LeadDiscoveryRequest,
    ProviderResult,
    RawLead,
)
from app.services.revenue_engine.apollo_client import (
    BULK_MATCH_MAX,
    ApolloClient,
    ApolloError,
)

SOURCE_TYPE = "apollo"


def _str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def person_to_raw_lead(person: dict[str, Any]) -> RawLead:
    """Map an Apollo person (search row or enriched match) into a RawLead."""
    raw_org = person.get("organization")
    org: dict[str, Any] = raw_org if isinstance(raw_org, dict) else {}
    website = _str(org.get("website_url"))
    host = _str(org.get("primary_domain")) or extract_host(website)
    first = _str(person.get("first_name"))
    last = _str(person.get("last_name"))
    full = _str(person.get("name")) or (" ".join(p for p in (first, last) if p) or None)
    email_status = _str(person.get("email_status"))
    email = _str(person.get("email"))
    if email and "email_not_unlocked" in email:
        email = None
    location_bits = [
        b
        for b in (_str(person.get("city")), _str(person.get("state")), _str(person.get("country")))
        if b
    ]
    industries = tuple(
        v
        for v in [_str(org.get("industry")), *(org.get("keywords") or [])[:5]]
        if isinstance(v, str)
    )
    return RawLead(
        source_type=SOURCE_TYPE,
        source_external_id=_str(person.get("id")),
        name=_str(org.get("name")) or full,
        email=email,
        # Firm switchboard numbers are shared by every person at the firm, so
        # they stay in metadata and never drive the (phone-first) dedupe key.
        phone_number=None,
        website=website,
        website_host=host.lower() if host else None,
        country_code=None,
        region=_str(person.get("state")),
        city=_str(person.get("city")),
        location_label=", ".join(location_bits) or None,
        types=industries,
        first_name=first,
        last_name=last,
        full_name=full,
        title=_str(person.get("title")),
        linkedin_url=_str(person.get("linkedin_url")),
        source_metadata={
            "apollo_person_id": _str(person.get("id")),
            "apollo_organization_id": _str(org.get("id")) or _str(person.get("organization_id")),
            "email_status": email_status,
            "seniority": _str(person.get("seniority")),
            "departments": person.get("departments") or [],
            "headline": _str(person.get("headline")),
            "organization_phone": _str(org.get("phone")),
        },
    )


def person_dedupe_key(lead: RawLead) -> str | None:
    """Person-level key (email, else name+firm host) — never firm-level."""
    return dedupe_key_for_person(
        email=lead.email,
        full_name=lead.full_name,
        first_name=lead.first_name,
        last_name=lead.last_name,
        website=lead.website,
        website_host=lead.website_host,
    )


def dedupe_people(leads: list[RawLead]) -> tuple[list[RawLead], int]:
    """Within-batch dedupe on Apollo id, then person key."""
    seen: set[str] = set()
    unique: list[RawLead] = []
    duplicates = 0
    for lead in leads:
        keys = [k for k in (lead.source_external_id, person_dedupe_key(lead)) if k]
        if any(k in seen for k in keys):
            duplicates += 1
            continue
        seen.update(keys)
        unique.append(lead)
    return unique, duplicates


class ApolloPeopleLeadProvider(BaseLeadDiscoveryProvider):
    """Discovery provider backed by a workspace :class:`ApolloClient`."""

    source_type: ClassVar[str] = SOURCE_TYPE

    def __init__(self, client: ApolloClient, *, owns_client: bool = False) -> None:
        self._client = client
        self._owns_client = owns_client

    async def search(self, request: LeadDiscoveryRequest) -> ProviderResult:
        params = dict(request.params or {})
        page = int(params.pop("page", 1) or 1)
        enrich = bool(params.pop("enrich", True))
        filters = dict(params)
        if request.query and "q_keywords" not in filters:
            filters["q_keywords"] = request.query
        if request.location_label and "person_locations" not in filters:
            filters["person_locations"] = [request.location_label]

        result = await self._client.search_people(
            filters, page=page, per_page=min(request.max_results, 100)
        )
        people = result.people[: request.max_results]
        warnings: list[DiscoveryWarning] = []
        if enrich and people:
            enriched: list[dict[str, Any]] = []
            for start in range(0, len(people), BULK_MATCH_MAX):
                chunk = people[start : start + BULK_MATCH_MAX]
                try:
                    match = await self._client.bulk_enrich_people(
                        [{"id": p["id"]} for p in chunk if p.get("id")]
                    )
                    enriched.extend(match.matches)
                except ApolloError as exc:
                    warnings.append(DiscoveryWarning(code="apollo_enrich_failed", message=str(exc)))
                    enriched.extend(chunk)
            people = enriched

        leads = [person_to_raw_lead(p) for p in people]
        deduped, duplicates = dedupe_people(leads)
        return ProviderResult(
            source_type=SOURCE_TYPE,
            leads=tuple(deduped),
            requested_count=request.max_results,
            raw_count=len(leads),
            duplicate_count=duplicates,
            warnings=tuple(warnings),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()
