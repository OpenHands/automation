"""Tests for execution backends."""

import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from openhands.automation.backends import (
    CloudSandboxBackend,
    ExecutionContext,
    LocalAgentServerBackend,
    get_backend,
)
from openhands.automation.backends.cloud import (
    _concurrency_limit_detail,
    summarize_status_detail,
)
from openhands.automation.backends.local import (
    local_runs_root,
    resolve_local_workspace_base,
)
from openhands.automation.config import clear_config_cache
from openhands.automation.exceptions import (
    ConcurrencyLimitReachedError,
    LicenseLimitReachedError,
    SandboxProvisioningError,
)
from openhands.automation.utils.agent_server import VerificationOutcome


class TestExecutionContext:
    """Tests for ExecutionContext dataclass."""

    def test_basic_fields(self):
        """ExecutionContext stores agent_url and session_key."""
        ctx = ExecutionContext(
            agent_url="http://localhost:3000",
            session_key="test-key",
        )
        assert ctx.agent_url == "http://localhost:3000"
        assert ctx.session_key == "test-key"
        assert ctx.sandbox_id is None

    def test_cloud_mode_fields(self):
        """ExecutionContext can store Cloud-specific fields."""
        ctx = ExecutionContext(
            agent_url="https://sandbox.example.com",
            session_key="session-key",
            sandbox_id="sandbox-123",
            api_url="https://api.example.com",
            api_key="api-key",
        )
        assert ctx.sandbox_id == "sandbox-123"
        assert ctx.api_url == "https://api.example.com"
        assert ctx.api_key == "api-key"


class TestLocalAgentServerBackend:
    """Tests for LocalAgentServerBackend."""

    @pytest.fixture
    def mock_run(self):
        """Create a mock AutomationRun."""
        run = MagicMock()
        run.id = "test-run-123"
        run.sandbox_id = None
        # Default to None — individual tests override when needed
        run.bash_command_id = None
        return run

    def test_is_local_mode(self, mock_run):
        """LocalAgentServerBackend reports local mode."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="test-key",
            run=mock_run,
        )
        assert backend.is_local_mode is True

    def test_strips_trailing_slash(self, mock_run):
        """URL trailing slash is stripped."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000/",
            api_key="test-key",
            run=mock_run,
        )
        assert backend.agent_server_url == "http://localhost:3000"

    @pytest.mark.asyncio
    async def test_get_execution_context_returns_context(self, mock_run):
        """get_execution_context() returns ExecutionContext with configured values."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="local-key",
            run=mock_run,
        )
        # get_execution_context() doesn't make HTTP calls in local mode
        ctx = await backend.get_execution_context(None)  # type: ignore
        assert ctx.agent_url == "http://localhost:3000"
        assert ctx.session_key == "local-key"
        assert ctx.sandbox_id is None

    @pytest.mark.asyncio
    async def test_release_context_is_noop(self, mock_run):
        """release_context() is a no-op for local backend."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="local-key",
            run=mock_run,
        )
        ctx = ExecutionContext(
            agent_url="http://localhost:3000",
            session_key="local-key",
        )
        # Should not raise
        await backend.release_context(None, ctx)  # type: ignore

    @pytest.mark.asyncio
    async def test_get_api_key_returns_config_key(self, mock_run):
        """get_api_key() returns the pre-configured API key."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="local-key",
            run=mock_run,
        )
        api_key = await backend.get_api_key()
        assert api_key == "local-key"

    def test_build_env_vars(self, mock_run):
        """build_env_vars() returns required env vars for local mode."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="agent-server-key",
            run=mock_run,
            callback_api_key="automation-service-key",
        )
        env_vars = backend.build_env_vars()
        # The presets pick local mode from this, not from AGENT_SERVER_URL (#688)
        assert env_vars["AUTOMATION_RUN_MODE"] == "local"
        # WORKSPACE_BASE should be run-isolated (includes run_id)
        assert env_vars["AGENT_SERVER_URL"] == "http://localhost:3000"
        assert env_vars["SESSION_API_KEY"] == "agent-server-key"
        # Workspace should be isolated per-run under workspace/ and have ~ expanded
        assert "test-run-123" in env_vars["WORKSPACE_BASE"]
        assert Path(env_vars["WORKSPACE_BASE"]).parts[-3:] == (
            "automation-runs",
            "test-run-123",
            "workspace",
        )
        assert Path(env_vars["WORKSPACE_BASE"]) != Path(
            backend.get_work_dir("test-run-123")
        )
        assert "~" not in env_vars["WORKSPACE_BASE"]  # ~ should be expanded
        # Callback API key should be the automation service's key (NOT agent server key)
        assert env_vars["AUTOMATION_CALLBACK_API_KEY"] == "automation-service-key"

    def test_build_env_vars_custom_workspace_base(self, mock_run):
        """build_env_vars() uses custom workspace_base when provided."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="agent-key",
            run=mock_run,
            workspace_base="/custom/workspace",
            callback_api_key="callback-key",
        )
        env_vars = backend.build_env_vars()
        # Custom workspace_base is used as the base, but still isolated per-run
        assert env_vars["AGENT_SERVER_URL"] == "http://localhost:3000"
        assert env_vars["SESSION_API_KEY"] == "agent-key"
        assert (
            Path(env_vars["WORKSPACE_BASE"])
            == Path("/custom/workspace")
            / "automation-runs"
            / "test-run-123"
            / "workspace"
        )
        assert env_vars["AUTOMATION_CALLBACK_API_KEY"] == "callback-key"

    def test_build_env_vars_no_callback_key(self, mock_run):
        """build_env_vars() omits callback key when callback_api_key is not set."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="agent-key",
            run=mock_run,
            # No callback_api_key provided
        )
        env_vars = backend.build_env_vars()
        assert env_vars["AGENT_SERVER_URL"] == "http://localhost:3000"
        assert env_vars["SESSION_API_KEY"] == "agent-key"
        # No callback key when callback_api_key is not set
        assert "AUTOMATION_CALLBACK_API_KEY" not in env_vars

    def test_build_env_vars_sandbox_url_override(self, mock_run):
        """sandbox_agent_server_url overrides AGENT_SERVER_URL only in the
        sandbox export — the backend itself still uses agent_server_url."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:18000",
            api_key="agent-key",
            run=mock_run,
            sandbox_agent_server_url="http://127.0.0.1:8000",
        )
        env_vars = backend.build_env_vars()
        # In-sandbox bash chain sees the override
        assert env_vars["AGENT_SERVER_URL"] == "http://127.0.0.1:8000"
        # But the backend still uses the original URL for its own HTTP calls
        assert backend.agent_server_url == "http://localhost:18000"

    def test_build_env_vars_sandbox_url_falls_back(self, mock_run):
        """When sandbox_agent_server_url is None or empty, the in-sandbox
        AGENT_SERVER_URL falls back to agent_server_url (current behaviour)."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="agent-key",
            run=mock_run,
            sandbox_agent_server_url=None,
        )
        assert backend.sandbox_agent_server_url is None
        env_vars = backend.build_env_vars()
        assert env_vars["AGENT_SERVER_URL"] == "http://localhost:3000"

    def test_get_work_dir_default_workspace(self, mock_run):
        """get_work_dir() returns isolated runner directory with ~ expanded."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="test-key",
            run=mock_run,
        )
        work_dir = backend.get_work_dir("my-run-id")
        # Should expand ~ and isolate runner/ separately from workspace/
        assert Path(work_dir).parts[-3:] == ("automation-runs", "my-run-id", "runner")
        assert "~" not in work_dir  # ~ should be expanded

    def test_get_work_dir_custom_workspace(self, mock_run):
        """get_work_dir() uses custom workspace_base when provided."""
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="test-key",
            run=mock_run,
            workspace_base="/my/custom/base",
        )
        work_dir = backend.get_work_dir("run-456")
        assert (
            Path(work_dir)
            == Path("/my/custom/base") / "automation-runs" / "run-456" / "runner"
        )

    def test_runner_and_workspace_are_distinct_siblings_per_run(self, mock_run):
        """Runner and agent folders are siblings inside the workspace root (#469)."""
        root = Path("/my/custom/base")
        run_a = MagicMock(id="run-a", bash_command_id=None)
        run_b = MagicMock(id="run-b", bash_command_id=None)
        backend_a = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="test-key",
            run=run_a,
            workspace_base=str(root),
        )
        backend_b = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="test-key",
            run=run_b,
            workspace_base=str(root),
        )
        runner_a = Path(backend_a.get_work_dir("run-a"))
        workspace_a = Path(backend_a.build_env_vars()["WORKSPACE_BASE"])
        runner_b = Path(backend_b.get_work_dir("run-b"))
        workspace_b = Path(backend_b.build_env_vars()["WORKSPACE_BASE"])

        assert runner_a != workspace_a
        assert (
            runner_a.parent == workspace_a.parent == root / "automation-runs" / "run-a"
        )
        assert runner_a.is_relative_to(root)
        assert workspace_a.is_relative_to(root)
        assert len({runner_a, workspace_a, runner_b, workspace_b}) == 4

    def test_workspace_base_resolution_contract(self, mock_run, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        explicit = tmp_path / "explicit"
        cases = (
            (None, tmp_path / ".openhands" / "workspaces"),
            ("", tmp_path / ".openhands" / "workspaces"),
            (str(explicit), explicit),
            ("~", tmp_path),
        )

        for configured, expected in cases:
            assert Path(resolve_local_workspace_base(configured)) == expected
            assert local_runs_root(configured) == expected / "automation-runs"
            backend = LocalAgentServerBackend(
                agent_server_url="http://localhost:3000",
                api_key="test-key",
                run=mock_run,
                workspace_base=configured,
            )
            assert Path(backend.get_work_dir("run-id")) == (
                expected / "automation-runs" / "run-id" / "runner"
            )

    @pytest.mark.asyncio
    async def test_verify_run_calls_agent_server(self, mock_run):
        """verify_run() delegates to verify_run_on_agent_server and
        forwards the stored bash_command_id so the verifier filters
        BashOutput events by *this run's* command instead of sampling
        the most recent BashOutput on a shared agent server.
        """
        mock_run.bash_command_id = "abc123def456"
        backend = LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="local-key",
            run=mock_run,
        )
        mock_result = MagicMock(verified=True, exit_code=0)

        with patch(
            "openhands.automation.backends.local.verify_run_on_agent_server",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_verify:
            result = await backend.verify_run("run-123")
            assert result == mock_result
            mock_verify.assert_called_once_with(
                agent_url="http://localhost:3000",
                session_key="local-key",
                run_id="run-123",
                bash_command_id="abc123def456",
            )

    def _cleanup_backend(self, mock_run, workspace_base):
        return LocalAgentServerBackend(
            agent_server_url="http://localhost:3000",
            api_key="local-key",
            run=mock_run,
            workspace_base=str(workspace_base),
        )

    @pytest.mark.asyncio
    async def test_cleanup_removes_only_this_runs_runner_and_keeps_workspace(
        self, mock_run, tmp_path
    ):
        """#422 / #948: drop the runner's bundle/.venv, keep the agent's work."""
        run_id = uuid.uuid4()
        other_id = uuid.uuid4()
        runs_root = local_runs_root(tmp_path)
        for candidate in (run_id, other_id):
            runner = runs_root / str(candidate) / "runner"
            workspace = runs_root / str(candidate) / "workspace"
            runner.mkdir(parents=True)
            workspace.mkdir(parents=True)
            (runner / "env.bin").write_bytes(b"x" * 32)
            (workspace / "work.txt").write_text("keep me", encoding="utf-8")

        backend = self._cleanup_backend(mock_run, tmp_path)
        await backend.cleanup_after_verification(str(run_id))

        assert not (runs_root / str(run_id) / "runner").exists()
        assert (runs_root / str(run_id) / "workspace" / "work.txt").exists()
        assert (runs_root / str(other_id) / "runner" / "env.bin").exists()
        assert (runs_root / str(other_id) / "workspace" / "work.txt").exists()

    @pytest.mark.asyncio
    async def test_cleanup_refuses_a_run_id_that_is_not_a_uuid(
        self, mock_run, tmp_path
    ):
        """A traversing run id must never reach rmtree."""
        runs_root = local_runs_root(tmp_path)
        sibling = runs_root.parent / "evil"
        sibling.mkdir(parents=True)
        (sibling / "keep.txt").write_text("keep", encoding="utf-8")

        backend = self._cleanup_backend(mock_run, tmp_path)
        await backend.cleanup_after_verification("../evil")

        assert (sibling / "keep.txt").exists()

    @pytest.mark.asyncio
    async def test_cleanup_of_a_missing_workspace_does_not_raise(
        self, mock_run, tmp_path
    ):
        """Cleanup runs after a crash too, where the directory may be gone."""
        backend = self._cleanup_backend(mock_run, tmp_path)
        await backend.cleanup_after_verification(str(uuid.uuid4()))


class TestCloudSandboxBackend:
    """Tests for CloudSandboxBackend."""

    @pytest.fixture
    def mock_run(self):
        """Create a mock AutomationRun."""
        run = MagicMock()
        run.sandbox_id = "sandbox-123"
        # Default to None — individual tests override when needed
        run.bash_command_id = None
        return run

    def test_is_local_mode(self, mock_run):
        """CloudSandboxBackend reports cloud mode."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)
        assert backend.is_local_mode is False

    def test_strips_trailing_slash(self, mock_run):
        """URL trailing slash is stripped."""
        backend = CloudSandboxBackend(
            api_url="https://app.all-hands.dev/", run=mock_run
        )
        assert backend.api_url == "https://app.all-hands.dev"

    @pytest.mark.asyncio
    async def test_create_and_wait_uses_sandbox_internal_url(
        self, mock_run, monkeypatch
    ):
        """The agent URL points at AUTOMATION_SANDBOX_INTERNAL_URL when set."""
        monkeypatch.setenv("AUTOMATION_SANDBOX_INTERNAL_URL", "http://proxy")
        clear_config_cache()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, json={"id": "sb1"})
            sandbox = {
                "id": "sb1",
                "status": "RUNNING",
                "session_api_key": "session-key",
                "exposed_urls": [
                    {
                        "name": "AGENT_SERVER",
                        "url": "http://localhost:9043/runtime/oh-agent-server-abc/8000",
                    }
                ],
            }
            return httpx.Response(200, json=[sandbox])

        backend = CloudSandboxBackend(api_url="https://app.test", run=mock_run)
        try:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                result = await backend._create_and_wait(client, "key")
        finally:
            clear_config_cache()

        assert result == (
            "sb1",
            "session-key",
            "http://proxy/runtime/oh-agent-server-abc/8000",
        )

    @pytest.mark.asyncio
    async def test_get_api_key_mints_per_user_key(self, mock_run):
        """get_api_key() mints a per-user key via service key."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        with patch(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run",
            new_callable=AsyncMock,
            return_value="sk-user-minted",
        ) as mock_mint:
            api_key = await backend.get_api_key()
            assert api_key == "sk-user-minted"
            mock_mint.assert_called_once_with(mock_run)

    @pytest.mark.asyncio
    async def test_build_env_vars(self, mock_run):
        """build_env_vars() includes Cloud API credentials after key is minted."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        with patch(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run",
            new_callable=AsyncMock,
            return_value="sk-user",
        ):
            # First ensure API key is minted
            await backend.get_api_key()

            env_vars = backend.build_env_vars()
            # AUTOMATION_RUN_MODE is what the presets read to pick cloud mode
            # (#688); a cloud run never gets AGENT_SERVER_URL.
            assert env_vars == {
                "OPENHANDS_API_KEY": "sk-user",
                "OPENHANDS_CLOUD_API_URL": "https://app.all-hands.dev",
                "AUTOMATION_RUN_MODE": "cloud",
            }

    def test_build_env_vars_raises_without_api_key(self, mock_run):
        """build_env_vars() raises if API key not initialized."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)
        with pytest.raises(RuntimeError, match="API key not initialized"):
            backend.build_env_vars()

    @pytest.mark.asyncio
    async def test_verify_run_without_sandbox_id(self, mock_run):
        """verify_run() returns error when sandbox_id is missing."""
        mock_run.sandbox_id = None
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        result = await backend.verify_run("run-123")
        assert result.verified is False
        assert result.error is not None and "No sandbox_id" in result.error

    @pytest.mark.asyncio
    async def test_verify_run_calls_verify_run_status(self, mock_run):
        """verify_run() delegates to verify_run_status and forwards the
        stored bash_command_id so BashOutput lookups are scoped to this
        run's specific command.
        """
        mock_run.bash_command_id = "deadbeefcafebabe"
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)
        mock_result = MagicMock(verified=True, exit_code=0)

        with (
            patch(
                "openhands.automation.backends.cloud.get_api_key_for_automation_run",
                new_callable=AsyncMock,
                return_value="sk-user",
            ),
            patch(
                "openhands.automation.backends.cloud.verify_run_status",
                new_callable=AsyncMock,
                return_value=mock_result,
            ) as mock_verify,
        ):
            result = await backend.verify_run("run-123")
            assert result == mock_result
            mock_verify.assert_called_once_with(
                api_url="https://app.all-hands.dev",
                api_key="sk-user",
                sandbox_id="sandbox-123",
                run_id="run-123",
                bash_command_id="deadbeefcafebabe",
            )

    @pytest.mark.asyncio
    async def test_cleanup_after_verification_deletes_sandbox(self, mock_run):
        """cleanup_after_verification() deletes sandbox when called."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        with (
            patch(
                "openhands.automation.backends.cloud.get_api_key_for_automation_run",
                new_callable=AsyncMock,
                return_value="sk-user",
            ),
            patch(
                "openhands.automation.backends.cloud.cleanup_sandbox",
                new_callable=AsyncMock,
            ) as mock_cleanup,
        ):
            await backend.cleanup_after_verification("run-123")
            mock_cleanup.assert_called_once_with(
                api_url="https://app.all-hands.dev",
                api_key="sk-user",
                sandbox_id="sandbox-123",
                run_id="run-123",
            )

    @pytest.mark.asyncio
    async def test_verify_run_of_a_shared_run_without_a_command_reads_no_history(
        self, mock_run
    ):
        """The sandbox's latest command may belong to another conversation."""
        mock_run.sandbox_shared = True
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        with patch(
            "openhands.automation.backends.cloud.verify_run_status",
            new_callable=AsyncMock,
        ) as mock_verify:
            result = await backend.verify_run("run-123")

        assert result.outcome == VerificationOutcome.VERIFICATION_ERROR
        mock_verify.assert_not_called()

    @pytest.mark.asyncio
    async def test_cleanup_after_verification_stops_only_the_run_in_a_shared_sandbox(
        self, mock_run
    ):
        mock_run.sandbox_shared = True
        mock_run.bash_command_id = "cmd-1"
        mock_run.conversation_id = "conversation-1"
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        with (
            patch(
                "openhands.automation.backends.cloud.get_api_key_for_automation_run",
                new_callable=AsyncMock,
                return_value="sk-user",
            ),
            patch(
                "openhands.automation.backends.cloud.get_sandbox_agent_url",
                new_callable=AsyncMock,
                return_value=("https://agent.test", "session-key"),
            ),
            patch(
                "openhands.automation.backends.cloud.stop_bash_command",
                new_callable=AsyncMock,
            ) as mock_stop,
            patch(
                "openhands.automation.backends.cloud.pause_conversation",
                new_callable=AsyncMock,
            ) as mock_pause,
            patch(
                "openhands.automation.backends.cloud.cleanup_sandbox",
                new_callable=AsyncMock,
            ) as mock_cleanup,
        ):
            await backend.cleanup_after_verification("run-123")

        mock_cleanup.assert_not_called()
        mock_stop.assert_awaited_once_with("https://agent.test", "session-key", "cmd-1")
        mock_pause.assert_awaited_once_with(
            "https://agent.test", "session-key", "conversation-1"
        )


class TestGetBackend:
    """Tests for get_backend factory function."""

    @pytest.fixture
    def mock_run(self):
        """Create a mock AutomationRun."""
        run = MagicMock()
        run.sandbox_id = "sandbox-123"
        return run

    def test_local_mode(self, monkeypatch, mock_run):
        """get_backend returns LocalAgentServerBackend when configured."""
        monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "http://localhost:3000")
        monkeypatch.setenv("AUTOMATION_AGENT_SERVER_API_KEY", "local-key")

        # Clear config cache to pick up new env vars
        from openhands.automation.config import clear_config_cache

        clear_config_cache()

        backend = get_backend(mock_run)
        assert isinstance(backend, LocalAgentServerBackend)
        assert backend.agent_server_url == "http://localhost:3000"
        assert backend.api_key == "local-key"

    def test_cloud_mode(self, monkeypatch, mock_run):
        """get_backend returns CloudSandboxBackend when not in local mode."""
        monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
        monkeypatch.setenv(
            "AUTOMATION_OPENHANDS_API_BASE_URL", "https://app.all-hands.dev"
        )

        # Clear config cache
        from openhands.automation.config import clear_config_cache

        clear_config_cache()

        backend = get_backend(mock_run)
        assert isinstance(backend, CloudSandboxBackend)
        assert backend.api_url == "https://app.all-hands.dev"


class TestConcurrencyLimitDetection:
    """Tests for `_concurrency_limit_detail`, the discriminator that tells an
    organization concurrency-limit 429 (→ mark run SKIPPED) apart from a
    transient rate-limit 429 (→ retry as before)."""

    @staticmethod
    def _resp(status: int, *, json=None, raw: bytes | None = None) -> httpx.Response:
        req = httpx.Request("POST", "https://app.all-hands.dev/api/v1/sandboxes")
        if raw is not None:
            return httpx.Response(status, request=req, content=raw)
        return httpx.Response(status, request=req, json=json)

    def test_detects_nested_fastapi_detail(self):
        """The real shape: FastAPI nests the HTTPException detail under "detail"."""
        resp = self._resp(
            429,
            json={
                "detail": {
                    "error": "CONCURRENCY_LIMIT_REACHED",
                    "message": "You have reached your limit of 3 ...",
                    "limit": 3,
                    "current": 3,
                }
            },
        )
        detail = _concurrency_limit_detail(resp)
        assert detail is not None
        assert detail["limit"] == 3

    def test_detects_flat_detail(self):
        """A non-nested {"error": ...} body is also tolerated."""
        resp = self._resp(429, json={"error": "CONCURRENCY_LIMIT_REACHED"})
        assert _concurrency_limit_detail(resp) is not None

    def test_ignores_transient_rate_limit_429(self):
        """A generic 429 with a string detail is a transient rate limit."""
        resp = self._resp(429, json={"detail": "Rate limited, slow down"})
        assert _concurrency_limit_detail(resp) is None

    def test_ignores_429_without_marker(self):
        """A 429 whose detail lacks the marker is not a concurrency limit."""
        resp = self._resp(429, json={"detail": {"error": "SOMETHING_ELSE"}})
        assert _concurrency_limit_detail(resp) is None

    def test_ignores_non_json_429(self):
        """A non-JSON 429 body never matches (and does not raise)."""
        resp = self._resp(429, raw=b"<html>too many requests</html>")
        assert _concurrency_limit_detail(resp) is None

    def test_ignores_non_429(self):
        """Only 429 responses can be a concurrency limit."""
        resp = self._resp(200, json={"id": "sandbox-abc"})
        assert _concurrency_limit_detail(resp) is None


class TestCloudSandboxConcurrencyLimit:
    """Tests that `_create_sandbox` surfaces the org concurrency limit as
    `ConcurrencyLimitReachedError` without retrying it."""

    @pytest.fixture
    def mock_run(self):
        run = MagicMock()
        run.sandbox_id = None
        run.bash_command_id = None
        return run

    @pytest.mark.asyncio
    async def test_create_sandbox_raises_and_does_not_retry(self, mock_run):
        """A concurrency-limit 429 raises ConcurrencyLimitReachedError on the
        first attempt — retrying cannot free a slot, so it must not be retried."""
        backend = CloudSandboxBackend(api_url="https://app.all-hands.dev", run=mock_run)

        req = httpx.Request("POST", "https://app.all-hands.dev/api/v1/sandboxes")
        resp = httpx.Response(
            429,
            request=req,
            json={
                "detail": {
                    "error": "CONCURRENCY_LIMIT_REACHED",
                    "message": "Reached limit of 3 concurrent conversations.",
                    "limit": 3,
                    "current": 3,
                }
            },
        )
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)

        with pytest.raises(
            ConcurrencyLimitReachedError, match="concurrent conversations"
        ):
            await backend._create_sandbox(client, {"Authorization": "Bearer x"})

        # No retry: the sandbox API was hit exactly once.
        assert client.post.await_count == 1


class TestCloudSandboxLicenseLimit:
    """Tests that `_create_sandbox` surfaces the refusal of an OpenHands
    Enterprise install without a valid license as `LicenseLimitReachedError`."""

    API = "https://app.all-hands.dev"

    @staticmethod
    def _backend() -> CloudSandboxBackend:
        run = MagicMock()
        run.sandbox_id = None
        run.bash_command_id = None
        return CloudSandboxBackend(api_url=TestCloudSandboxLicenseLimit.API, run=run)

    @staticmethod
    def _client(detail) -> MagicMock:
        req = httpx.Request(
            "POST", f"{TestCloudSandboxLicenseLimit.API}/api/v1/sandboxes"
        )
        client = MagicMock()
        client.post = AsyncMock(
            return_value=httpx.Response(402, request=req, json={"detail": detail})
        )
        return client

    @pytest.mark.asyncio
    async def test_create_sandbox_raises_and_does_not_retry(self):
        """The 402 carries the reason to show, and a retry cannot succeed until
        the install has a license."""
        message = "Only the first Super Admin can start conversations."
        client = self._client({"error": "LICENSE_LIMIT_REACHED", "message": message})

        with pytest.raises(LicenseLimitReachedError) as exc_info:
            await self._backend()._create_sandbox(client, {"Authorization": "Bearer x"})

        assert str(exc_info.value) == message
        assert client.post.await_count == 1

    @pytest.mark.asyncio
    async def test_create_sandbox_keeps_another_402_an_http_error(self):
        """Only the license code marks the refusal; any other 402 fails the
        run as before."""
        client = self._client("Payment required")

        with pytest.raises(httpx.HTTPStatusError):
            await self._backend()._create_sandbox(client, {"Authorization": "Bearer x"})


class TestCloudSandboxProvisioningFailure:
    """A sandbox that never becomes ready raises SandboxProvisioningError with
    the runtime's reason, and is deleted before the error propagates."""

    API = "https://app.test"

    @staticmethod
    def _backend() -> CloudSandboxBackend:
        run = MagicMock()
        run.sandbox_id = None
        run.bash_command_id = None
        backend = CloudSandboxBackend(
            api_url=TestCloudSandboxProvisioningFailure.API, run=run
        )
        backend._poll_interval = 0
        return backend

    @staticmethod
    def _client(
        polled: list | Exception,
        calls: list[str],
        delete_status: int = 200,
        started: dict | None = None,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json={"id": "sb1", **(started or {})})
            if request.method == "DELETE":
                return httpx.Response(delete_status, json=True)
            if isinstance(polled, Exception):
                raise polled
            return httpx.Response(200, json=polled)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    @pytest.mark.asyncio
    async def test_error_status_carries_runtime_detail_and_deletes(self):
        calls: list[str] = []
        polled = [
            {
                "id": "sb1",
                "status": "ERROR",
                "status_detail": "runtime_ingress:connection_error",
            }
        ]
        async with self._client(polled, calls) as client:
            with pytest.raises(SandboxProvisioningError) as exc_info:
                await self._backend()._create_and_wait(client, "key")

        exc = exc_info.value
        assert exc.sandbox_id == "sb1"
        assert exc.status == "ERROR"
        assert exc.reason == "runtime_ingress:connection_error"
        assert exc.code == "sandbox_error"
        assert not exc.timed_out
        assert "status=ERROR" in str(exc)
        assert "runtime_ingress:connection_error" in str(exc)
        assert calls[-1] == "DELETE"

    @pytest.mark.asyncio
    async def test_raw_pod_detail_is_summarized(self):
        calls: list[str] = []
        raw = "0/3 nodes are available: 3 Insufficient cpu. node pool-internal-7"
        polled = [{"id": "sb1", "status": "ERROR", "status_detail": raw}]
        async with self._client(polled, calls) as client:
            with pytest.raises(SandboxProvisioningError) as exc_info:
                await self._backend()._create_and_wait(client, "key")

        assert exc_info.value.reason == "insufficient_cpu"
        assert "pool-internal" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_ready_timeout_deletes_sandbox(self):
        calls: list[str] = []
        polled = [{"id": "sb1", "status": "STARTING"}]
        backend = self._backend()
        setattr(backend, "_poll_interval", 0.001)
        async with self._client(polled, calls) as client:
            with pytest.raises(SandboxProvisioningError) as exc_info:
                await backend._create_and_wait(client, "key", ready_timeout=0.002)

        exc = exc_info.value
        assert exc.timed_out
        assert exc.status == "STARTING"
        assert exc.code == "sandbox_ready_timeout"
        assert calls[-1] == "DELETE"

    @pytest.mark.asyncio
    async def test_a_sandbox_other_conversations_already_use_is_not_deleted(self):
        calls: list[str] = []
        polled = [{"id": "sb1", "status": "ERROR"}]
        joined = {"agent_profile_id": "profile-1", "shared": True, "reused": True}
        async with self._client(polled, calls, started=joined) as client:
            with pytest.raises(SandboxProvisioningError):
                await self._backend()._create_and_wait(
                    client,
                    "key",
                    agent_profile_id="profile-1",
                    allow_shared_sandbox=True,
                )

        assert "DELETE" not in calls

    @pytest.mark.asyncio
    async def test_unknown_sandbox_is_missing(self):
        """The batch endpoint returns null for an id it doesn't know."""
        calls: list[str] = []
        async with self._client([None], calls) as client:
            with pytest.raises(SandboxProvisioningError) as exc_info:
                await self._backend()._create_and_wait(client, "key")

        assert exc_info.value.status == "MISSING"
        assert exc_info.value.code == "sandbox_missing"
        assert calls[-1] == "DELETE"

    @pytest.mark.asyncio
    async def test_failed_delete_does_not_mask_error(self):
        calls: list[str] = []
        polled = [{"id": "sb1", "status": "ERROR"}]
        async with self._client(polled, calls, delete_status=500) as client:
            with pytest.raises(SandboxProvisioningError) as exc_info:
                await self._backend()._create_and_wait(client, "key")

        assert exc_info.value.reason is None
        assert calls[-1] == "DELETE"

    @pytest.mark.asyncio
    async def test_other_failure_after_create_deletes_sandbox(self):
        calls: list[str] = []
        async with self._client(httpx.ConnectError("down"), calls) as client:
            with pytest.raises(httpx.ConnectError):
                await self._backend()._create_and_wait(client, "key")

        assert calls[-1] == "DELETE"


class TestSummarizeStatusDetail:
    @pytest.mark.parametrize(
        ("detail", "expected"),
        [
            (None, None),
            ("", None),
            ("runtime_ingress:timeout", "runtime_ingress:timeout"),
            ("runtime_ingress:http_status:503", "runtime_ingress:http_status:503"),
            ("runtime_ingress:bad value", "unclassified"),
            ("Back-off pulling image: ImagePullBackOff", "image_pull_error"),
            ("CreateContainerConfigError: secret missing", "container_config_error"),
            ("CreateContainerError", "container_create_error"),
            ("0/2 nodes: Insufficient memory", "insufficient_memory"),
            ("1 node(s) had untolerated taint {x: y}", "scheduling_constraint"),
            ("something else", "unclassified"),
        ],
    )
    def test_summary(self, detail, expected):
        assert summarize_status_detail(detail) == expected
