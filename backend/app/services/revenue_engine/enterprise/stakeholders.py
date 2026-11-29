"""Operator-entered stakeholder contact details -> linked ``LeadProspect``.

Only an operator (API, owner/admin) supplies a stakeholder email; nothing here
scrapes or guesses personal addresses. The email lives (encrypted) on the
``LeadProspect`` so suppression, unsubscribe, reply matching and bounce
handling reuse the revenue-engine flow. Prospects are deduplicated by email
hash within the workspace; a suppressed address is still linked (so replies
and history attach) but the prospect is marked ``suppressed`` and every send
guard blocks it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.enterprise_acquisition import EnterpriseAccount, EnterpriseStakeholder
from app.models.lead_prospect import LeadProspect, ProspectIdentityKind, ProspectStatus
from app.services.revenue_engine.enterprise.events import EAEvent, record
from app.services.revenue_engine.outreach import valid_email
from app.services.revenue_engine.suppression import is_email_suppressed

STAKEHOLDER_ROLES = frozenset(
    {"buyer", "champion", "user", "security", "procurement", "executive", "unknown"}
)
SOURCE_TYPE = "enterprise_operator"


class StakeholderError(ValueError):
    pass


@dataclass
class StakeholderUpdate:
    stakeholder: EnterpriseStakeholder
    prospect: LeadProspect | None
    created_prospect: bool
    suppressed: bool


def _split(name: str) -> tuple[str | None, str | None]:
    parts = name.split()
    if not parts:
        return None, None
    return parts[0][:100], (" ".join(parts[1:])[:100] or None)


async def update_stakeholder(
    db: AsyncSession,
    stakeholder: EnterpriseStakeholder,
    *,
    email: str | None = None,
    clear_email: bool = False,
    role: str | None = None,
    actor: str = "operator",
) -> StakeholderUpdate:
    """Set role and/or the operator-entered email (create/link prospect). Flushes."""
    if role is not None:
        if role not in STAKEHOLDER_ROLES:
            raise StakeholderError(f"unknown role: {role}")
        stakeholder.role = role
    prospect: LeadProspect | None = None
    created = False
    if clear_email:
        stakeholder.prospect_id = None
    elif email is not None:
        address = email.strip()
        if not valid_email(address):
            raise StakeholderError("invalid email")
        account = await db.get(EnterpriseAccount, stakeholder.account_id)
        prospect = (
            await db.execute(
                select(LeadProspect)
                .where(
                    LeadProspect.workspace_id == stakeholder.workspace_id,
                    LeadProspect.email_hash == hash_value(address),
                )
                .order_by(LeadProspect.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
        if prospect is None:
            first, last = _split(stakeholder.name)
            prospect = LeadProspect(
                workspace_id=stakeholder.workspace_id,
                identity_kind=ProspectIdentityKind.EMAIL,
                first_name=first,
                last_name=last,
                full_name=stakeholder.name[:255],
                title=stakeholder.title,
                email=address,
                email_hash=hash_value(address),
                company_name=account.name if account else None,
                website_url=account.website_url if account else None,
                source_type=SOURCE_TYPE,
                provenance={
                    "source": SOURCE_TYPE,
                    "entered_by": actor,
                    "account_id": str(stakeholder.account_id),
                    "stakeholder_id": str(stakeholder.id),
                },
                status=ProspectStatus.ENRICHED,
            )
            db.add(prospect)
            await db.flush()
            created = True
        stakeholder.prospect_id = prospect.id
    else:
        prospect = (
            await db.get(LeadProspect, stakeholder.prospect_id) if stakeholder.prospect_id else None
        )
    suppressed = False
    if prospect is not None and prospect.email:
        suppressed = prospect.status == ProspectStatus.SUPPRESSED or await is_email_suppressed(
            db, stakeholder.workspace_id, prospect.email
        )
        if suppressed and prospect.status != ProspectStatus.SUPPRESSED:
            prospect.status = ProspectStatus.SUPPRESSED
            prospect.suppression_reason = prospect.suppression_reason or "email_suppressed"
    record(
        db,
        workspace_id=stakeholder.workspace_id,
        event=EAEvent.CONTROL,
        account_id=stakeholder.account_id,
        prospect_id=prospect.id if prospect else None,
        payload={
            "stakeholder_id": str(stakeholder.id),
            "changes": {
                "role": role,
                "email_set": email is not None and not clear_email,
                "email_cleared": clear_email,
            },
            "created_prospect": created,
            "suppressed": suppressed,
            "actor": actor,
        },
    )
    await db.flush()
    return StakeholderUpdate(stakeholder, prospect, created, suppressed)


async def get_stakeholder(
    db: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID, stakeholder_id: uuid.UUID
) -> EnterpriseStakeholder | None:
    sh = await db.get(EnterpriseStakeholder, stakeholder_id)
    if sh is None or sh.workspace_id != workspace_id or sh.account_id != account_id:
        return None
    return sh
