"""Base classes for execution backends."""

from abc import ABC, abstractmethod
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx


if TYPE_CHECKING:
    from openhands.automation.plugin_secrets import PluginSourceSecrets
    from openhands.automation.utils.agent_server import VerificationResult


@dataclass
class ExecutionContext:
    """Context for executing commands on an agent server.

    Attributes:
        agent_url: Base URL of the agent server (e.g., "http://localhost:3000")
        session_key: API key for authenticating with the agent server
        sandbox_id: Sandbox ID (Cloud mode only, None for local mode)
        api_url: Cloud API URL (Cloud mode only, needed for sandbox cleanup)
        api_key: Cloud API key (Cloud mode only, needed for sandbox cleanup)
        shared: The sandbox may hold other conversations, now or later (Cloud
            mode, when the run's Agent Profile asks for a new workspace in an
            existing sandbox). The run works in a directory of its own, and
            the sandbox is never deleted or paused for it.
    """

    agent_url: str
    session_key: str
    sandbox_id: str | None = None
    api_url: str | None = None
    api_key: str | None = None
    shared: bool = False


@dataclass
class ConversationStart:
    """What the profile owner needs to start a run's conversation in its sandbox.

    Everything else (the LLM key, MCP servers, secrets and skills) the app
    server resolves itself, as it does for a chat.
    """

    agent_profile_id: str | None = None
    llm_profile: str | None = None
    conversation_id: str | None = None
    plugins: list[dict[str, Any]] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)
    # Repositories the app server clones, the primary first, as
    # ``{"repository", "git_provider", "branch"}``. It then runs their setup and
    # loads their skills and instruction files, as for a chat.
    repositories: list[dict[str, Any]] = field(default_factory=list)
    # Hard ceiling in USD on the conversation's accumulated LLM cost, sent as
    # the start request's top-level ``max_budget_per_run``. None sends nothing.
    max_budget_per_run: float | None = None


@dataclass
class StartedConversation:
    """A conversation the app server started, and the profile it launched from."""

    conversation_id: str
    agent_profile_id: str | None
    # Whether the app server reported the conversation's repositories. Before
    # it supported several (enterprise 1.81) it ignores all but the primary.
    reports_repositories: bool = True
    # The folder the app server gave the conversation in its sandbox, when it
    # reports one. In a shared sandbox it is the conversation's own.
    workspace_dir: str | None = None


class ExecutionBackend(ABC):
    """Abstract base class for execution backends.

    Execution backends encapsulate all mode-specific behavior:
    - Sandbox/agent server lifecycle (acquire/release)
    - API key acquisition
    - Environment variable injection
    - Run verification and cleanup

    This keeps dispatcher and watchdog mode-agnostic.
    """

    @abstractmethod
    async def get_execution_context(
        self,
        client: httpx.AsyncClient,
        agent_profile_id: str | None = None,
        allow_shared_sandbox: bool = False,
    ) -> ExecutionContext:
        """Get the execution context (agent server URL + credentials).

        For Cloud mode: Creates a sandbox on the sandbox spec of
        ``agent_profile_id`` (the run's selected agent profile, if any), waits
        for it to be RUNNING, and extracts the agent server URL from
        exposed_urls. With ``allow_shared_sandbox`` the profile's sandbox
        option applies as it does to a conversation: a profile set to "New
        workspace in an existing sandbox" gets a running sandbox started with
        it, or a new one that later launches may join. The context is then
        ``shared``.

        For Local mode: Returns the pre-configured agent server URL.

        Args:
            client: HTTP client for making requests

        Returns:
            ExecutionContext with agent_url and session_key

        Raises:
            RuntimeError: If context cannot be obtained
            TimeoutError: If sandbox doesn't become ready in time (Cloud mode)
        """

    @abstractmethod
    async def release_context(
        self, client: httpx.AsyncClient, ctx: ExecutionContext
    ) -> None:
        """Release the execution context (cleanup).

        For Cloud mode: Deletes the sandbox, unless it is shared.
        For Local mode: No-op (persistent server).

        Args:
            client: HTTP client for making requests
            ctx: The execution context to release
        """

    @abstractmethod
    async def get_api_key(self) -> str:
        """Get the API key for executing an automation run.

        For Cloud mode: Mints/returns the per-user API key.
        For Local mode: Returns the pre-configured API key.

        Returns:
            API key string
        """

    @abstractmethod
    async def plugin_source_secrets(
        self, client: httpx.AsyncClient, names: Collection[str]
    ) -> "PluginSourceSecrets":
        """References for the secrets a run's plugin sources name.

        For Cloud mode: lookup references the app server signs for the
        identity the automation runs as.
        For Local mode: references into the local agent server's secret store.

        Raises:
            PluginSpecError: when the references cannot be obtained.
        """

    async def plugin_preflight_secrets(
        self, client: httpx.AsyncClient, names: Collection[str]
    ) -> "PluginSourceSecrets":
        """References for this service's own preflight of a run's plugins.

        Cloud mode binds GitLab provider references to this service
        (OHE-4328). The default is ``plugin_source_secrets``.
        """
        return await self.plugin_source_secrets(client, names)

    async def plugin_fetch_secrets(
        self,
        client: httpx.AsyncClient,
        names: Collection[str],
        ctx: ExecutionContext,  # noqa: ARG002
    ) -> "PluginSourceSecrets":
        """References for the agent server of ``ctx`` to fetch a run's plugins.

        Cloud mode binds GitLab provider references to ``ctx``'s sandbox
        (OHE-4328). The default is ``plugin_source_secrets``.
        """
        return await self.plugin_source_secrets(client, names)

    @abstractmethod
    def build_env_vars(self) -> dict[str, str]:
        """Build environment variables to inject into the execution environment.

        For Cloud mode: OPENHANDS_API_KEY, OPENHANDS_CLOUD_API_URL
        For Local mode: AGENT_SERVER_URL, SESSION_API_KEY
        Both set AUTOMATION_RUN_MODE (``cloud`` / ``local``) for the presets.

        Returns:
            Dictionary of environment variable name -> value
        """

    @abstractmethod
    async def verify_run(self, run_id: str) -> "VerificationResult":
        """Verify the status of a running automation.

        For Cloud mode: Discovers sandbox, queries agent server, cleans up.
        For Local mode: Queries agent server directly, no cleanup.

        Args:
            run_id: Run ID string for logging

        Returns:
            VerificationResult with verification outcome
        """

    @abstractmethod
    async def cleanup_after_verification(self, run_id: str) -> None:
        """Clean up resources after verification fails.

        For Cloud mode: Deletes the sandbox when called by policy-aware callers.
        A shared sandbox is kept; the run's command and conversation are
        stopped in it instead.
        For Local mode: Deletes the run's ``runner/`` folder while keeping its
        agent ``workspace/`` folder for the retention purge.

        Args:
            run_id: Run ID string for logging
        """

    async def cleanup_runner(self, run_id: str) -> None:  # noqa: ARG002
        """Delete a run's temporary runner folder while keeping its workspace.

        For Cloud mode: a no-op; dedicated sandboxes are deleted as a whole and
        shared sandboxes remove their runner directory on command exit.
        For Local mode: deletes ``automation-runs/<run_id>/runner/`` so the
        runner bundle and ``.venv`` are reclaimed immediately at terminal state
        without discarding the agent's ``workspace/`` folder.
        """
        return None

    async def stop_command(self, command_id: str) -> None:  # noqa: ARG002
        """Stop a run's entrypoint command when the run is cancelled.

        For Cloud mode: a no-op; cancelling deletes the run's sandbox, which
        kills every process in it. A shared sandbox is not deleted, so there
        the run's command and conversation are stopped, as in local mode.
        For Local mode: the agent server is shared and persistent, so only
        this command (and its process group) is stopped.
        """
        return None

    @property
    @abstractmethod
    def is_local_mode(self) -> bool:
        """Whether this backend operates in local mode."""

    @abstractmethod
    def get_work_dir(self, run_id: str, shared: bool = False) -> str:
        """Get the working directory for tarball extraction and execution.

        For Cloud mode: Returns /workspace/project (container filesystem), or
        a directory of the run's own in a ``shared`` sandbox.
        For Local mode: Returns ``{workspace_base}/automation-runs/{run_id}/runner``
        (separate from the agent's ``.../workspace`` directory).

        Args:
            run_id: The automation run ID (used for isolation in local mode)
            shared: Whether other runs and conversations use the sandbox

        Returns:
            Absolute path to the working directory
        """

    async def start_conversation(
        self,
        client: httpx.AsyncClient,  # noqa: ARG002
        ctx: ExecutionContext,  # noqa: ARG002
        start: ConversationStart,  # noqa: ARG002
    ) -> StartedConversation | None:
        """Start the run's conversation through the profile owner.

        Cloud mode asks the app server to start it in the run's sandbox, so
        the run gets the owner's agent profile, MCP servers and secrets the
        way a chat does. Local mode returns None: that agent server already
        holds them, and the runner creates the conversation itself.
        """
        return None

    async def git_connections(
        self,
        client: httpx.AsyncClient,  # noqa: ARG002
        ctx: ExecutionContext,  # noqa: ARG002
    ) -> dict[str, str | None] | None:
        """The git providers the run's owner is connected to, with their hosts.

        None where no app server clones repositories for the run (local mode).
        """
        return None
