"""AsyncOpenAI adapter for the ChatGPT/Codex subscription Responses route.

OpenAI OAuth (Codex sign-in) tokens lack the ``model.request`` /
``api.responses.write`` scopes on api.openai.com, but the Codex backend route
(``chatgpt.com/backend-api/codex/responses``) serves them. That route only
accepts streamed, unstored Responses requests for Codex-listed models. This
module wraps it in an httpx transport so ordinary SDK calls work unchanged:

* ``POST /responses`` is forced to ``stream=true, store=false`` and the SSE
  stream is folded back into one Response JSON.
* ``POST /chat/completions`` (text messages plus function tools/tool calls)
  is translated to the Responses shape and back.

Audio and embeddings are not available on the subscription route.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from openai import AsyncOpenAI

from app.core.config import settings

# Parameters the Codex route rejects; they are tuning hints, safe to drop.
_UNSUPPORTED_PARAMS = (
    "temperature",
    "top_p",
    "max_output_tokens",
    "seed",
    "truncation",
    "service_tier",
    "user",
    "metadata",
    "prompt_cache_retention",
)


class CodexOpenAIClient(AsyncOpenAI):
    """AsyncOpenAI bound to the Codex subscription route (text only)."""

    supports_audio = False


HeaderProvider = Callable[[], Awaitable[dict[str, str]]]


def create_codex_client(
    headers: dict[str, str], *, auth: HeaderProvider | None = None
) -> CodexOpenAIClient:
    """Build a Codex-route client from OAuth headers (Authorization etc.).

    ``auth`` (optional) is awaited per request and its headers override the
    static ones, so long-lived clients pick up refreshed tokens.
    """
    bearer = headers.get("Authorization", "").removeprefix("Bearer ")
    extra = {k: v for k, v in headers.items() if k != "Authorization"}
    return CodexOpenAIClient(
        api_key=bearer,
        base_url=settings.openai_codex_base_url,
        default_headers=extra,
        http_client=httpx.AsyncClient(transport=CodexTransport(auth=auth), timeout=120.0),
    )


class CodexTransport(httpx.AsyncBaseTransport):
    """Rewrite SDK requests for the Codex Responses route."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None = None,
        *,
        auth: HeaderProvider | None = None,
    ) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()
        self._auth = auth

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method != "POST" or not path.endswith(("/responses", "/chat/completions")):
            return httpx.Response(
                404,
                json={"error": {"message": f"{path} is not available on the Codex route"}},
                request=request,
            )
        body = json.loads(await request.aread())
        chat = path.endswith("/chat/completions")
        payload = _chat_to_responses(body) if chat else _sanitize_responses(body)
        base = path.removesuffix("/chat/completions").removesuffix("/responses")
        upstream = request.url.copy_with(path=base + "/responses")
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in ("content-length", "host", "accept-encoding")
        }
        if self._auth is not None:
            fresh = await self._auth()
            names = {name.lower() for name in fresh}
            headers = {k: v for k, v in headers.items() if k.lower() not in names}
            headers.update(fresh)
        headers["Accept"] = "text/event-stream"
        content = json.dumps(payload).encode()
        out = httpx.Request("POST", upstream, headers=headers, content=content)
        response = await self._inner.handle_async_request(out)
        raw = await response.aread()
        await response.aclose()
        if response.status_code >= 400:
            return httpx.Response(
                response.status_code,
                content=raw,
                headers={"content-type": response.headers.get("content-type", "application/json")},
                request=request,
            )
        result = _fold_stream(raw.decode("utf-8", "replace"))
        if result is None:
            return httpx.Response(
                502,
                json={"error": {"message": "Codex stream ended without a response"}},
                request=request,
            )
        data = _responses_to_chat(result, payload["model"]) if chat else result
        return httpx.Response(200, json=data, request=request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _sanitize_responses(body: dict[str, Any]) -> dict[str, Any]:
    payload = {k: v for k, v in body.items() if k not in _UNSUPPORTED_PARAMS}
    payload["model"] = settings.openai_codex_text_model
    payload["stream"] = True
    payload["store"] = False
    items = payload.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    instructions = [str(payload.get("instructions") or "")]
    kept: list[Any] = []
    for item in items or []:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        if item.get("type") == "reasoning":
            continue  # unstored reasoning ids cannot be referenced again
        if item.get("role") in ("system", "developer"):
            instructions.append(_text_of(item.get("content")))
            continue
        kept.append({k: v for k, v in item.items() if k != "id"})
    if not kept:
        # The route needs at least one input item; system-only prompts are common.
        kept.append({"role": "user", "content": "Continue."})
    payload["input"] = kept
    payload["instructions"] = "\n\n".join(part for part in instructions if part)
    return payload


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def _chat_to_responses(body: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for message in body.get("messages") or []:
        role = message.get("role")
        text = _text_of(message.get("content"))
        if role in ("system", "developer"):
            items.append({"role": "system", "content": text})
        elif role == "assistant":
            calls = message.get("tool_calls") or []
            if text or not calls:
                items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                )
            for call in calls:
                function = call.get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.get("id"),
                        "name": function.get("name"),
                        "arguments": function.get("arguments") or "{}",
                    }
                )
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.get("tool_call_id"),
                    "output": text,
                }
            )
        else:
            items.append({"role": "user", "content": [{"type": "input_text", "text": text}]})
    payload: dict[str, Any] = {"input": items}
    tools = [_chat_tool(tool) for tool in body.get("tools") or [] if tool.get("type") == "function"]
    if tools:
        payload["tools"] = tools
        choice = body.get("tool_choice")
        if isinstance(choice, dict):
            name = (choice.get("function") or {}).get("name")
            payload["tool_choice"] = {"type": "function", "name": name}
        elif choice is not None:
            payload["tool_choice"] = choice
    return _sanitize_responses(payload)


def _chat_tool(tool: dict[str, Any]) -> dict[str, Any]:
    function = tool.get("function") or {}
    converted: dict[str, Any] = {
        "type": "function",
        "name": function.get("name"),
        "description": function.get("description") or "",
        "parameters": function.get("parameters") or {"type": "object", "properties": {}},
    }
    if "strict" in function:
        converted["strict"] = function["strict"]
    return converted


def _fold_stream(raw: str) -> dict[str, Any] | None:
    """Return the final Response object from an SSE stream."""
    final: dict[str, Any] | None = None
    output: list[Any] = []
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "response.output_item.done":
            output.append(event.get("item"))
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            final = dict(event.get("response") or {})
    if final is None:
        return None
    if not final.get("output"):
        final["output"] = output
    return final


def _responses_to_chat(result: dict[str, Any], model: str) -> dict[str, Any]:
    text = "".join(
        str(part.get("text", ""))
        for item in result.get("output") or []
        if isinstance(item, dict) and item.get("type") == "message"
        for part in item.get("content") or []
        if isinstance(part, dict) and part.get("type") == "output_text"
    )
    tool_calls = [
        {
            "id": item.get("call_id") or item.get("id"),
            "type": "function",
            "function": {"name": item.get("name"), "arguments": item.get("arguments") or "{}"},
        }
        for item in result.get("output") or []
        if isinstance(item, dict) and item.get("type") == "function_call"
    ]
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    elif not text:
        message["content"] = ""
    usage = result.get("usage") or {}
    prompt_tokens = int(usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or 0)
    return {
        "id": result.get("id") or "codex",
        "object": "chat.completion",
        "created": int(result.get("created_at") or time.time()),
        "model": result.get("model") or model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
