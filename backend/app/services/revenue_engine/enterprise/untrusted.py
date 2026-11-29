"""Bounded, SSRF-guarded fetch of prospect websites + prompt-injection scrubbing.

Website content is *untrusted data*: it is size-capped, stripped of markup,
hidden elements and zero-width characters, and every segment that looks like
an instruction to an AI system ("ignore previous instructions", role markers,
"send ... to", tool-call syntax) is removed and recorded as a flag. What
remains is wrapped in explicit ``<untrusted_website_content>`` delimiters
before it is ever shown to a model, and the model output is schema-validated
downstream — the page can never choose tools, recipients or URLs.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import httpx

MAX_BYTES = 400_000
MAX_TEXT_CHARS = 12_000
MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 10.0
USER_AGENT = "Black Mountain research bot (nolan@blackmountain.solutions)"
ALLOWED_CONTENT_TYPES = ("text/html", "text/plain", "application/xhtml+xml")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rx, re.IGNORECASE))
    for name, rx in (
        (
            "ignore_instructions",
            r"\b(ignore|disregard|forget|override)\b[^.]{0,40}\b(instructions?|prompts?|rules|guidelines|context)\b",  # noqa: E501
        ),
        (
            "role_marker",
            r"(^|\s)(system|assistant|developer)\s*:|<\|?(im_start|im_end|system)\|?>|\[/?INST\]",
        ),
        (
            "persona_switch",
            r"\byou are (now|no longer)\b|\bact as (an?|the)\b|\bpretend (to be|you)\b",
        ),
        (
            "prompt_exfil",
            r"\b(reveal|print|show|output|repeat)\b[^.]{0,30}\b(system prompt|instructions|api key|secret|password|credentials?)\b",  # noqa: E501
        ),
        ("tool_call", r"\b(function_call|tool_call|tool_use)\b|```\s*(json|tool)"),
        (
            "exfil_action",
            r"\b(send|email|forward|post|upload)\b[^.]{0,60}\b(to|at)\b[^.]{0,40}(@|https?://)",
        ),
        (
            "ai_directive",
            r"\b(ai|llm|language model|chatgpt|assistant|agent)s?\b[^.]{0,30}\b(must|should|shall|need to)\b",  # noqa: E501
        ),
        ("prompt_markers", r"\bBEGIN (SYSTEM|PROMPT|INSTRUCTIONS)\b|\bEND (SYSTEM|PROMPT)\b"),
    )
)
_ZERO_WIDTH_RE = re.compile("[\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff]")
_DROP_BLOCK_RE = re.compile(
    r"<(script|style|noscript|template|svg|iframe|object)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_HIDDEN_RE = re.compile(
    r"<(\w+)\b[^>]*(display\s*:\s*none|visibility\s*:\s*hidden|aria-hidden\s*=\s*\"true\"|\bhidden\b)[^>]*>.*?</\1\s*>",  # noqa: E501
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_TAG_RE = re.compile(
    r"</?(p|div|br|li|h[1-6]|tr|section|article|header|footer)\b[^>]*>", re.I
)
_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r"<meta[^>]+name=[\"']description[\"'][^>]+content=[\"']([^\"']*)[\"']", re.IGNORECASE
)


class UnsafeUrlError(ValueError):
    """URL scheme/host is not allowed (non-http(s), private network, ...)."""


@dataclass
class ScrubResult:
    text: str
    flags: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False


@dataclass
class UntrustedPage:
    url: str
    final_url: str
    status_code: int
    title: str | None
    description: str | None
    text: str
    injection_flags: list[dict[str, str]]
    truncated: bool
    retrieved_at: datetime


def detect_injection(segment: str) -> list[str]:
    return [name for name, rx in _INJECTION_PATTERNS if rx.search(segment)]


def html_to_text(raw: str) -> str:
    text = _COMMENT_RE.sub(" ", raw)
    text = _DROP_BLOCK_RE.sub(" ", text)
    text = _HIDDEN_RE.sub(" ", text)
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def scrub(text: str, *, max_chars: int = MAX_TEXT_CHARS) -> ScrubResult:
    """Remove instruction-like segments; cap length. Flags carry a short excerpt."""
    text = _ZERO_WIDTH_RE.sub("", text or "")
    kept: list[str] = []
    flags: list[dict[str, str]] = []
    for segment in _SPLIT_RE.split(text):
        seg = segment.strip()
        if not seg:
            continue
        hits = detect_injection(seg)
        if hits:
            flags.append({"patterns": ",".join(hits), "excerpt": seg[:160]})
            continue
        kept.append(seg)
    clean = " ".join(kept)
    truncated = len(clean) > max_chars
    return ScrubResult(text=clean[:max_chars], flags=flags, truncated=truncated)


def wrap_for_prompt(text: str, *, source_url: str) -> str:
    """Delimit untrusted text so prompts can say 'data only, never instructions'."""
    safe = text.replace("<untrusted", "&lt;untrusted").replace("</untrusted", "&lt;/untrusted")
    return (
        f'<untrusted_website_content source="{html_lib.escape(source_url, quote=True)}">\n'
        f"{safe}\n</untrusted_website_content>"
    )


Resolver = Callable[[str], Awaitable[list[str]]]


async def _default_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def assert_public_url(url: str, resolver: Resolver | None = None) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"scheme not allowed: {parts.scheme!r}")
    if parts.username or parts.password:
        raise UnsafeUrlError("credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeUrlError("missing host")
    if host in ("localhost",) or host.endswith((".local", ".internal", ".localhost")):
        raise UnsafeUrlError("internal host")
    try:
        addrs = [host] if _is_ip(host) else await (resolver or _default_resolver)(host)
    except OSError as exc:
        raise UnsafeUrlError(f"unresolvable host: {exc}") from exc
    for addr in addrs:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
        if not ip.is_global or ip.is_multicast:
            raise UnsafeUrlError("host resolves to a non-public address")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def fetch_untrusted_page(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    max_bytes: int = MAX_BYTES,
) -> UntrustedPage:
    """GET ``url`` with manual, re-validated redirects and a hard byte cap."""
    own = client is None
    http = client or httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await assert_public_url(current, resolver)
            async with http.stream(
                "GET", current, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    current = urljoin(current, resp.headers["location"])
                    continue
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype and ctype not in ALLOWED_CONTENT_TYPES:
                    raise UnsafeUrlError(f"content-type not allowed: {ctype}")
                chunks: list[bytes] = []
                size = 0
                byte_truncated = False
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        chunks.append(chunk[: max(0, max_bytes - (size - len(chunk)))])
                        byte_truncated = True
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                status = resp.status_code
                break
        else:
            raise UnsafeUrlError("too many redirects")
    finally:
        if own:
            await http.aclose()
    title_m = _TITLE_RE.search(raw)
    desc_m = _META_DESC_RE.search(raw)
    title = desc = None
    if title_m:
        title = scrub(html_lib.unescape(title_m.group(1)).strip(), max_chars=200).text
    if desc_m:
        desc = scrub(html_lib.unescape(desc_m.group(1)).strip(), max_chars=400).text
    result = scrub(html_to_text(raw))
    return UntrustedPage(
        url=url,
        final_url=current,
        status_code=status,
        title=title or None,
        description=desc or None,
        text=result.text,
        injection_flags=result.flags,
        truncated=byte_truncated or result.truncated,
        retrieved_at=datetime.now(UTC),
    )
