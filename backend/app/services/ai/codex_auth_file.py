"""Refresh the local Codex CLI login and write it back in the CLI's own shape.

OpenAI rotates refresh tokens, so refreshing in memory only would leave the
Codex CLI holding a dead refresh token. Instead the rotated tokens are written
back to the same ``auth.json`` (same keys, ``last_refresh`` updated) so both the
CLI and the app stay logged in. The write is atomic (temp file + ``os.replace``,
0600), serialized across processes by an ``fcntl`` lock, and the previous file
is copied once to ``auth.json.tribunal-backup``. Token values are never logged.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings

_DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
BACKUP_SUFFIX = ".tribunal-backup"
LOCK_SUFFIX = ".tribunal-lock"


class CodexAuthRefreshError(RuntimeError):
    """Refresh failed; the message never contains token material."""


async def request_refresh(refresh_token: str) -> dict[str, Any]:
    """POST the refresh grant; return the token JSON (access/refresh/id tokens)."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                settings.openai_oauth_token_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": settings.openai_oauth_client_id or _DEFAULT_CLIENT_ID,
                },
            )
    except httpx.RequestError as exc:
        raise CodexAuthRefreshError(f"refresh request failed: {type(exc).__name__}") from exc
    if response.status_code != httpx.codes.OK:
        raise CodexAuthRefreshError(f"refresh rejected with HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise CodexAuthRefreshError("refresh returned invalid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise CodexAuthRefreshError("refresh returned no access token")
    return data


def _lock(path: Path) -> int:
    fd = os.open(f"{path}{LOCK_SUFFIX}", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _unlock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    backup = Path(f"{path}{BACKUP_SUFFIX}")
    if not backup.exists():
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


async def refresh_and_write_back(path: Path, *, is_fresh: Any) -> dict[str, Any]:
    """Refresh the file's tokens under a cross-process lock; return the new ``tokens``.

    ``is_fresh(tokens)`` lets the caller skip the network call when another
    process already refreshed the file while we waited for the lock.
    """
    fd = await asyncio.to_thread(_lock, path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(tokens, dict):
            raise CodexAuthRefreshError("auth file has no tokens")
        if is_fresh(tokens):
            return tokens
        refresh_token = tokens.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise CodexAuthRefreshError("auth file has no refresh token")
        new = await request_refresh(refresh_token)
        tokens = dict(tokens)
        tokens["access_token"] = new["access_token"]
        for key in ("refresh_token", "id_token"):
            if isinstance(new.get(key), str) and new[key]:
                tokens[key] = new[key]
        data = dict(data)
        data["tokens"] = tokens
        data["last_refresh"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        _write_atomic(path, data)
        return tokens
    finally:
        _unlock(fd)
