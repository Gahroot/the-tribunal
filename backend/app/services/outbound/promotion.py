"""Promote enriched lead prospects into CRM contacts.

Closes the missing "prospect -> Contact" path. For a qualified/enriched
:class:`LeadProspect` it:

* Checks suppression/opt-out (phone on the global opt-out list) before creating
  anything.
* Creates (or reuses, by ``phone_hash``) a :class:`Contact`, copying the ad
  evidence — including the **specific ad to reference** — into
  ``business_intel`` so outreach is concrete.
* Applies tags (``ad-library``, ``stale-creative``, ``long-runner``,
  ``no-testing``) so these contacts are filterable.
* Links ``lead_prospects.contact_id`` + stamps ``promoted_at``.
* Optionally opens an :class:`Opportunity` in the workspace's default pipeline.

By default a prospect with no phone after enrichment is skipped with a clear
reason. Callers that work email-first (the revenue engine) pass
``allow_email_only=True``: the contact is then matched/created by
``email_hash`` and gated on the workspace email suppression list instead of
the phone opt-out list.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_phone, hash_value
from app.models.contact import Contact
from app.models.lead_prospect import LeadProspect, ProspectStatus
from app.models.opportunity import Opportunity
from app.models.pipeline import Pipeline, PipelineStage
from app.services.opportunities import ensure_default_pipeline
from app.services.rate_limiting.opt_out_manager import OptOutManager
from app.services.tags.tag_service import TagService

logger = structlog.get_logger()

_DEFAULT_TAGS = ("ad-library",)


@dataclass(slots=True)
class PromotionResult:
    """Outcome of promoting one prospect."""

    prospect_id: uuid.UUID
    promoted: bool
    contact_id: int | None = None
    opportunity_id: uuid.UUID | None = None
    skipped_reason: str | None = None


class ProspectPromotionService:
    """Promote enriched prospects into CRM contacts (+ optional opportunity)."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._opt_out = OptOutManager()
        self._tags = TagService(db)
        self._logger = logger.bind(component="prospect_promotion")

    async def promote(
        self,
        prospect: LeadProspect,
        *,
        create_opportunity: bool = False,
        extra_tags: list[str] | None = None,
        allow_email_only: bool = False,
        contact_source: str = "ad_library",
        default_tags: tuple[str, ...] | None = None,
        opportunity_source: str = "ad_library",
        opportunity_name: str | None = None,
        opportunity_description: str | None = None,
        opportunity_amount: float | None = None,
    ) -> PromotionResult:
        """Promote one prospect into a Contact. Flushes; does not commit."""
        log = self._logger.bind(prospect_id=str(prospect.id))

        if prospect.contact_id is not None:
            return PromotionResult(
                prospect_id=prospect.id,
                promoted=False,
                contact_id=prospect.contact_id,
                skipped_reason="already_promoted",
            )

        if prospect.status == ProspectStatus.SUPPRESSED:
            return PromotionResult(
                prospect_id=prospect.id, promoted=False, skipped_reason="suppressed"
            )

        phone = prospect.phone_number
        if not phone and not (allow_email_only and prospect.email):
            return PromotionResult(
                prospect_id=prospect.id, promoted=False, skipped_reason="no_phone"
            )

        if not phone and prospect.email:
            from app.services.revenue_engine.suppression import is_email_suppressed

            if await is_email_suppressed(self._db, prospect.workspace_id, prospect.email):
                prospect.status = ProspectStatus.SUPPRESSED
                prospect.suppression_reason = "email_suppressed"
                log.info("promotion_suppressed_email")
                return PromotionResult(
                    prospect_id=prospect.id, promoted=False, skipped_reason="email_suppressed"
                )

        # Suppression / opt-out gate.
        if phone and await self._opt_out.check_opt_out(prospect.workspace_id, phone, self._db):
            prospect.status = ProspectStatus.SUPPRESSED
            prospect.suppression_reason = "global_opt_out"
            log.info("promotion_suppressed_opt_out")
            return PromotionResult(
                prospect_id=prospect.id, promoted=False, skipped_reason="opt_out"
            )

        contact = await self._find_or_create_contact(prospect, phone, source=contact_source)
        await self._db.flush()

        base_tags = list(_DEFAULT_TAGS if default_tags is None else default_tags)
        tags = base_tags + _signal_tags(prospect) + list(extra_tags or [])
        await self._tags.add_tags_to_contact(
            workspace_id=prospect.workspace_id,
            contact_id=contact.id,
            names=tags,
        )

        opportunity_id: uuid.UUID | None = None
        if create_opportunity:
            opportunity = await self._open_opportunity(
                prospect,
                contact,
                source=opportunity_source,
                name=opportunity_name,
                description=opportunity_description,
                amount=opportunity_amount,
            )
            opportunity_id = opportunity.id if opportunity else None

        # Link + stamp the prospect.
        prospect.contact_id = contact.id
        prospect.promoted_at = datetime.now(UTC)
        prospect.status = ProspectStatus.CONVERTED
        await self._db.flush()

        log.info(
            "prospect_promoted",
            contact_id=contact.id,
            opportunity_id=str(opportunity_id) if opportunity_id else None,
        )
        return PromotionResult(
            prospect_id=prospect.id,
            promoted=True,
            contact_id=contact.id,
            opportunity_id=opportunity_id,
        )

    async def _find_or_create_contact(
        self, prospect: LeadProspect, phone: str | None, *, source: str = "ad_library"
    ) -> Contact:
        """Reuse an existing contact by phone_hash (or email_hash), else create one."""
        if phone:
            match = Contact.phone_hash == hash_phone(phone)
        else:
            match = Contact.email_hash == hash_value(prospect.email or "")
        existing = await self._db.execute(
            select(Contact)
            .where(Contact.workspace_id == prospect.workspace_id, match)
            .order_by(Contact.id.asc())
            .limit(1)
        )
        contact = existing.scalar_one_or_none()
        business_intel = _build_business_intel(prospect)

        if contact is not None:
            # Merge ad intel onto the existing contact without clobbering.
            merged = dict(contact.business_intel or {})
            merged.setdefault("ad_library", business_intel["ad_library"])
            contact.business_intel = merged
            if prospect.lead_score > (contact.lead_score or 0):
                contact.lead_score = prospect.lead_score
            # Contact.website_url is String(500); the prospect column is wider.
            contact.website_url = contact.website_url or (
                prospect.website_url[:500] if prospect.website_url else None
            )
            contact.linkedin_url = contact.linkedin_url or prospect.linkedin_url
            return contact

        contact = Contact(
            workspace_id=prospect.workspace_id,
            first_name=_first_name(prospect),
            last_name=prospect.last_name,
            email=prospect.email,
            phone_number=phone,
            company_name=prospect.company_name,
            website_url=prospect.website_url[:500] if prospect.website_url else None,
            linkedin_url=prospect.linkedin_url,
            status="new",
            source=source,
            lead_score=prospect.lead_score,
            enrichment_status="enriched" if prospect.last_enriched_at else "pending",
            enriched_at=prospect.last_enriched_at,
            business_intel=business_intel,
        )
        self._db.add(contact)
        return contact

    async def _open_opportunity(
        self,
        prospect: LeadProspect,
        contact: Contact,
        *,
        source: str = "ad_library",
        name: str | None = None,
        description: str | None = None,
        amount: float | None = None,
    ) -> Opportunity | None:
        """Open an opportunity in the workspace's default pipeline."""
        pipeline_result = await self._db.execute(
            select(Pipeline)
            .where(Pipeline.workspace_id == prospect.workspace_id, Pipeline.is_active.is_(True))
            .order_by(Pipeline.created_at.asc())
            .limit(1)
        )
        pipeline = pipeline_result.scalar_one_or_none()
        if pipeline is None:
            # Self-heal: a workspace should always have a default pipeline, but
            # older workspaces may predate provisioning. Create one so the
            # opportunity lands in a real pipeline instead of being dropped.
            self._logger.info(
                "promotion_provisioning_default_pipeline",
                workspace_id=str(prospect.workspace_id),
            )
            pipeline = await ensure_default_pipeline(self._db, prospect.workspace_id)
        stage_result = await self._db.execute(
            select(PipelineStage)
            .where(PipelineStage.pipeline_id == pipeline.id)
            .order_by(PipelineStage.order.asc())
            .limit(1)
        )
        stage = stage_result.scalar_one_or_none()

        company = prospect.company_name or contact.company_name or "Ad-library lead"
        opportunity = Opportunity(
            workspace_id=prospect.workspace_id,
            pipeline_id=pipeline.id,
            stage_id=stage.id if stage else None,
            primary_contact_id=contact.id,
            name=(name or f"Ad creative testing — {company}")[:255],
            description=(description or _opportunity_description(prospect))[:2000],
            amount=amount,
            probability=stage.probability if stage else 0,
            source=source,
            status="open",
        )
        self._db.add(opportunity)
        await self._db.flush()
        return opportunity


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _first_name(prospect: LeadProspect) -> str:
    """Resolve a non-null first name (Contact requires one)."""
    if prospect.first_name:
        return prospect.first_name[:100]
    if prospect.full_name:
        return prospect.full_name.split()[0][:100]
    if prospect.company_name:
        return prospect.company_name[:100]
    return "Lead"


def _ad_signal(prospect: LeadProspect) -> dict[str, Any]:
    """Return the ad-signal evidence blob from a prospect, if present."""
    for item in prospect.evidence or []:
        if isinstance(item, dict) and item.get("type") == "ad_signal":
            return item
    return {}


def _build_business_intel(prospect: LeadProspect) -> dict[str, Any]:
    """Carry the ad signal + the specific ad to reference into business_intel."""
    signal = _ad_signal(prospect)
    return {
        "ad_library": {
            "platform": signal.get("platform"),
            "opportunity_score": signal.get("opportunity_score"),
            "longest_running_active_days": signal.get("longest_running_active_days"),
            "distinct_creative_count": signal.get("distinct_creative_count"),
            "creative_refresh_rate": signal.get("creative_refresh_rate"),
            "continuity_score": signal.get("continuity_score"),
            "reasons": signal.get("reasons", []),
            # The exact ad outreach can reference.
            "example_creative": signal.get("example_creative"),
            "page_url": signal.get("page_url"),
        }
    }


def _signal_tags(prospect: LeadProspect) -> list[str]:
    """Derive descriptive tags from the ad signal."""
    signal = _ad_signal(prospect)
    if not signal:
        return []
    tags: list[str] = []
    if (signal.get("longest_running_active_days") or 0) >= 90:
        tags.append("long-runner")
    if (signal.get("distinct_creative_count") or 99) <= 3:
        tags.append("stale-creative")
    if (signal.get("creative_refresh_rate") or 99) < 1.0:
        tags.append("no-testing")
    return tags


def _opportunity_description(prospect: LeadProspect) -> str:
    """Human-readable opportunity description naming the specific ad."""
    signal = _ad_signal(prospect)
    reasons = signal.get("reasons") or []
    example = signal.get("example_creative") or {}
    parts: list[str] = []
    if reasons:
        parts.append(" ".join(reasons))
    running = example.get("running_days")
    snippet = example.get("body_snippet")
    if running and snippet:
        parts.append(f'Reference ad ({running}d running): "{snippet}"')
    elif running:
        parts.append(f"Reference ad running {running} days.")
    return " ".join(parts) or "Ad-library prospect: consistent spender, low creative iteration."
