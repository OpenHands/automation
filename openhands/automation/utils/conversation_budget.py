"""Per-run conversation cost caps (``max_budget_per_run``).

The app server is asked to start a capped run's conversation with the cap, but
an app server that predates the field may ignore it without an error, and its
own conversation read does not report it. So the cap is read back from the
agent server that owns the conversation, the run's sandbox, with the session
key the dispatcher already holds, before the prompt is sent. That agent server
enforces the cap (``ConversationState.max_budget_per_run``) after each agent
step and stops the run with a ``MaxBudgetReached`` conversation error.
"""

from __future__ import annotations

import math
from typing import Any

import httpx

from openhands.automation.exceptions import ConversationStartError


# Run status codes for a capped run that cannot run capped. All are final for
# the run: a later run meets the same deployment.
BUDGET_UNSUPPORTED_MODE = "budget_unsupported_mode"
BUDGET_UNSUPPORTED = "budget_unsupported"
BUDGET_UNVERIFIED = "budget_unverified"

# The SDK's ConversationErrorEvent code when a run reaches its cap.
MAX_BUDGET_REACHED_CODE = "MaxBudgetReached"
CONVERSATION_ERROR_EVENT_KIND = "ConversationErrorEvent"

# Env var telling the stock prompt runner that its conversation was started
# with a verified cap, so it must attach to it and never create its own.
MAX_BUDGET_PER_RUN_ENV = "AUTOMATION_MAX_BUDGET_PER_RUN"

BUDGET_READBACK_TIMEOUT_SECONDS = 30.0
# The completion callback's budget-stop lookup must finish well inside the SDK
# workspace's 10 s callback timeout.
BUDGET_STOP_LOOKUP_TIMEOUT_SECONDS = 5.0
# run_metadata key: the conversation the dispatcher started and verified the
# cap on. The callback reads a budget stop only for that conversation.
CAPPED_CONVERSATION_KEY = "capped_conversation_id"
# status_detail marker for a budget stop the service read back from that
# conversation's agent server. Auto-disable treats it as an expected outcome.
BUDGET_STOP_MARKER = "budget_stop"
# status_detail key: the id of the agent-server event the marker was read from.
BUDGET_STOP_EVENT_ID_KEY = "budget_stop_event_id"


def budget_matches(reported: Any, expected: float) -> bool:
    """Whether the agent server reports the cap the run asked for.

    Only a finite positive number counts: a missing field (an agent server
    without conversation budgets), null (the app server dropped the cap) or a
    different value all fail.
    """
    if isinstance(reported, bool) or not isinstance(reported, (int, float)):
        return False
    reported = float(reported)
    if not math.isfinite(reported) or reported <= 0:
        return False
    return math.isclose(reported, expected, rel_tol=1e-9, abs_tol=0.0)


async def verify_conversation_budget(
    client: httpx.AsyncClient,
    agent_url: str,
    session_key: str,
    conversation_id: str,
    expected: float,
) -> None:
    """Confirm the owning agent server holds ``expected`` as the conversation cap.

    ``GET /api/conversations/{id}`` returns the conversation's ``ConversationInfo``,
    whose ``max_budget_per_run`` comes from the state the run loop checks.
    Raises ConversationStartError (``budget_unverified``) unless it matches; an
    unreachable agent server is transient, everything else is final.
    """
    try:
        response = await client.get(
            f"{agent_url.rstrip('/')}/api/conversations/{conversation_id}",
            headers={"X-Session-API-Key": session_key},
            timeout=BUDGET_READBACK_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise ConversationStartError(
            "Could not read the conversation's cost cap back from the agent "
            f"server: {type(exc).__name__}",
            transient=True,
            code=BUDGET_UNVERIFIED,
        ) from exc
    if response.status_code >= 500:
        raise ConversationStartError(
            "Could not read the conversation's cost cap back from the agent "
            f"server (HTTP {response.status_code})",
            status_code=response.status_code,
            transient=True,
            code=BUDGET_UNVERIFIED,
        )
    if response.status_code >= 400:
        raise ConversationStartError(
            f"The agent server did not return conversation {conversation_id} "
            f"(HTTP {response.status_code}), so its cost cap cannot be verified",
            status_code=response.status_code,
            code=BUDGET_UNVERIFIED,
        )
    try:
        info = response.json()
    except ValueError:
        info = None
    if not isinstance(info, dict):
        raise ConversationStartError(
            "The agent server returned an unreadable conversation, so its cost "
            "cap cannot be verified",
            code=BUDGET_UNVERIFIED,
        )
    if "max_budget_per_run" not in info:
        raise ConversationStartError(
            "The agent server does not report conversation cost caps; upgrade "
            "it before running automations with max_budget_per_run",
            code=BUDGET_UNVERIFIED,
        )
    reported = info.get("max_budget_per_run")
    if not budget_matches(reported, expected):
        raise ConversationStartError(
            f"Conversation {conversation_id} was started with cost cap "
            f"{'none' if reported is None else reported} instead of {expected}; "
            "the OpenHands API may not support max_budget_per_run yet",
            code=BUDGET_UNVERIFIED,
        )


async def fetch_latest_conversation_error(
    client: httpx.AsyncClient,
    agent_url: str,
    session_key: str,
    conversation_id: str,
) -> dict[str, Any] | None:
    """The conversation's most recent ConversationErrorEvent, as JSON, or None."""
    response = await client.get(
        f"{agent_url.rstrip('/')}/api/conversations/{conversation_id}/events/search",
        params={
            "kind": CONVERSATION_ERROR_EVENT_KIND,
            "sort_order": "TIMESTAMP_DESC",
            "limit": 1,
        },
        headers={"X-Session-API-Key": session_key},
        timeout=30.0,
    )
    response.raise_for_status()
    page = response.json()
    items = page.get("items") if isinstance(page, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    return items[0]
