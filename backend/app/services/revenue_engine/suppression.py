"""Workspace email do-not-contact list (unsubscribe / bounce / complaint)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import hash_value
from app.models.revenue_engine_event import EmailSuppression

SUPPRESSION_REASONS = frozenset(
    {"unsubscribe", "bounce", "complaint", "manual", "reply_opt_out", "global"}
)


async def is_email_suppressed(db: AsyncSession, workspace_id: uuid.UUID, email: str | None) -> bool:
    """True when ``email`` is on the workspace's suppression list."""
    if not email or not email.strip():
        return False
    stmt = select(EmailSuppression.id).where(
        EmailSuppression.workspace_id == workspace_id,
        EmailSuppression.email_hash == hash_value(email),
    )
    return (await db.execute(stmt)).first() is not None


async def suppress_email(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    email: str,
    *,
    reason: str,
    source: str | None = None,
) -> None:
    """Idempotently add ``email`` to the suppression list."""
    if reason not in SUPPRESSION_REASONS:
        raise ValueError(f"unknown suppression reason: {reason}")
    stmt = (
        insert(EmailSuppression)
        .values(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            email_hash=hash_value(email),
            reason=reason,
            source=source,
        )
        .on_conflict_do_nothing(constraint="uq_email_suppressions_ws_hash")
    )
    await db.execute(stmt)
