"""Read-only use of EZ Coder's ChatGPT/Codex subscription login.

``~/.ezcoder/auth.json`` (or ``EZCODER_AUTH_FILE``) holds an ``openai`` entry
with ``accessToken``, ``refreshToken``, ``expiresAt`` (ms epoch) and
``accountId``. EZ Coder refreshes it itself, so this module never refreshes or
writes the file: a refresh would rotate the token and log EZ Coder out. An
expired token (2-minute margin) is skipped. Token values are never logged.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from app.core.config import settings

logger = structlog.get_logger()

EZCODER_SOURCE = "ezcoder_auth_file"
_EXPIRY_MARGIN_MS = 2 * 60 * 1000


@dataclass(frozen=True, slots=True)
class EzcoderLogin:
    """Token material from the EZ Coder login. Never log ``access_token``."""

    access_token: str
    account_id: str | None
    expires_at: int | None


@dataclass(slots=True)
class _Cache:
    key: tuple[str, int] | None = None
    login: EzcoderLogin | None = None


_cache = _Cache()


def ezcoder_auth_file_path() -> Path:
    """``EZCODER_AUTH_FILE`` or ``~/.ezcoder/auth.json``."""
    if settings.ezcoder_auth_file:
        return Path(settings.ezcoder_auth_file).expanduser()
    return Path.home() / ".ezcoder" / "auth.json"


def _parse(data: Any) -> EzcoderLogin | None:
    entry = data.get("openai") if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    token = entry.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        return None
    account = entry.get("accountId")
    expires = entry.get("expiresAt")
    return EzcoderLogin(
        access_token=token.strip(),
        account_id=account if isinstance(account, str) and account else None,
        expires_at=int(expires) if isinstance(expires, int | float) else None,
    )


def load_ezcoder_login() -> EzcoderLogin | None:
    """Return the login if enabled, readable and not expired; else ``None``."""
    if not settings.ai_local_ezcoder_auth:
        return None
    path = ezcoder_auth_file_path()
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if _cache.key != key:
        login: EzcoderLogin | None = None
        try:
            login = _parse(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            logger.warning("ezcoder_auth_file_unreadable", error_type=type(exc).__name__)
        _cache.key = key
        _cache.login = login
    login = _cache.login
    if login is None:
        return None
    if login.expires_at is not None and login.expires_at <= time.time() * 1000 + _EXPIRY_MARGIN_MS:
        return None
    return login
