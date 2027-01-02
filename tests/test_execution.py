"""Tests for the execution module — build_tarball, _shell_quote, and result types.

Only tests pure logic that can run without a network.  The e2e flow
(run_automation against a real sandbox) lives in scripts/test_automation.py.
"""

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path, PureWindowsPath
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from openhands.automation import windows_runner
from openhands.automation.config import get_config
from openhands.automation.constants import TARBALL_PATH
from openhands.automation.exceptions import PermanentDispatchError, TarballNotFoundError
from openhands.automation.execution import (
    DEFAULT_WORK_DIR,
    AutomationResult,
    DispatchResult,
    _env_command_prefix,
    _is_windows_path,
    _serialize_env_vars,
    _setup_step,
    _shell_quote,
    _upload,
    build_tarball,
    execute_in_context,
    run_automation,
)


class TestBuildTarball:
    def test_produces_valid_tarball(self):
        tb = build_tarball({"hello.txt": "world", "bin.dat": b"\x00\x01"})
        with tarfile.open(fileobj=io.BytesIO(tb), mode="r:gz") as tar:
            names = sorted(tar.getnames())
            assert names == ["bin.dat", "hello.txt"]
            hello = tar.extractfile("hello.txt")
            assert hello is not None
            assert hello.read() == b"world"
            bindat = tar.extractfile("bin.dat")
            assert bindat is not None
            assert bindat.read() == b"\x00\x01"

    def test_empty_files(self):
        tb = build_tarball({})
        with tarfile.open(fileobj=io.BytesIO(tb), mode="r:gz") as tar:
            assert tar.getnames() == []

    def test_setup_and_entrypoint(self):
        tb = build_tarball(
            {
                "setup.sh": "#!/bin/bash\npip install requests\n",
                "run.py": 'print("ok")\n',
            }
        )
        with tarfile.open(fileobj=io.BytesIO(tb), mode="r:gz") as tar:
            assert "setup.sh" in tar.getnames()
            assert "run.py" in tar.getnames()
            setup_file = tar.extractfile("setup.sh")
            assert setup_file is not None
            setup = setup_file.read().decode()
            assert "pip install" in setup


class TestShellQuote:
    def test_simple_string(self):
        assert _shell_quote("hello") == "'hello'"

    def test_string_with_spaces(self):
        assert _shell_quote("hello world") == "'hello world'"

    def test_string_with_single_quotes(self):
        assert _shell_quote("it's") == "'it'\\''s'"

    def test_empty_string(self):
        assert _shell_quote("") == "''"

    def test_special_characters(self):
        assert _shell_quote("$HOME") == "'$HOME'"


class TestAutomationResult:
    """Tests for AutomationResult (blocking execution result)."""

    def test_frozen_dataclass(self):
        r = AutomationResult(success=True, sandbox_id="sb-1", exit_code=0, stdout="ok")
        assert r.success is True
        assert r.sandbox_id == "sb-1"
        assert r.exit_code == 0
        assert r.stdout == "ok"
        with pytest.raises(AttributeError):
            r.success = False  # type: ignore[misc]

    def test_with_error(self):
        r = AutomationResult(
            success=False,
            sandbox_id="sb-1",
            exit_code=1,
            stderr="error",
            error="Failed",
        )
        assert r.success is False
        assert r.exit_code == 1
        assert r.stderr == "error"
        assert r.error == "Failed"


class TestDispatchResult:
    """Tests for DispatchResult (fire-and-forget execution result)."""

    def test_frozen_dataclass(self):
        r = DispatchResult(success=True, sandbox_id="sb-1")
        assert r.success is True
        assert r.sandbox_id == "sb-1"
        with pytest.raises(AttributeError):
            r.success = False  # type: ignore[misc]

    def test_with_error(self):
        r = DispatchResult(success=False, sandbox_id="sb-1", error="Failed to start")
        assert r.success is False
        assert r.error == "Failed to start"


class TestAutomationTarballSource:
    """Tests for tarball_source parameter."""

    def test_tarball_source_accepts_bytes(self):
        """tarball_source accepts bytes (will be uploaded)."""
        # This just validates the type - actual execution would need mocking
        source: bytes | str = b"test tarball content"
        assert isinstance(source, bytes)

    def test_tarball_source_accepts_str(self):
        """tarball_source accepts str URL (will be downloaded in sandbox)."""
        source: bytes | str = "https://example.com/file.tar.gz"
        assert isinstance(source, str)


class TestExternalDownloadConstants:
    """Tests for external download configuration constants."""

    def test_timeout_is_reasonable(self):
        """External download timeout should be reasonable (60-300s)."""
        timeout = get_config().sandbox.external_download_timeout
        assert 60 <= timeout <= 300

    def test_max_filesize_is_reasonable(self):
        """Max filesize should be reasonable (10MB - 500MB)."""
        max_filesize = get_config().sandbox.external_max_filesize
        assert 10 * 1024 * 1024 <= max_filesize <= 500 * 1024 * 1024


class TestUploadUsesSdkWorkspace:
    """Tests that uploads use the SDK's workspace transport."""

    @pytest.mark.asyncio
    async def test_upload_delegates_to_sdk_workspace(self):
        workspace = MagicMock()
        workspace.file_upload = AsyncMock()

        await _upload(
            workspace=workspace,
            data=b"test data",
            dest="/tmp/automation.tar.gz",
        )

        workspace.file_upload.assert_awaited_once_with(
            b"test data", "/tmp/automation.tar.gz"
        )


class TestExecuteInContextErrors:
    """Tests for execute_in_context error handling."""

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._download_in_sandbox")
    async def test_reraises_permanent_error(self, mock_download_in_sandbox):
        """PermanentDispatchError is re-raised for caller to handle."""
        mock_download_in_sandbox.side_effect = TarballNotFoundError(
            "External tarball URL is not accessible"
        )

        with pytest.raises(TarballNotFoundError) as exc_info:
            await execute_in_context(
                agent_url="https://agent.example.com",
                session_key="test-session-key",
                entrypoint="python main.py",
                tarball_source="https://example.com/missing.tar.gz",
                work_dir=DEFAULT_WORK_DIR,
            )

        assert "not accessible" in str(exc_info.value)

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._download_in_sandbox")
    async def test_transient_error_returns_dispatch_result(
        self, mock_download_in_sandbox
    ):
        """Non-permanent errors return DispatchResult with success=False."""
        mock_download_in_sandbox.side_effect = RuntimeError("Connection timeout")

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="test-session-key",
            entrypoint="python main.py",
            tarball_source="https://example.com/file.tar.gz",
            work_dir=DEFAULT_WORK_DIR,
        )

        assert isinstance(result, DispatchResult)
        assert result.success is False
        assert result.error is not None
        assert "Connection timeout" in result.error

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_custom_timeout_is_passed_to_bash(self, mock_upload, mock_start_bash):
        """execute_in_context passes above-default custom timeouts to bash."""
        mock_start_bash.return_value = "cmd-1"

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="test-session-key",
            entrypoint="python main.py",
            tarball_source=b"test tarball",
            work_dir=DEFAULT_WORK_DIR,
            timeout=1200,
        )

        assert result.success is True
        mock_upload.assert_awaited_once()
        assert mock_start_bash.await_args.kwargs["timeout"] == 1200

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    async def test_permanent_error_with_bytes_tarball_reraises(self, mock_upload):
        """PermanentDispatchError during upload is also re-raised."""
        mock_upload.side_effect = PermanentDispatchError("Upload permanently failed")

        with pytest.raises(PermanentDispatchError) as exc_info:
            await execute_in_context(
                agent_url="https://agent.example.com",
                session_key="test-session-key",
                entrypoint="python main.py",
                tarball_source=b"fake tarball bytes",
                work_dir=DEFAULT_WORK_DIR,
            )

        assert "permanently failed" in str(exc_info.value)

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_success_returns_dispatch_result(self, mock_start_bash, mock_upload):
        """Successful execution returns DispatchResult with success=True."""
        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-123"

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="test-session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=DEFAULT_WORK_DIR,
            sandbox_id="test-sandbox-id",
        )

        assert isinstance(result, DispatchResult)
        assert result.success is True
        assert result.sandbox_id == "test-sandbox-id"


@pytest.mark.skipif(os.name == "nt", reason="runs the POSIX setup step with bash")
class TestSetupStep:
    """The stored ``setup_script_path`` is what runs (#343)."""

    def _run(self, tmp_path, setup_script_path):
        return subprocess.run(
            ["bash", "-c", f"{_setup_step(setup_script_path)} && echo ENTRYPOINT"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    def _script(self, path, marker):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"echo {marker}\n")

    @pytest.mark.parametrize("setup_script_path", [None, "", "setup.sh"])
    def test_default_root_setup_sh_runs_when_present(self, tmp_path, setup_script_path):
        self._script(tmp_path / "setup.sh", "ROOT_SETUP")
        result = self._run(tmp_path, setup_script_path)
        assert result.returncode == 0
        assert result.stdout.split() == ["ROOT_SETUP", "ENTRYPOINT"]

    @pytest.mark.parametrize("setup_script_path", [None, "setup.sh"])
    def test_default_setup_sh_stays_optional(self, tmp_path, setup_script_path):
        result = self._run(tmp_path, setup_script_path)
        assert result.returncode == 0
        assert result.stdout.split() == ["ENTRYPOINT"]

    def test_custom_path_runs_instead_of_root_setup_sh(self, tmp_path):
        self._script(tmp_path / "scripts" / "install.sh", "CUSTOM_SETUP")
        self._script(tmp_path / "setup.sh", "ROOT_SETUP")
        result = self._run(tmp_path, "scripts/install.sh")
        assert result.returncode == 0
        assert result.stdout.split() == ["CUSTOM_SETUP", "ENTRYPOINT"]

    def test_missing_custom_path_fails_before_the_entrypoint(self, tmp_path):
        self._script(tmp_path / "setup.sh", "ROOT_SETUP")
        result = self._run(tmp_path, "scripts/install.sh")
        assert result.returncode == 1
        assert result.stdout == ""
        assert (
            "setup script not found in the tarball: scripts/install.sh" in result.stderr
        )

    def test_failing_custom_setup_stops_the_run(self, tmp_path):
        path = tmp_path / "scripts" / "install.sh"
        path.parent.mkdir()
        path.write_text("exit 3\n")
        result = self._run(tmp_path, "scripts/install.sh")
        assert result.returncode == 3
        assert "ENTRYPOINT" not in result.stdout

    def test_path_is_quoted(self, tmp_path):
        # The validator rejects metacharacters; the quoting must hold anyway.
        weird = "scripts/it's here.sh"
        self._script(tmp_path / weird, "QUOTED_SETUP")
        result = self._run(tmp_path, weird)
        assert result.returncode == 0
        assert result.stdout.split() == ["QUOTED_SETUP", "ENTRYPOINT"]


class TestSetupScriptPathWiring:
    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    async def test_execute_in_context_runs_the_stored_setup_script(
        self, mock_start_bash, mock_upload
    ):
        mock_start_bash.return_value = "cmd-1"
        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python3 main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
            setup_script_path="scripts/install.sh",
        )
        command = mock_start_bash.await_args.args[1]
        assert f"&& {_setup_step('scripts/install.sh')} && python3 main.py" in command

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    async def test_execute_in_context_defaults_to_optional_setup_sh(
        self, mock_start_bash, mock_upload
    ):
        mock_start_bash.return_value = "cmd-1"
        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python3 main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
        )
        command = mock_start_bash.await_args.args[1]
        assert "&& ([ ! -f setup.sh ] || bash setup.sh) && python3 main.py" in command

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._create_and_wait", new_callable=AsyncMock)
    @patch("openhands.automation.execution.httpx.AsyncClient")
    async def test_run_automation_runs_the_stored_setup_script(
        self, mock_async_client, mock_create_and_wait, mock_upload, mock_bash
    ):
        context_manager = MagicMock()
        context_manager.__aenter__ = AsyncMock(return_value=AsyncMock())
        context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_async_client.return_value = context_manager
        mock_create_and_wait.return_value = (
            "sandbox-1",
            "session-key",
            "https://agent.example.com",
        )
        mock_bash.return_value = (0, "", "")

        result = await run_automation(
            api_url="https://api.example.com",
            api_key="api-key",
            entrypoint="python3 main.py",
            tarball_source=b"fake tarball bytes",
            keep_sandbox=True,
            setup_script_path="scripts/install.sh",
        )

        assert result.success is True
        command = mock_bash.await_args.args[1]
        assert f"&& {_setup_step('scripts/install.sh')} && python3 main.py" in command


@pytest.mark.skipif(os.name == "nt", reason="runs the POSIX command with bash")
class TestWorkDirRemoval:
    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    async def test_the_command_removes_its_work_dir_on_exit_when_asked(
        self, mock_start_bash, mock_upload, tmp_path, monkeypatch
    ):
        """A run in a sandbox that outlives it leaves no files behind."""
        tarball = tmp_path / "run.tar.gz"
        tarball.write_bytes(build_tarball({"main.sh": "printf RAN"}))
        monkeypatch.setattr("openhands.automation.execution.TARBALL_PATH", str(tarball))
        work_dir = tmp_path / "runs" / "run-1"
        mock_start_bash.return_value = "cmd-1"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="bash main.sh",
            tarball_source=b"uploaded by the mock",
            work_dir=str(work_dir),
            remove_work_dir_on_exit=True,
        )
        result = subprocess.run(
            ["bash", "-c", mock_start_bash.await_args.args[1]],
            capture_output=True,
            text=True,
            check=True,
        )

        assert result.stdout == "RAN"
        assert not work_dir.exists()

    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_agent_workspace_dir_is_created_and_survives_runner_cleanup(
        self, mock_upload, mock_start_bash, tmp_path, monkeypatch
    ):
        from pathlib import Path

        tarball = tmp_path / "run.tar.gz"
        tarball_bytes = build_tarball(
            {"main.sh": 'test -d "$WORKSPACE_BASE" && printf OK'}
        )
        monkeypatch.setattr("openhands.automation.execution.TARBALL_PATH", str(tarball))
        runner_dir = tmp_path / "runs" / "run-1" / "runner"
        workspace_dir = tmp_path / "runs" / "run-1" / "workspace"
        mock_start_bash.return_value = "cmd-1"

        async def write_uploaded(_workspace, data: bytes, dest: str) -> None:
            Path(dest).write_bytes(data)

        mock_upload.side_effect = write_uploaded

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="bash main.sh",
            tarball_source=tarball_bytes,
            work_dir=str(runner_dir),
            env_vars={"WORKSPACE_BASE": str(workspace_dir)},
            remove_work_dir_on_exit=True,
            agent_workspace_dir=str(workspace_dir),
        )
        result = subprocess.run(
            ["bash", "-c", mock_start_bash.await_args.args[1]],
            capture_output=True,
            text=True,
            check=True,
        )

        assert result.stdout == "OK"
        assert not runner_dir.exists()
        assert workspace_dir.is_dir()


@pytest.mark.skipif(
    os.name == "nt",
    reason="runs the POSIX env-file prefix with bash; Windows uses windows_runner.py",
)
class TestPrivateEnvironmentInjection:
    def test_env_file_is_loaded_and_removed(self, tmp_path):
        env_path = tmp_path / "private.env"
        value = "it's $private"
        env_path.write_bytes(_serialize_env_vars({"PRIVATE_VALUE": value}))

        result = subprocess.run(
            [
                "bash",
                "-c",
                f'{_env_command_prefix(str(env_path))}printf %s "$PRIVATE_VALUE"',
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        assert result.stdout == value
        assert not env_path.exists()

    def test_env_file_removed_when_sourcing_fails(self, tmp_path):
        env_path = tmp_path / "private.env"
        env_path.write_bytes(b"export BAD=(\n")

        result = subprocess.run(
            [
                "bash",
                "-c",
                f"{_env_command_prefix(str(env_path))}echo unreachable",
            ],
            capture_output=True,
            text=True,
        )

        assert result.returncode != 0
        assert "unreachable" not in result.stdout
        assert not env_path.exists()

    @pytest.mark.parametrize(
        "name",
        ["BAD-NAME", "1FOO", "A B", "", "FOO=x", "FOO;id"],
    )
    def test_rejects_invalid_env_var_names(self, name):
        with pytest.raises(ValueError):
            _serialize_env_vars({name: "value"})

    def test_env_file_is_gone_before_the_entrypoint_runs(self, tmp_path):
        env_path = tmp_path / "private.env"
        env_path.write_bytes(_serialize_env_vars({"PRIVATE_VALUE": "secret"}))
        quoted_path = _shell_quote(str(env_path))

        result = subprocess.run(
            [
                "bash",
                "-c",
                f"{_env_command_prefix(str(env_path))}"
                f"test ! -e {quoted_path} && printf GONE",
            ],
            capture_output=True,
            text=True,
            check=True,
        )

        assert result.stdout == "GONE"

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_execute_command_omits_env_values(self, mock_upload, mock_start_bash):
        secret = "github_pat_" + "a" * 80
        run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        mock_start_bash.return_value = "cmd-123"

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=DEFAULT_WORK_DIR,
            env_vars={"GITHUB_TOKEN": secret, "QUOTED": "it's $private"},
            run_id=run_id,
        )

        assert result.success is True
        assert mock_upload.await_count == 2
        env_upload = mock_upload.await_args_list[1]
        assert env_upload.args[2] == f"/tmp/automation-{run_id}.tar.gz.env"
        assert secret.encode() in env_upload.args[1]

        command = mock_start_bash.await_args.args[1]
        assert secret not in command
        assert "it's $private" not in command
        assert "set +x" in command
        assert "chmod 600" in command
        assert f"/tmp/automation-{run_id}.tar.gz.env" in command

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_successful_start_leaves_env_cleanup_to_the_command(
        self,
        mock_upload,
        mock_start_bash,
        mock_bash,
    ):
        mock_start_bash.return_value = "cmd-123"

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=DEFAULT_WORK_DIR,
            env_vars={"PRIVATE_VALUE": "secret"},
        )

        assert result.success is True
        mock_upload.assert_awaited()
        mock_bash.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_start_failure_removes_uploaded_env(
        self,
        mock_upload,
        mock_start_bash,
        mock_bash,
    ):
        run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        env_path = f"/tmp/automation-{run_id}.tar.gz.env"
        mock_start_bash.side_effect = RuntimeError("command startup failed")
        mock_bash.return_value = (0, "", "")

        result = await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=DEFAULT_WORK_DIR,
            env_vars={"PRIVATE_VALUE": "secret"},
            run_id=run_id,
        )

        assert result.success is False
        assert result.error == "command startup failed"
        assert mock_upload.await_count == 2
        mock_bash.assert_awaited_once_with(
            ANY,
            f"rm -f -- '{env_path}'",
            timeout=int(get_config().http.http_timeout),
        )

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_cleanup_failure_preserves_permanent_start_error(
        self,
        mock_upload,
        mock_start_bash,
        mock_bash,
    ):
        start_error = PermanentDispatchError("permanent startup failure")
        mock_start_bash.side_effect = start_error
        mock_bash.side_effect = RuntimeError("cleanup failed")

        with pytest.raises(PermanentDispatchError) as exc_info:
            await execute_in_context(
                agent_url="https://agent.example.com",
                session_key="session-key",
                entrypoint="python main.py",
                tarball_source=b"fake tarball bytes",
                work_dir=DEFAULT_WORK_DIR,
                env_vars={"PRIVATE_VALUE": "secret"},
            )

        assert exc_info.value is start_error
        mock_upload.assert_awaited()
        mock_bash.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._create_and_wait", new_callable=AsyncMock)
    @patch("openhands.automation.execution.httpx.AsyncClient")
    async def test_blocking_command_omits_session_key(
        self,
        mock_async_client,
        mock_create_and_wait,
        mock_upload,
        mock_bash,
    ):
        session_key = "session_" + "b" * 64
        context_manager = MagicMock()
        context_manager.__aenter__ = AsyncMock(return_value=AsyncMock())
        context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_async_client.return_value = context_manager
        mock_create_and_wait.return_value = (
            "sandbox-1",
            session_key,
            "https://agent.example.com",
        )
        mock_bash.return_value = (0, "", "")

        result = await run_automation(
            api_url="https://api.example.com",
            api_key="api-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            keep_sandbox=True,
        )

        assert result.success is True
        assert mock_upload.await_count == 2
        assert session_key.encode() in mock_upload.await_args_list[1].args[1]
        command = mock_bash.await_args.args[1]
        assert session_key not in command
        assert f"{TARBALL_PATH}.env" in command

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._create_and_wait", new_callable=AsyncMock)
    @patch("openhands.automation.execution.httpx.AsyncClient")
    async def test_blocking_command_injects_callback_key_but_not_agent_server_url(
        self,
        mock_async_client,
        mock_create_and_wait,
        mock_upload,
        mock_bash,
    ):
        """AUTOMATION_CALLBACK_API_KEY is injected so scripts can sign their
        completion callback (see issue #679). AGENT_SERVER_URL is not: stored
        scripts read it as running on a local Agent Canvas."""
        session_key = "session_" + "b" * 64
        agent_url = "https://agent.example.com"
        api_key = "api-key-123"
        context_manager = MagicMock()
        context_manager.__aenter__ = AsyncMock(return_value=AsyncMock())
        context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_async_client.return_value = context_manager
        mock_create_and_wait.return_value = ("sandbox-1", session_key, agent_url)
        mock_bash.return_value = (0, "", "")

        await run_automation(
            api_url="https://api.example.com",
            api_key=api_key,
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            keep_sandbox=True,
        )

        # Second upload is the env file; its bytes contain the injected vars.
        env_bytes = mock_upload.await_args_list[1].args[1]
        assert agent_url.encode() not in env_bytes
        assert api_key.encode() in env_bytes
        assert b"AGENT_SERVER_URL=" not in env_bytes
        assert b"AUTOMATION_CALLBACK_API_KEY=" in env_bytes

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._create_and_wait", new_callable=AsyncMock)
    @patch("openhands.automation.execution.httpx.AsyncClient")
    async def test_blocking_command_marks_the_run_as_cloud_mode(
        self,
        mock_async_client,
        mock_create_and_wait,
        mock_upload,
        mock_bash,
    ):
        """run_automation() always uses a cloud sandbox; the presets read
        AUTOMATION_RUN_MODE to tell (#688)."""
        session_key = "session_" + "b" * 64
        context_manager = MagicMock()
        context_manager.__aenter__ = AsyncMock(return_value=AsyncMock())
        context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_async_client.return_value = context_manager
        mock_create_and_wait.return_value = (
            "sandbox-1",
            session_key,
            "https://agent.example.com",
        )
        mock_bash.return_value = (0, "", "")

        await run_automation(
            api_url="https://api.example.com",
            api_key="api-key-123",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            keep_sandbox=True,
        )

        env_bytes = mock_upload.await_args_list[1].args[1]
        assert b"AUTOMATION_RUN_MODE=" in env_bytes
        assert b"cloud" in env_bytes
        assert b"AGENT_SERVER_URL=" not in env_bytes
        assert b"SANDBOX_ID=" in env_bytes

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    @patch("openhands.automation.execution._create_and_wait", new_callable=AsyncMock)
    @patch("openhands.automation.execution.httpx.AsyncClient")
    async def test_blocking_command_env_vars_not_overridden_by_caller(
        self,
        mock_async_client,
        mock_create_and_wait,
        mock_upload,
        mock_bash,
    ):
        """A caller-provided callback key wins over the run's API key."""
        session_key = "session_" + "b" * 64
        agent_url = "https://agent.example.com"
        override_key = "caller-callback-key"
        context_manager = MagicMock()
        context_manager.__aenter__ = AsyncMock(return_value=AsyncMock())
        context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_async_client.return_value = context_manager
        mock_create_and_wait.return_value = ("sandbox-1", session_key, agent_url)
        mock_bash.return_value = (0, "", "")

        await run_automation(
            api_url="https://api.example.com",
            api_key="api-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            env_vars={"AUTOMATION_CALLBACK_API_KEY": override_key},
            keep_sandbox=True,
        )

        env_bytes = mock_upload.await_args_list[1].args[1]
        assert override_key.encode() in env_bytes
        assert b"'api-key'" not in env_bytes


class TestPerRunTarballPath:
    """Tests that execute_in_context uses an isolated per-run tarball path.

    In sandboxless/local mode all automation runs share the same host
    filesystem.  Using the shared TARBALL_PATH constant causes a race
    condition when two automations fire at the same cron tick: the second
    upload overwrites the first before extraction, so both runs execute the
    wrong script.

    The fix derives a unique path from the run_id so concurrent uploads
    cannot collide.
    """

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_bytes_upload_uses_per_run_path(self, mock_start_bash, mock_upload):
        """When run_id is provided, tarball is uploaded to a run-scoped path."""
        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-abc"
        run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
            run_id=run_id,
        )

        uploaded_dest = mock_upload.call_args.args[2]
        assert uploaded_dest == f"/tmp/automation-{run_id}.tar.gz"
        assert uploaded_dest != TARBALL_PATH

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._download_in_sandbox")
    @patch("openhands.automation.execution._start_bash")
    async def test_url_download_uses_per_run_path(
        self, mock_start_bash, mock_download_in_sandbox
    ):
        """When run_id is provided, URL tarball is downloaded to a run-scoped path."""
        mock_download_in_sandbox.return_value = None
        mock_start_bash.return_value = "cmd-abc"
        run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python main.py",
            tarball_source="https://example.com/script.tar.gz",
            work_dir=DEFAULT_WORK_DIR,
            run_id=run_id,
        )

        download_dest = mock_download_in_sandbox.call_args.args[2]
        assert download_dest == f"/tmp/automation-{run_id}.tar.gz"
        assert download_dest != TARBALL_PATH

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_bash_cmd_uses_per_run_path_and_cleans_up(
        self, mock_start_bash, mock_upload
    ):
        """The bash command extracts from the per-run path and removes it afterwards."""
        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-abc"
        run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        expected_path = f"/tmp/automation-{run_id}.tar.gz"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
            run_id=run_id,
        )

        bash_cmd = mock_start_bash.call_args.args[1]
        assert f"tar xzf {expected_path}" in bash_cmd
        assert f"rm -f {expected_path}" in bash_cmd
        assert TARBALL_PATH not in bash_cmd

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_no_run_id_falls_back_to_shared_constant(
        self, mock_start_bash, mock_upload
    ):
        """Without a run_id the shared TARBALL_PATH constant is used as a fallback."""
        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-abc"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
            run_id=None,
        )

        uploaded_dest = mock_upload.call_args.args[2]
        assert uploaded_dest == TARBALL_PATH
        bash_cmd = mock_start_bash.call_args.args[1]
        assert f"tar xzf {TARBALL_PATH}" in bash_cmd

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_concurrent_runs_use_distinct_paths(
        self, mock_start_bash, mock_upload
    ):
        """Two concurrent calls with different run_ids upload to different paths.

        This is the core race condition that the fix prevents: if both runs
        wrote to the same path the second upload would silently overwrite the
        first, causing both runs to execute the wrong script.
        """
        import asyncio

        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-abc"

        run_id_a = "11111111-0000-0000-0000-000000000000"
        run_id_b = "22222222-0000-0000-0000-000000000000"

        await asyncio.gather(
            execute_in_context(
                agent_url="https://agent.example.com",
                session_key="key",
                entrypoint="python main.py",
                tarball_source=b"script A",
                work_dir=DEFAULT_WORK_DIR,
                run_id=run_id_a,
            ),
            execute_in_context(
                agent_url="https://agent.example.com",
                session_key="key",
                entrypoint="python main.py",
                tarball_source=b"script B",
                work_dir=DEFAULT_WORK_DIR,
                run_id=run_id_b,
            ),
        )

        upload_dests = {c.args[2] for c in mock_upload.call_args_list}
        assert f"/tmp/automation-{run_id_a}.tar.gz" in upload_dests
        assert f"/tmp/automation-{run_id_b}.tar.gz" in upload_dests
        assert len(upload_dests) == 2, "Each run must upload to its own unique path"

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._upload")
    @patch("openhands.automation.execution._start_bash")
    async def test_run_id_with_slash_falls_back_to_shared_constant(
        self, mock_start_bash, mock_upload
    ):
        """A run_id containing '/' falls back to TARBALL_PATH (path traversal guard)."""
        mock_upload.return_value = None
        mock_start_bash.return_value = "cmd-abc"

        await execute_in_context(
            agent_url="https://agent.example.com",
            session_key="key",
            entrypoint="python main.py",
            tarball_source=b"fake bytes",
            work_dir=DEFAULT_WORK_DIR,
            run_id="../../etc/passwd",
        )

        uploaded_dest = mock_upload.call_args.args[2]
        assert uploaded_dest == TARBALL_PATH
        assert "etc/passwd" not in uploaded_dest


class TestWindowsAgentServer:
    """A Windows work dir routes the run through windows_runner.py.

    On Windows the agent server rejects /tmp/... as not absolute and runs
    commands with cmd.exe, so neither the /tmp tarball path nor the POSIX
    chain can be used there.
    """

    WORK_DIR = (
        "C:\\Users\\runner\\.openhands\\workspaces\\automation-runs\\"
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    )

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("C:\\Users\\runner\\runs\\1", True),
            ("C:/Users/runner/runs/1", True),
            ("\\\\server\\share\\runs\\1", True),
            (DEFAULT_WORK_DIR, False),
            ("/tmp/automation-runs/1", False),
            ("runs/1", False),
        ],
    )
    def test_is_windows_path(self, path, expected):
        assert _is_windows_path(path) is expected

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_stages_run_in_work_dir_and_starts_runner(
        self, mock_upload, mock_start_bash
    ):
        secret = "token_" + "a" * 80
        mock_start_bash.return_value = "cmd-123"

        result = await execute_in_context(
            agent_url="http://127.0.0.1:18000",
            session_key="session-key",
            entrypoint=".venv/Scripts/python.exe main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=self.WORK_DIR,
            env_vars={"PRIVATE_TOKEN": secret},
            run_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        )

        assert result.success is True
        assert result.bash_command_id == "cmd-123"
        uploads = {c.args[2]: c.args[1] for c in mock_upload.await_args_list}
        tarball_path = f"{self.WORK_DIR}\\.automation-run.tar.gz"
        spec_path = f"{self.WORK_DIR}\\.automation-run.json"
        runner_path = f"{self.WORK_DIR}\\.automation-run.py"
        assert set(uploads) == {tarball_path, spec_path, runner_path}
        assert all(PureWindowsPath(path).is_absolute() for path in uploads)
        assert uploads[tarball_path] == b"fake tarball bytes"
        assert json.loads(uploads[spec_path]) == {
            "work_dir": self.WORK_DIR,
            "tarball": tarball_path,
            "entrypoint": ".venv/Scripts/python.exe main.py",
            "env": {"PRIVATE_TOKEN": secret},
        }
        assert uploads[runner_path] == Path(windows_runner.__file__).read_bytes()

        command = mock_start_bash.await_args.args[1]
        assert command == (
            f'uv run --no-project --python ">=3.12" python'
            f' "{runner_path}" "{spec_path}"'
        )
        assert secret not in command

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._download_in_sandbox")
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    async def test_tarball_url_fails_without_downloading(
        self, mock_start_bash, mock_download
    ):
        result = await execute_in_context(
            agent_url="http://127.0.0.1:18000",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source="https://example.com/automation.tar.gz",
            work_dir=self.WORK_DIR,
        )

        assert result.success is False
        assert "Windows" in (result.error or "")
        mock_download.assert_not_called()
        mock_start_bash.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_start_failure_removes_spec_with_cmd_syntax(
        self, mock_upload, mock_start_bash, mock_bash
    ):
        mock_start_bash.side_effect = RuntimeError("command startup failed")
        mock_bash.return_value = (0, "", "")

        result = await execute_in_context(
            agent_url="http://127.0.0.1:18000",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=self.WORK_DIR,
            env_vars={"PRIVATE_VALUE": "secret"},
        )

        assert result.success is False
        mock_upload.assert_awaited()
        mock_bash.assert_awaited_once_with(
            ANY,
            f'del /f /q "{self.WORK_DIR}\\.automation-run.json"',
            timeout=int(get_config().http.http_timeout),
        )

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_successful_start_leaves_the_spec_for_the_runner(
        self, mock_upload, mock_start_bash, mock_bash
    ):
        """The runner starts after this call returns (uv may first fetch a
        Python), so deleting the spec here would fail the run."""
        mock_start_bash.return_value = "cmd-123"

        result = await execute_in_context(
            agent_url="http://127.0.0.1:18000",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=self.WORK_DIR,
            env_vars={"PRIVATE_VALUE": "secret"},
        )

        assert result.success is True
        mock_bash.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("openhands.automation.execution._start_bash", new_callable=AsyncMock)
    @patch("openhands.automation.execution._upload", new_callable=AsyncMock)
    async def test_run_without_env_vars_sends_an_empty_env(
        self, mock_upload, mock_start_bash
    ):
        """The runner merges ``spec["env"]`` into its environment, so the spec
        must carry a mapping even when the run has no variables."""
        mock_start_bash.return_value = "cmd-123"

        await execute_in_context(
            agent_url="http://127.0.0.1:18000",
            session_key="session-key",
            entrypoint="python main.py",
            tarball_source=b"fake tarball bytes",
            work_dir=self.WORK_DIR,
        )

        uploads = {c.args[2]: c.args[1] for c in mock_upload.await_args_list}
        spec = json.loads(uploads[f"{self.WORK_DIR}\\.automation-run.json"])
        assert spec["env"] == {}
