"""Per-run conversation cost caps (``max_budget_per_run``).

Before a capped run starts, the dispatcher requires the run's agent server to
advertise the conversation-budget contract. Service-started conversations carry
the cap in their start request. Custom SDK code receives the same value in
``AUTOMATION_MAX_BUDGET_PER_RUN`` and must pass it to the conversations it
starts. The SDK reports a budget stop with a structured ``MaxBudgetReached``
``ConversationErrorEvent`` in the completion callback.
"""

from __future__ import annotations

from typing import Annotated, Any

import httpx
from pydantic import Field, TypeAdapter, ValidationError

from openhands.automation.exceptions import ConversationStartError


# Run status codes for a capped run that cannot run capped. All are final for
# the run: a later run meets the same deployment.
BUDGET_UNSUPPORTED_MODE = "budget_unsupported_mode"
BUDGET_UNSUPPORTED = "budget_unsupported"

CONVERSATION_BUDGET_CAPABILITY = "conversation_budget_v1"

# Env var telling SDK runners which USD cap to pass to new conversations.
MAX_BUDGET_PER_RUN_ENV = "AUTOMATION_MAX_BUDGET_PER_RUN"

BUDGET_CAPABILITY_TIMEOUT_SECONDS = 30.0
# run_metadata key: the conversation the dispatcher started with the cap.
CAPPED_CONVERSATION_KEY = "capped_conversation_id"


MAX_BUDGET_PER_RUN_DESCRIPTION = (
    "Hard ceiling in USD on the accumulated LLM cost that SDK code applies to "
    "the run's conversation. Not with an event trigger whose destination is "
    "continue_conversation. The agent server checks conversation caps after "
    "every agent step, so the final step can overshoot it; a run that reaches "
    "it fails with MaxBudgetReached. A run is dispatched only after the agent "
    "server confirms the cap, so a deployment that cannot apply it fails the "
    "run instead of running it uncapped. Null means no cap."
)
MAX_BUDGET_PER_RUN_CONTINUE_CONVERSATION_ERROR = (
    "max_budget_per_run cannot be combined with an event trigger whose "
    "destination is continue_conversation: later events are delivered as turns "
    "of an existing conversation, which the cap cannot be applied to or verified on"
)


def max_budget_per_run_field() -> Any:
    """The cap's field, with the agent server's own constraints."""
    return Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description=MAX_BUDGET_PER_RUN_DESCRIPTION,
    )


_MAX_BUDGET_PER_RUN_ADAPTER: TypeAdapter[float | None] = TypeAdapter(
    Annotated[float | None, Field(gt=0, allow_inf_nan=False)]
)


def validate_max_budget_per_run(value: Any) -> float | None:
    """A cap from outside the API (git sync), with the API's constraints.

    Raises ValueError, so git sync skips the directory like any invalid field.
    """
    try:
        return _MAX_BUDGET_PER_RUN_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise ValueError(
            "max_budget_per_run must be a positive finite number or null"
        ) from exc


def max_budget_per_run_conflict(
    max_budget_per_run: float | None,
    *,
    trigger: Any,
) -> str | None:
    """Why an automation cannot carry ``max_budget_per_run``, or None.

    A continued conversation receives later events as turns, without a fresh
    conversation start where the cap can be applied. Custom SDK code receives
    the cap in ``AUTOMATION_MAX_BUDGET_PER_RUN`` and must pass it to the
    conversations it starts.
    """
    if max_budget_per_run is None:
        return None
    if isinstance(trigger, dict):
        destination = trigger.get("destination")
    else:
        destination = getattr(trigger, "destination", None)
    if destination == "continue_conversation":
        return MAX_BUDGET_PER_RUN_CONTINUE_CONVERSATION_ERROR
    return None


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
