"""Text agent orchestrator for AI-powered SMS responses.

Handles:
- Inbound message processing with AI response generation
- Response scheduling with debounce for message batching
- AI-powered opt-out detection

This module delegates to focused submodules:
- message_context_builder: Conversation context assembly
- text_response_generator: LLM response generation
- opt_out_detector: Opt-out keyword detection and AI classification
"""

import asyncio
import time
import uuid
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.conversation import Conversation, Message
from app.models.prompt_version import PromptVersion
from app.models.workspace import Workspace
from app.services.ai.message_context_builder import build_message_context
from app.services.ai.openai_credentials import (
    OpenAICredentialError,
    openai_credentials_scope,
    resolve_text_credentials,
)
from app.services.ai.opt_out_detector import (
    classify_opt_out_intent,
    has_potential_opt_out_keywords,
)
from app.services.ai.text_response_generator import generate_text_response
from app.services.ai.text_response_timing import calculate_text_response_delay_ms
from app.services.outbound.message_trace import (
    OutboundTraceDraft,
    build_conversation_state,
    build_mandate_authorization,
    message_trace_service,
)

logger = structlog.get_logger()

# Pending responses waiting for debounce
_pending_responses: dict[str, asyncio.Task[None]] = {}


async def process_inbound_with_ai(  # noqa: PLR0911
    conversation_id: uuid.UUID,
    workspace_id: uuid.UUID,
    db: AsyncSession,
    response_started_at: float | None = None,
) -> None:
    """Process inbound message and generate AI response.

    Includes AI-powered opt-out detection that runs during the debounce delay,
    distinguishing between genuine opt-outs and false positives like
    "I think you should quit" (insult) vs "quit texting me" (opt-out).

    Args:
        conversation_id: The conversation ID
        workspace_id: Workspace ID
        db: Database session
        response_started_at: Monotonic timestamp for when the latest inbound text arrived.
    """
    log = logger.bind(conversation_id=str(conversation_id))
    if response_started_at is None:
        response_started_at = time.monotonic()
    log.info("processing_inbound_with_ai")

    # Get conversation with agent
    result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.workspace_id == workspace_id,
        )
    )
    conversation = result.scalar_one_or_none()

    if not conversation:
        log.error("conversation_not_found")
        return

    if not conversation.ai_enabled or conversation.ai_paused:
        log.info("ai_disabled_for_conversation")
        return

    if not conversation.assigned_agent_id:
        log.info("no_agent_assigned")
        return

    # Get agent
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == conversation.assigned_agent_id,
            Agent.workspace_id == workspace_id,
        )
    )
    agent = agent_result.scalar_one_or_none()

    if not agent or not agent.is_active:
        log.info("agent_not_active")
        return

    try:
        # Workspace integration, else the global Codex-subscription order.
        credential_context = await resolve_text_credentials(db, workspace_id)
    except OpenAICredentialError:
        log.error("no_openai_credential")
        return

    # === AI-POWERED OPT-OUT DETECTION ===
    # Get last inbound message to check for opt-out intent
    last_msg_result = await db.execute(
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.direction == "inbound",
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )
    last_inbound = last_msg_result.scalar_one_or_none()

    if last_inbound and has_potential_opt_out_keywords(last_inbound.body):
        log.info("potential_opt_out_detected", message_preview=last_inbound.body[:50])

        # Get conversation context for better classification
        messages_context = await build_message_context(conversation, db, max_messages=5)

        # Run AI classifier to verify intent
        with openai_credentials_scope(credential_context):
            is_genuine_opt_out = await classify_opt_out_intent(
                message=last_inbound.body,
                conversation_context=messages_context,
            )

        if is_genuine_opt_out:
            # Confirmed opt-out - disable AI and don't respond
            conversation.ai_enabled = False
            await db.commit()
            log.info(
                "opt_out_confirmed_by_ai",
                message=last_inbound.body[:100],
            )
            return
        else:
            log.info(
                "opt_out_rejected_by_ai",
                message=last_inbound.body[:100],
            )
            # Not a genuine opt-out - proceed with normal response

    # Build a decision/trace draft so this autonomous send is explainable later.
    trace = OutboundTraceDraft(
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        agent_id=agent.id,
        prompt_version_id=await _active_prompt_version_id(db, agent.id),
    )

    # Generate response
    with openai_credentials_scope(credential_context):
        response_text = await generate_text_response(
            agent=agent,
            conversation=conversation,
            db=db,
            trace=trace,
        )

    if not response_text:
        log.warning("no_response_generated")
        return

    # Snapshot the prospect/conversation state and the authorizing mandate rule
    # at decision time (before the human-like send delay mutates anything).
    mandate = await _workspace_autonomy_mandate(db, workspace_id)
    trace.conversation_state = build_conversation_state(conversation, last_inbound=last_inbound)
    trace.mandate = build_mandate_authorization(
        mandate,
        last_inbound_body=last_inbound.body if last_inbound else None,
    )

    response_delay_ms = calculate_text_response_delay_ms(
        response_text=response_text,
        minimum_delay_ms=agent.text_response_delay_ms,
    )
    elapsed_ms = round((time.monotonic() - response_started_at) * 1000)
    send_wait_ms = max(0, response_delay_ms - elapsed_ms)
    agent_id = agent.id

    await _send_ai_text_response_after_delay(
        db=db,
        conversation_id=conversation_id,
        workspace_id=workspace_id,
        agent_id=agent_id,
        response_text=response_text,
        target_delay_ms=response_delay_ms,
        elapsed_ms=elapsed_ms,
        wait_ms=send_wait_ms,
        log=log,
        trace=trace,
    )


async def _send_ai_text_response_after_delay(
    *,
    db: AsyncSession,
    conversation_id: uuid.UUID,
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    response_text: str,
    target_delay_ms: int,
    elapsed_ms: int,
    wait_ms: int,
    log: Any,
    trace: OutboundTraceDraft | None = None,
) -> None:
    """Wait the remaining human-like delay, re-check state, then send."""
    from app.services.telephony.text_provider import get_text_message_provider

    if wait_ms > 0:
        log.info(
            "ai_response_waiting_to_send",
            response_length=len(response_text),
            target_delay_ms=target_delay_ms,
            elapsed_ms=elapsed_ms,
            wait_ms=wait_ms,
        )
        await db.rollback()
        await asyncio.sleep(wait_ms / 1000.0)

    current_conversation = await _load_sendable_conversation(
        db=db,
        conversation_id=conversation_id,
        agent_id=agent_id,
        log=log,
    )
    if current_conversation is None:
        return

    provider_name = _preferred_provider_for_conversation(current_conversation)
    sms_service = get_text_message_provider(provider_name)
    try:
        sent_message = await sms_service.send_message(
            to_number=current_conversation.contact_phone,
            from_number=current_conversation.workspace_phone,
            body=response_text,
            db=db,
            workspace_id=workspace_id,
            agent_id=agent_id,
        )
        if trace is not None:
            try:
                await message_trace_service.record(db, draft=trace, message=sent_message)
                await db.commit()
            except Exception:
                # Trace persistence must never block or undo a real send.
                log.exception("ai_response_trace_persist_failed")
                await db.rollback()
        log.info(
            "ai_response_sent",
            response_length=len(response_text),
            target_delay_ms=target_delay_ms,
            wait_ms=wait_ms,
        )
    except Exception as e:
        log.error(
            "failed_to_send_ai_response",
            error=str(e),
            error_type=type(e).__name__,
        )
    finally:
        await sms_service.close()


async def _active_prompt_version_id(db: AsyncSession, agent_id: uuid.UUID) -> uuid.UUID | None:
    """Return the agent's active prompt-version id for trace attribution, if any."""
    result = await db.execute(
        select(PromptVersion.id).where(
            PromptVersion.agent_id == agent_id,
            PromptVersion.is_active.is_(True),
        )
    )
    return result.scalars().first()


async def _workspace_autonomy_mandate(
    db: AsyncSession, workspace_id: uuid.UUID
) -> dict[str, Any] | None:
    """Load the raw workspace autonomy mandate that authorizes autonomous sends."""
    result = await db.execute(
        select(Workspace.autonomy_mandate).where(Workspace.id == workspace_id)
    )
    return result.scalars().first()


async def _load_sendable_conversation(
    *,
    db: AsyncSession,
    conversation_id: uuid.UUID,
    agent_id: uuid.UUID,
    log: Any,
) -> Conversation | None:
    """Return the conversation if it should still receive the delayed AI reply."""
    current_result = await db.execute(
        select(Conversation).where(Conversation.id == conversation_id)
    )
    current_conversation = current_result.scalar_one_or_none()
    if not current_conversation:
        log.info("conversation_removed_before_ai_response_send")
        return None
    if (
        not current_conversation.ai_enabled
        or current_conversation.ai_paused
        or current_conversation.assigned_agent_id != agent_id
    ):
        log.info("ai_response_skipped_after_delay")
        return None
    return current_conversation


def _preferred_provider_for_conversation(conversation: Conversation) -> str | None:
    """Keep AI replies on the same text transport as the inbound thread."""
    if conversation.channel == "imessage":
        return "mac_relay"
    return None


async def schedule_ai_response(
    conversation_id: uuid.UUID,
    workspace_id: uuid.UUID,
    delay_ms: int = 3000,
) -> None:
    """Schedule an AI response after a delay (for message batching).

    If called multiple times for the same conversation within the delay,
    the timer resets to wait for more messages.

    Args:
        conversation_id: The conversation ID
        workspace_id: Workspace ID
        delay_ms: Delay in milliseconds before responding
    """
    from app.db.session import AsyncSessionLocal

    key = str(conversation_id)
    log = logger.bind(conversation_id=key, delay_ms=delay_ms)

    # Cancel any existing pending response
    if key in _pending_responses:
        _pending_responses[key].cancel()
        log.debug("cancelled_pending_response")

    scheduled_at = time.monotonic()

    async def delayed_response() -> None:
        """Execute response after delay."""
        log.info("delayed_response_started")
        try:
            await asyncio.sleep(delay_ms / 1000.0)

            # Process in new database session
            async with AsyncSessionLocal() as db:
                await process_inbound_with_ai(
                    conversation_id,
                    workspace_id,
                    db,
                    response_started_at=scheduled_at,
                )

        except asyncio.CancelledError:
            log.info("response_cancelled")
        except Exception:
            log.exception("delayed_response_error")
        finally:
            _pending_responses.pop(key, None)

    # Create and store task
    task = asyncio.create_task(delayed_response())
    _pending_responses[key] = task
    log.info("ai_response_scheduled")
