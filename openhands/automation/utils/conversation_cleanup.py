"""Checks and deletes an expired local run's conversation on the agent server.

The agent server owns everything it keeps for a conversation (its directory,
its container and its runtime data), so this only calls its API and never
touches those files.
"""

import logging
from datetime import datetime
from enum import Enum, auto

import httpx

from openhands.automation.backends import get_backend
from openhands.automation.models import AutomationRun
from openhands.automation.utils import log_extra
from openhands.automation.utils.time import ensure_utc


logger = logging.getLogger("automation.conversation_cleanup")

# Removing a conversation can include stopping and removing its container.
REQUEST_TIMEOUT_SECONDS = 30.0


class ConversationOutcome(Enum):
    """What the agent server said about a conversation."""

    # Running, or used since the cutoff.
    ACTIVE = auto()
    # Not used since the cutoff, or already gone.
    IDLE = auto()
    # Deleted now, or already gone.
    DELETED = auto()
    # The server answered, but not with what was asked.
    FAILED = auto()
    # The server did not answer.
    UNREACHABLE = auto()


async def _request(
    method: str,
    run: AutomationRun,
    conversation_id: str,
    path: str = "",
    params: dict[str, str] | None = None,
) -> httpx.Response | None:
    """Call the local agent server; None when it does not answer."""
    backend = get_backend(run)
    if not backend.is_local_mode:
        # A cloud conversation goes away with its sandbox, and resolving a
        # cloud execution context would create a new one.
        raise ValueError("Conversations are only cleaned up in local mode")

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            ctx = await backend.get_execution_context(client)
            return await client.request(
                method,
                f"{ctx.agent_url.rstrip('/')}/api/conversations/{conversation_id}{path}",
                params=params,
                headers={"X-Session-API-Key": ctx.session_key},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "Agent server did not answer %s for conversation %s: %r",
            method,
            conversation_id,
            exc,
            extra=log_extra(run_id=str(run.id)),
        )
        return None


def _refused(
    method: str, run: AutomationRun, conversation_id: str, reason: str
) -> ConversationOutcome:
    logger.warning(
        "Agent server could not handle %s for conversation %s: %s",
        method,
        conversation_id,
        reason,
        extra=log_extra(run_id=str(run.id)),
    )
    return ConversationOutcome.FAILED


async def check_run_conversation(
    run: AutomationRun, conversation_id: str, cutoff: datetime
) -> ConversationOutcome:
    """Tell whether a person or the agent used the conversation since ``cutoff``.

    A conversation can go on in Canvas long after the run that opened it. A
    recent ``updated_at`` proves that, but an old one proves nothing: a Docker
    conversation's container holds the new value until it stops, and a crash
    loses it. So the stored events decide. Neither read starts a container.
    """
    response = await _request("GET", run, conversation_id)
    if response is None:
        return ConversationOutcome.UNREACHABLE
    if response.status_code == httpx.codes.NOT_FOUND:
        return ConversationOutcome.IDLE
    if not response.is_success:
        return _refused("GET", run, conversation_id, f"HTTP {response.status_code}")
    try:
        info = response.json()
        running = info["execution_status"] == "running"
        updated_at = ensure_utc(datetime.fromisoformat(info["updated_at"]))
    except (ValueError, KeyError, TypeError) as exc:
        return _refused("GET", run, conversation_id, f"unexpected answer: {exc!r}")
    if running or updated_at >= cutoff:
        return ConversationOutcome.ACTIVE

    response = await _request(
        "GET",
        run,
        conversation_id,
        "/events/search",
        {"limit": "1", "timestamp__gte": cutoff.isoformat()},
    )
    if response is None:
        return ConversationOutcome.UNREACHABLE
    if response.status_code == httpx.codes.NOT_FOUND:
        return ConversationOutcome.IDLE
    if not response.is_success:
        return _refused("GET", run, conversation_id, f"HTTP {response.status_code}")
    try:
        recent_events = response.json()["items"]
    except (ValueError, KeyError, TypeError) as exc:
        return _refused("GET", run, conversation_id, f"unexpected answer: {exc!r}")
    return ConversationOutcome.ACTIVE if recent_events else ConversationOutcome.IDLE


async def delete_run_conversation(
    run: AutomationRun, conversation_id: str
) -> ConversationOutcome:
    """Ask the agent server to delete the conversation."""
    response = await _request("DELETE", run, conversation_id)
    if response is None:
        return ConversationOutcome.UNREACHABLE
    if response.is_success:
        logger.info(
            "Deleted expired conversation %s of run %s",
            conversation_id,
            run.id,
            extra=log_extra(run_id=str(run.id)),
        )
        return ConversationOutcome.DELETED
    if response.status_code == httpx.codes.NOT_FOUND:
        return ConversationOutcome.DELETED
    return _refused("DELETE", run, conversation_id, f"HTTP {response.status_code}")
