# Text AI on the ChatGPT/Codex subscription

All text AI in the backend goes through one factory, `create_openai_client()`
in `app/services/ai/openai_credentials.py`. By default it is billed to the
ChatGPT/Codex subscription, not a metered OpenAI API key or xAI.

## What routes through Codex

Every text call, including chat completions, Responses calls, structured output
(pydantic-ai) and function tools: SMS replies and follow-ups, opt-out and reply
classification, qualification, offer and lead-magnet generation, SMS fallback,
roleplay, website analysis, outbound-brief web research (formerly Grok), call
judging and transcript analysis, prompt improvement, reports, the CRM
assistant and the revenue engine.

The adapter (`codex_responses.py`) sends requests to
`chatgpt.com/backend-api/codex/responses`. It forces `stream=true, store=false`,
replaces the model with `OPENAI_CODEX_TEXT_MODEL`, removes unsupported tuning
parameters (temperature, max tokens, seed…) and converts chat-completions
requests (including tool calls) to the Responses format and back.

## What cannot use Codex

| Feature | Needs | Without it |
|---|---|---|
| Embeddings (`embeddings.py`, knowledge retrieval, caller memory) | `OPENAI_API_KEY` | logs `embeddings_unavailable_no_api_key` once, returns an empty result |
| Whisper transcription (IVR gate, voicemail) | `OPENAI_API_KEY` | logs once, returns an empty transcript |
| Realtime voice | env OAuth token or API key. The GPT-Live lane also needs the `codex` binary (`LIVE_VOICE_CODEX_BINARY`) | the voice provider reports unavailable |
| Grok / ElevenLabs voice | `XAI_API_KEY` | unchanged |

These features use `create_openai_api_key_client()`, which returns `None` when no API key exists.

## Credential order (no workspace scope)

A workspace's own OpenAI integration always wins (`workspace_openai_scope`,
`resolve_text_credentials`). Otherwise:

1. `OPENAI_OAUTH_ACCESS_TOKEN` / `OPENAI_OAUTH_REFRESH_TOKEN`
2. Local Codex CLI login: `CODEX_AUTH_FILE`, or `~/.codex/auth.json`
3. EZ Coder's ChatGPT login: `EZCODER_AUTH_FILE`, or `~/.ezcoder/auth.json`
   (the `openai` entry: `accessToken`, `refreshToken`, `expiresAt` in ms, `accountId`)
4. `OPENAI_API_KEY`, only if `OPENAI_ALLOW_API_KEY_FALLBACK=true`

A source that can't be used (missing, malformed, expired, or a Codex CLI login
whose refresh failed) is skipped in favour of the next one, both when a client
is created and on every request.

## Settings

| Setting | Default | Effect |
|---|---|---|
| `AI_PROVIDER` | `codex` | `api_key` tries `OPENAI_API_KEY` first |
| `OPENAI_ALLOW_API_KEY_FALLBACK` | `false` | allow the metered key for text |
| `AI_LOCAL_CODEX_CLI` | `true` | use the local Codex CLI login (tests set it to `false`) |
| `CODEX_AUTH_FILE` | empty (`~/.codex/auth.json`) | path to the login file |
| `CODEX_AUTH_FILE_REFRESH` | `true` | refresh an expired login and write it back |
| `AI_LOCAL_EZCODER_AUTH` | `true` | use EZ Coder's login (tests set it to `false`) |
| `EZCODER_AUTH_FILE` | empty (`~/.ezcoder/auth.json`) | path to EZ Coder's login file |
| `OPENAI_CODEX_TEXT_MODEL` | `gpt-5.6-luna` | model used on the Codex route |
| `OPENAI_CODEX_BASE_URL` | `https://chatgpt.com/backend-api/codex` | Codex route base URL |

## Refresh and writeback

OpenAI rotates refresh tokens on every refresh. A refresh held only in memory
would therefore log the Codex CLI out. When the file's access token is within
5 minutes of expiry, `codex_auth_file.refresh_and_write_back`:

1. takes an exclusive `fcntl` lock on `auth.json.tribunal-lock`, and re-reads
   the file. If another process already refreshed it, that result is used.
2. sends the refresh grant to `OPENAI_OAUTH_TOKEN_URL`.
3. copies the old file once to `auth.json.tribunal-backup` (only if no backup
   exists yet).
4. writes the same JSON keys with the new `access_token` / `refresh_token` /
   `id_token`, an updated `last_refresh`, mode `0600`, using a temp file and
   `os.replace`.

If the refresh fails, the file is left unchanged and the source is skipped. The
log shows only the HTTP status. Token values are never logged. If the refresh
token itself is rejected (HTTP 401), run `codex login` on the host.

## EZ Coder login (read-only)

EZ Coder keeps its own ChatGPT/Codex login fresh. The backend only reads it
(`app/services/ai/ezcoder_auth.py`): it re-reads the file when the modification
time changes, uses the token only while it has more than 2 minutes left, and
otherwise skips to the next source. It never refreshes or writes the file,
because a refresh would rotate the token and log EZ Coder out. `accountId` is
sent as `ChatGPT-Account-ID`, and calls go through the Codex route.
