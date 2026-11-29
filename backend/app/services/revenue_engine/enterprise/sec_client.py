"""Free public-data clients: SEC EDGAR (full-text search, submissions, Form D)
and IAPD (Form ADV adviser search).

* Every request carries the SEC-required ``User-Agent`` with a contact email
  and goes through one process-wide limiter (SEC fair access is 10 req/s; we
  stay at ~5 req/s). 429/5xx are retried with bounded backoff.
* Responses are size-capped; Form D XML is parsed with DTD/entities refused.
* No API key, no cost. Tests inject an ``httpx.MockTransport``.

Endpoints (verified live 2026-11-27):

* ``https://efts.sec.gov/LATEST/search-index?q=...&forms=D`` — EDGAR FTS hits
  (``_source``: ciks, display_names, file_date, form, adsh, biz_states, ...)
* ``https://data.sec.gov/submissions/CIK##########.json`` — entity submissions
* ``https://www.sec.gov/Archives/edgar/data/<cik>/<adsh>/primary_doc.xml`` — Form D
* ``https://api.adviserinfo.sec.gov/search/firm?query=...`` — IAPD firms (CRD)
"""

from __future__ import annotations

import asyncio
import json
import time
import xml.etree.ElementTree as ET  # noqa: S405 - DTD/entities rejected before parse
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from app.services.revenue_engine.enterprise.normalize import (
    clean_display_name,
    normalize_cik,
    normalize_crd,
)

logger = structlog.get_logger()

SEC_USER_AGENT = "Black Mountain nolan@blackmountain.solutions"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FORM_D_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{adsh_nodash}/primary_doc.xml"
FILING_INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{adsh_nodash}/"
IAPD_SEARCH_URL = "https://api.adviserinfo.sec.gov/search/firm"
IAPD_FIRM_PAGE = "https://adviserinfo.sec.gov/firm/summary/{crd}"
MAX_RESPONSE_BYTES = 5_000_000
MIN_INTERVAL_SECONDS = 0.2
MAX_RETRIES = 3


class SecError(Exception):
    pass


class _RateLimiter:
    """Process-wide minimum spacing between requests (shared by all clients)."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            delay = self._last + self.min_interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


_LIMITER = _RateLimiter(MIN_INTERVAL_SECONDS)


@dataclass
class FormDHit:
    cik: str
    name: str
    adsh: str
    form: str
    file_date: str | None
    biz_states: list[str] = field(default_factory=list)
    biz_locations: list[str] = field(default_factory=list)
    related_ciks: list[str] = field(default_factory=list)
    related_names: list[str] = field(default_factory=list)

    @property
    def filing_url(self) -> str:
        return FILING_INDEX_URL.format(
            cik_int=int(self.cik), adsh_nodash=self.adsh.replace("-", "")
        )


@dataclass
class IapdFirm:
    crd: str
    name: str
    sec_number: str | None
    scope: str | None
    address: dict[str, Any]
    other_names: list[str]
    relying_adviser_count: int

    @property
    def source_url(self) -> str:
        return IAPD_FIRM_PAGE.format(crd=self.crd)


class SecClient:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: _RateLimiter | None = None,
        user_agent: str = SEC_USER_AGENT,
        backoff_seconds: float = 1.0,
    ) -> None:
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=20.0,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
        )
        self._limiter = limiter or _LIMITER
        self._backoff = backoff_seconds

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> SecClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> bytes:
        for attempt in range(MAX_RETRIES + 1):
            await self._limiter.wait()
            try:
                resp = await self._http.get(url, params=params)
            except httpx.HTTPError as exc:
                if attempt >= MAX_RETRIES:
                    raise SecError(f"request failed: {exc}") from exc
                await asyncio.sleep(self._backoff * 2**attempt)
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                await asyncio.sleep(self._backoff * 2**attempt)
                continue
            if resp.status_code == 404:
                raise SecError(f"not found: {url}")
            if resp.status_code >= 400:
                raise SecError(f"HTTP {resp.status_code} for {url}")
            if len(resp.content) > MAX_RESPONSE_BYTES:
                raise SecError("response too large")
            return resp.content
        raise SecError("retries exhausted")

    async def _json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return json.loads(await self._get(url, params))
        except json.JSONDecodeError as exc:
            raise SecError(f"invalid JSON from {url}") from exc

    # ----------------------------------------------------------------- EDGAR

    async def search_form_d(
        self,
        query: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        offset: int = 0,
    ) -> list[FormDHit]:
        """EDGAR full-text search restricted to Form D / D/A filings."""
        params: dict[str, Any] = {"q": query, "forms": "D", "from": offset}
        if start_date and end_date:
            params.update({"dateRange": "custom", "startdt": start_date, "enddt": end_date})
        data = await self._json(EFTS_URL, params)
        return parse_fts_hits(data)

    async def submissions(self, cik: str) -> dict[str, Any]:
        norm = normalize_cik(cik)
        if norm is None:
            raise SecError("invalid CIK")
        data = await self._json(SUBMISSIONS_URL.format(cik=norm))
        return data if isinstance(data, dict) else {}

    async def company_tickers(self) -> list[dict[str, Any]]:
        data = await self._json(TICKERS_URL)
        return list(data.values()) if isinstance(data, dict) else []

    async def form_d(self, cik: str, adsh: str) -> dict[str, Any]:
        url = FORM_D_URL.format(cik_int=int(cik), adsh_nodash=adsh.replace("-", ""))
        return parse_form_d(await self._get(url)) | {"source_url": url}

    # ----------------------------------------------------------------- IAPD

    async def search_advisers(self, query: str, *, rows: int = 10) -> list[IapdFirm]:
        params = {
            "query": query,
            "hl": "false",
            "nrows": rows,
            "start": 0,
            "r": 25,
            "sort": "score+desc",
            "wt": "json",
        }
        return parse_iapd_hits(await self._json(IAPD_SEARCH_URL, params))


# --------------------------------------------------------------------- parsers


def parse_fts_hits(data: Any) -> list[FormDHit]:
    hits = ((data or {}).get("hits") or {}).get("hits") or []
    out: list[FormDHit] = []
    for hit in hits:
        src = hit.get("_source") or {}
        ciks = [c for c in (normalize_cik(x) for x in src.get("ciks") or []) if c]
        names = [clean_display_name(n) for n in src.get("display_names") or []]
        adsh = src.get("adsh") or str(hit.get("_id", "")).split(":", 1)[0]
        if not ciks or not names or not adsh:
            continue
        out.append(
            FormDHit(
                cik=ciks[0],
                name=names[0],
                adsh=adsh,
                form=str(src.get("form") or "D"),
                file_date=src.get("file_date"),
                biz_states=list(src.get("biz_states") or []),
                biz_locations=list(src.get("biz_locations") or []),
                related_ciks=ciks[1:],
                related_names=names[1:],
            )
        )
    return out


def parse_iapd_hits(data: Any) -> list[IapdFirm]:
    hits = ((data or {}).get("hits") or {}).get("hits") or []
    out: list[IapdFirm] = []
    for hit in hits:
        src = hit.get("_source") or {}
        crd = normalize_crd(src.get("firm_source_id"))
        if not crd or not src.get("firm_name"):
            continue
        address: dict[str, Any] = {}
        raw_addr = src.get("firm_ia_address_details")
        if isinstance(raw_addr, str) and raw_addr:
            try:
                address = (json.loads(raw_addr) or {}).get("officeAddress") or {}
            except json.JSONDecodeError:
                address = {}
        out.append(
            IapdFirm(
                crd=crd,
                name=str(src["firm_name"]),
                sec_number=src.get("firm_ia_full_sec_number"),
                scope=src.get("firm_ia_scope"),
                address=address,
                other_names=[str(n) for n in (src.get("firm_other_names") or [])][:50],
                relying_adviser_count=len(src.get("firm_relying_advisors") or []),
            )
        )
    return out


def _text(node: ET.Element | None, path: str) -> str | None:
    if node is None:
        return None
    found = node.find(path)
    if found is None or found.text is None:
        return None
    value = found.text.strip()
    return value or None


def _amount(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None  # "Indefinite"


def parse_form_d(raw: bytes) -> dict[str, Any]:
    """Extract issuer, related persons and offering data from Form D XML."""
    head = raw[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in raw.lower():
        raise SecError("Form D XML with DTD/entities refused")
    try:
        root = ET.fromstring(raw)  # noqa: S314 - DTD refused above, size-capped
    except ET.ParseError as exc:
        raise SecError("invalid Form D XML") from exc
    issuer = root.find("primaryIssuer")
    offering = root.find("offeringData")
    persons: list[dict[str, Any]] = []
    for info in root.findall("relatedPersonsList/relatedPersonInfo"):
        first = _text(info, "relatedPersonName/firstName") or ""
        last = _text(info, "relatedPersonName/lastName") or ""
        name = f"{first} {last}".strip()
        if not name:
            continue
        persons.append(
            {
                "name": name,
                "relationships": [
                    r.text.strip()
                    for r in info.findall("relatedPersonRelationshipList/relationship")
                    if r.text
                ],
                "clarification": _text(info, "relationshipClarification"),
            }
        )
    return {
        "issuer_name": _text(issuer, "entityName"),
        "cik": normalize_cik(_text(issuer, "cik")),
        "entity_type": _text(issuer, "entityType"),
        "city": _text(issuer, "issuerAddress/city"),
        "state": _text(issuer, "issuerAddress/stateOrCountry"),
        "phone": _text(issuer, "issuerPhoneNumber"),
        "year_of_inc": _text(issuer, "yearOfInc/value"),
        "industry_group": _text(offering, "industryGroup/industryGroupType"),
        "fund_type": _text(offering, "industryGroup/investmentFundInfo/investmentFundType"),
        "date_of_first_sale": _text(offering, "typeOfFiling/dateOfFirstSale/value"),
        "total_offering_amount": _amount(
            _text(offering, "offeringSalesAmounts/totalOfferingAmount")
        ),
        "total_amount_sold": _amount(_text(offering, "offeringSalesAmounts/totalAmountSold")),
        "investor_count": _amount(_text(offering, "investors/totalNumberAlreadyInvested")),
        "related_persons": persons[:25],
    }
