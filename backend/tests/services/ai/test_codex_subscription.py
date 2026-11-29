"""Text AI runs on the ChatGPT/Codex subscription by default (no network)."""

from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from structlog.testing import capture_logs

from app.core.config import settings
from app.services.ai import codex_responses, openai_credentials
from app.services.ai.codex_responses import CodexOpenAIClient
from app.services.ai.openai_credentials import (
    OpenAICredentialContext,
    OpenAICredentialError,
    create_openai_client,
    is_text_ai_configured,
)

APP = Path(__file__).resolve().parents[3] / "app"


def _jwt(account_id: str, exp: int) -> str:
    claims = {"exp": exp, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.s"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    auth_file = tmp_path / "auth.json"
    for name, value in {
        "openai_api_key": "",
        "openai_oauth_access_token": "",
        "openai_oauth_refresh_token": "",
        "openai_oauth_expires_at": None,
        "openai_oauth_account_id": "",
        "ai_provider": "codex",
        "openai_allow_api_key_fallback": False,
        "ai_local_codex_cli": True,
        "codex_auth_file": str(auth_file),
        "codex_auth_file_refresh": False,
        "ai_local_ezcoder_auth": False,
        "ezcoder_auth_file": str(tmp_path / "ezcoder-auth.json"),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(openai_credentials, "_auth_file_cache", openai_credentials._AuthFileCache())
    monkeypatch.setattr(openai_credentials, "_env_oauth_cache", {})
    from app.services.ai import ezcoder_auth

    monkeypatch.setattr(ezcoder_auth, "_cache", ezcoder_auth._Cache())
    return auth_file


def _write_auth(path: Path, *, exp_offset: int = 3600, refresh: str = "rt-file-secret") -> str:
    token = _jwt("acct_file", int(time.time()) + exp_offset)
    tokens = {"access_token": token, "refresh_token": refresh, "account_id": "acct_file"}
    path.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": tokens}))
    return token


def _mock_codex_upstream(monkeypatch: pytest.MonkeyPatch, seen: list[httpx.Request]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        done = {
            "type": "response.completed",
            "response": {
                "id": "r1",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        }
        return httpx.Response(200, text=f"data: {json.dumps(done)}\n\n")

    monkeypatch.setattr(
        codex_responses.httpx, "AsyncHTTPTransport", lambda: httpx.MockTransport(handler)
    )


async def test_factory_uses_codex_auth_file(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _write_auth(_isolated)
    settings.openai_api_key = "sk-should-not-be-used"
    seen: list[httpx.Request] = []
    _mock_codex_upstream(monkeypatch, seen)

    client = create_openai_client()
    assert isinstance(client, CodexOpenAIClient)
    reply = await client.chat.completions.create(
        model="gpt-4o-mini", messages=[{"role": "user", "content": "reply OK"}]
    )

    assert reply.choices[0].message.content == "OK"
    assert str(seen[0].url) == f"{settings.openai_codex_base_url}/responses"
    assert seen[0].headers["Authorization"] == f"Bearer {token}"
    assert seen[0].headers["ChatGPT-Account-ID"] == "acct_file"
    assert json.loads(seen[0].content)["model"] == settings.openai_codex_text_model


def test_api_key_is_not_used_by_default() -> None:
    settings.openai_api_key = "sk-metered"
    assert not is_text_ai_configured()
    with pytest.raises(OpenAICredentialError):
        create_openai_client()


def test_api_key_only_when_explicitly_allowed() -> None:
    settings.openai_api_key = "sk-metered"
    settings.openai_allow_api_key_fallback = True
    client = create_openai_client()
    assert not isinstance(client, CodexOpenAIClient)
    assert client.api_key == "sk-metered"


def test_env_oauth_token_precedes_auth_file(_isolated: Path) -> None:
    _write_auth(_isolated)
    settings.openai_oauth_access_token = _jwt("acct_env", int(time.time()) + 3600)
    client = create_openai_client()
    assert isinstance(client, CodexOpenAIClient)
    assert client.default_headers["ChatGPT-Account-ID"] == "acct_env"


def test_ai_provider_api_key_puts_key_first(_isolated: Path) -> None:
    _write_auth(_isolated)
    settings.openai_api_key = "sk-metered"
    settings.ai_provider = "api_key"
    assert not isinstance(create_openai_client(), CodexOpenAIClient)


def test_local_cli_can_be_disabled(_isolated: Path) -> None:
    _write_auth(_isolated)
    settings.ai_local_codex_cli = False
    assert not is_text_ai_configured()


async def test_expired_auth_file_not_refreshed_when_disabled(_isolated: Path) -> None:
    _write_auth(_isolated, exp_offset=-60)
    with pytest.raises(OpenAICredentialError):
        await openai_credentials.resolve_global_text_credentials()


def test_refresh_is_on_by_default() -> None:
    from app.core.config import Settings

    assert Settings.model_fields["codex_auth_file_refresh"].default is True


def _refresh_reply(exp_offset: int = 3600) -> dict[str, str]:
    return {
        "access_token": _jwt("acct_file", int(time.time()) + exp_offset),
        "refresh_token": "rt-rotated-secret",
        "id_token": _jwt("acct_file", int(time.time()) + exp_offset),
    }


async def test_expired_auth_file_refreshes_and_writes_back(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ai import codex_auth_file

    _write_auth(_isolated, exp_offset=-60)
    _isolated.chmod(0o600)
    before = _isolated.read_text()
    settings.codex_auth_file_refresh = True
    reply = _refresh_reply()
    refresh = AsyncMock(return_value=reply)
    monkeypatch.setattr(codex_auth_file, "request_refresh", refresh)

    context = await openai_credentials.resolve_global_text_credentials()
    again = await openai_credentials.resolve_global_text_credentials()

    assert context.bearer_token == reply["access_token"] == again.bearer_token
    refresh.assert_awaited_once_with("rt-file-secret")
    written = json.loads(_isolated.read_text())
    assert set(written) == {"auth_mode", "tokens", "last_refresh"}
    assert written["auth_mode"] == "chatgpt"
    assert written["last_refresh"].endswith("Z")
    assert written["tokens"] == {
        "access_token": reply["access_token"],
        "refresh_token": "rt-rotated-secret",
        "id_token": reply["id_token"],
        "account_id": "acct_file",
    }
    assert _isolated.stat().st_mode & 0o777 == 0o600
    backup = Path(f"{_isolated}{codex_auth_file.BACKUP_SUFFIX}")
    assert backup.read_text() == before
    assert not list(_isolated.parent.glob(".auth.json.*.tmp"))


async def test_backup_is_written_only_once(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ai import codex_auth_file

    _write_auth(_isolated, exp_offset=-60)
    original = _isolated.read_text()
    monkeypatch.setattr(
        codex_auth_file, "request_refresh", AsyncMock(return_value=_refresh_reply(-30))
    )
    never_fresh = lambda _tokens: False  # noqa: E731
    await codex_auth_file.refresh_and_write_back(_isolated, is_fresh=never_fresh)
    await codex_auth_file.refresh_and_write_back(_isolated, is_fresh=never_fresh)
    assert Path(f"{_isolated}{codex_auth_file.BACKUP_SUFFIX}").read_text() == original


async def test_concurrent_refreshes_hit_the_network_once(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from app.services.ai import codex_auth_file

    _write_auth(_isolated, exp_offset=-60)
    settings.codex_auth_file_refresh = True
    refresh = AsyncMock(return_value=_refresh_reply())
    monkeypatch.setattr(codex_auth_file, "request_refresh", refresh)
    results = await asyncio.gather(
        *(openai_credentials.resolve_global_text_credentials() for _ in range(5))
    )
    assert len({r.bearer_token for r in results}) == 1
    refresh.assert_awaited_once()


async def test_refresh_failure_leaves_file_untouched(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ai import codex_auth_file

    _write_auth(_isolated, exp_offset=-60)
    before = _isolated.read_text()
    settings.codex_auth_file_refresh = True
    monkeypatch.setattr(
        codex_auth_file,
        "request_refresh",
        AsyncMock(side_effect=codex_auth_file.CodexAuthRefreshError("rejected with HTTP 401")),
    )
    with capture_logs() as logs, pytest.raises(OpenAICredentialError):
        await openai_credentials.resolve_global_text_credentials()
    assert _isolated.read_text() == before
    assert "rt-file-secret" not in json.dumps(logs, default=str)


async def test_auth_file_contents_are_never_logged(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    token = _write_auth(_isolated, exp_offset=-60)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logs:
        with pytest.raises(OpenAICredentialError):
            await openai_credentials.resolve_global_text_credentials()
        _isolated.write_text("{not json rt-file-secret")
        assert openai_credentials.load_codex_auth_file() is None
    dumped = json.dumps(logs, default=str) + caplog.text
    assert logs, "expected a warning about the expired/unreadable login"
    for secret in (token, "rt-file-secret", "acct_file"):
        assert secret not in dumped


# --- every text caller goes through the shared factory ----------------------

_ALLOWED_DIRECT = {"services/ai/openai_credentials.py", "services/ai/codex_responses.py"}


def test_no_direct_async_openai_construction_in_app() -> None:
    offenders = [
        str(path.relative_to(APP))
        for path in APP.rglob("*.py")
        if "AsyncOpenAI(" in path.read_text() and str(path.relative_to(APP)) not in _ALLOWED_DIRECT
    ]
    assert offenders == []
    assert not any('api.x.ai/v1"' in p.read_text() for p in (APP / "services/ai").glob("*.py"))


@pytest.mark.parametrize(
    "module_path",
    [
        "app.services.scraping.ai_content_analyzer",
        "app.services.reactivation.response_classifier",
        "app.services.ai.lead_magnet_generator",
        "app.services.ai.opt_out_detector",
        "app.services.ai.offer_generator",
        "app.services.ai.qualification",
        "app.services.ai.text_response_generator",
        "app.services.campaigns.ai_fallback",
    ],
)
def test_migrated_modules_import_the_factory(module_path: str) -> None:
    import importlib

    module = importlib.import_module(module_path)
    assert module.create_openai_client is openai_credentials.create_openai_client


def _chat_client(content: str) -> MagicMock:
    client = MagicMock()
    message = MagicMock(content=content)
    client.chat.completions.create = AsyncMock(
        return_value=MagicMock(choices=[MagicMock(message=message)])
    )
    return client


async def test_opt_out_classifier_uses_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ai import opt_out_detector

    client = _chat_client("true")
    monkeypatch.setattr(opt_out_detector, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(opt_out_detector, "create_openai_client", lambda: client)
    assert await opt_out_detector.classify_opt_out_intent("stop texting me") is True
    client.chat.completions.create.assert_awaited_once()


async def test_reply_classifier_uses_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.drip_campaign import ResponseCategory
    from app.services.reactivation import response_classifier

    client = _chat_client("question")
    monkeypatch.setattr(response_classifier, "is_text_ai_configured", lambda: True)
    monkeypatch.setattr(response_classifier, "create_openai_client", lambda: client)
    result = await response_classifier.classify_response("hmm what does that cost exactly")
    assert result is ResponseCategory.QUESTION


async def test_outbound_brief_hook_uses_factory_not_xai(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ai import outbound_brief

    client = MagicMock()
    client.close = AsyncMock()
    response = MagicMock(output_text="Opened a new office in May.")
    response.model_dump.return_value = {
        "output": [
            {
                "type": "message",
                "content": [{"annotations": [{"type": "url_citation", "url": "https://x"}]}],
            }
        ]
    }
    client.responses.create = AsyncMock(return_value=response)
    monkeypatch.setattr(openai_credentials, "create_openai_client", lambda: client)

    assert await outbound_brief._public_hook("Example Realty") == "Opened a new office in May."
    assert client.responses.create.await_args.kwargs["tools"] == [{"type": "web_search"}]


async def test_roleplay_client_uses_text_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from app.services.ai.roleplay import roleplay_service

    context = OpenAICredentialContext(bearer_token="t", source="codex", is_oauth=True)
    monkeypatch.setattr(
        roleplay_service, "resolve_text_credentials", AsyncMock(return_value=context)
    )
    client = await roleplay_service.RoleplayService(MagicMock())._client(uuid.uuid4())
    assert isinstance(client, CodexOpenAIClient)


async def test_embeddings_degrade_without_api_key(_isolated: Path) -> None:
    from app.services.ai.embeddings import embed_texts

    _write_auth(_isolated)
    result = await embed_texts(["hello"])
    assert result.ok is False and result.error


async def test_codex_transport_translates_tool_calls() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        call = {"type": "function_call", "call_id": "c1", "name": "book", "arguments": "{}"}
        done = {"type": "response.completed", "response": {"output": [call]}}
        return httpx.Response(200, text=f"data: {json.dumps(done)}\n\n")

    transport = codex_responses.CodexTransport(httpx.MockTransport(handler))
    client = httpx.AsyncClient(transport=transport)
    response = await client.post(
        "https://chatgpt.com/backend-api/codex/chat/completions",
        json={
            "model": "gpt-5.4-nano",
            "messages": [{"role": "user", "content": "book me"}],
            "tools": [{"type": "function", "function": {"name": "book", "parameters": {}}}],
            "tool_choice": "required",
        },
    )
    assert seen["body"]["tools"][0]["name"] == "book"
    assert seen["body"]["tool_choice"] == "required"
    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "book"


# --- EZ Coder login (strictly read-only) -------------------------------------


def _write_ezcoder(path: Path, *, expires_in_ms: int = 3_600_000, token: str = "ez-access") -> None:
    entry = {
        "accessToken": token,
        "refreshToken": "ez-refresh-secret",
        "expiresAt": int(time.time() * 1000) + expires_in_ms,
        "accountId": "acct_ez",
    }
    path.write_text(json.dumps({"anthropic": {"accessToken": "other"}, "openai": entry}))


@pytest.fixture
def ez_file(_isolated: Path) -> Path:
    settings.ai_local_ezcoder_auth = True
    return Path(settings.ezcoder_auth_file)


async def test_ezcoder_login_used_after_dead_codex_cli_login(
    _isolated: Path, ez_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ai import codex_auth_file

    _write_auth(_isolated, exp_offset=-60)
    settings.codex_auth_file_refresh = True
    monkeypatch.setattr(
        codex_auth_file,
        "request_refresh",
        AsyncMock(side_effect=codex_auth_file.CodexAuthRefreshError("rejected with HTTP 401")),
    )
    _write_ezcoder(ez_file)
    before = ez_file.read_bytes(), ez_file.stat().st_mtime_ns

    context = await openai_credentials.resolve_global_text_credentials()
    assert context.source == "ezcoder_auth_file" and context.is_oauth
    assert context.bearer_token == "ez-access"
    client = create_openai_client()  # dead CLI login is now skipped synchronously
    assert isinstance(client, CodexOpenAIClient)
    assert client.default_headers["ChatGPT-Account-ID"] == "acct_ez"
    assert (ez_file.read_bytes(), ez_file.stat().st_mtime_ns) == before


async def test_ezcoder_client_sends_its_token(
    ez_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ezcoder(ez_file)
    seen: list[httpx.Request] = []
    _mock_codex_upstream(monkeypatch, seen)
    reply = await create_openai_client().chat.completions.create(
        model="m", messages=[{"role": "user", "content": "hi"}]
    )
    assert reply.choices[0].message.content == "OK"
    assert seen[0].headers["Authorization"] == "Bearer ez-access"
    assert seen[0].headers["ChatGPT-Account-ID"] == "acct_ez"


def test_expired_ezcoder_login_is_skipped(ez_file: Path) -> None:
    _write_ezcoder(ez_file, expires_in_ms=60_000)  # inside the 2-minute margin
    settings.openai_api_key = "sk-metered"
    settings.openai_allow_api_key_fallback = True
    client = create_openai_client()
    assert not isinstance(client, CodexOpenAIClient)


def test_missing_ezcoder_login_is_skipped(ez_file: Path) -> None:
    assert not ez_file.exists()
    assert not is_text_ai_configured()


def test_malformed_ezcoder_login_is_skipped_and_not_logged(ez_file: Path) -> None:
    ez_file.write_text('{"openai": {"accessToken": "ez-secret-token"')
    with capture_logs() as logs:
        assert not is_text_ai_configured()
    assert "ez-secret-token" not in json.dumps(logs, default=str)
    ez_file.write_text(json.dumps({"openai": {"refreshToken": "x"}}))
    assert not is_text_ai_configured()


def test_ezcoder_login_rereads_on_mtime_change(ez_file: Path) -> None:
    import os

    _write_ezcoder(ez_file, token="ez-old")
    assert create_openai_client().api_key == "ez-old"
    _write_ezcoder(ez_file, token="ez-new")
    stat = ez_file.stat()
    os.utime(ez_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert create_openai_client().api_key == "ez-new"


def test_ezcoder_login_can_be_disabled(ez_file: Path) -> None:
    _write_ezcoder(ez_file)
    settings.ai_local_ezcoder_auth = False
    assert not is_text_ai_configured()


def test_ezcoder_module_never_writes() -> None:
    source = (APP / "services/ai/ezcoder_auth.py").read_text()
    for forbidden in ("write_text", "open(", "os.replace", "refresh_openai_oauth_token"):
        assert forbidden not in source
