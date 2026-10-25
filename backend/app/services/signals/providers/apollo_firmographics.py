"""Buying signals derived from Apollo provenance already stored on the prospect.

No network: reads ``prospect.provenance["apollo"]`` written by stage 1 and
emits typed signals for a recent funding round (<=12 months), headcount growth
(when Apollo supplied growth figures) and a new role (<=6 months).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.lead_prospect import LeadProspect
from app.models.prospect_signal import ProspectSignalType
from app.services.signals.protocol import BaseSignalProvider
from app.services.signals.types import CollectedSignal

SIGNAL_NEW_ROLE = "new_role"
SIGNAL_HEADCOUNT_GROWTH = "headcount_growth"
FUNDING_WINDOW_DAYS = 365
NEW_ROLE_WINDOW_DAYS = 183
_GROWTH_KEYS = (
    "organization_headcount_six_month_growth",
    "headcount_six_month_growth",
    "organization_headcount_twelve_month_growth",
    "headcount_twelve_month_growth",
)


def parse_date(value: Any) -> date | None:
    """Parse Apollo dates (``YYYY-MM-DD``, ISO datetimes, ``YYYY-MM``)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    for candidate in (text[:10], f"{text[:7]}-01"):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            continue
    return None


def _days_ago(day: date, now: datetime) -> int:
    return (now.astimezone(UTC).date() - day).days


def apollo_signals(
    provenance: dict[str, Any] | None, *, now: datetime | None = None
) -> list[CollectedSignal]:
    """Pure function: Apollo provenance -> buying signals."""
    now = now or datetime.now(UTC)
    apollo = (provenance or {}).get("apollo") or {}
    if not isinstance(apollo, dict):
        return []
    org = apollo.get("organization") or {}
    signals: list[CollectedSignal] = []
    source = ApolloFirmographicsSignalProvider.signal_source

    round_date = parse_date(org.get("latest_funding_round_date"))
    if round_date is not None and 0 <= _days_ago(round_date, now) <= FUNDING_WINDOW_DAYS:
        age = _days_ago(round_date, now)
        stage = org.get("latest_funding_stage")
        detail = f"Raised {stage or 'a funding round'} on {round_date.isoformat()}"
        signals.append(
            CollectedSignal(
                signal_type=ProspectSignalType.FUNDING.value,
                strength=80 if age <= 180 else 60,
                source=source,
                summary=detail,
                payload={
                    "summary": detail,
                    "round_date": round_date.isoformat(),
                    "stage": stage,
                    "total_funding": org.get("total_funding"),
                    "days_ago": age,
                },
            )
        )

    for key in _GROWTH_KEYS:
        growth = org.get(key)
        if isinstance(growth, int | float) and growth > 0:
            pct = growth * 100 if growth < 5 else growth
            signals.append(
                CollectedSignal(
                    signal_type=SIGNAL_HEADCOUNT_GROWTH,
                    strength=min(80, 40 + int(pct)),
                    source=source,
                    summary=f"Headcount grew about {pct:.0f}%",
                    payload={
                        "summary": f"Headcount grew about {pct:.0f}%",
                        "metric": key,
                        "growth_pct": round(pct, 1),
                    },
                )
            )
            break

    for job in apollo.get("employment_history") or []:
        if not isinstance(job, dict) or not job.get("current"):
            continue
        start = parse_date(job.get("start_date"))
        if start is not None and 0 <= _days_ago(start, now) <= NEW_ROLE_WINDOW_DAYS:
            summary = (
                f"Started as {job.get('title') or 'new role'} at "
                f"{job.get('organization_name') or 'current firm'} on {start.isoformat()}"
            )
            signals.append(
                CollectedSignal(
                    signal_type=SIGNAL_NEW_ROLE,
                    strength=70,
                    source=source,
                    summary=summary,
                    payload={
                        "summary": summary,
                        "title": job.get("title"),
                        "organization_name": job.get("organization_name"),
                        "start_date": start.isoformat(),
                    },
                )
            )
            break
    return signals


class ApolloFirmographicsSignalProvider(BaseSignalProvider):
    """Signals from stored Apollo person/organization data (free, offline)."""

    signal_source: ClassVar[str] = "apollo"

    def __init__(self, now: datetime | None = None) -> None:
        self._now = now

    async def collect(self, db: AsyncSession, prospect: LeadProspect) -> list[CollectedSignal]:
        return apollo_signals(prospect.provenance, now=self._now)
