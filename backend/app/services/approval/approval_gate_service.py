"""Central approval gate for the HITL (Human-In-The-Loop) system.

Decides whether an AI-proposed action should execute immediately,
be blocked, or be queued for human approval based on the agent's
HumanProfile policies.
"""

from __future__ import annotations

import inspect
import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.human_profile import HumanProfile
from app.models.pending_action import PendingAction
from app.models.workspace import Workspace
from app.services.approval.booking_approval import BookAppointmentActionHandler
from app.services.autonomy_mandate import autonomy_allows_action
from app.services.telephony.text_delivery import TextDeliveryError

logger = logging.getLogger(__name__)


def _status_value(status: Any) -> str | None:
    """Return a model/enum/string status as a plain string."""
    value = getattr(status, "value", status)
    return str(value) if value is not None else None


class ApprovalActionExecutionError(RuntimeError):
    """Raised when an approved action handler fails and should be retried."""

    def __init__(self, action_id: uuid.UUID, action_type: str) -> None:
        self.action_id = action_id
        self.action_type = action_type
        super().__init__(f"Failed to execute approved action {action_id} ({action_type})")


class ApprovalRetryError(ValueError):
    """Raised when a failed action cannot be sent back for another attempt."""


# Action types with external side effects that must never run twice. Their
# execution claims the row (``FOR UPDATE SKIP LOCKED``) and re-checks status so
# concurrent workers or repeated approvals cannot execute the same action.
EXCLUSIVE_ACTION_TYPES = frozenset({"book_appointment"})


class ApprovedActionHandler(Protocol):
    """Typed handler contract for executing one pending-action command type."""

    @property
    def action_type(self) -> str:
        """PendingAction.action_type handled by this command handler."""
        ...

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        """Execute the approved pending action and return a JSON-serializable result."""
        ...


@dataclass(slots=True, frozen=True)
class OutboundFollowUpCampaignSuggestionHandler:
    """Acknowledge an approved outbound follow-up campaign suggestion."""

    action_type: str = "outbound_improvement.follow_up_campaign"

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        return {
            "status": "acknowledged",
            "recommendation": action.action_payload.get("recommended_campaign", {}),
            "source": action.context.get("source"),
            "dedupe_key": action.context.get("dedupe_key"),
        }


@dataclass(slots=True, frozen=True)
class DealCoachFollowUpActionHandler:
    """Send an approved Deal Coach drafted SMS via the normal contact send path.

    The Deal Coach queues a ready-to-send follow-up for human approval. Once an
    operator approves it, execution must perform the outbound send so the
    PendingAction ``executed`` state means the drafted message was handed to the
    configured text provider.
    """

    action_type: str = "deal_coach.follow_up"

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        from app.services.contacts import ContactService
        from app.services.contacts.exceptions import (
            ContactNotFoundError,
            ContactPhoneNotConfiguredError,
            ContactValidationError,
        )
        from app.services.idempotency import derive_outbound_key

        payload = action.action_payload
        channel = str(payload.get("channel") or "").strip().lower()
        if channel != "sms":
            return {
                "error": "unsupported_deal_coach_channel",
                "channel": payload.get("channel"),
                "detail": "Only Deal Coach SMS drafts can be sent on approval.",
            }

        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            return {"error": "missing_message_body", "channel": channel}

        raw_contact_id = payload.get("contact_id") or action.context.get("contact_id")
        if raw_contact_id is None:
            return {"error": "missing_contact_id", "contact_id": None}
        try:
            contact_id = int(raw_contact_id)
        except (TypeError, ValueError):
            return {"error": "missing_contact_id", "contact_id": raw_contact_id}

        from_number = payload.get("from_number")
        idempotency_key = derive_outbound_key("approval_deal_coach_follow_up", action.id)

        try:
            message = await ContactService(db).send_message(
                contact_id=contact_id,
                workspace_id=action.workspace_id,
                message_body=body,
                from_number=str(from_number) if from_number else None,
                agent_id=action.agent_id,
                idempotency_key=idempotency_key,
            )
        except TextDeliveryError as exc:
            message = exc.failed_message
        except (
            ContactNotFoundError,
            ContactPhoneNotConfiguredError,
            ContactValidationError,
        ) as exc:
            return {
                "error": "deal_coach_send_not_ready",
                "channel": channel,
                "contact_id": contact_id,
                "detail": str(exc),
            }

        message_status = _status_value(getattr(message, "status", None))
        result = {
            "status": "sent",
            "channel": channel,
            "opportunity_id": action.context.get("opportunity_id"),
            "contact_id": contact_id,
            "message_id": str(getattr(message, "id", "")),
            "message_status": message_status,
            "source": action.context.get("source"),
        }
        if message_status == "failed":
            result = {
                "error": "message_send_failed",
                "channel": channel,
                "contact_id": contact_id,
                "message_id": str(getattr(message, "id", "")),
                "message_status": message_status,
                "detail": TextDeliveryError(message).message,
            }
        return result


@dataclass(slots=True, frozen=True)
class LaunchCampaignHandler:
    """Start an auto-drafted outbound campaign once a human approves it.

    The auto-draft worker parks a draft campaign behind an
    ``outbound.launch_campaign`` PendingAction; approval flips the draft to
    running via the shared campaign lifecycle (same path as the campaigns
    API), so every send still passes the human gate.
    """

    action_type: str = "outbound.launch_campaign"

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        from app.services.campaigns.campaign_lifecycle import (
            CampaignLifecycleError,
            get_campaign_for_workspace,
            start_campaign,
        )

        raw_campaign_id = action.action_payload.get("campaign_id")
        try:
            campaign_id = uuid.UUID(str(raw_campaign_id))
        except (TypeError, ValueError):
            return {"error": "invalid_campaign_id", "campaign_id": raw_campaign_id}

        campaign = await get_campaign_for_workspace(db, campaign_id, action.workspace_id)
        if campaign is None:
            return {"error": "campaign_not_found", "campaign_id": str(campaign_id)}

        try:
            result = await start_campaign(db, campaign)
        except CampaignLifecycleError as exc:
            return {
                "error": "campaign_not_startable",
                "campaign_id": str(campaign_id),
                "detail": str(exc),
            }

        return {
            "status": "started",
            "campaign_id": str(campaign_id),
            "campaign_status": result.status.value,
            "contact_count": result.contact_count,
        }


@dataclass(slots=True, frozen=True)
class SendSmsActionHandler:
    """Execute a send_sms pending action via the configured text provider."""

    action_type: str = "send_sms"
    provider_factory: Callable[[], Any] | None = None

    async def execute(self, db: AsyncSession, action: PendingAction) -> dict[str, Any]:
        from app.services.idempotency import derive_outbound_key
        from app.services.telephony.text_provider import get_text_message_provider

        payload = action.action_payload
        provider_factory = self.provider_factory or get_text_message_provider
        sms_service = provider_factory()
        # Stable per-pending-action key. A pending action is executed at
        # most once on success; the approval_worker retries this method on
        # transient failure, and the key ensures the SMS isn't sent twice
        # if the prior attempt reached the provider but failed to commit.
        idempotency_key = derive_outbound_key("approval_send_sms", action.id)
        try:
            message = await sms_service.send_message(
                to_number=payload["to_number"],
                from_number=payload["from_number"],
                body=payload["text"],
                db=db,
                workspace_id=action.workspace_id,
                agent_id=action.agent_id,
                idempotency_key=idempotency_key,
            )
            message_status = _status_value(getattr(message, "status", None))
            if message_status == "failed":
                return {
                    "error": "message_send_failed",
                    "to": payload["to_number"],
                    "message_id": str(getattr(message, "id", "")),
                    "message_status": message_status,
                    "detail": TextDeliveryError(message).message,
                }
            return {
                "status": "sent",
                "to": payload["to_number"],
                "message_id": str(getattr(message, "id", "")),
                "message_status": message_status,
            }
        except TextDeliveryError as exc:
            return {
                "error": "message_send_failed",
                "to": payload["to_number"],
                "message_id": str(exc.failed_message.id),
                "message_status": "failed",
                "detail": exc.message,
            }
        finally:
            await sms_service.close()


class ApprovalGateService:
    """Central decision point: should an action execute immediately or be queued for approval?"""

    def __init__(self, action_handlers: Iterable[ApprovedActionHandler] | None = None) -> None:
        handlers = (
            tuple(action_handlers) if action_handlers is not None else self._default_handlers()
        )
        self._action_handlers = {handler.action_type: handler for handler in handlers}

    @staticmethod
    def _default_handlers() -> tuple[ApprovedActionHandler, ...]:
        book_appointment_handler: ApprovedActionHandler = BookAppointmentActionHandler()
        send_sms_handler: ApprovedActionHandler = SendSmsActionHandler()
        outbound_handler: ApprovedActionHandler = OutboundFollowUpCampaignSuggestionHandler()
        deal_coach_handler: ApprovedActionHandler = DealCoachFollowUpActionHandler()
        launch_campaign_handler: ApprovedActionHandler = LaunchCampaignHandler()
        from app.services.revenue_engine.approvals import revenue_engine_handlers

        return (
            book_appointment_handler,
            send_sms_handler,
            outbound_handler,
            deal_coach_handler,
            launch_campaign_handler,
            *revenue_engine_handlers(),
        )

    async def check_and_execute_or_queue(
        self,
        db: AsyncSession | None,
        agent_id: uuid.UUID | None,
        workspace_id: uuid.UUID,
        action_type: str,
        action_payload: dict[str, Any],
        description: str,
        context: dict[str, Any] | None = None,
        urgency: str = "normal",
        require_approval_without_agent: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Evaluate action against the agent's HumanProfile policy.

        Returns a tuple of (decision, metadata) where decision is one of:
        - "auto": caller should proceed with normal execution
        - "blocked": action is permanently blocked by policy
        - "pending": action queued for human review (metadata has action_id)
        """
        if agent_id is None and not require_approval_without_agent:
            return ("auto", None)

        if db is None:
            from app.db.session import AsyncSessionLocal

            async with AsyncSessionLocal() as session:
                return await self._evaluate(
                    session,
                    agent_id=agent_id,
                    workspace_id=workspace_id,
                    action_type=action_type,
                    action_payload=action_payload,
                    description=description,
                    context=context or {},
                    urgency=urgency,
                    require_approval_without_agent=require_approval_without_agent,
                )

        return await self._evaluate(
            db,
            agent_id=agent_id,
            workspace_id=workspace_id,
            action_type=action_type,
            action_payload=action_payload,
            description=description,
            context=context or {},
            urgency=urgency,
            require_approval_without_agent=require_approval_without_agent,
        )

    async def _evaluate(
        self,
        db: AsyncSession,
        *,
        agent_id: uuid.UUID | None,
        workspace_id: uuid.UUID,
        action_type: str,
        action_payload: dict[str, Any],
        description: str,
        context: dict[str, Any],
        urgency: str,
        require_approval_without_agent: bool,
    ) -> tuple[str, dict[str, Any] | None]:
        """Core evaluation logic."""
        # Live-call helpers inherit their parent tool's policy, but cannot be
        # replayed later by an approval worker after the call/hold has expired.
        live_call_parent = {
            "hold_booking_slot": "book_appointment",
            "booking_recovery": "book_appointment",
            "navigate_booking_menu": "send_dtmf",
        }.get(action_type)
        policy_action_type = live_call_parent or action_type
        raw_workspace = db.get(Workspace, workspace_id)
        workspace = await raw_workspace if inspect.isawaitable(raw_workspace) else None
        if workspace is not None and autonomy_allows_action(
            workspace.autonomy_mandate,
            action_type=policy_action_type,
            action_payload=action_payload,
            context=context,
        ):
            logger.info(
                "Workspace autonomy mandate auto-approved %s for workspace %s",
                action_type,
                workspace_id,
            )
            return ("auto", {"source": "autonomy_mandate"})

        profile: HumanProfile | None = None
        if agent_id is not None:
            result = await db.execute(select(HumanProfile).where(HumanProfile.agent_id == agent_id))
            profile = result.scalar_one_or_none()

        if profile is None and not require_approval_without_agent:
            logger.debug(
                "No HumanProfile for agent %s — auto-approving %s",
                agent_id,
                action_type,
            )
            return ("auto", None)

        policy = (
            profile.action_policies.get(policy_action_type, profile.default_policy)
            if profile
            else "ask"
        )

        if policy == "auto":
            logger.info("Policy auto-approve for %s on agent %s", action_type, agent_id)
            return ("auto", None)

        if policy == "never":
            logger.info("Policy blocked %s on agent %s", action_type, agent_id)
            return ("blocked", None)

        # policy == "ask" (or any unrecognised value falls through to ask)
        if live_call_parent:
            return ("blocked", {"reason": "live_call_action_requires_operator"})
        action = await self._create_pending_action(
            db,
            agent_id=agent_id,
            workspace_id=workspace_id,
            action_type=action_type,
            action_payload=action_payload,
            description=description,
            context=context,
            urgency=urgency,
            profile=profile,
        )
        logger.info(
            "Queued PendingAction %s (%s) for agent %s",
            action.id,
            action_type,
            agent_id,
        )
        return ("pending", {"action_id": str(action.id), "description": description})

    async def _create_pending_action(
        self,
        db: AsyncSession,
        *,
        agent_id: uuid.UUID | None,
        workspace_id: uuid.UUID,
        action_type: str,
        action_payload: dict[str, Any],
        description: str,
        context: dict[str, Any],
        urgency: str,
        profile: HumanProfile | None,
    ) -> PendingAction:
        """Create a PendingAction row with expiration derived from profile settings."""
        timeout_minutes = profile.auto_reject_timeout_minutes if profile else 1440
        expires_at: datetime | None = None
        if timeout_minutes > 0:
            expires_at = datetime.now(UTC) + timedelta(minutes=timeout_minutes)

        action = PendingAction(
            agent_id=agent_id,
            workspace_id=workspace_id,
            action_type=action_type,
            action_payload=action_payload,
            description=description,
            context=context,
            urgency=urgency,
            status="pending",
            expires_at=expires_at,
        )
        db.add(action)
        await db.commit()
        await db.refresh(action)
        return action

    async def approve_action(
        self,
        db: AsyncSession,
        action_id: uuid.UUID,
        user_id: int,
        channel: str = "web",
    ) -> PendingAction:
        """Mark a pending action as approved.

        Idempotent: the row is locked and only a still-``pending`` action is
        approved, so a repeated or concurrent approval cannot re-queue an action
        that already ran (or is running).
        """
        result = await db.execute(
            select(PendingAction)
            .where(PendingAction.id == action_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        action = result.scalar_one()
        if action.status != "pending":
            await db.commit()
            return action

        action.status = "approved"
        action.reviewed_by_id = user_id
        action.reviewed_at = datetime.now(UTC)
        action.review_channel = channel
        await db.commit()
        await db.refresh(action)
        return action

    async def reject_action(
        self,
        db: AsyncSession,
        action_id: uuid.UUID,
        user_id: int,
        reason: str | None = None,
        channel: str = "web",
    ) -> PendingAction:
        """Mark a pending action as rejected."""
        result = await db.execute(select(PendingAction).where(PendingAction.id == action_id))
        action = result.scalar_one()

        action.status = "rejected"
        action.reviewed_by_id = user_id
        action.reviewed_at = datetime.now(UTC)
        action.review_channel = channel
        action.rejection_reason = reason
        await db.commit()
        await db.refresh(action)
        return action

    async def execute_approved_action(
        self,
        db: AsyncSession,
        action: PendingAction,
    ) -> dict[str, Any]:
        """Execute an approved action by dispatching to the appropriate service.

        Supported action types:
        - book_appointment -> BookingService
        - send_sms -> TelnyxSMSService
        """
        if action.status != "approved":
            logger.warning(
                "Refusing to execute non-approved action %s with status %s",
                action.id,
                action.status,
            )
            return {
                "error": "action_not_approved",
                "action_id": str(action.id),
                "status": action.status,
            }

        if action.action_type in EXCLUSIVE_ACTION_TYPES and not await self._claim_for_execution(
            db, action
        ):
            return {
                "error": "action_not_claimed",
                "action_id": str(action.id),
                "status": action.status,
            }

        try:
            execution_result = await self._dispatch_action(db, action)
        except Exception as exc:
            logger.exception(
                "Failed to execute approved action %s (%s)",
                action.id,
                action.action_type,
            )
            raise ApprovalActionExecutionError(action.id, action.action_type) from exc

        action.status = "failed" if execution_result.get("error") else "executed"
        action.executed_at = datetime.now(UTC)
        action.execution_result = execution_result
        await db.commit()
        return execution_result

    async def _claim_for_execution(self, db: AsyncSession, action: PendingAction) -> bool:
        """Lock the action row and confirm it is still approved.

        Another executor holding the lock (or having already moved the row out of
        ``approved``) makes this return False, so the side effect runs once.
        """
        result = await db.execute(
            select(PendingAction)
            .where(
                PendingAction.id == action.id,
                PendingAction.workspace_id == action.workspace_id,
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        claimed = result.scalar_one_or_none()
        if claimed is None or claimed.status != "approved":
            logger.info("Skipping action %s: already claimed or no longer approved", action.id)
            return False
        return True

    async def retry_failed_action(
        self,
        db: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        action_id: uuid.UUID,
        user_id: int,
        slot: tuple[str, str] | None = None,
        channel: str = "web",
    ) -> PendingAction:
        """Send a retryable failed action back to ``approved`` for another attempt.

        ``slot`` lets the operator pick a new booking time (for example one of the
        alternatives returned when the requested slot was taken). The original
        request is preserved in ``context["requested_slot"]``. Availability is
        re-checked with the provider when the retry runs.
        """
        result = await db.execute(
            select(PendingAction)
            .where(PendingAction.id == action_id, PendingAction.workspace_id == workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        action = result.scalar_one_or_none()
        if action is None:
            raise LookupError("Pending action not found")
        if action.status != "failed":
            raise ApprovalRetryError(f"Action is {action.status}; only failed actions can retry")
        previous = action.execution_result or {}
        if previous.get("retryable") is not True:
            raise ApprovalRetryError("This failure cannot be retried safely")

        context = dict(action.context or {})
        if slot is not None:
            if action.action_type != "book_appointment":
                raise ApprovalRetryError("Only booking actions accept a new time")
            payload = dict(action.action_payload or {})
            context.setdefault(
                "requested_slot", {"date": payload.get("date"), "time": payload.get("time")}
            )
            payload["date"], payload["time"] = slot
            action.action_payload = payload
            context["slot_changed_by_user_id"] = user_id
        context["retry_count"] = int(context.get("retry_count") or 0) + 1
        context["last_failure"] = {
            "error_code": previous.get("error_code"),
            "error": previous.get("error"),
        }
        action.context = context
        action.status = "approved"
        action.reviewed_by_id = user_id
        action.reviewed_at = datetime.now(UTC)
        action.review_channel = channel
        action.executed_at = None
        action.execution_result = None
        await db.commit()
        await db.refresh(action)
        return action

    async def _dispatch_action(
        self,
        db: AsyncSession,
        action: PendingAction,
    ) -> dict[str, Any]:
        """Route an action to the correct service for execution."""
        from app.services.ai.crm_assistant._tool_metadata import get_approved_action_executor

        handler = self._action_handlers.get(action.action_type)
        if handler is not None:
            return await handler.execute(db, action)

        crm_assistant_handler = get_approved_action_executor(action.action_type)
        if crm_assistant_handler is not None:
            result: dict[str, Any] = await crm_assistant_handler(db, action)
            return result

        logger.warning(
            "No handler for action type %s (action %s)",
            action.action_type,
            action.id,
        )
        return {"error": "unsupported_action_type", "type": action.action_type}

    async def _execute_outbound_follow_up_campaign_suggestion(
        self,
        db: AsyncSession,
        action: PendingAction,
    ) -> dict[str, Any]:
        """Acknowledge an approved outbound follow-up campaign suggestion."""
        return await OutboundFollowUpCampaignSuggestionHandler().execute(db, action)

    async def _execute_book_appointment(
        self,
        db: AsyncSession,
        action: PendingAction,
    ) -> dict[str, Any]:
        """Execute a book_appointment action via BookingService."""
        return await BookAppointmentActionHandler().execute(db, action)

    async def _execute_send_sms(
        self,
        db: AsyncSession,
        action: PendingAction,
    ) -> dict[str, Any]:
        """Execute a send_sms action via the configured text provider."""
        return await SendSmsActionHandler().execute(db, action)


approval_gate_service = ApprovalGateService()
