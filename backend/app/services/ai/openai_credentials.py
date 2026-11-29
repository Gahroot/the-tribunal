"""OpenAI credential helpers.

Supports classic API keys, workspace OpenAI integrations, and OpenAI OAuth
access tokens with refresh-token renewal. Bearer values are intentionally never
logged by this module.

Text AI (``create_openai_client``) runs on the ChatGPT/Codex subscription by
default. Outside a workspace scope the global credential order is (see
``settings.ai_provider``):

1. ``OPENAI_OAUTH_ACCESS_TOKEN`` / ``OPENAI_OAUTH_REFRESH_TOKEN``;
2. the local Codex CLI login (``~/.codex/auth.json`` or ``CODEX_AUTH_FILE``),
   refreshed when expired and written back in the CLI's shape
   (``CODEX_AUTH_FILE_REFRESH``, default on; see ``codex_auth_file``);
3. EZ Coder's login (``~/.ezcoder/auth.json`` or ``EZCODER_AUTH_FILE``),
   strictly read-only, used only while unexpired;
4. ``OPENAI_API_KEY`` only when ``OPENAI_ALLOW_API_KEY_FALLBACK=true``
   (or first, when ``AI_PROVIDER=api_key``).

Embeddings and audio cannot use the Codex route; they use
``create_openai_api_key_client`` and degrade when no API key exists.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog
from openai import AsyncOpenAI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.workspace import WorkspaceIntegration

logger = structlog.get_logger()

_OPENAI_INTEGRATION_TYPE = "openai"
_OPENAI_JWT_AUTH_CLAIM = "https://api.openai.com/auth"
_DEFAULT_OPENAI_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_DEFAULT_OPENAI_OAUTH_ORIGINATOR = "codex_cli_rs"
_DEFAULT_OPENAI_OAUTH_USER_AGENT = f"{_DEFAULT_OPENAI_OAUTH_ORIGINATOR}/0.0.0"
_OAUTH_REFRESH_WINDOW_MS = 5 * 60 * 1000


class OpenAICredentialError(RuntimeError):
    """Raised when usable OpenAI credentials cannot be resolved."""


@dataclass(frozen=True, slots=True)
class OpenAICredentialContext:
    """Resolved OpenAI credential metadata.

    ``bearer_token`` is the only secret-bearing field. Do not log or serialize the
    full object. Log only ``source``, ``account_id``, ``organization_id``, and
    ``expires_at`` when needed.
    """

    bearer_token: str
    source: str
    account_id: str | None = None
    organization_id: str | None = None
    expires_at: int | None = None
    is_oauth: bool = False
    refresh_token: str | None = None

    def openai_headers(self) -> dict[str, str]:
        """Build OpenAI API headers for this context."""
        headers = {"Authorization": f"Bearer {self.bearer_token}"}
        if self.organization_id:
            headers["OpenAI-Organization"] = self.organization_id
        if self.is_oauth:
            headers["originator"] = (
                settings.openai_oauth_originator or _DEFAULT_OPENAI_OAUTH_ORIGINATOR
            )
            headers["User-Agent"] = (
                settings.openai_oauth_user_agent or _DEFAULT_OPENAI_OAUTH_USER_AGENT
            )
            if self.account_id:
                headers["ChatGPT-Account-ID"] = self.account_id
        return headers


@dataclass(frozen=True, slots=True)
class _CredentialResolution:
    """Internal credential result plus optional encrypted-credential updates."""

    context: OpenAICredentialContext
    updated_credentials: dict[str, Any] | None = None


def get_openai_bearer_token() -> str:
    """Return the global env bearer token for realtime voice (OAuth first).

    Text AI must not use this; call ``create_openai_client()`` instead.
    """
    return settings.openai_oauth_access_token or settings.openai_api_key


def is_openai_configured() -> bool:
    """Return whether a global env OpenAI credential exists (realtime voice)."""
    return bool(get_openai_bearer_token())


# --- global text credentials (Codex subscription first) ----------------------

_GlobalTextSource = Literal["env_oauth", "codex_auth_file", "ezcoder_auth_file", "api_key"]
_CODEX_AUTH_FILE_SOURCE = "codex_cli_auth_file"


@dataclass(slots=True)
class _AuthFileCache:
    key: tuple[str, int] | None = None
    context: OpenAICredentialContext | None = None
    refreshed: OpenAICredentialContext | None = None
    # Set when refreshing this file version failed, so callers skip to the next
    # source instead of retrying a dead refresh token on every request.
    refresh_failed: bool = False


_auth_file_cache = _AuthFileCache()
_env_oauth_cache: dict[str, OpenAICredentialContext] = {}
_refresh_lock = asyncio.Lock()
_expired_auth_file_logged = False


def codex_auth_file_path() -> Path:
    """Path of the local Codex CLI login (``CODEX_AUTH_FILE`` or ``~/.codex/auth.json``)."""
    if settings.codex_auth_file:
        return Path(settings.codex_auth_file).expanduser()
    return Path.home() / ".codex" / "auth.json"


def load_codex_auth_file() -> OpenAICredentialContext | None:
    """Read the local Codex CLI login. Re-reads only when the file changes.

    Returns ``None`` when disabled, missing, unreadable, or without a token. The
    file's contents are never logged; only ``codex_auth_file`` writes it (on refresh).
    """
    if not settings.ai_local_codex_cli:
        return None
    path = codex_auth_file_path()
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if _auth_file_cache.key == key:
        return _auth_file_cache.context
    context: OpenAICredentialContext | None = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("codex_auth_file_unreadable", error_type=type(exc).__name__)
    else:
        context = _context_from_codex_auth(data)
    _auth_file_cache.key = key
    _auth_file_cache.context = context
    _auth_file_cache.refreshed = None
    _auth_file_cache.refresh_failed = False
    return context


def _context_from_codex_auth(data: object) -> OpenAICredentialContext | None:
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, dict):
        return None
    access_token = _string_value(tokens.get("access_token"))
    if not access_token:
        return None
    id_token = _string_value(tokens.get("id_token"))
    account_id = (
        _string_value(tokens.get("account_id"))
        or (_extract_openai_account_id(id_token) if id_token else None)
        or _extract_openai_account_id(access_token)
    )
    exp = _int_value(_decode_jwt_payload(access_token).get("exp"))
    return OpenAICredentialContext(
        bearer_token=access_token,
        source=_CODEX_AUTH_FILE_SOURCE,
        account_id=account_id,
        expires_at=exp * 1000 if exp is not None else None,
        is_oauth=True,
        refresh_token=_string_value(tokens.get("refresh_token")),
    )


def _global_text_sources() -> list[_GlobalTextSource]:
    codex: list[_GlobalTextSource] = ["env_oauth", "codex_auth_file", "ezcoder_auth_file"]
    if settings.ai_provider == "api_key":
        return ["api_key", *codex]
    if settings.openai_allow_api_key_fallback:
        return [*codex, "api_key"]
    return codex


def _source_available(source: _GlobalTextSource) -> bool:
    if source == "env_oauth":
        return bool(settings.openai_oauth_access_token or settings.openai_oauth_refresh_token)
    if source == "codex_auth_file":
        return _codex_auth_file_usable()
    if source == "ezcoder_auth_file":
        from app.services.ai.ezcoder_auth import load_ezcoder_login

        return load_ezcoder_login() is not None
    return bool(settings.openai_api_key)


def _codex_auth_file_usable() -> bool:
    context = load_codex_auth_file()
    if context is None or _auth_file_cache.refresh_failed:
        return False
    if not _requires_refresh(context.expires_at, require_fresh=True):
        return True
    return settings.codex_auth_file_refresh and bool(context.refresh_token)


def _ezcoder_context() -> OpenAICredentialContext:
    from app.services.ai.ezcoder_auth import EZCODER_SOURCE, load_ezcoder_login

    login = load_ezcoder_login()
    if login is None:
        raise OpenAICredentialError("EZ Coder login is missing or expired")
    return OpenAICredentialContext(
        bearer_token=login.access_token,
        source=EZCODER_SOURCE,
        account_id=login.account_id or _extract_openai_account_id(login.access_token),
        expires_at=login.expires_at,
        is_oauth=True,
    )


def _first_global_text_source() -> _GlobalTextSource | None:
    return next((src for src in _global_text_sources() if _source_available(src)), None)


def is_text_ai_configured() -> bool:
    """Return whether text AI has a usable credential (scope or global order)."""
    return _scoped_credentials.get() is not None or _first_global_text_source() is not None


async def _fresh_env_oauth_context() -> OpenAICredentialContext:
    cache_key = settings.openai_oauth_access_token or settings.openai_oauth_refresh_token
    cached = _env_oauth_cache.get(cache_key)
    if cached is not None and not _requires_refresh(cached.expires_at, require_fresh=True):
        return cached
    async with _refresh_lock:
        resolution = await _resolve_credentials_dict(
            {
                "access_token": settings.openai_oauth_access_token,
                "refresh_token": settings.openai_oauth_refresh_token,
                "expires_at": settings.openai_oauth_expires_at,
                "account_id": settings.openai_oauth_account_id,
            },
            source_base="env",
            require_fresh=True,
        )
    _env_oauth_cache.clear()
    _env_oauth_cache[cache_key] = resolution.context
    return resolution.context


async def _fresh_codex_auth_file_context() -> OpenAICredentialContext:
    global _expired_auth_file_logged
    context = load_codex_auth_file()
    if context is None:
        raise OpenAICredentialError("Codex CLI login is not available")
    refreshed = _auth_file_cache.refreshed
    if refreshed is not None and not _requires_refresh(refreshed.expires_at, require_fresh=True):
        return refreshed
    if not _requires_refresh(context.expires_at, require_fresh=True):
        return context
    if not settings.codex_auth_file_refresh or not context.refresh_token:
        if not _expired_auth_file_logged:
            _expired_auth_file_logged = True
            logger.warning(
                "codex_auth_file_token_expired",
                hint="run `codex` to refresh the CLI login (CODEX_AUTH_FILE_REFRESH is off)",
            )
        raise OpenAICredentialError("Codex CLI login has expired; run `codex` to refresh it")
    from app.services.ai.codex_auth_file import CodexAuthRefreshError, refresh_and_write_back

    def _is_fresh(tokens: dict[str, Any]) -> bool:
        ctx = _context_from_codex_auth({"tokens": tokens})
        return ctx is not None and not _requires_refresh(ctx.expires_at, require_fresh=True)

    try:
        async with _refresh_lock:
            tokens = await refresh_and_write_back(codex_auth_file_path(), is_fresh=_is_fresh)
    except (CodexAuthRefreshError, OSError, ValueError) as exc:
        _auth_file_cache.refresh_failed = True
        logger.warning("codex_auth_file_refresh_failed", error=str(exc))
        raise OpenAICredentialError("Codex CLI login could not be refreshed") from exc
    fresh = _context_from_codex_auth({"tokens": tokens})
    if fresh is None:
        raise OpenAICredentialError("Codex CLI login refresh returned no token")
    # The file was rewritten; cache the result so the next call skips a re-read.
    _auth_file_cache.refreshed = fresh
    logger.info(
        "codex_auth_file_token_refreshed",
        account_id=fresh.account_id,
        expires_at=fresh.expires_at,
    )
    return fresh


async def _fresh_source_context(source: _GlobalTextSource) -> OpenAICredentialContext:
    if source == "env_oauth":
        return await _fresh_env_oauth_context()
    if source == "codex_auth_file":
        return await _fresh_codex_auth_file_context()
    if source == "ezcoder_auth_file":
        return _ezcoder_context()
    return OpenAICredentialContext(bearer_token=settings.openai_api_key, source="env_api_key")


async def resolve_global_text_credentials() -> OpenAICredentialContext:
    """Fresh global text credentials, trying each source in configured order."""
    last_error: OpenAICredentialError | None = None
    for source in _global_text_sources():
        if not _source_available(source):
            continue
        try:
            return await _fresh_source_context(source)
        except OpenAICredentialError as exc:
            logger.warning("openai_text_credential_source_unusable", source=source)
            last_error = exc
    raise last_error or OpenAICredentialError(
        "No ChatGPT/Codex subscription credential is configured for text AI"
    )


async def resolve_text_credentials(
    db: AsyncSession | None, workspace_id: uuid.UUID | None
) -> OpenAICredentialContext:
    """Workspace integration if present (errors propagate), else global text order."""
    if (
        db is not None
        and workspace_id is not None
        and await _get_workspace_openai_integration(db, workspace_id) is not None
    ):
        return await resolve_openai_credentials(db, workspace_id)
    return await resolve_global_text_credentials()


def _global_text_client(source: _GlobalTextSource) -> AsyncOpenAI:
    if source == "api_key":
        return AsyncOpenAI(api_key=settings.openai_api_key)
    from app.services.ai.codex_responses import create_codex_client

    if source == "codex_auth_file":
        initial = load_codex_auth_file()
    elif source == "ezcoder_auth_file":
        initial = _ezcoder_context()
    else:
        initial = OpenAICredentialContext(
            bearer_token=settings.openai_oauth_access_token,
            source="env_oauth",
            account_id=settings.openai_oauth_account_id
            or _extract_openai_account_id(settings.openai_oauth_access_token),
            is_oauth=True,
        )
    headers = initial.openai_headers() if initial else {}
    if not headers.get("Authorization", "").removeprefix("Bearer "):
        headers["Authorization"] = "Bearer pending-refresh"

    async def fresh_headers() -> dict[str, str]:
        # Fall through later subscription sources if this one stops working
        # (e.g. a dead refresh token); never fall through to an API key here.
        order = _global_text_sources()
        start = order.index(source) if source in order else 0
        last: OpenAICredentialError | None = None
        for candidate in order[start:]:
            if candidate == "api_key" or not _source_available(candidate):
                continue
            try:
                return (await _fresh_source_context(candidate)).openai_headers()
            except OpenAICredentialError as exc:
                logger.warning("openai_text_credential_source_unusable", source=candidate)
                last = exc
        raise last or OpenAICredentialError("No ChatGPT/Codex subscription credential")

    return create_codex_client(headers, auth=fresh_headers)


def create_openai_api_key_client() -> AsyncOpenAI | None:
    """API-key client for embeddings/audio, which the Codex route cannot serve.

    Uses a scoped workspace API key, else ``OPENAI_API_KEY``. Returns ``None``
    when no API key exists so callers can degrade.
    """
    scoped = _scoped_credentials.get()
    if scoped is not None and not scoped.is_oauth:
        return AsyncOpenAI(api_key=scoped.bearer_token, organization=scoped.organization_id)
    if settings.openai_api_key:
        return AsyncOpenAI(api_key=settings.openai_api_key)
    return None


# Workspace credentials for background AI work. Set by ``workspace_openai_scope``
# so services that call ``create_openai_client()`` pick up the workspace's own
# integration (e.g. the Codex/ChatGPT subscription sign-in) without threading
# a db session through every helper. Tasks copy the context, so concurrent
# ``asyncio.gather`` work inside a scope inherits it.
_scoped_credentials: ContextVar[OpenAICredentialContext | None] = ContextVar(
    "openai_scoped_credentials", default=None
)


def create_openai_client() -> AsyncOpenAI:
    """Create the shared text AI client.

    Inside ``workspace_openai_scope`` this uses the workspace's credentials;
    otherwise the global text order (Codex subscription first, see module doc).
    Raises ``OpenAICredentialError`` when nothing is configured.
    """
    scoped = _scoped_credentials.get()
    if scoped is not None:
        return client_for_credentials(scoped)
    source = _first_global_text_source()
    if source is None:
        raise OpenAICredentialError(
            "No ChatGPT/Codex subscription credential is configured for text AI"
        )
    return _global_text_client(source)


def has_workspace_openai_scope() -> bool:
    """Return whether a workspace credential scope is active (don't cache clients)."""
    return _scoped_credentials.get() is not None


def client_for_credentials(context: OpenAICredentialContext) -> AsyncOpenAI:
    """Return a text-capable client for resolved credentials.

    OAuth (Codex/ChatGPT subscription) tokens cannot call chat/responses on
    api.openai.com (missing ``model.request`` scope), so they go through the
    Codex Responses route adapter. API keys use the standard client.
    """
    if context.is_oauth:
        from app.services.ai.codex_responses import create_codex_client

        return create_codex_client(context.openai_headers())
    return AsyncOpenAI(api_key=context.bearer_token, organization=context.organization_id)


async def resolve_workspace_text_credentials(
    db: AsyncSession, workspace_id: uuid.UUID | None
) -> OpenAICredentialContext | None:
    """Resolve the workspace's own OpenAI integration, or ``None`` for global fallback."""
    if workspace_id is None:
        return None
    try:
        if await _get_workspace_openai_integration(db, workspace_id) is None:
            return None
        return await resolve_openai_credentials(db, workspace_id)
    except Exception as exc:
        # Background AI must not fail outright on a broken workspace integration;
        # fall back to the global credentials and leave a trace.
        logger.warning(
            "openai_workspace_credentials_unavailable",
            workspace_id=str(workspace_id),
            error_type=type(exc).__name__,
        )
        return None


async def create_openai_client_for_workspace(
    db: AsyncSession, workspace_id: uuid.UUID | None
) -> AsyncOpenAI:
    """Client for background AI on behalf of a workspace, falling back to global."""
    context = await resolve_workspace_text_credentials(db, workspace_id)
    return client_for_credentials(context) if context else create_openai_client()


@contextmanager
def openai_credentials_scope(context: OpenAICredentialContext | None) -> Iterator[None]:
    """Make ``create_openai_client()`` use ``context`` within this block (None = no-op)."""
    if context is None:
        yield
        return
    token = _scoped_credentials.set(context)
    try:
        yield
    finally:
        _scoped_credentials.reset(token)


@asynccontextmanager
async def workspace_openai_scope(
    db: AsyncSession, workspace_id: uuid.UUID | None
) -> AsyncIterator[None]:
    """Resolve a workspace's credentials and scope ``create_openai_client()`` to them."""
    context = await resolve_workspace_text_credentials(db, workspace_id)
    with openai_credentials_scope(context):
        yield


async def get_workspace_openai_bearer_token(
    db: AsyncSession,
    workspace_id: uuid.UUID,
) -> str:
    """Return the best OpenAI bearer token for a workspace-aware voice session."""
    return (await resolve_openai_credentials(db, workspace_id)).bearer_token


async def resolve_openai_credentials(
    db: AsyncSession | None = None,
    workspace_id: uuid.UUID | None = None,
    *,
    require_fresh: bool = True,
) -> OpenAICredentialContext:
    """Resolve the best OpenAI credential for a workspace-aware request.

    Resolution order:
    1. Active ``WorkspaceIntegration`` credentials for ``integration_type=openai``
       when ``db`` and ``workspace_id`` are provided.
    2. Global environment settings.

    Workspace credentials only fall back to environment credentials when the
    workspace integration is absent or contains no usable credential material. If
    a workspace explicitly configured expired OAuth credentials that cannot be
    refreshed, the resolver raises a generic credential error instead of silently
    using another workspace/global identity.
    """
    if db is not None and workspace_id is not None:
        integration = await _get_workspace_openai_integration(db, workspace_id)
        if integration is not None:
            resolution = await _resolve_credentials_dict(
                integration.credentials,
                source_base="workspace",
                require_fresh=require_fresh,
            )
            if resolution.updated_credentials is not None:
                integration.credentials = resolution.updated_credentials
                await db.commit()
                logger.info(
                    "openai_workspace_oauth_refreshed",
                    workspace_id=str(workspace_id),
                    source=resolution.context.source,
                    account_id=resolution.context.account_id,
                    expires_at=resolution.context.expires_at,
                )
            return resolution.context

    return await _resolve_env_credentials(require_fresh=require_fresh)


async def refresh_openai_oauth_token(refresh_token: str) -> OpenAICredentialContext:
    """Refresh an OpenAI OAuth access token using the Codex OAuth client."""
    client_id = settings.openai_oauth_client_id or _DEFAULT_OPENAI_OAUTH_CLIENT_ID

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                settings.openai_oauth_token_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                },
            )
    except httpx.RequestError as exc:
        logger.warning(
            "openai_oauth_refresh_request_failed",
            error_type=type(exc).__name__,
        )
        raise OpenAICredentialError("OpenAI OAuth credentials could not be refreshed") from exc

    if response.status_code != httpx.codes.OK:
        logger.warning(
            "openai_oauth_refresh_rejected",
            status_code=response.status_code,
        )
        raise OpenAICredentialError("OpenAI OAuth credentials could not be refreshed")

    try:
        data = response.json()
    except ValueError as exc:
        raise OpenAICredentialError("OpenAI OAuth refresh returned invalid data") from exc

    access_token = _string_value(data.get("access_token"))
    refreshed_refresh_token = _string_value(data.get("refresh_token")) or refresh_token
    expires_in_seconds = _int_value(data.get("expires_in"))
    if not access_token or expires_in_seconds is None:
        raise OpenAICredentialError("OpenAI OAuth refresh returned incomplete data")

    expires_at = int(time.time() * 1000) + expires_in_seconds * 1000
    return OpenAICredentialContext(
        bearer_token=access_token,
        source="oauth_refresh",
        account_id=_extract_openai_account_id(access_token),
        expires_at=expires_at,
        is_oauth=True,
        refresh_token=refreshed_refresh_token,
    )


async def _get_workspace_openai_integration(
    db: AsyncSession,
    workspace_id: uuid.UUID,
) -> WorkspaceIntegration | None:
    result = await db.execute(
        select(WorkspaceIntegration).where(
            WorkspaceIntegration.workspace_id == workspace_id,
            WorkspaceIntegration.integration_type == _OPENAI_INTEGRATION_TYPE,
            WorkspaceIntegration.is_active.is_(True),
        )
    )
    return result.scalar_one_or_none()


async def _resolve_env_credentials(*, require_fresh: bool) -> OpenAICredentialContext:
    credentials: dict[str, Any] = {
        "api_key": settings.openai_api_key,
        "access_token": settings.openai_oauth_access_token,
        "refresh_token": settings.openai_oauth_refresh_token,
        "expires_at": settings.openai_oauth_expires_at,
        "account_id": settings.openai_oauth_account_id,
    }
    resolution = await _resolve_credentials_dict(
        credentials,
        source_base="env",
        require_fresh=require_fresh,
    )
    return resolution.context


async def _resolve_credentials_dict(
    credentials: dict[str, Any],
    *,
    source_base: str,
    require_fresh: bool,
) -> _CredentialResolution:
    access_token = _string_value(credentials.get("access_token"))
    refresh_token = _string_value(credentials.get("refresh_token"))
    api_key = _string_value(credentials.get("api_key"))
    account_id = _string_value(credentials.get("account_id")) or _string_value(
        credentials.get("chatgpt_account_id")
    )
    organization_id = _string_value(credentials.get("organization_id"))
    expires_at = _coerce_expires_at(credentials.get("expires_at"))

    if access_token and not _requires_refresh(expires_at, require_fresh=require_fresh):
        return _CredentialResolution(
            OpenAICredentialContext(
                bearer_token=access_token,
                source=f"{source_base}_oauth",
                account_id=account_id or _extract_openai_account_id(access_token),
                organization_id=organization_id,
                expires_at=expires_at,
                is_oauth=True,
                refresh_token=refresh_token,
            )
        )

    if refresh_token is not None and (access_token is not None or not api_key):
        refreshed = await refresh_openai_oauth_token(refresh_token)
        context = replace(
            refreshed,
            source=f"{source_base}_oauth",
            account_id=refreshed.account_id or account_id,
            organization_id=organization_id,
        )
        updated_credentials = dict(credentials)
        updated_credentials["access_token"] = context.bearer_token
        updated_credentials["refresh_token"] = context.refresh_token or refresh_token
        updated_credentials["expires_at"] = context.expires_at
        if context.account_id:
            updated_credentials["account_id"] = context.account_id
        if organization_id:
            updated_credentials["organization_id"] = organization_id
        return _CredentialResolution(context, updated_credentials)

    if api_key:
        return _CredentialResolution(
            OpenAICredentialContext(
                bearer_token=api_key,
                source=f"{source_base}_api_key",
                organization_id=organization_id,
                is_oauth=False,
            )
        )

    if access_token and _requires_refresh(expires_at, require_fresh=require_fresh):
        raise OpenAICredentialError("OpenAI OAuth credentials are expired and cannot be refreshed")

    raise OpenAICredentialError("OpenAI credentials are not configured")


def _requires_refresh(expires_at: int | None, *, require_fresh: bool) -> bool:
    if not require_fresh or expires_at is None:
        return False
    return expires_at <= int(time.time() * 1000) + _OAUTH_REFRESH_WINDOW_MS


def _coerce_expires_at(value: object) -> int | None:
    int_value = _int_value(value)
    if int_value is None:
        return None
    if int_value < 20_000_000_000:
        return int_value * 1000
    return int_value


def _int_value(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    if not isinstance(value, str):
        return None

    stripped = value.strip()
    if not stripped:
        return None
    try:
        return int(float(stripped))
    except ValueError:
        return None


def _string_value(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _extract_openai_account_id(access_token: str) -> str | None:
    payload = _decode_jwt_payload(access_token)
    auth_claim = payload.get(_OPENAI_JWT_AUTH_CLAIM)
    if isinstance(auth_claim, dict):
        account_id = auth_claim.get("chatgpt_account_id")
        if isinstance(account_id, str) and account_id:
            return account_id

    account_id = payload.get("chatgpt_account_id")
    if isinstance(account_id, str) and account_id:
        return account_id
    return None


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(f"{payload}{padding}".encode("ascii"))
        parsed = json.loads(decoded)
    except (ValueError, json.JSONDecodeError):
        return {}
    if isinstance(parsed, dict):
        return parsed
    return {}
