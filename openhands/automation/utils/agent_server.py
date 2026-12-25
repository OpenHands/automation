"""Agent server utilities for verifying run status.

Provides functions to query an agent server's bash command history to verify
automation run status. These functions work with both Cloud sandboxes and
local agent servers.
"""

import logging
from datetime import datetime
from enum import StrEnum

import httpx
from pydantic.dataclasses import dataclass

from openhands.automation.utils.log_context import log_extra
from openhands.automation.utils.time import ensure_utc
from openhands.automation.utils.transient import (
    TransientErrorInfo,
    classify_httpx_transient_error,
)
from openhands.sdk.workspace import AsyncRemoteWorkspace


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BashCommandResult:
    """Result of querying an agent server for the last bash command."""

    found: bool
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    error_info: TransientErrorInfo | None = None


async def stop_bash_command(agent_url: str, session_key: str, command_id: str) -> bool:
    """Stop one BashCommand and its process group on the agent server.

    The server treats finished and unknown ids as already stopped. A failure
    is logged, not raised, and returns False.
    """
    try:
        async with AsyncRemoteWorkspace(
            host=agent_url,
            api_key=session_key,
            working_dir="/",
        ) as workspace:
            await workspace.stop_command(command_id)
    except Exception:
        logger.warning("Failed to stop bash command %s", command_id, exc_info=True)
        return False
    logger.info("Stopped bash command %s", command_id)
    return True


async def pause_conversation(
    agent_url: str, session_key: str, conversation_id: str
) -> bool:
    """Pause a conversation on the agent server, so its agent stops working.

    Stopping a run's command only stops the script that drives the
    conversation; the agent loop runs in the agent server. A finished
    conversation is left as it is. A failure is logged, not raised, and
    returns False.
    """
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{agent_url.rstrip('/')}/api/conversations/{conversation_id}/pause",
                headers={"X-Session-API-Key": session_key},
            )
            resp.raise_for_status()
    except Exception:
        logger.warning(
            "Failed to pause conversation %s", conversation_id, exc_info=True
        )
        return False
    logger.info("Paused conversation %s", conversation_id)
    return True


# The SDK's RemoteWorkspace tags every conversation it creates with the
# AUTOMATION_RUN_ID it runs under, custom runners included.
RUN_ID_TAG = "automationrunid"
_SEARCH_PAGE_LIMIT = 100


async def find_run_conversations(
    agent_url: str,
    session_key: str,
    run_id: str,
    created_after: datetime | None = None,
) -> list[tuple[str, str]]:
    """Return (id, execution_status) of the conversations tagged with this run.

    Pages newest first until the first conversation created before
    *created_after*, or the end. Raises on transport and HTTP errors.
    """
    found: list[tuple[str, str]] = []
    params: dict[str, str | int] = {
        "limit": _SEARCH_PAGE_LIMIT,
        "sort_order": "CREATED_AT_DESC",
    }
    cutoff = ensure_utc(created_after) if created_after else None
    # The ACP route lists every conversation; the plain one skips ACP agents.
    # Servers without the ACP route (404) get the plain one.
    base = agent_url.rstrip("/")
    acp_url = url = f"{base}/api/acp/conversations/search"
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            resp = await client.get(
                url, params=params, headers={"X-Session-API-Key": session_key}
            )
            if resp.status_code == 404 and url == acp_url and "page_id" not in params:
                url = f"{base}/api/conversations/search"
                continue
            resp.raise_for_status()
            page = resp.json()
            for item in page.get("items", []):
                created = item.get("created_at")
                if (
                    cutoff
                    and created
                    and ensure_utc(datetime.fromisoformat(created)) < cutoff
                ):
                    return found
                if (item.get("tags") or {}).get(RUN_ID_TAG) == run_id:
                    found.append((str(item["id"]), str(item.get("execution_status"))))
            if not page.get("next_page_id"):
                return found
            params["page_id"] = page["next_page_id"]


async def get_last_bash_command_result(
    agent_url: str,
    session_key: str,
    command_id: str | None = None,
) -> BashCommandResult:
    """Query the agent server for a bash command's result.

    When *command_id* is supplied, returns the latest BashOutput for that
    specific command. This is the correct path on shared agent servers
    (local mode), where multiple bash commands from different runs — and
    from the agent's own TerminalTool — can be in flight concurrently;
    without the filter, "the latest BashOutput" can easily belong to
    something else and produce nonsensical error_detail values on the
    run record.

    When *command_id* is None, falls back to the (legacy) most-recent-
    output behavior. Callers that have a command id should always pass it.

    Args:
        agent_url: Agent server URL
        session_key: API key for the agent server
        command_id: Optional BashCommand id (hex) to filter by

    Returns:
        BashCommandResult with found=True if command result was retrieved
    """
    try:
        async with AsyncRemoteWorkspace(
            host=agent_url,
            api_key=session_key,
            working_dir="/",
        ) as workspace:
            output = await workspace.get_command_output(command_id)
        if output is None:
            return BashCommandResult(found=False, error="No bash output found")
        exit_code = output.get("exit_code")

        # If exit_code is None, the command is still running
        if exit_code is None:
            return BashCommandResult(
                found=True,
                exit_code=None,
                error="Command still running",
            )

        return BashCommandResult(
            found=True,
            exit_code=exit_code,
            stdout=output.get("stdout") or "",
            stderr=output.get("stderr") or "",
        )
    except Exception as e:
        logger.warning("Failed to get bash command result: %s", e)
        error_info = classify_httpx_transient_error(
            e,
            source="agent_server",
            operation="bash_events_search",
        )
        return BashCommandResult(
            found=False,
            error=error_info.detail if error_info else str(e),
            error_info=error_info,
        )


class VerificationOutcome(StrEnum):
    """Typed result of trying to verify an automation run."""

    COMPLETED = "completed"
    FAILED = "failed"
    STILL_RUNNING = "still_running"
    ENVIRONMENT_UNAVAILABLE = "environment_unavailable"
    TRANSIENT_ERROR = "transient_error"
    VERIFICATION_ERROR = "verification_error"


@dataclass(frozen=True)
class VerificationResult:
    """Result of verifying an automation run's status.

    The legacy fields (``verified``, ``success``, ``error``, and ``transient``)
    remain for compatibility. New code should branch on ``outcome`` and use
    ``detail`` / ``error_info`` for verification-system errors.
    """

    verified: bool | None = None
    success: bool | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    transient: bool = False
    outcome: VerificationOutcome | None = None
    detail: str | None = None
    error_info: TransientErrorInfo | None = None

    def __post_init__(self) -> None:
        outcome = self.outcome or self._infer_outcome()
        detail = self.detail if self.detail is not None else self.error
        error = self.error
        if (
            error is None
            and detail is not None
            and outcome
            not in (
                VerificationOutcome.COMPLETED,
                VerificationOutcome.FAILED,
            )
        ):
            error = detail

        verified = self.verified
        if verified is None:
            verified = outcome in (
                VerificationOutcome.COMPLETED,
                VerificationOutcome.FAILED,
            )

        success = self.success
        if success is None:
            if outcome == VerificationOutcome.COMPLETED:
                success = True
            elif outcome == VerificationOutcome.FAILED:
                success = False

        transient = self.transient or outcome == VerificationOutcome.TRANSIENT_ERROR

        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "detail", detail)
        object.__setattr__(self, "error", error)
        object.__setattr__(self, "verified", verified)
        object.__setattr__(self, "success", success)
        object.__setattr__(self, "transient", transient)

    def _infer_outcome(self) -> VerificationOutcome:
        if self.transient:
            return VerificationOutcome.TRANSIENT_ERROR
        if self.verified:
            if self.success is True or self.exit_code == 0:
                return VerificationOutcome.COMPLETED
            return VerificationOutcome.FAILED
        if self.error in ("Command still running", "No bash output found"):
            return VerificationOutcome.STILL_RUNNING
        if self.error and (
            self.error == "Sandbox not available" or "No sandbox_id" in self.error
        ):
            return VerificationOutcome.ENVIRONMENT_UNAVAILABLE
        return VerificationOutcome.VERIFICATION_ERROR


async def verify_run_on_agent_server(
    agent_url: str,
    session_key: str,
    run_id: str | None = None,
    bash_command_id: str | None = None,
) -> VerificationResult:
    """Verify an automation run's status by querying an agent server directly.

    This function queries the agent server's bash command history to determine
    if the automation command has completed and what its exit status was.

    Use this for local mode where the agent server is persistent and we don't
    need to discover the sandbox first.

    Args:
        agent_url: Agent server URL
        session_key: API key for the agent server
        run_id: Optional run ID for logging
        bash_command_id: Optional BashCommand id (hex) recorded for this
            run; when present, BashOutput lookups are scoped to it so the
            verifier doesn't sample an unrelated command's output from a
            shared agent server.

    Returns:
        VerificationResult with the verification outcome
    """
    agent_url = agent_url.rstrip("/")
    extra = log_extra(run_id=run_id)

    # Get last bash command result, scoped to this run's command if known.
    bash_result = await get_last_bash_command_result(
        agent_url, session_key, command_id=bash_command_id
    )

    if not bash_result.found:
        logger.warning(
            "Could not find bash command result: %s",
            bash_result.error,
            extra=extra,
        )
        if bash_result.error_info is not None:
            return VerificationResult(
                outcome=VerificationOutcome.TRANSIENT_ERROR,
                detail=bash_result.error,
                error_info=bash_result.error_info,
            )
        return VerificationResult(
            outcome=VerificationOutcome.STILL_RUNNING
            if bash_result.error == "No bash output found"
            else VerificationOutcome.VERIFICATION_ERROR,
            detail=bash_result.error,
        )

    if bash_result.exit_code is None:
        logger.info("Bash command still running", extra=extra)
        return VerificationResult(
            outcome=VerificationOutcome.STILL_RUNNING,
            detail="Command still running",
        )

    success = bash_result.exit_code == 0
    logger.info(
        "Verified run status: exit_code=%s, success=%s",
        bash_result.exit_code,
        success,
        extra=extra,
    )

    return VerificationResult(
        outcome=VerificationOutcome.COMPLETED
        if success
        else VerificationOutcome.FAILED,
        exit_code=bash_result.exit_code,
        stdout=bash_result.stdout,
        stderr=bash_result.stderr,
    )
