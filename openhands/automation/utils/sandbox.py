"""Sandbox verification and cleanup utilities.

Provides functions to verify automation run status by querying the sandbox's
bash command history, and to clean up sandboxes after runs complete.

For Cloud mode only — uses sandbox discovery to find agent server URL.
For local mode, use utils/agent_server.py directly.
"""

import logging
from urllib.parse import urlsplit, urlunsplit

import httpx

from openhands.automation.config import get_config
from openhands.automation.utils.agent_server import (
    BashCommandResult,
    VerificationOutcome,
    VerificationResult,
    get_last_bash_command_result,
)
from openhands.automation.utils.log_context import log_extra
from openhands.automation.utils.transient import (
    TransientErrorInfo,
    classify_httpx_transient_error,
)


# Re-export for backward compatibility
__all__ = [
    "BashCommandResult",
    "VerificationResult",
    "get_last_bash_command_result",
    "SandboxApiTransientError",
    "find_agent_server_url",
    "get_sandbox_agent_url",
    "resume_sandbox",
    "request_sandbox_resume",
    "get_sandbox_status",
    "delete_sandbox",
    "cleanup_sandbox",
    "pause_sandbox",
    "verify_run_status",
]

logger = logging.getLogger(__name__)


class SandboxApiTransientError(RuntimeError):
    """Raised when sandbox state could not be checked reliably."""

    def __init__(self, error_info: TransientErrorInfo):
        self.error_info = error_info
        super().__init__(error_info.detail)


def find_agent_server_url(sandbox: dict) -> tuple[str, str] | None:
    """Return ``(agent_url, session_key)`` from an OpenHands API sandbox.

    Returns None if the sandbox has no AGENT_SERVER URL. When
    AUTOMATION_SANDBOX_INTERNAL_URL is set, that URL replaces the origin of
    the agent URL.
    """
    for url_info in sandbox.get("exposed_urls") or []:
        if url_info.get("name") == "AGENT_SERVER":
            url: str = url_info["url"]
            internal_url = get_config().sandbox.sandbox_internal_url.rstrip("/")
            if internal_url:
                parts = urlsplit(url)
                url = internal_url + urlunsplit(parts._replace(scheme="", netloc=""))
            return url.rstrip("/"), sandbox.get("session_api_key", "")
    return None


async def get_sandbox_agent_url(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> tuple[str, str] | None:
    """Get the agent server URL and session key for a sandbox.

    Returns (agent_url, session_key) if the sandbox is running with an agent server,
    or None if a successful sandbox lookup says the sandbox is not available.

    Raises:
        SandboxApiTransientError: The sandbox API could not be checked reliably.
        httpx.HTTPStatusError: Authentication failures, so callers may refresh auth.

    Cloud mode only — discovers agent server via sandbox API.
    """
    try:
        resp = await client.get(
            f"{api_url}/api/v1/sandboxes",
            params={"id": sandbox_id},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        resp.raise_for_status()
        items = resp.json()
        if not items:
            return None

        sandbox = items[0]
        if sandbox.get("status") != "RUNNING":
            return None

        return find_agent_server_url(sandbox)
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
        if status_code in (401, 403):
            logger.warning("Sandbox API auth failed for %s: %s", sandbox_id, e)
            raise
        error_info = classify_httpx_transient_error(
            e,
            source="sandbox_api",
            operation="get_sandbox",
        )
        if error_info is not None:
            logger.warning("%s", error_info.detail)
            raise SandboxApiTransientError(error_info) from e
        logger.warning("Failed to get sandbox %s: %s", sandbox_id, e)
        return None
    except (httpx.TimeoutException, httpx.TransportError) as e:
        error_info = classify_httpx_transient_error(
            e,
            source="sandbox_api",
            operation="get_sandbox",
        )
        if error_info is not None:
            logger.warning("%s", error_info.detail)
            raise SandboxApiTransientError(error_info) from e
        logger.warning("Failed to get sandbox %s: %s", sandbox_id, e)
        return None
    except Exception as e:
        logger.warning("Failed to get sandbox %s: %s", sandbox_id, e)
        return None


async def resume_sandbox(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> bool:
    """Resume a paused sandbox. Returns True if the API accepted the resume.

    True only means the sandbox exists and is starting; the caller still has to
    wait for it to report RUNNING. A 404 is ordinary -- the sandbox is gone.
    """
    try:
        resp = await client.post(
            f"{api_url}/api/v1/sandboxes/{sandbox_id}/resume",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if resp.status_code >= 300:
            logger.info("Resume sandbox %s failed: %s", sandbox_id, resp.text)
            return False
        return True
    except Exception as e:
        logger.info("Error resuming sandbox %s: %s", sandbox_id, e)
        return False


async def request_sandbox_resume(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> bool:
    """Ask the API to resume a sandbox. False means the sandbox is gone.

    Unlike ``resume_sandbox`` this tells a sandbox that no longer exists (a
    404: no record, or its runtime was reaped) from one the API could not
    resume just now (any other failure, which raises). A caller that keeps
    state in the sandbox must not replace it over an API error. A sandbox that
    is already starting or running answers 200.
    """
    resp = await client.post(
        f"{api_url}/api/v1/sandboxes/{sandbox_id}/resume",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    return True


async def get_sandbox_status(
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> str | None:
    """Return a sandbox's status, or None when it cannot be read (best-effort)."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                f"{api_url.rstrip('/')}/api/v1/sandboxes",
                params={"id": sandbox_id},
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            items = resp.json()
        sandbox = items[0] if items else None
        return sandbox.get("status") if isinstance(sandbox, dict) else None
    except Exception as e:
        logger.info("Could not read status of sandbox %s: %s", sandbox_id, e)
        return None


async def delete_sandbox(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> bool:
    """Delete a sandbox using an existing client. Returns True if successful."""
    try:
        resp = await client.delete(
            f"{api_url}/api/v1/sandboxes/{sandbox_id}",
            params={"sandbox_id": sandbox_id},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if resp.status_code >= 300:
            logger.warning("Delete sandbox %s failed: %s", sandbox_id, resp.text)
            return False
        return True
    except Exception as e:
        logger.warning("Error deleting sandbox %s: %s", sandbox_id, e)
        return False


async def cleanup_sandbox(
    api_url: str,
    api_key: str,
    sandbox_id: str,
    run_id: str | None = None,
) -> bool:
    """Delete a sandbox (best-effort, creates its own HTTP client).

    This is the main entry point for sandbox cleanup. Use this from routes
    and background tasks.

    Args:
        api_url: OpenHands API URL
        api_key: API key for authentication
        sandbox_id: The sandbox to delete
        run_id: Optional run ID for logging

    Returns:
        True if sandbox was deleted successfully
    """
    api_url = api_url.rstrip("/")
    extra = log_extra(run_id=run_id, sandbox_id=sandbox_id)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            deleted = await delete_sandbox(client, api_url, api_key, sandbox_id)
            if deleted:
                logger.info("Sandbox deleted", extra=extra)
            else:
                logger.warning("Failed to delete sandbox", extra=extra)
            return deleted
    except Exception:
        logger.exception("Error deleting sandbox", extra=extra)
        return False


async def pause_sandbox(
    api_url: str,
    api_key: str,
    sandbox_id: str,
    run_id: str | None = None,
) -> bool:
    """Pause a sandbox (best-effort, creates its own HTTP client).

    Used in place of ``cleanup_sandbox`` when sandbox deletion is deferred: a
    paused sandbox keeps the run's conversation resumable without holding a
    running-sandbox slot. A 404 is ordinary -- the sandbox is already gone.
    """
    api_url = api_url.rstrip("/")
    extra = log_extra(run_id=run_id, sandbox_id=sandbox_id)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{api_url}/api/v1/sandboxes/{sandbox_id}/pause",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code >= 300:
            logger.info("Pause sandbox failed: %s", resp.text, extra=extra)
            return False
        logger.info("Sandbox paused", extra=extra)
        return True
    except Exception:
        logger.exception("Error pausing sandbox", extra=extra)
        return False


async def verify_run_status(
    api_url: str,
    api_key: str,
    sandbox_id: str,
    run_id: str | None = None,
    bash_command_id: str | None = None,
) -> VerificationResult:
    """Verify an automation run's status by querying its sandbox.

    Connects to the sandbox, queries the last bash command's exit code,
    without deleting the sandbox. Cleanup is handled by callers according to
    the automation's sandbox cleanup policy.

    Args:
        api_url: OpenHands API URL
        api_key: API key for authentication
        sandbox_id: The sandbox to query
        run_id: Optional run ID for logging
        bash_command_id: Optional BashCommand id (hex) recorded for this
            run; scopes the BashOutput lookup to this specific command.
            In cloud mode each run owns its sandbox so contamination is
            unlikely, but scoping is still safer when the agent inside
            the sandbox runs other bash commands during the run.

    Returns:
        VerificationResult with the verification outcome
    """
    api_url = api_url.rstrip("/")
    extra = log_extra(run_id=run_id, sandbox_id=sandbox_id)

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Get sandbox agent URL
        try:
            result = await get_sandbox_agent_url(client, api_url, api_key, sandbox_id)
        except SandboxApiTransientError as e:
            logger.warning(
                "Sandbox status temporarily unavailable for verification: %s",
                e,
                extra=extra,
            )
            return VerificationResult(
                outcome=VerificationOutcome.TRANSIENT_ERROR,
                detail=str(e),
                error_info=e.error_info,
            )

        if result is None:
            logger.info("Sandbox not available for verification", extra=extra)
            return VerificationResult(
                outcome=VerificationOutcome.ENVIRONMENT_UNAVAILABLE,
                detail="Sandbox not available",
            )

        agent_url, session_key = result
        logger.info("Connected to sandbox for verification", extra=extra)

        # Get last bash command result, scoped to this run's command if known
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
