"""Sandbox execution for automation runs.

One function does the whole job: spin up a sandbox, upload a tarball,
extract it, run setup, run the entrypoint, tear down.
"""

import asyncio
import io
import json
import logging
import re
import tarfile
from pathlib import Path, PureWindowsPath
from typing import Any

import httpx
from pydantic.dataclasses import dataclass
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from openhands.automation.config import get_config
from openhands.automation.constants import TARBALL_PATH
from openhands.automation.exceptions import PermanentDispatchError, TarballNotFoundError
from openhands.automation.utils import log_extra
from openhands.automation.utils.finish_plugin import FINISH_PLUGIN_BASE_DIR
from openhands.automation.utils.sandbox import delete_sandbox, find_agent_server_url
from openhands.automation.utils.timeout import resolve_automation_timeout_seconds
from openhands.sdk.workspace import AsyncRemoteWorkspace


# Default working directory for cloud/container mode
DEFAULT_WORK_DIR = "/workspace/project"

# Uploaded into the run's work directory when the agent server runs on
# Windows; see windows_runner.py.
_WINDOWS_RUNNER_SOURCE = Path(__file__).with_name("windows_runner.py")

logger = logging.getLogger(__name__)
_ENV_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_rate_limit_error(exc: BaseException) -> bool:
    """Check if exception is a 429 rate limit error."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429
    return False


# Module-level retry decorator for sandbox operations.
# Config is read at import time and frozen for the process lifetime.
_sandbox_config = get_config().sandbox
_sandbox_retry = retry(
    retry=retry_if_exception(_is_rate_limit_error),
    stop=stop_after_attempt(_sandbox_config.rate_limit_max_retries),
    wait=wait_exponential(
        min=_sandbox_config.rate_limit_min_wait,
        max=_sandbox_config.rate_limit_max_wait,
    ),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)


def build_tarball(files: dict[str, str | bytes]) -> bytes:
    """Build a .tar.gz in memory from ``{relative_path: content}``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# -- Sandbox helpers (private) ------------------------------------------------


async def _create_sandbox(
    client: httpx.AsyncClient, api_url: str, headers: dict[str, str]
) -> str:
    """Create a sandbox and return its ID. Retries on rate limit."""

    @_sandbox_retry
    async def _do_create():
        resp = await client.post(f"{api_url}/api/v1/sandboxes", headers=headers)
        resp.raise_for_status()
        return resp.json()["id"]

    return await _do_create()


async def _poll_sandbox(
    client: httpx.AsyncClient, api_url: str, sandbox_id: str, headers: dict[str, str]
) -> dict[str, Any]:
    """Poll sandbox status. Retries on rate limit."""

    @_sandbox_retry
    async def _do_poll():
        resp = await client.get(
            f"{api_url}/api/v1/sandboxes",
            params={"id": sandbox_id},
            headers=headers,
        )
        resp.raise_for_status()
        items = resp.json()
        if not items:
            raise RuntimeError(f"Sandbox {sandbox_id} disappeared")
        return items[0]

    return await _do_poll()


async def _create_and_wait(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    ready_timeout: float | None = None,
) -> tuple[str, str, str]:
    """Create a sandbox and poll until RUNNING.

    Returns ``(sandbox_id, session_api_key, agent_server_url)``.
    Handles 429 rate limits via tenacity retry.
    """
    sandbox_config = get_config().sandbox
    if ready_timeout is None:
        ready_timeout = sandbox_config.sandbox_ready_timeout
    poll_interval = sandbox_config.sandbox_poll_interval

    headers = {"Authorization": f"Bearer {api_key}"}

    sandbox_id = await _create_sandbox(client, api_url, headers)

    elapsed = 0.0
    while elapsed < ready_timeout:
        sb = await _poll_sandbox(client, api_url, sandbox_id, headers)
        status = sb.get("status", "UNKNOWN")

        if status == "RUNNING":
            result = find_agent_server_url(sb)
            if result is None:
                raise RuntimeError(f"No AGENT_SERVER URL in sandbox {sandbox_id}")
            agent_url, session_key = result
            return sandbox_id, session_key, agent_url

        if status in ("ERROR", "MISSING"):
            # Extract error details from sandbox response
            error_code = sb.get("error_code", "")
            error_message = sb.get("error_message", "")
            error_detail = f"status={status}"
            if error_code:
                error_detail += f", error_code={error_code}"
            if error_message:
                error_detail += f", error_message={error_message}"
            raise RuntimeError(f"Sandbox {sandbox_id} failed: {error_detail}")

        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

    raise TimeoutError(f"Sandbox {sandbox_id} not ready after {ready_timeout}s")


async def _upload(
    workspace: AsyncRemoteWorkspace,
    data: bytes,
    dest: str,
) -> None:
    """Upload bytes through the SDK workspace API."""
    await workspace.file_upload(data, dest)


async def upload_files(
    agent_url: str, session_key: str, files: dict[str, bytes]
) -> None:
    """Write files into the execution environment, keyed by absolute path."""
    workspace = AsyncRemoteWorkspace(
        host=agent_url, api_key=session_key, working_dir="/"
    )
    try:
        for path, data in files.items():
            await _upload(workspace, data, path)
    finally:
        await workspace.reset_client()


async def _bash(
    workspace: AsyncRemoteWorkspace,
    command: str,
    timeout: int | None = None,
) -> tuple[int | None, str, str]:
    """Run a bash command synchronously. Returns ``(exit_code, stdout, stderr)``."""
    if timeout is None:
        timeout = resolve_automation_timeout_seconds(None)
    result = await workspace.execute_command(command, timeout=timeout)
    return result.exit_code, result.stdout or "", result.stderr or ""


async def _start_bash(
    workspace: AsyncRemoteWorkspace,
    command: str,
    timeout: int | None = None,
) -> str:
    """Start a bash command in the background. Returns the command ID."""
    if timeout is None:
        timeout = resolve_automation_timeout_seconds(None)
    return await workspace.start_command(command, timeout=timeout)


def _is_permanent_http_error(stderr: str) -> bool:
    """Check if curl stderr indicates a permanent HTTP error (4xx client errors).

    We only treat 4xx errors as permanent because they indicate the URL is wrong
    or inaccessible (404 Not Found, 403 Forbidden, 401 Unauthorized, etc.).
    5xx errors are transient server issues that may resolve on retry.

    Returns True if the error is permanent and the automation should be disabled.
    """
    # curl error format: "The requested URL returned error: 404"
    # We look for 4xx status codes
    match = re.search(r"returned error:\s*(\d{3})", stderr)
    if match:
        status_code = int(match.group(1))
        return 400 <= status_code < 500
    return False


async def _download_in_sandbox(
    workspace: AsyncRemoteWorkspace,
    tarball_url: str,
    dest: str,
    timeout: int | None = None,
    max_filesize: int | None = None,
) -> None:
    """Download a tarball directly inside the sandbox using curl.

    This is used for external URLs (https://) to avoid downloading
    untrusted, potentially large files on the automation service.

    Raises:
        TarballNotFoundError: If the URL returns a 4xx HTTP error (permanent).
            This indicates the URL is wrong or inaccessible.
        RuntimeError: For other download failures (transient).
    """
    sandbox_config = get_config().sandbox
    if timeout is None:
        timeout = sandbox_config.external_download_timeout
    if max_filesize is None:
        max_filesize = sandbox_config.external_max_filesize

    # Use curl with safety limits:
    # -f: fail silently on HTTP errors (returns exit code 22)
    # -s: silent mode (no progress)
    # -S: show errors even in silent mode
    # -L: follow redirects
    # --max-filesize: limit download size
    # --max-time: limit total time
    cmd = (
        f"curl -fsSL "
        f"--max-filesize {max_filesize} "
        f"--max-time {timeout} "
        f"-o {dest} "
        f"{_shell_quote(tarball_url)}"
    )

    exit_code, stdout, stderr = await _bash(workspace, cmd, timeout=timeout + 30)

    if exit_code != 0:
        # curl exit codes: 22 = HTTP error, 63 = max filesize exceeded
        if exit_code == 63:
            raise RuntimeError(
                f"Tarball exceeds size limit ({max_filesize // 1024 // 1024} MB)"
            )

        # Check if this is a permanent HTTP error (4xx)
        if exit_code == 22 and _is_permanent_http_error(stderr):
            raise TarballNotFoundError(
                f"External tarball URL is not accessible: {tarball_url}. "
                f"HTTP error: {stderr.strip()}"
            )

        raise RuntimeError(f"Failed to download tarball (exit={exit_code}): {stderr}")


# -- Public API ---------------------------------------------------------------


@dataclass(frozen=True)
class DispatchResult:
    """Result of dispatching an automation to a sandbox (fire-and-forget)."""

    success: bool
    sandbox_id: str | None = None
    error: str | None = None
    # Agent-server BashCommand id assigned to this dispatch. Surfaced so the
    # caller can persist it on the AutomationRun and the verifier can later
    # filter BashOutput by exactly this command (see watchdog → backend.
    # verify_run → get_last_bash_command_result(command_id=...)). Only set
    # when dispatch reached `_start_bash`; remains None on earlier failures.
    bash_command_id: str | None = None


async def execute_in_context(
    agent_url: str,
    session_key: str,
    entrypoint: str,
    tarball_source: bytes | str,
    work_dir: str,
    env_vars: dict[str, str] | None = None,
    timeout: int | None = None,
    run_id: str | None = None,
    sandbox_id: str | None = None,
    setup_script_path: str | None = None,
    replace_previous_tarball: bool = False,
) -> DispatchResult:
    """Execute automation code in an existing execution context.

    This is the core execution logic used by both Cloud and Local modes.
    The context (agent_url, session_key) is obtained from the backend.

    1. Get tarball into environment (upload bytes OR download from URL).
    2. Extract it, run the setup script (see ``_setup_step``), then start
       *entrypoint*. When *work_dir* is a Windows path, ``windows_runner.py``
       does this step instead and runs ``setup.py`` (if present);
       *setup_script_path* does not apply there.
    3. Return immediately without waiting for the entrypoint to complete.

    Args:
        agent_url: URL of the agent server
        session_key: API key for the agent server
        entrypoint: Command to run
        tarball_source: Either raw bytes or URL string
        work_dir: Working directory for tarball extraction
        env_vars: Environment variables to export
        timeout: Max execution time
        run_id: Run ID — used for logging and to derive an isolated tarball
            path (/tmp/automation-<run_id>.tar.gz) that prevents collisions
            when concurrent runs share the same filesystem (sandboxless mode)
        sandbox_id: Sandbox ID for logging (Cloud mode only)
        setup_script_path: The automation's stored setup script, relative to
            the extracted tarball. Validated at the request layer (relative,
            no traversal, no shell metacharacters); quoted here regardless.
        replace_previous_tarball: The sandbox is reused across runs, so the
            files the previous run's tarball left in *work_dir* are removed
            before this one is extracted (see ``_replace_previous_tarball``).

    Returns:
        DispatchResult with success status
    """
    timeout = resolve_automation_timeout_seconds(timeout)

    env_vars = dict(env_vars) if env_vars else {}

    def _log_ctx() -> dict[str, Any]:
        return log_extra(run_id=run_id, sandbox_id=sandbox_id)

    # Local mode hands us a host path. A drive-qualified one means the agent
    # server runs on Windows, where /tmp is not absolute and commands run in
    # cmd.exe, so the run is staged in its own work directory instead.
    windows = _is_windows_path(work_dir)
    if windows:
        tarball_path = str(PureWindowsPath(work_dir, ".automation-run.tar.gz"))
    else:
        # Use a per-run tarball path to avoid collisions when multiple
        # automations run concurrently on a shared filesystem (sandboxless/local
        # mode). Guard against path separators in run_id before embedding it in
        # a shell command.
        tarball_path = (
            f"/tmp/automation-{run_id}.tar.gz"
            if run_id and "/" not in run_id
            else TARBALL_PATH
        )
    env_path: str | None = None
    workspace = AsyncRemoteWorkspace(
        host=agent_url,
        api_key=session_key,
        working_dir="/",
    )

    try:
        # Get tarball into environment: upload bytes or download from URL
        if isinstance(tarball_source, bytes):
            logger.info("Uploading tarball", extra=_log_ctx())
            await _upload(workspace, tarball_source, tarball_path)
        elif windows:
            raise ValueError(
                "Tarball URLs are not supported on a Windows agent server; "
                "upload the tarball instead"
            )
        else:
            logger.info("Downloading tarball from URL", extra=_log_ctx())
            await _download_in_sandbox(workspace, tarball_source, tarball_path)

        if windows:
            # Same steps as the POSIX chain below, done by a Python runner.
            # Secrets travel in the spec file, never in the command text.
            env_path = str(PureWindowsPath(work_dir, ".automation-run.json"))
            spec = {
                "work_dir": work_dir,
                "tarball": tarball_path,
                "entrypoint": entrypoint,
                "env": env_vars,
            }
            await _upload(workspace, json.dumps(spec).encode(), env_path)
            runner_path = str(PureWindowsPath(work_dir, ".automation-run.py"))
            await _upload(workspace, _WINDOWS_RUNNER_SOURCE.read_bytes(), runner_path)
            cmd = (
                f'uv run --no-project --python ">=3.12" python'
                f' "{runner_path}" "{env_path}"'
            )
        else:
            env_prefix = ""
            if env_vars:
                env_path = f"{tarball_path}.env"
                await _upload(
                    workspace,
                    _serialize_env_vars(env_vars),
                    env_path,
                )
                env_prefix = _env_command_prefix(env_path)

            replace_step = (
                f" && {_replace_previous_tarball(work_dir, tarball_path)}"
                if replace_previous_tarball
                else ""
            )
            cmd = (
                f"{env_prefix}mkdir -p {work_dir}"
                f"{replace_step}"
                f" && tar xzf {tarball_path} -C {work_dir}"
                f" && rm -f {tarball_path}"
                f" && cd {work_dir}"
                f" && {_setup_step(setup_script_path)}"
                f" && {entrypoint}"
            )

        logger.info("Starting entrypoint: %s", entrypoint, extra=_log_ctx())
        command_id = await _start_bash(workspace, cmd, timeout=timeout)
        env_path = None
        logger.info(
            "Entrypoint started (command_id=%s), disconnecting",
            command_id,
            extra=_log_ctx(),
        )

        return DispatchResult(
            success=True,
            sandbox_id=sandbox_id,
            bash_command_id=command_id,
        )

    except PermanentDispatchError:
        # Re-raise so caller can handle (e.g., disable automation)
        raise
    except Exception as e:
        logger.exception("Execution failed", extra=_log_ctx())
        return DispatchResult(success=False, sandbox_id=sandbox_id, error=str(e))
    finally:
        if env_path is not None:
            remove_cmd = (
                f'del /f /q "{env_path}"'
                if windows
                else f"rm -f -- {_shell_quote(env_path)}"
            )
            try:
                exit_code, _, stderr = await _bash(
                    workspace,
                    remove_cmd,
                    timeout=int(get_config().http.http_timeout),
                )
                if exit_code != 0:
                    raise RuntimeError(
                        f"Environment file cleanup failed (exit={exit_code}): {stderr}"
                    )
            except Exception:
                logger.exception(
                    "Failed to remove private environment file",
                    extra=_log_ctx(),
                )
        await workspace.reset_client()


@dataclass(frozen=True)
class AutomationResult:
    """Result of running an automation (blocking mode)."""

    success: bool
    sandbox_id: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None


async def run_automation(
    api_url: str,
    api_key: str,
    entrypoint: str,
    tarball_source: bytes | str,
    env_vars: dict[str, str] | None = None,
    timeout: int | None = None,
    callback_url: str | None = None,
    run_id: str | None = None,
    keep_sandbox: bool = False,
    work_dir: str = DEFAULT_WORK_DIR,
    setup_script_path: str | None = None,
) -> AutomationResult:
    """Execute an automation end-to-end in a fresh sandbox (blocking).

    Use this for testing or when you need to wait for the result immediately.
    For production async execution, use the dispatcher with execute_in_context().

    1. Create sandbox and wait until RUNNING.
    2. Get tarball into sandbox (upload bytes OR download from URL).
    3. Extract it, run the setup script (see ``_setup_step``), then run
       *entrypoint*.
    4. Wait for completion and return the result.
    5. Delete the sandbox (unless *keep_sandbox* is True).

    *tarball_source*: Either raw bytes (uploaded to sandbox) or a URL string
    (downloaded directly inside sandbox via curl). URLs avoid downloading
    untrusted/large files on the automation service.

    *env_vars* are exported before the setup script and the entrypoint run,
    so setup can consume injected values such as ``AUTOMATION_API_URL``.
    The sandbox identity env vars (``SANDBOX_ID``, ``SESSION_API_KEY``,
    ``AUTOMATION_CALLBACK_API_KEY``) are **always** injected so the SDK's
    ``local_agent_server_mode`` works and scripts can sign their completion
    callback, along with ``AUTOMATION_RUN_MODE=cloud``. ``AGENT_SERVER_URL``
    is not: stored scripts read it as running on a local Agent Canvas.
    If *callback_url* / *run_id* are set they are injected as
    ``AUTOMATION_CALLBACK_URL`` / ``AUTOMATION_RUN_ID`` so the SDK's
    ``OpenHandsCloudWorkspace`` can POST completion status on exit.

    *work_dir* is the working directory for tarball extraction
    (default: /workspace/project).
    """
    timeout = resolve_automation_timeout_seconds(timeout)
    http_timeout = get_config().http.http_long_timeout

    env_vars = dict(env_vars) if env_vars else {}
    if callback_url:
        env_vars["AUTOMATION_CALLBACK_URL"] = callback_url
    if run_id:
        env_vars["AUTOMATION_RUN_ID"] = run_id
    api_url = api_url.rstrip("/")
    sandbox_id: str | None = None

    # Helper for consistent structured logging with run_id/sandbox_id
    def _log_ctx() -> dict[str, Any]:
        return log_extra(run_id=run_id, sandbox_id=sandbox_id)

    logger.info("Starting automation execution", extra=_log_ctx())

    async with httpx.AsyncClient(timeout=http_timeout) as client:
        try:
            sandbox_id, session_key, agent_url = await _create_and_wait(
                client, api_url, api_key
            )
            logger.info(
                "Sandbox ready: %s at %s", sandbox_id, agent_url, extra=_log_ctx()
            )
        except Exception as e:
            # If sandbox creation started but failed to reach RUNNING,
            # still attempt cleanup.
            logger.exception("Sandbox creation failed", extra=_log_ctx())
            if sandbox_id:
                await delete_sandbox(client, api_url, api_key, sandbox_id)
            return AutomationResult(success=False, sandbox_id=sandbox_id, error=str(e))

        workspace = AsyncRemoteWorkspace(
            host=agent_url,
            api_key=session_key,
            working_dir="/",
        )
        try:
            # Always inject sandbox identity so the SDK can call
            # get_llm() / get_secrets() inside the sandbox.
            env_vars.setdefault("SANDBOX_ID", sandbox_id)
            env_vars.setdefault("SESSION_API_KEY", session_key)
            # The per-run API key used for callbacks is the same one the SDK
            # authenticates with. AGENT_SERVER_URL is not exported: scripts
            # read it as running on a local Agent Canvas.
            env_vars.setdefault("AUTOMATION_CALLBACK_API_KEY", api_key)
            # This helper always runs in a cloud sandbox; say so.
            env_vars.setdefault("AUTOMATION_RUN_MODE", "cloud")

            # Get tarball into sandbox: upload bytes or download from URL
            if isinstance(tarball_source, bytes):
                logger.info("Uploading tarball to sandbox", extra=_log_ctx())
                await _upload(workspace, tarball_source, TARBALL_PATH)
            else:
                logger.info("Downloading tarball in sandbox from URL", extra=_log_ctx())
                await _download_in_sandbox(workspace, tarball_source, TARBALL_PATH)

            env_prefix = ""
            if env_vars:
                env_path = f"{TARBALL_PATH}.env"
                await _upload(
                    workspace,
                    _serialize_env_vars(env_vars),
                    env_path,
                )
                env_prefix = _env_command_prefix(env_path)

            cmd = (
                f"{env_prefix}mkdir -p {work_dir}"
                f" && tar xzf {TARBALL_PATH} -C {work_dir}"
                f" && cd {work_dir}"
                f" && {_setup_step(setup_script_path)}"
                f" && {entrypoint}"
            )

            logger.info("Executing entrypoint: %s", entrypoint, extra=_log_ctx())
            exit_code, stdout, stderr = await _bash(workspace, cmd, timeout=timeout)

            success = exit_code == 0
            error_msg = None
            if not success:
                # Include both stderr and stdout tail - some errors go to stdout
                error_parts = [f"exit_code={exit_code}"]
                if stderr:
                    error_parts.append(f"stderr: {stderr[-1000:]}")
                if stdout:
                    error_parts.append(f"stdout: {stdout[-500:]}")
                error_msg = "\n".join(error_parts)
                logger.warning(
                    "Entrypoint failed with exit_code=%s", exit_code, extra=_log_ctx()
                )
            else:
                logger.info("Entrypoint completed successfully", extra=_log_ctx())

            return AutomationResult(
                success=success,
                sandbox_id=sandbox_id,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                error=error_msg,
            )

        except Exception as e:
            logger.exception("Automation execution failed", extra=_log_ctx())
            return AutomationResult(success=False, sandbox_id=sandbox_id, error=str(e))
        finally:
            await workspace.reset_client()
            if not keep_sandbox:
                logger.info("Deleting sandbox", extra=_log_ctx())
                await delete_sandbox(client, api_url, api_key, sandbox_id)


def _is_windows_path(path: str) -> bool:
    """Return True for a drive-qualified or UNC path such as ``C:\\runs\\1``."""
    return not path.startswith("/") and bool(PureWindowsPath(path).drive)


DEFAULT_SETUP_SCRIPT = "setup.sh"


def _setup_step(setup_script_path: str | None) -> str:
    """Shell fragment that runs the automation's setup script.

    The default root ``setup.sh`` stays optional, as it always has been. A
    script the automation names explicitly must exist: skipping it silently
    only moves the failure to the entrypoint, with nothing pointing at setup.
    """
    if not setup_script_path or setup_script_path == DEFAULT_SETUP_SCRIPT:
        return f"([ ! -f {DEFAULT_SETUP_SCRIPT} ] || bash {DEFAULT_SETUP_SCRIPT})"
    path = _shell_quote(setup_script_path)
    missing = _shell_quote(
        f"setup script not found in the tarball: {setup_script_path}"
    )
    return f"([ -f {path} ] || {{ echo {missing} >&2; exit 1; }}) && bash {path}"


# Lists the files the last run's tarball put in the work directory of a sandbox
# that is reused across runs. On the workspace volume, outside the project.
TARBALL_MANIFEST_PATH = f"{FINISH_PLUGIN_BASE_DIR}/tarball-files"


def _replace_previous_tarball(work_dir: str, tarball_path: str) -> str:
    """Shell fragment that removes the previous run's tarball files.

    A reused sandbox keeps its work directory, and extracting over it would
    leave files the automation no longer ships (a preset's repos_config.json
    after its repositories were cleared). So the files the last tarball listed
    are removed and this tarball's are listed for the next run. Everything
    else in the directory (clones, caches, build output) stays.
    """
    manifest = TARBALL_MANIFEST_PATH
    return (
        f"mkdir -p {FINISH_PLUGIN_BASE_DIR}"
        f" && (cd {work_dir} && [ -f {manifest} ]"
        f" && tr '\\n' '\\0' < {manifest} | xargs -0 rm -f -- 2>/dev/null; true)"
        f" && tar tzf {tarball_path} > {manifest}"
    )


def _shell_quote(s: str) -> str:
    """Single-quote a string for safe shell interpolation."""
    return "'" + s.replace("'", "'\\''") + "'"


def _serialize_env_vars(env_vars: dict[str, str]) -> bytes:
    lines = []
    for name, value in env_vars.items():
        if _ENV_VAR_NAME_RE.fullmatch(name) is None:
            raise ValueError("Invalid environment variable name")
        lines.append(f"export {name}={_shell_quote(value)}")
    return ("\n".join(lines) + "\n").encode()


def _env_command_prefix(env_path: str) -> str:
    quoted_path = _shell_quote(env_path)
    cleanup = _shell_quote(f"rm -f {quoted_path}")
    return (
        f"set +x && trap {cleanup} EXIT"
        f" && chmod 600 {quoted_path}"
        f" && . {quoted_path}"
        f" && rm -f {quoted_path}"
        f" && "
    )
