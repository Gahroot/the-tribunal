"""Komendly voice bridge models (Kly lead hand-off + call outcome event log)."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encryption import EncryptedString
from app.db.base import Base


class KomendlyBridgeLead(Base):
    """One decision per Kly ``external_id``; also caches the phone line type."""

    __tablename__ = "komendly_bridge_leads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    phone_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    line_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    campaign_contact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("campaign_contacts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # v1.1: Komendly texts sent via /sms: [{"hash", "message_id", "at"}] (limit + idempotency).
    sms_sends: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class KomendlyBridgeEvent(Base):
    """Append-only audit log of bridge decisions and call outcomes (id = cursor)."""

    __tablename__ = "komendly_bridge_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    email: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # v1.1 text delivery (gift_yes / info_requested only).
    delivery: Mapped[str | None] = mapped_column(String(10), nullable=True)
    sms_phone: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    sms_phone_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False, index=True
    )
