"""Transcript analysis worker.

Polls voice call messages with a transcript but no sentiment analysis,
runs them through the transcript analysis service, and merges results
into the linked CallOutcome.signals dict.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import AsyncSessionLocal
from app.models.call_outcome import CallOutcome
from app.models.conversation import Message
from app.services.ai.bandit_reward_service import record_bandit_reward
from app.services.ai.call_judge import judge_call
from app.services.ai.model_config import Selection, resolve_model
from app.services.ai.openai_credentials import (
    openai_credentials_scope,
    resolve_workspace_text_credentials,
)
from app.services.ai.transcript_analysis import analyze_transcript
from app.workers.base import BaseWorker, WorkerRegistry
from app.workers.retryable import RetryableWorker

BATCH_SIZE = 10


def _failure_detail(exc: BaseException) -> dict[str, object]:
    """Describe an evaluation failure without echoing transcript text into logs."""
    detail: dict[str, object] = {"error_type": type(exc).__name__}
    if isinstance(exc, ValidationError):
        detail["invalid_fields"] = [
            ".".join(str(part) for part in err["loc"]) for err in exc.errors(include_input=False)
        ][:10]
    elif isinstance(exc, ValueError):
        # validate_judgment raises short, transcript-free reasons (e.g. "Unverifiable evidence").
        detail["error"] = str(exc)[:200]
    return detail


async def _load_policies(
    db: AsyncSession, items: list[tuple[Message, CallOutcome, str | None]]
) -> dict[tuple[uuid.UUID, uuid.UUID | None], tuple[Selection, Selection]]:
    policies: dict[tuple[uuid.UUID, uuid.UUID | None], tuple[Selection, Selection]] = {}
    for msg, _, _ in items:
        key = (msg.conversation.workspace_id, msg.agent_id)
        if key not in policies:
            policies[key] = (
                await resolve_model(db, "transcript_analysis", *key),
                await resolve_model(db, "transcript_judgment", *key),
            )
    return policies


class TranscriptAnalysisWorker(RetryableWorker, BaseWorker):
    """Background worker that analyzes voice call transcripts."""

    POLL_INTERVAL_SECONDS = 30
    COMPONENT_NAME = "transcript_analysis_worker"
    # Each cycle pulls up to BATCH_SIZE messages and runs them through the
    # transcript analysis service concurrently; cap matches BATCH_SIZE so a
    # full batch can fan out without bursting beyond the OpenAI rate budget.
    MAX_CONCURRENCY = BATCH_SIZE
    max_retries = 3
    backoff_base_seconds = 2.0

    async def _process_items(self) -> None:
        await self.execute_with_retry(self._process_batch, item_key="transcript_batch")

    async def _process_batch(self) -> None:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Message)
                .join(CallOutcome, CallOutcome.message_id == Message.id)
                .options(selectinload(Message.call_outcome), selectinload(Message.conversation))
                .where(
                    Message.channel == "voice",
                    CallOutcome.signals["live_only"].astext.is_(None),
                    or_(
                        CallOutcome.signals["analyzed"].astext.is_(None),
                        CallOutcome.signals["judge"].astext.is_(None),
                        (
                            (CallOutcome.signals["judge"]["error"].astext == "evaluation_failed")
                            & (CallOutcome.updated_at < datetime.now(UTC) - timedelta(minutes=30))
                        ),
                        (
                            (CallOutcome.signals["judge"]["error"].astext == "no_transcript")
                            & Message.transcript.is_not(None)
                        ),
                    ),
                    or_(
                        Message.transcript.is_not(None),
                        CallOutcome.created_at < datetime.now(UTC) - timedelta(minutes=5),
                    ),
                )
                .limit(BATCH_SIZE)
            )
            items: list[tuple[Message, CallOutcome, str | None]] = [
                (m, m.call_outcome, m.transcript)
                for m in result.scalars().all()
                if m.call_outcome is not None
            ]

            if not items:
                return

            self.logger.info("transcript_analysis_batch", count=len(items))

            policies = await _load_policies(db, items)
            # Background judging runs on each workspace's own OpenAI integration
            # (e.g. its Codex/ChatGPT subscription sign-in), else global creds.
            credentials = {
                workspace_id: await resolve_workspace_text_credentials(db, workspace_id)
                for workspace_id in {msg.conversation.workspace_id for msg, _, _ in items}
            }

            async def evaluate(
                workspace_id: uuid.UUID,
                transcript: str | None,
                analyzed: object,
                judged: object,
                extraction: Selection,
                judging: Selection,
            ) -> tuple[object, object]:
                if not transcript:
                    return None, None
                if isinstance(judged, dict) and judged.get("error") in (
                    "no_transcript",
                    "evaluation_failed",
                ):
                    judged = None
                with openai_credentials_scope(credentials.get(workspace_id)):
                    return await _evaluate_scoped(transcript, analyzed, judged, extraction, judging)

            async def _evaluate_scoped(
                transcript: str,
                analyzed: object,
                judged: object,
                extraction: Selection,
                judging: Selection,
            ) -> tuple[object, object]:
                analysis = await asyncio.gather(
                    analyze_transcript(transcript, selection=extraction)
                    if analyzed is None
                    else asyncio.sleep(0),
                    judge_call(transcript, selection=judging)
                    if judged is None
                    else asyncio.sleep(0),
                    return_exceptions=True,
                )
                return analysis

            results = await asyncio.gather(
                *(
                    evaluate(
                        msg.conversation.workspace_id,
                        text,
                        None
                        if outcome.signals.get("analyzed") == "unavailable"
                        else outcome.signals.get("analyzed"),
                        outcome.signals.get("judge"),
                        *policies[(msg.conversation.workspace_id, msg.agent_id)],
                    )
                    for msg, outcome, text in items
                ),
                return_exceptions=True,
            )
            for (msg, outcome, _text), evaluation_result in zip(items, results, strict=True):
                current: dict[str, object] = dict(outcome.signals or {})
                analysis: object
                judgment: object
                if isinstance(evaluation_result, BaseException):
                    self.logger.error(
                        "call_evaluation_failed",
                        message_id=str(msg.id),
                        **_failure_detail(evaluation_result),
                    )
                    analysis, judgment = evaluation_result, evaluation_result
                else:
                    analysis, judgment = evaluation_result
                if "analyzed" not in current or (current["analyzed"] == "unavailable" and _text):
                    if isinstance(analysis, BaseException):
                        self.logger.error(
                            "transcript_analysis_failed",
                            message_id=str(msg.id),
                            **_failure_detail(analysis),
                        )
                        current["analyzed"] = "error"
                    elif isinstance(analysis, dict):
                        current.update(analysis)
                        current["analyzed"] = True
                    else:
                        current["analyzed"] = "unavailable"
                if "judge" not in current or (
                    isinstance(current["judge"], dict)
                    and current["judge"].get("error") in ("no_transcript", "evaluation_failed")
                    and _text
                ):
                    if isinstance(judgment, BaseException):
                        self.logger.error(
                            "call_judge_failed", message_id=str(msg.id), **_failure_detail(judgment)
                        )
                        attempts = current.get("judge_attempts")
                        current["judge_attempts"] = (attempts if type(attempts) is int else 0) + 1
                        current["judge"] = {"human_review": True, "error": "evaluation_failed"}
                    else:
                        current["judge"] = judgment or {
                            "human_review": True,
                            "error": "no_transcript",
                        }
                outcome.signals = current
            await db.commit()
            for _, outcome, _ in items:
                await record_bandit_reward(db, outcome)


_registry = WorkerRegistry(TranscriptAnalysisWorker)
start_transcript_analysis_worker = _registry.start
stop_transcript_analysis_worker = _registry.stop
get_transcript_analysis_worker = _registry.get
