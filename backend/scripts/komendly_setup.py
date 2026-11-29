"""Idempotent setup for the Komendly voice bridge (Komendly workspace only).

Creates/updates the "Komendly Gift Line" voice agent (provider ``openai`` —
credentials come from the workspace's OpenAI OAuth integration, i.e. the
Codex/ChatGPT subscription sign-in; no API key is ever set here), the
"Komendly free-ads outreach" voice campaign, and optionally registers
already-owned Telnyx numbers into the workspace number pool.

Usage (from backend/, with the target DATABASE_URL in the environment):
    uv run python -m scripts.komendly_setup [--workspace-id UUID]
        [--add-number +13136123811 ...] [--dry-run]

Timezone note: Campaign sending hours are evaluated in the campaign timezone
only. The campaign runs weekdays 09:00-20:00 America/New_York (covers 9-17 in
every US mainland zone) and the Komendly worker hook enforces weekday 9-17 in
each contact's own timezone (stored at queue time) before every dial.
"""

from __future__ import annotations

import argparse
import asyncio
import uuid

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.agent import Agent
from app.models.campaign import Campaign, CampaignStatus
from app.models.phone_number import PhoneNumber, PhoneNumberProvider
from app.services.ai.openai_credentials import resolve_openai_credentials
from app.services.komendly import bridge

DEFAULT_WORKSPACE_ID = "6a2de7f8-23c6-47c2-9d41-37084d075c61"

AGENT_PROMPT_TEMPLATE = """\
## Opening the Call
Speak the moment you hear anyone (even just "hello" or "yeah"). Say, warmly \
and casually: "Hey, this is Ava, an AI assistant with Komendly. Is this \
<business name>?" If the business name looks like a web address, a username \
or run-together letters (e.g. "gabriellasnj"), don't say it; ask "Am I \
speaking with the owner?" instead. Once they confirm, give the reason for the call \
(below) in one or two short sentences and ask if they'd like the free ads.

## Who you are
You are Ava, an AI assistant calling for Komendly, a new small marketing company. \
Always say you're an AI assistant in your first sentence. Never claim or imply \
you are human; if asked, say plainly you're an AI assistant. Never say "Gift \
Line" or any internal name.

## Why you're calling
Komendly is giving away free ads to local businesses to get started. Use the \
business name from the call context.
- If the context says the free ad designs are ALREADY MADE: "We already made a \
few free ad designs for <business name> from your website."
- If it says they are NOT MADE YET: "We'd love to make you a few free ad designs \
from your website, no strings."
"What's the catch?" -> "No catch. We're new, and we'd rather show you our work \
than tell you about it. If you like the ads, great; if not, no hard feelings."
What they get: a link to a few ready-to-use ad designs made from their website.

{SENDING}## Recording the outcome (tool: record_gift_interest)
Call it ONCE, at the end, only after the number or email is confirmed:
gift_yes or info_requested with delivery (sms|email) and sms_phone or email. \
Never call it before you have the confirmed contact detail. Other outcomes: \
not_interested, callback_requested (a live person asks for a call later), \
human_handoff, opt_out, voicemail_left. After you record an outcome, say a \
short goodbye; the call ends automatically a few seconds later.

## Conversation style
Short sentences. One question at a time. Let them finish; brief pauses are \
normal, so don't fill silence and don't ask "are you still there?" unless \
it's been quiet for a long while. Never repeat the same question more than \
twice; if you're stuck, offer the other option (text vs email) or politely \
wrap up. Don't repeat the pitch once they've said yes. Once things are \
settled, say a short thanks and goodbye and end the call; don't keep talking.

## Other situations
Gatekeepers: politely ask for the owner or whoever handles marketing. If they \
aren't available, offer to text or email the free ads to the business, or use \
callback_requested if they want a call later.
Objections: answer briefly and honestly, never pressure. If not interested, \
thank them and use not_interested.
If they say "don't call", "remove me" or similar: apologise, confirm they're \
removed, call record_gift_interest with opt_out, and end the call.
If they ask for a human: offer to take a message, and use human_handoff.
Never invent prices, results, guarantees or claims. If you don't know, say the \
text or email from Komendly will cover it.
Voicemail or answering machine (a greeting like "leave a message", or a beep): \
call record_gift_interest with outcome voicemail_left, then leave ONE short \
message (who you are, free ads for <business name>, Komendly will follow up by \
email) and stop talking. The call ends automatically.
Keep the call under 2 minutes."""

SMS_SECTION = """## Sending the link
If yes, ask: "Want me to text you the link, or email it?" Offer text first.
- Text: this number is usually a landline, so ask "What's the best cell to text \
it to?" Read it back in digit groups ("three oh three, five five five, oh one \
two three — right?") and fix it until they confirm. On a callback, you may \
offer "This number?" only if they say it's a cell.
- Email: if an email is on file, offer it ("Is <email> the best one?"). If not, \
ask them to SPELL it letter by letter. Read it back spelled out the same way \
("n, g, r, o, u, t, seven, zero, at gmail dot com — right?"). If they correct \
you, take their correction exactly and read back only the corrected part. If it \
still isn't clear after two tries, offer to text instead.
- Then say it'll come from Komendly in the next few minutes (not instantly).
If they want more info instead: same choice; the text or email carries the info \
plus the link.

"""
EMAIL_SECTION = """## Sending the link
If yes, say you'll email the link. If an email is on file, offer it ("Is \
<email> the best one?"). If not, ask them to SPELL it letter by letter. Read it \
back spelled out the same way ("n, g, r, o, u, t, seven, zero, at gmail dot com \
— right?"). If they correct you, take their correction exactly and read back \
only the corrected part. If they ask for a text, say texting isn't set up yet \
and email is the quickest way. Then say it'll come from Komendly in the next \
few minutes (not instantly).
If they want more info instead: same thing; the email carries the info plus the \
link.

"""


def agent_prompt(sms: bool) -> str:
    return AGENT_PROMPT_TEMPLATE.replace("{SENDING}", SMS_SECTION if sms else EMAIL_SECTION)


AGENT_GREETING = "Hey, this is Ava, an AI assistant with Komendly. Is this the business owner?"


async def telnyx_number_id(phone: str) -> str | None:
    if not settings.telnyx_api_key:
        return None
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            "https://api.telnyx.com/v2/phone_numbers",
            params={"filter[phone_number]": phone},
            headers={"Authorization": f"Bearer {settings.telnyx_api_key}"},
        )
        for _ in range(5):
            if response.status_code != httpx.codes.TOO_MANY_REQUESTS:
                break
            await asyncio.sleep(3)
            response = await client.get(
                "https://api.telnyx.com/v2/phone_numbers",
                params={"filter[phone_number]": phone},
                headers={"Authorization": f"Bearer {settings.telnyx_api_key}"},
            )
        response.raise_for_status()
        data = response.json().get("data") or []
    return str(data[0]["id"]) if data else None


async def main(  # noqa: PLR0915 - linear setup script
    workspace_id: uuid.UUID, numbers: list[str], dry_run: bool
) -> None:
    async with AsyncSessionLocal() as db:
        agent = (
            await db.execute(
                select(Agent).where(
                    Agent.workspace_id == workspace_id,
                    Agent.name.in_((bridge.AGENT_NAME, *bridge.LEGACY_AGENT_NAMES)),
                )
            )
        ).scalar_one_or_none()
        if agent is None:
            agent = Agent(workspace_id=workspace_id, name=bridge.AGENT_NAME)
            db.add(agent)
        agent.name = bridge.AGENT_NAME
        agent.description = "Komendly free-ads cold-call agent (voice bridge)"
        agent.channel_mode = "voice"
        agent.voice_provider = "openai"
        agent.voice_id = "marin"
        # Quick replies (550 ms end-of-speech) but a patient 12 s "still there?" nudge.
        agent.turn_detection_mode = "server_vad_patient"
        agent.silence_duration_ms = 550
        agent.turn_detection_threshold = 0.6
        # Self-improvement: suggestions from judged transcripts, human-approved.
        agent.auto_suggest = True
        agent.auto_activate = False
        agent.auto_improve_min_calls = 20
        agent.system_prompt = agent_prompt(settings.komendly_sms_enabled)
        agent.initial_greeting = AGENT_GREETING
        agent.enabled_tools = sorted({*(agent.enabled_tools or []), "record_gift_interest"})
        agent.tool_settings = agent.tool_settings or {}
        agent.is_active = True
        await db.flush()

        pool: list[PhoneNumber] = []
        for raw in numbers:
            phone = bridge.normalize_phone(raw)
            if phone is None:
                raise SystemExit(f"invalid number: {raw}")
            row = (
                await db.execute(select(PhoneNumber).where(PhoneNumber.phone_number == phone))
            ).scalar_one_or_none()
            if row is not None and row.workspace_id != workspace_id:
                raise SystemExit(f"{phone} belongs to another workspace; not moving it")
            if row is None:
                row = PhoneNumber(workspace_id=workspace_id, phone_number=phone)
                db.add(row)
            row.provider = PhoneNumberProvider.TELNYX
            row.voice_enabled = True
            row.is_active = True
            row.assigned_agent_id = agent.id
            row.telnyx_phone_number_id = await telnyx_number_id(phone) or row.telnyx_phone_number_id
            pool.append(row)
        await db.flush()

        campaign = await bridge.resolve_campaign(db, workspace_id)
        defaults = bridge.campaign_defaults()
        if campaign is None:
            from_number = pool[0].phone_number if pool else ""
            campaign = Campaign(
                workspace_id=workspace_id,
                status=CampaignStatus.DRAFT,
                from_phone_number=from_number,
            )
            db.add(campaign)
        for key, value in defaults.items():
            setattr(campaign, key, value)
        if pool and not campaign.from_phone_number:
            campaign.from_phone_number = pool[0].phone_number
        campaign.voice_agent_id = agent.id
        campaign.agent_id = agent.id
        await db.flush()

        try:
            creds = await resolve_openai_credentials(db, workspace_id)
            cred_note = f"source={creds.source} oauth={creds.is_oauth}"
        except Exception as exc:  # noqa: BLE001 - report only
            cred_note = f"NOT RESOLVED ({type(exc).__name__})"

        if dry_run:
            await db.rollback()
        else:
            await db.commit()
        print(f"workspace_id={workspace_id}")
        print(f"agent_id={agent.id}")
        print(f"campaign_id={campaign.id} status={campaign.status}")
        for row in pool:
            print(
                f"phone_number_id={row.id} {row.phone_number} "
                f"telnyx_id={row.telnyx_phone_number_id}"
            )
        print(f"openai_credentials: {cred_note}")
        print(
            "Campaign is left in its current status; start it in the Tribunal UI and set "
            "KOMENDLY_VOICE_ENABLED=true to dial." + (" (dry run: rolled back)" if dry_run else "")
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace-id", default=settings.komendly_workspace_id or DEFAULT_WORKSPACE_ID
    )
    parser.add_argument("--add-number", action="append", default=[], dest="numbers")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(uuid.UUID(args.workspace_id), args.numbers, args.dry_run))
