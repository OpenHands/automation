"""Per-run conversation cost caps (``max_budget_per_run``).

Before a capped run starts, the dispatcher requires the run's agent server to
advertise the conversation-budget contract. Service-started conversations carry
the cap in their start request. Custom SDK code receives the same value in
``AUTOMATION_MAX_BUDGET_PER_RUN`` and must pass it to the conversations it
starts. The SDK reports a budget stop with a structured ``MaxBudgetReached``
``ConversationErrorEvent`` in the completion callback.
"""

from __future__ import annotations

import httpx

from openhands.automation.exceptions import ConversationStartError


# Run status codes for a capped run that cannot run capped. All are final for
# the run: a later run meets the same deployment.
BUDGET_UNSUPPORTED_MODE = "budget_unsupported_mode"
BUDGET_UNSUPPORTED = "budget_unsupported"

# The SDK's ConversationErrorEvent code when a run reaches its cap.
MAX_BUDGET_REACHED_CODE = "MaxBudgetReached"
CONVERSATION_BUDGET_CAPABILITY = "conversation_budget_v1"

# Env var telling SDK runners which USD cap to pass to new conversations.
MAX_BUDGET_PER_RUN_ENV = "AUTOMATION_MAX_BUDGET_PER_RUN"

BUDGET_CAPABILITY_TIMEOUT_SECONDS = 30.0
# run_metadata key: the conversation the dispatcher started with the cap.
CAPPED_CONVERSATION_KEY = "capped_conversation_id"
# status_detail marker for a structured budget-stop callback. Auto-disable
# treats it as an expected outcome.
BUDGET_STOP_MARKER = "budget_stop"
# status_detail key: the id of the structured callback error event.
BUDGET_STOP_EVENT_ID_KEY = "budget_stop_event_id"


async def verify_agent_server_budget_capability(
    client: httpx.AsyncClient,
    agent_url: str,
    session_key: str,
) -> None:
    """Fail unless this agent server advertises conversation budget support."""
    try:
        response = await client.get(
            f"{agent_url.rstrip('/')}/server_info",
            headers={"X-Session-API-Key": session_key},
            timeout=BUDGET_CAPABILITY_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise ConversationStartError(
            f"Could not read the agent server budget capability: {type(exc).__name__}",
            transient=True,
            code=BUDGET_UNSUPPORTED,
        ) from exc
    if response.status_code >= 500:
        raise ConversationStartError(
            "Could not read the agent server budget capability "
            f"(HTTP {response.status_code})",
            status_code=response.status_code,
            transient=True,
            code=BUDGET_UNSUPPORTED,
        )
    if response.status_code >= 400:
        raise ConversationStartError(
            "The agent server does not expose its capability contract "
            f"(HTTP {response.status_code})",
            status_code=response.status_code,
            code=BUDGET_UNSUPPORTED,
        )
    try:
        info = response.json()
    except ValueError:
        info = None
    capabilities = info.get("capabilities") if isinstance(info, dict) else None
    if not isinstance(capabilities, list) or CONVERSATION_BUDGET_CAPABILITY not in {
        str(capability) for capability in capabilities
    }:
        raise ConversationStartError(
            "The agent server does not advertise conversation budget support; "
            "upgrade it before running automations with max_budget_per_run",
            code=BUDGET_UNSUPPORTED,
        )
