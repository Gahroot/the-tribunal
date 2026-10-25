"""Shared fakes for revenue-engine tests (no network, no Apollo credits)."""

from __future__ import annotations

from typing import Any

from app.services.revenue_engine.apollo_client import BulkMatchResult, PeopleSearchPage


def apollo_person(
    idx: int,
    *,
    title: str = "Portfolio Manager",
    seniority: str = "partner",
    firm: str | None = None,
    domain: str | None = None,
    industry: str = "investment management",
    employees: int = 25,
    email_status: str = "verified",
) -> dict[str, Any]:
    firm = firm or f"Fund {idx} Capital"
    domain = domain or f"fund{idx}.com"
    return {
        "id": f"apollo-{idx}",
        "first_name": f"First{idx}",
        "last_name": f"Last{idx}",
        "name": f"First{idx} Last{idx}",
        "title": title,
        "seniority": seniority,
        "email": f"first{idx}@{domain}",
        "email_status": email_status,
        "linkedin_url": f"https://www.linkedin.com/in/person{idx}",
        "city": "New York",
        "state": "New York",
        "country": "United States",
        "organization": {
            "id": f"org-{idx}",
            "name": firm,
            "website_url": f"https://www.{domain}",
            "primary_domain": domain,
            "industry": industry,
            "keywords": ["hedge fund", "alternative investments"],
            "estimated_num_employees": employees,
            "short_description": f"{firm} is a multi-strategy fund.",
            "phone": "+1 212-555-0100",
        },
        "employment_history": [
            {"title": title, "organization_name": firm, "current": True, "start_date": "2019-01-01"}
        ],
    }


def search_row(person: dict[str, Any]) -> dict[str, Any]:
    """Apollo api_search shape: no email, obfuscated last name."""
    return {
        "id": person["id"],
        "first_name": person["first_name"],
        "last_name_obfuscated": person["last_name"][:1] + "***",
        "title": person["title"],
        "seniority": person.get("seniority"),
        "has_email": True,
        "organization": {
            "name": person["organization"]["name"],
            "industry": person["organization"].get("industry"),
            "estimated_num_employees": person["organization"].get("estimated_num_employees"),
        },
    }


class FakeApolloClient:
    """In-memory stand-in for :class:`ApolloClient`."""

    def __init__(self, people: list[dict[str, Any]], *, per_page_cap: int | None = None) -> None:
        self.people = people
        self.search_calls: list[dict[str, Any]] = []
        self.enrich_calls: list[list[dict[str, Any]]] = []
        self.per_page_cap = per_page_cap
        self.closed = False

    async def search_people(
        self, filters: dict[str, Any] | None, *, page: int = 1, per_page: int = 25
    ) -> PeopleSearchPage:
        per_page = min(per_page, self.per_page_cap or per_page)
        self.search_calls.append({"filters": filters, "page": page, "per_page": per_page})
        start = (page - 1) * per_page
        rows = [search_row(p) for p in self.people[start : start + per_page]]
        total_pages = max(1, -(-len(self.people) // per_page))
        return PeopleSearchPage(
            people=rows,
            page=page,
            per_page=per_page,
            total_entries=len(self.people),
            total_pages=total_pages,
        )

    async def bulk_enrich_people(
        self, details: list[dict[str, Any]], *, reveal_personal_emails: bool = False
    ) -> BulkMatchResult:
        self.enrich_calls.append(details)
        by_id = {p["id"]: p for p in self.people}
        matches = [by_id[d["id"]] for d in details if d.get("id") in by_id]
        return BulkMatchResult(matches=matches, credits_consumed=len(matches))

    async def enrich_organization(self, domain: str) -> dict[str, Any] | None:
        for p in self.people:
            if p["organization"]["primary_domain"] == domain:
                return dict(p["organization"])
        return None

    async def usage_stats(self) -> dict[str, Any]:
        return {"team_id": "team-1", "credits": {"used": 0, "limit": 1000}}

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> FakeApolloClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
