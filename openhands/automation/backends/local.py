"""Local agent-server execution backend.

Uses a pre-configured local agent server instead of creating Cloud sandboxes.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

import httpx

from openhands.automation.backends.base import ExecutionBackend, ExecutionContext
from openhands.automation.plugin_secrets import (
    PluginSourceSecrets,
    local_plugin_source_secrets,
)
from openhands.automation.utils.agent_server import (
    VerificationResult,
    stop_bash_command,
    verify_run_on_agent_server,
)
from openhands.automation.utils.workspace import DeleteOutcome, delete_runner


if TYPE_CHECKING:
    from openhands.automation.models import AutomationRun

logger = logging.getLogger(__name__)

# Default workspace base for local mode when running natively (not in container).
# Used as fallback when workspace_base is not explicitly configured.
#
# Why ~/.openhands/workspaces (not /workspace)?
# - Native local mode (macOS/Linux) runs outside containers; /workspace may not exist
# - ~/.openhands/workspaces follows the SDK convention for local development
# - Containerized local mode should explicitly set WORKSPACE_BASE=/workspace
#
# Note: The preset scripts (sdk_main.py) use the same fallback logic but have
# /workspace as their default because they run inside containers where this
# path is guaranteed to exist. The backend's WORKSPACE_BASE env var always
# overrides the preset's default, so the effective path is consistent.
DEFAULT_LOCAL_WORKSPACE_BASE = "~/.openhands/workspaces"


def resolve_local_workspace_base(
    workspace_base: str | os.PathLike[str] | None,
) -> str:
    """Resolve the workspace base used by every local backend consumer."""
    return os.path.expanduser(os.fspath(workspace_base or DEFAULT_LOCAL_WORKSPACE_BASE))


def local_runs_root(workspace_base: str | os.PathLike[str] | None) -> Path:
    """Return the workspace root that contains isolated automation runs."""
    return Path(resolve_local_workspace_base(workspace_base)) / "automation-runs"


def local_run_dir(workspace_base: str | os.PathLike[str] | None, run_id: str) -> Path:
    """Return the per-run root containing ``runner/`` and ``workspace/``."""
    return local_runs_root(workspace_base) / run_id


def local_runner_dir(
    workspace_base: str | os.PathLike[str] | None, run_id: str
) -> Path:
    """Return the runner directory for bundle extraction, setup, and ``.venv``."""
    return local_run_dir(workspace_base, run_id) / "runner"


def local_agent_workspace_dir(
    workspace_base: str | os.PathLike[str] | None, run_id: str
) -> Path:
    """Return the conversation working directory exported as ``WORKSPACE_BASE``."""
    return local_run_dir(workspace_base, run_id) / "workspace"


class LocalAgentServerBackend(ExecutionBackend):
    """Execution backend for local/self-hosted deployments.

    Uses a persistent, pre-configured agent server: no sandbox is created or
    deleted, and the server itself is assumed to be running and managed
    externally. Each run gets two sibling directories under
    ``automation-runs/<run_id>/``: ``runner/`` (bundle, setup, ``.venv``,
    deleted once the run is terminal) and ``workspace/`` (``WORKSPACE_BASE``,
    kept for the retention purge).

    This is suitable for:
    - Local development
    - Self-hosted deployments
    - Single-tenant environments
    """

    def __init__(
        self,
        agent_server_url: str,
        api_key: str,
        run: AutomationRun,
        workspace_base: str | None = None,
        callback_api_key: str | None = None,
        sandbox_agent_server_url: str | None = None,
    ):
        """Initialize the local agent-server backend for a specific run.

        Args:
            agent_server_url: URL of the local agent server
                (e.g., "http://localhost:3000"). Used by the backend itself
                to upload tarballs and start bash commands.
            api_key: API key for authenticating with the agent server
            run: The automation run this backend will operate on
            workspace_base: Base workspace directory. If None, defaults to
                ~/.openhands/workspaces (suitable for native local mode).
            callback_api_key: API key for authenticating completion callbacks
                to the automation service (local_api_key from config). If None,
                callbacks will be sent without authentication.
            sandbox_agent_server_url: Optional override for the
                AGENT_SERVER_URL env var exported into the in-sandbox bash
                chain. Defaults to ``agent_server_url`` when None. Useful in
                container-split setups (e.g. ``dev:docker``) where the
                backend reaches the agent-server at one URL but the bash
                chain runs inside the agent-server container and needs a
                different one (e.g. ``http://127.0.0.1:8000``).
        """
        self.agent_server_url = agent_server_url.rstrip("/")
        self.api_key = api_key
        self._run = run
        self.workspace_base = workspace_base
        self.callback_api_key = callback_api_key
        self.sandbox_agent_server_url = (
            sandbox_agent_server_url.rstrip("/") if sandbox_agent_server_url else None
        )

    @property
    def is_local_mode(self) -> bool:
        return True

    async def get_execution_context(
        self,
        client: httpx.AsyncClient,  # noqa: ARG002
        agent_profile_id: str | None = None,  # noqa: ARG002
        allow_shared_sandbox: bool = False,  # noqa: ARG002
    ) -> ExecutionContext:
        """Return the pre-configured agent server context.

        No sandbox creation needed — the agent server is already running.
        """
        logger.debug(
            "Using local agent server at %s",
            self.agent_server_url,
        )
        return ExecutionContext(
            agent_url=self.agent_server_url,
            session_key=self.api_key,
            sandbox_id=None,  # No sandbox in local mode
        )

    async def release_context(
        self,
        client: httpx.AsyncClient,  # noqa: ARG002
        ctx: ExecutionContext,  # noqa: ARG002
    ) -> None:
        """No-op — local agent server is persistent."""
        logger.debug("Local mode: skipping context release (persistent server)")

    async def get_api_key(self) -> str:
        """Return the pre-configured API key."""
        return self.api_key

    async def plugin_source_secrets(
        self,
        client: httpx.AsyncClient,  # noqa: ARG002
        names: Collection[str],
    ) -> PluginSourceSecrets:
        """References into the agent server's secret store."""
        return local_plugin_source_secrets(
            names,
            agent_server_url=self.agent_server_url,
            api_key=self.api_key,
            sandbox_agent_server_url=self.sandbox_agent_server_url,
        )

    def build_env_vars(self) -> dict[str, str]:
        """Build local mode environment variables.

        Provides the env vars needed for local mode:
        - AUTOMATION_RUN_MODE: ``local``; the presets pick their workspace from
          this
        - AGENT_SERVER_URL: URL of the local agent server — from the
          *sandbox's* point of view; cloud runs never get it. Defaults to
          ``agent_server_url`` (the URL the backend uses) but can be
          overridden via ``sandbox_agent_server_url`` for container-split
          setups.
        - SESSION_API_KEY: API key for authenticating with the agent server
        - WORKSPACE_BASE: Run-isolated agent workspace directory
          (``automation-runs/<run_id>/workspace``), kept separate from the
          runner directory returned by ``get_work_dir``.
        - AUTOMATION_CALLBACK_API_KEY: API key for callback auth to automation service

        The workspace is isolated per-run to avoid conflicts between concurrent
        automations. Each run gets its own directory under the base workspace.

        Note: AUTOMATION_CALLBACK_URL and AUTOMATION_RUN_ID are added by the
        dispatcher after calling this method.
        """
        # Use a dedicated per-run workspace sibling separate from runner/
        run_workspace = os.fspath(
            local_agent_workspace_dir(self.workspace_base, str(self._run.id))
        )
        env_vars = {
            "AUTOMATION_RUN_MODE": "local",
            "AGENT_SERVER_URL": self.sandbox_agent_server_url or self.agent_server_url,
            "SESSION_API_KEY": self.api_key,
            "WORKSPACE_BASE": run_workspace,
        }
        # Add callback API key for RemoteWorkspace completion callback auth.
        # This is the automation service's local_api_key, NOT the agent server key.
        #
        # Note: AUTOMATION_CALLBACK_API_KEY support was added in SDK PR #3110.
        # Earlier SDK versions will ignore this env var and send callbacks without
        # authentication, which is acceptable for local-only deployments but may
        # fail if the automation service requires auth.
        #
        # See: https://github.com/All-Hands-AI/openhands-software-agent-sdk/pull/3110
        if self.callback_api_key:
            env_vars["AUTOMATION_CALLBACK_API_KEY"] = self.callback_api_key
        return env_vars

    async def verify_run(self, run_id: str) -> VerificationResult:
        """Verify run status by querying agent server directly.

        The stored ``bash_command_id`` (recorded right after dispatch) is
        forwarded so the verifier reads BashOutput from *this run's* bash
        chain only. Without it, the verifier samples the most recent
        BashOutput on the agent server — which on a shared dev/local
        server can easily belong to another run or to the agent's own
        TerminalTool, producing misleading error_detail values like
        "fatal: not a git repository" attributed to a run that never
        ran a git command.
        """
        return await verify_run_on_agent_server(
            agent_url=self.agent_server_url,
            session_key=self.api_key,
            run_id=run_id,
            bash_command_id=self._run.bash_command_id,
        )

    async def stop_command(self, command_id: str) -> None:
        """Stop only this command; other commands on the shared server keep running."""
        await stop_bash_command(
            agent_url=self.agent_server_url,
            session_key=self.api_key,
            command_id=command_id,
        )

    async def cleanup_runner(self, run_id: str) -> None:
        """Remove only this run's ``runner/`` directory, keeping ``workspace/``.

        Deletion is guarded against a runs root, run directory, or runner
        directory that is a link/junction, and against anything resolving
        outside its parent.
        """
        try:
            parsed_run_id = UUID(run_id)
        except ValueError:
            logger.warning("Refusing runner cleanup for non-UUID run %s", run_id)
            return

        result = await asyncio.to_thread(
            delete_runner, local_runs_root(self.workspace_base), parsed_run_id
        )
        if result.outcome is DeleteOutcome.DELETED:
            logger.info(
                "Removed runner directory for run %s (%d bytes freed)",
                run_id,
                result.bytes_freed,
            )

    async def cleanup_after_verification(self, run_id: str) -> None:
        """Remove this run's ``runner/`` directory while keeping ``workspace/``.

        The agent server itself is persistent and is left untouched. The
        agent's ``workspace/`` sibling stays on disk for inspection and is
        reclaimed later by the retention purge; only the runner bundle and its
        uv environment are deleted here.
        """
        await self.cleanup_runner(run_id)

    def get_work_dir(self, run_id: str, shared: bool = False) -> str:  # noqa: ARG002
        """Get the isolated runner directory for this run.

        In local mode, each run extracts its bundle, runs ``setup.sh``, and
        creates ``.venv`` in ``automation-runs/{run_id}/runner``, separate from
        the agent's ``automation-runs/{run_id}/workspace`` directory.

        Returns:
            Path like ~/.openhands/workspaces/automation-runs/{run_id}/runner
        """
        work_dir = local_runner_dir(self.workspace_base, run_id)
        logger.debug(f"Local mode runner directory: {work_dir}")
        return os.fspath(work_dir)
