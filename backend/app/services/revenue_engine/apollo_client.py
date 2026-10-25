"""Per-workspace Apollo.io API client.

Apollo is the data source (search + enrichment); The Tribunal does everything
else. Endpoints used (Apollo REST API, ``X-Api-Key`` header):

* ``POST /api/v1/mixed_people/api_search`` — people search by filters. Does not
  consume credits and returns people without emails (obfuscated last names).
* ``POST /api/v1/people/bulk_match`` — enrich up to 10 people per call (by
  Apollo person ``id``); consumes credits and returns email/email_status,
  LinkedIn, employment history and the full ``organization`` record.
* ``GET  /api/v1/organizations/enrich`` — company enrichment by domain.
* ``POST /api/v1/usage_stats/api_usage_stats`` — key validation / credit usage.

The key is stored per workspace as a Fernet-encrypted ``WorkspaceIntegration``
row of type ``apollo`` (credentials ``{"api_key": ...}``) and is never logged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workspace import WorkspaceIntegration

logger = structlog.get_logger()

APOLLO_BASE_URL = "https://api.apollo.io"
INTEGRATION_TYPE = "apollo"
BULK_MATCH_MAX = 10
SEARCH_PER_PAGE_MAX = 100

# Filters accepted by mixed_people/api_search that we pass through verbatim.
SEARCH_FILTER_KEYS = frozenset(
    {
        "person_titles",
        "include_similar_titles",
        "person_seniorities",
        "person_locations",
        "person_department_or_subdepartments",
        "organization_locations",
        "organization_ids",
        "organization_num_employees_ranges",
        "q_organization_domains_list",
        "q_organization_keyword_tags",
        "q_keywords",
        "contact_email_status",
        "revenue_range",
        "currently_using_any_of_technology_uids",
    }
)


class ApolloError(RuntimeError):
    """Apollo request failed. Never carries the API key."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ApolloAuthError(ApolloError):
    """Invalid/expired key or plan without API access (401/403)."""


class ApolloRateLimitError(ApolloError):
    """429 from Apollo; ``retry_after`` seconds when provided."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message, status_code=429)
        self.retry_after = retry_after


class ApolloNotConfiguredError(ApolloError):
    """Workspace has no active Apollo integration."""


@dataclass(slots=True)
class PeopleSearchPage:
    people: list[dict[str, Any]]
    page: int
    per_page: int
    total_entries: int | None
    total_pages: int | None

    @property
    def exhausted(self) -> bool:
        if self.total_pages is not None:
            return self.page >= self.total_pages
        return len(self.people) < self.per_page


@dataclass(slots=True)
class BulkMatchResult:
    matches: list[dict[str, Any]]
    credits_consumed: int
    missing: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


def _error_message(payload: Any, status_code: int) -> str:
    if isinstance(payload, dict):
        for key in ("error", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict) and isinstance(first.get("message"), str):
                return str(first["message"])
    return f"Apollo request failed with status {status_code}"


def clean_search_filters(filters: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only supported, non-empty filters."""
    cleaned: dict[str, Any] = {}
    for key, value in (filters or {}).items():
        if key not in SEARCH_FILTER_KEYS or value in (None, "", [], {}):
            continue
        cleaned[key] = value
    return cleaned


class ApolloClient:
    """Thin async client for the Apollo REST API."""

    def __init__(
        self,
        api_key: str,
        *,
        http: httpx.AsyncClient | None = None,
        base_url: str = APOLLO_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ApolloNotConfiguredError("Apollo API key is empty")
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(timeout))

    def __repr__(self) -> str:  # never expose the key
        return f"<ApolloClient base_url={self._base_url!r}>"

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> ApolloClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "X-Api-Key": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        }
        try:
            response = await self._http.request(
                method, f"{self._base_url}{path}", json=json, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise ApolloError(f"Apollo request error: {type(exc).__name__}") from exc

        try:
            payload: Any = response.json() if response.content else {}
        except ValueError:
            payload = {}

        if response.status_code == 429:
            retry_after_raw = response.headers.get("retry-after")
            retry_after: float | None
            try:
                retry_after = float(retry_after_raw) if retry_after_raw else None
            except ValueError:
                retry_after = None
            raise ApolloRateLimitError(_error_message(payload, 429), retry_after=retry_after)
        if response.status_code in (401, 403):
            raise ApolloAuthError(
                _error_message(payload, response.status_code), status_code=response.status_code
            )
        if response.status_code >= 400:
            raise ApolloError(
                _error_message(payload, response.status_code), status_code=response.status_code
            )
        if not isinstance(payload, dict):
            raise ApolloError("Apollo returned a non-object payload", status_code=502)
        return payload

    async def search_people(
        self, filters: dict[str, Any] | None, *, page: int = 1, per_page: int = 25
    ) -> PeopleSearchPage:
        """People search (no credits). ``filters`` are Apollo api_search params."""
        per_page = max(1, min(per_page, SEARCH_PER_PAGE_MAX))
        body = {**clean_search_filters(filters), "page": max(page, 1), "per_page": per_page}
        payload = await self._request("POST", "/api/v1/mixed_people/api_search", json=body)
        people = payload.get("people") or []
        pagination = payload.get("pagination") or {}
        total_entries = payload.get("total_entries", pagination.get("total_entries"))
        total_pages = pagination.get("total_pages")
        if total_pages is None and isinstance(total_entries, int):
            total_pages = max(1, -(-total_entries // per_page))
        return PeopleSearchPage(
            people=[p for p in people if isinstance(p, dict)],
            page=int(pagination.get("page") or page),
            per_page=per_page,
            total_entries=int(total_entries) if isinstance(total_entries, int) else None,
            total_pages=int(total_pages) if isinstance(total_pages, int) else None,
        )

    async def bulk_enrich_people(
        self,
        details: list[dict[str, Any]],
        *,
        reveal_personal_emails: bool = False,
    ) -> BulkMatchResult:
        """Enrich up to 10 people (``[{"id": ...}]`` or name+domain dicts)."""
        if not details:
            return BulkMatchResult(matches=[], credits_consumed=0)
        if len(details) > BULK_MATCH_MAX:
            raise ValueError(f"bulk_match accepts at most {BULK_MATCH_MAX} people")
        params = {"reveal_personal_emails": str(reveal_personal_emails).lower()}
        payload = await self._request(
            "POST", "/api/v1/people/bulk_match", json={"details": details}, params=params
        )
        matches = [m for m in (payload.get("matches") or []) if isinstance(m, dict)]
        credits = payload.get("credits_consumed")
        return BulkMatchResult(
            matches=matches,
            credits_consumed=int(credits) if isinstance(credits, int | float) else len(matches),
            missing=int(payload.get("missing_records") or 0),
            raw={k: v for k, v in payload.items() if k != "matches"},
        )

    async def enrich_organization(self, domain: str) -> dict[str, Any] | None:
        """Company enrichment by domain; ``None`` when Apollo has no match."""
        payload = await self._request(
            "GET", "/api/v1/organizations/enrich", params={"domain": domain}
        )
        org = payload.get("organization")
        return org if isinstance(org, dict) else None

    async def usage_stats(self) -> dict[str, Any]:
        """Validate the key and return Apollo usage/credit stats."""
        return await self._request("POST", "/api/v1/usage_stats/api_usage_stats", json={})


async def get_apollo_api_key(db: AsyncSession, workspace_id: uuid.UUID) -> str | None:
    """Return the workspace's active Apollo key, or ``None``."""
    result = await db.execute(
        select(WorkspaceIntegration).where(
            WorkspaceIntegration.workspace_id == workspace_id,
            WorkspaceIntegration.integration_type == INTEGRATION_TYPE,
            WorkspaceIntegration.is_active.is_(True),
        )
    )
    integration = result.scalar_one_or_none()
    if integration is None:
        return None
    values = integration.safe_credentials()
    if not isinstance(values, dict):
        logger.warning("apollo_credentials_unreadable", workspace_id=str(workspace_id))
        return None
    key = values.get("api_key")
    return key.strip() if isinstance(key, str) and key.strip() else None


async def resolve_apollo_client(
    db: AsyncSession, workspace_id: uuid.UUID, *, http: httpx.AsyncClient | None = None
) -> ApolloClient:
    """Build a client for the workspace or raise :class:`ApolloNotConfiguredError`."""
    key = await get_apollo_api_key(db, workspace_id)
    if key is None:
        raise ApolloNotConfiguredError(
            "Connect Apollo for this workspace in Settings → Integrations."
        )
    return ApolloClient(key, http=http)
