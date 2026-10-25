"""Shared tokens for outreach emails: reply routing + one-click unsubscribe.

* Reply routing: outreach sets ``Reply-To: <local>+re-<enrollment_id_hex>@<domain>``
  (plus-addressing on the configured ``sender.reply_to`` inbox). The inbound
  handler parses the token back to the enrollment; if the token is missing
  (client stripped it) it falls back to the sender-address lookup hash.
* Unsubscribe: a signed JWT (``secret_key``) carrying workspace + email hash +
  prospect id; verified by the public unsubscribe endpoint. No plaintext email
  is embedded in the link.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.core.config import settings
from app.core.encryption import hash_value

_REPLY_TOKEN_RE = re.compile(r"\+re-([0-9a-f]{32})@", re.IGNORECASE)
_UNSUB_AUDIENCE = "revenue_engine_unsubscribe"
UNSUBSCRIBE_TTL = timedelta(days=365 * 2)


def build_reply_to(reply_to: str | None, enrollment_id: uuid.UUID) -> str | None:
    """Plus-address ``reply_to`` with the enrollment token (None if unset)."""
    if not reply_to or "@" not in reply_to:
        return None
    local, domain = reply_to.rsplit("@", 1)
    local = local.split("+", 1)[0]
    return f"{local}+re-{enrollment_id.hex}@{domain}"


def parse_reply_token(addresses: list[str] | str | None) -> uuid.UUID | None:
    """Extract the enrollment id from any recipient address, if present."""
    if not addresses:
        return None
    for address in [addresses] if isinstance(addresses, str) else addresses:
        match = _REPLY_TOKEN_RE.search(address or "")
        if match:
            return uuid.UUID(hex=match.group(1))
    return None


def create_unsubscribe_token(
    *, workspace_id: uuid.UUID, email: str, prospect_id: uuid.UUID | None = None
) -> str:
    payload: dict[str, Any] = {
        "aud": _UNSUB_AUDIENCE,
        "ws": str(workspace_id),
        "eh": hash_value(email),
        "pid": str(prospect_id) if prospect_id else None,
        "exp": datetime.now(UTC) + UNSUBSCRIBE_TTL,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def verify_unsubscribe_token(token: str) -> dict[str, Any] | None:
    """Return ``{"workspace_id", "email_hash", "prospect_id"}`` or None if invalid."""
    try:
        data = jwt.decode(
            token, settings.secret_key, algorithms=[settings.algorithm], audience=_UNSUB_AUDIENCE
        )
    except jwt.PyJWTError:
        return None
    try:
        return {
            "workspace_id": uuid.UUID(data["ws"]),
            "email_hash": str(data["eh"]),
            "prospect_id": uuid.UUID(data["pid"]) if data.get("pid") else None,
        }
    except (KeyError, ValueError, TypeError):
        return None
