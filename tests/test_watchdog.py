"""Tests for the watchdog module.

The watchdog processes stale runs (RUNNING but past timeout_at) and marks them
with appropriate status based on sandbox verification results.
"""

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select

from openhands.automation import runtime_policy
from openhands.automation.backends.cloud import CloudSandboxBackend
from openhands.automation.config import Settings, clear_config_cache, get_config
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    IntegrationEvent,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.agent_server import (
    BashCommandResult,
    VerificationOutcome,
    VerificationResult,
)
from openhands.automation.utils.api_key import APIKeyError
from openhands.automation.utils.timeout import resolve_automation_timeout_seconds
from openhands.automation.watchdog import (
    PRUNE_BATCH_SIZE,
    _should_cleanup_after_terminal,
    _verify_and_mark_run,
    cleanup_due_sandboxes,
    mark_stale_runs,
    prune_integration_events,
    watchdog_loop,
)


# Test UUIDs
TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")


def _create_mock_backend(verification_result: VerificationResult) -> MagicMock:
    """Create a mock backend with configured verification result."""
    mock_backend = MagicMock()
    mock_backend.is_local_mode = False
    mock_backend.verify_run = AsyncMock(return_value=verification_result)
    mock_backend.cleanup_after_verification = AsyncMock()
    mock_backend.get_api_key = AsyncMock(return_value="test-api-key")
    return mock_backend


def _local_backend() -> MagicMock:
    backend = MagicMock()
    backend.is_local_mode = True
    return backend


def _cloud_backend() -> MagicMock:
    backend = MagicMock()
    backend.is_local_mode = False
    return backend


def _sandboxless_run() -> MagicMock:
    run = MagicMock(spec=AutomationRun)
    run.sandbox_id = None
    run.subject_key = None
    return run


@pytest.fixture
async def automation_with_run(async_session_factory):
    """Create an automation with a RUNNING run that is past timeout."""
    async with async_session_factory() as session:
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run main.py",
            enabled=True,
            timeout=60,
        )
        session.add(automation)
        await session.commit()

        now = utcnow()
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="test-sandbox-123",
            started_at=now - timedelta(minutes=5),
            timeout_at=now - timedelta(minutes=1),  # Already past timeout
        )
        session.add(run)
        await session.commit()

        yield {"automation": automation, "run": run, "run_id": run.id}


class TestVerifyAndMarkRunExitCodes:
    """Tests for _verify_and_mark_run handling different exit codes."""

    @pytest.mark.asyncio
    async def test_exit_code_0_marks_completed(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Exit code 0 means command succeeded - mark as COMPLETED."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=True,
            success=True,
            exit_code=0,
            stdout="Success output",
            stderr="",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as COMPLETED
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED
            assert run.completed_at is not None
            assert run.error_detail is None

    @pytest.mark.asyncio
    async def test_exit_code_0_keep_alive_true_skips_cleanup(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """keep_alive=true skips cleanup after verified terminal exit."""
        run_id = automation_with_run["run_id"]

        async with async_session_factory() as session:
            automation = await session.get(
                Automation, automation_with_run["automation"].id
            )
            automation.keep_alive = True
            await session.commit()

        verification = VerificationResult(
            verified=True,
            success=True,
            exit_code=0,
            stdout="Success output",
            stderr="",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_not_called()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED
            assert run.completed_at is not None
            assert run.error_detail is None

    @pytest.mark.asyncio
    async def test_exit_code_minus_1_marks_timed_out(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Exit code -1 means command was killed/timed out."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=True,
            success=False,
            exit_code=-1,
            stdout="",
            stderr="Command timed out after 60 seconds",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as FAILED with timeout message
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.completed_at is not None
            assert "Timed out" in run.error_detail
            assert "timed out" in run.error_detail.lower()

    @pytest.mark.asyncio
    async def test_exit_code_none_marks_timed_out(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Exit code None means command was killed - mark as FAILED with timeout."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=True,
            success=False,
            exit_code=None,
            stdout="",
            stderr="",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as FAILED with timeout message
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.completed_at is not None
            assert "Timed out" in run.error_detail

    @pytest.mark.asyncio
    async def test_nonzero_exit_code_marks_failed_without_timeout(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Non-zero exit code (not -1) means command failed."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=True,
            success=False,
            exit_code=1,
            stdout="Some output",
            stderr="Error: something went wrong",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as FAILED with exit code (not timeout)
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.completed_at is not None
            assert "exit_code=1" in run.error_detail
            assert "Timed out" not in run.error_detail
            assert "stderr: Error: something went wrong" in run.error_detail

    @pytest.mark.asyncio
    async def test_exit_code_127_marks_failed_without_timeout(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Exit code 127 (command not found) - mark as FAILED without timeout."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=True,
            success=False,
            exit_code=127,
            stdout="",
            stderr="bash: command not found",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as FAILED with exit code (not timeout)
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert "exit_code=127" in run.error_detail
            assert "Timed out" not in run.error_detail


class TestWatchdogKeepsTheConversationLink:
    """A run the watchdog ends still names the conversation it created (#330).

    The run is linked as soon as its conversation exists (dispatcher or
    ``/runs/{id}/conversation``); no watchdog path may clear that link.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("verification", "expected_status"),
        [
            (
                VerificationResult(verified=True, success=True, exit_code=0),
                AutomationRunStatus.COMPLETED,
            ),
            (
                VerificationResult(verified=True, success=False, exit_code=1),
                AutomationRunStatus.FAILED,
            ),
            (
                VerificationResult(verified=True, success=False, exit_code=-1),
                AutomationRunStatus.FAILED,
            ),
            (
                VerificationResult(
                    outcome=VerificationOutcome.ENVIRONMENT_UNAVAILABLE,
                    detail="sandbox not found",
                ),
                AutomationRunStatus.FAILED,
            ),
            (RuntimeError("agent server unreachable"), AutomationRunStatus.FAILED),
        ],
        ids=[
            "missed-callback",
            "failed",
            "timed-out",
            "environment-unavailable",
            "verification-failed",
        ],
    )
    async def test_the_link_survives_every_watchdog_ending(
        self,
        async_session_factory,
        automation_with_run,
        mock_settings,
        verification,
        expected_status,
    ):
        run_id = automation_with_run["run_id"]
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.conversation_id = "conv-linked-early"
            await session.commit()

        if isinstance(verification, Exception):
            mock_backend = _create_mock_backend(VerificationResult())
            mock_backend.verify_run = AsyncMock(side_effect=verification)
        else:
            mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                assert await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == expected_status
            assert run.conversation_id == "conv-linked-early"


class TestVerifyAndMarkRunFirstRunOutcome:
    """First-run outcome recording when the watchdog terminates a run."""

    @pytest.mark.asyncio
    async def test_watchdog_failure_records_watchdog_stage(
        self, async_session_factory, mock_settings
    ):
        """A stale template run failed by the watchdog records its stage."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Template Automation",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=60,
                preset_metadata={
                    "preset_type": "prompt",
                    "prompt": "p",
                    "template": {"id": "tpl", "version": "1.0.0"},
                },
            )
            session.add(automation)
            await session.commit()
            automation_id = automation.id

            now = utcnow()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                sandbox_id="test-sandbox-123",
                started_at=now - timedelta(minutes=5),
                timeout_at=now - timedelta(minutes=1),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        verification = VerificationResult(
            verified=True,
            success=False,
            exit_code=3,
            stdout="",
            stderr="boom",
        )
        mock_backend = _create_mock_backend(verification)

        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            first_run = automation.preset_metadata["first_run"]
            assert first_run["status"] == "failure"
            assert first_run["failure_stage"] == "watchdog"


class _FakeTelemetryResponse:
    def raise_for_status(self) -> None:
        return None


class _FakeTelemetryClient:
    """Stand-in for the external PostHog HTTP transport only."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    async def post(self, url: str, json: dict) -> _FakeTelemetryResponse:
        self.posts.append((url, json))
        return _FakeTelemetryResponse()


class TestVerifyAndMarkRunTelemetry:
    """Terminal watchdog failures emit bounded, categorized telemetry."""

    @pytest.mark.parametrize(
        ("exit_code", "expected_kind"),
        [(1, "execution_error"), (-1, "timeout")],
    )
    @pytest.mark.asyncio
    async def test_verified_failure_emits_categorized_telemetry(
        self, monkeypatch, mock_settings, exit_code, expected_kind
    ):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.orm import selectinload

        from openhands.automation import telemetry
        from openhands.automation.models import Base

        monkeypatch.setenv("AUTOMATION_POSTHOG_API_KEY", "ph_test")
        monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
        clear_config_cache()
        fake_client = _FakeTelemetryClient()
        monkeypatch.setattr(telemetry, "_telemetry_http_client", fake_client)

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            async with session_factory() as session:
                automation = Automation(
                    user_id=TEST_USER_ID,
                    org_id=TEST_ORG_ID,
                    name="Telemetry Automation",
                    trigger={"type": "cron", "schedule": "* * * * *"},
                    tarball_path="s3://bucket/code.tar.gz",
                    entrypoint="uv run main.py",
                    enabled=True,
                    timeout=60,
                )
                session.add(automation)
                await session.commit()
                now = utcnow()
                run = AutomationRun(
                    automation_id=automation.id,
                    status=AutomationRunStatus.RUNNING,
                    sandbox_id="test-sandbox-123",
                    started_at=now - timedelta(minutes=5),
                    timeout_at=now - timedelta(minutes=1),
                )
                session.add(run)
                await session.commit()
                run_id = run.id

            verification = VerificationResult(
                verified=True,
                success=False,
                exit_code=exit_code,
                stdout="",
                stderr="boom token=sekrit",
            )
            mock_backend = _create_mock_backend(verification)
            with patch(
                "openhands.automation.watchdog.get_backend",
                return_value=mock_backend,
            ):
                async with session_factory() as session:
                    run = (
                        (
                            await session.execute(
                                select(AutomationRun)
                                .options(selectinload(AutomationRun.automation))
                                .where(AutomationRun.id == run_id)
                            )
                        )
                        .scalars()
                        .first()
                    )
                    assert run is not None
                    result = await _verify_and_mark_run(session, run, mock_settings)
                    await session.commit()

            assert result is True
            assert len(fake_client.posts) == 1
            _, payload = fake_client.posts[0]
            assert payload["event"] == "automation_run_failed"
            assert payload["distinct_id"] == str(TEST_USER_ID)
            properties = payload["properties"]
            assert properties["failure_kind"] == expected_kind
            assert properties["failure_stage"] == "watchdog"
            assert properties["trigger_source"] == "watchdog"
            assert properties["trigger_type"] == "cron"
            assert properties["run_status"] == "FAILED"
            assert properties["deployment_mode"] == "cloud"
            assert "sekrit" not in str(properties)
        finally:
            await engine.dispose()
            clear_config_cache()


class TestVerifyAndMarkRunVerificationFailed:
    """Tests for _verify_and_mark_run when verification fails."""

    @pytest.mark.asyncio
    async def test_verification_failed_with_null_keep_alive_cleans_up(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Null keep_alive marks timed out and performs explicit cleanup."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=False,
            error="Sandbox not available",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        # Verify the run was marked as FAILED with timeout message
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.completed_at is not None
            assert "Timed out" in run.error_detail
            assert "Sandbox not available" in run.error_detail

    @pytest.mark.asyncio
    async def test_verification_failed_keep_alive_true_does_not_cleanup(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """keep_alive=true leaves cleanup to the runtime TTL reaper."""
        run_id = automation_with_run["run_id"]

        async with async_session_factory() as session:
            automation_id = automation_with_run["automation"].id
            automation = await session.get(Automation, automation_id)
            automation.keep_alive = True
            await session.commit()

        verification = VerificationResult(
            verified=False,
            error="Sandbox not available",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_not_called()

    @pytest.mark.asyncio
    async def test_verification_failed_keep_alive_false_cleans_up(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """keep_alive=false preserves explicit cleanup on verification failure."""
        run_id = automation_with_run["run_id"]

        async with async_session_factory() as session:
            automation_id = automation_with_run["automation"].id
            automation = await session.get(Automation, automation_id)
            automation.keep_alive = False
            await session.commit()

        verification = VerificationResult(
            verified=False,
            error="Sandbox not available",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

    @pytest.mark.asyncio
    async def test_transient_verification_error_leaves_run_running(self, mock_settings):
        """Transient verification errors do not fail or clean up the run."""
        verification = VerificationResult(
            verified=False,
            error=(
                "Sandbox API temporarily unavailable while checking "
                "sandbox-123: HTTP 429"
            ),
            transient=True,
        )
        run = MagicMock()
        run.id = uuid.uuid4()
        run.sandbox_id = "sandbox-123"
        run.status_detail = None
        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock(rowcount=1))

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            result = await _verify_and_mark_run(session, run, mock_settings)

        assert result is False
        session.execute.assert_awaited_once()
        stmt = session.execute.await_args.args[0]
        params = stmt.compile().params
        assert params["status_detail"]["phase"] == "verification"
        assert params["status_detail"]["transient"] is True
        assert params["status_detail"]["detail"] == verification.detail
        mock_backend.cleanup_after_verification.assert_not_called()


class TestVerifyAndMarkRunTransientKeyMint:
    """A transient failure minting the verification API key is not terminal.

    Runs the real watchdog scan and ``CloudSandboxBackend.verify_run``; only
    the key mint and the sandbox/agent-server HTTP calls are stubbed.
    """

    @pytest.fixture
    def cloud_verification(self, monkeypatch):
        mint_errors: list[Exception] = []
        mint_calls: list[uuid.UUID] = []

        async def mint(run):
            mint_calls.append(run.id)
            if mint_errors:
                raise mint_errors.pop(0)
            return "sk-user"

        async def agent_url(client, api_url, api_key, sandbox_id):
            return ("http://agent.test", "sess")

        async def bash_result(agent_url, session_key, command_id=None):
            return BashCommandResult(found=True, exit_code=0)

        monkeypatch.setattr(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run", mint
        )
        monkeypatch.setattr(
            "openhands.automation.utils.sandbox.get_sandbox_agent_url", agent_url
        )
        monkeypatch.setattr(
            "openhands.automation.utils.sandbox.get_last_bash_command_result",
            bash_result,
        )
        monkeypatch.setattr(
            "openhands.automation.backends.cloud.cleanup_sandbox", AsyncMock()
        )
        monkeypatch.setattr(
            "openhands.automation.watchdog.get_backend",
            lambda run: CloudSandboxBackend(api_url="https://api.test", run=run),
        )
        return mint_errors, mint_calls

    @staticmethod
    def _network_error() -> APIKeyError:
        error = APIKeyError("Request failed: connection reset")
        error.__cause__ = httpx.ConnectError("connection reset")
        return error

    @staticmethod
    def _forbidden() -> APIKeyError:
        request = httpx.Request("POST", "https://api.test/api/service/keys")
        error = APIKeyError("HTTP 403: not a member", status_code=403)
        error.__cause__ = httpx.HTTPStatusError(
            "forbidden", request=request, response=httpx.Response(403)
        )
        return error

    async def test_one_failed_key_mint_does_not_fail_a_finished_run(
        self,
        async_session_factory,
        automation_with_run,
        mock_settings,
        cloud_verification,
    ):
        mint_errors, mint_calls = cloud_verification
        mint_errors.append(self._network_error())
        run_id = automation_with_run["run_id"]

        marked = await mark_stale_runs(async_session_factory, mock_settings)

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.RUNNING, run.error_detail
            assert marked == 0
            assert run.status_detail["phase"] == "verification"
            assert run.status_detail["transient"] is True
            assert run.status_detail["kind"] == "transport"
            assert run.status_detail["source"] == "openhands_api"
            assert "connection reset" in run.status_detail["detail"]

        marked = await mark_stale_runs(async_session_factory, mock_settings)

        assert marked == 1
        assert len(mint_calls) == 2
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED

    @pytest.mark.parametrize("error_kind", ["forbidden", "bad_response"])
    async def test_permanent_key_mint_failure_still_fails_the_run(
        self,
        error_kind,
        async_session_factory,
        automation_with_run,
        mock_settings,
        cloud_verification,
    ):
        mint_errors, _ = cloud_verification
        mint_errors.append(
            self._forbidden()
            if error_kind == "forbidden"
            else APIKeyError("API key not found in response: []")
        )
        run_id = automation_with_run["run_id"]

        marked = await mark_stale_runs(async_session_factory, mock_settings)

        assert marked == 1
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert "verification failed" in run.error_detail
            assert run.status_detail["transient"] is False


class TestVerifyAndMarkRunStillRunning:
    """Tests for the bounded deferral when the bash command may still be running."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "verification_error",
        ["Command still running", "No bash output found"],
    )
    async def test_still_running_defers_instead_of_failing(
        self,
        async_session_factory,
        automation_with_run,
        mock_settings,
        verification_error,
    ):
        """A still-running command defers timeout_at; no FAILED, no cleanup."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=False,
            error=verification_error,
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is False
        mock_backend.cleanup_after_verification.assert_not_called()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.RUNNING
            assert run.completed_at is None
            # Deadline pushed up to one watchdog interval into the future.
            deferred_for = (run.timeout_at - utcnow()).total_seconds()
            assert 0 < deferred_for <= mock_settings.watchdog_interval_seconds

    @pytest.mark.parametrize(
        ("stored_timeout", "legacy_budget"), [(None, 600), (3600, 1800)]
    )
    async def test_unstamped_run_keeps_watchdog_grace_after_policy_refresh(
        self,
        async_session_factory,
        automation_with_run,
        monkeypatch,
        stored_timeout,
        legacy_budget,
    ):
        config = get_config()
        monkeypatch.setattr(config.service, "service_key", "synthetic-key")
        monkeypatch.setattr(config.sandbox, "default_run_duration", 600)
        monkeypatch.setattr(config.sandbox, "max_run_duration", 1800)
        monkeypatch.setattr(
            runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
        )

        started_at = utcnow()
        original_deadline = started_at + timedelta(
            seconds=legacy_budget + config.sandbox.run_timeout_margin
        )
        hard_deadline = started_at + timedelta(
            seconds=legacy_budget
            + config.sandbox.sandbox_ready_timeout
            + config.sandbox.run_timeout_hard_grace
        )
        run_id = automation_with_run["run_id"]
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            automation = await session.get(Automation, run.automation_id)
            automation.timeout = stored_timeout
            run.started_at = started_at
            run.timeout_at = original_deadline
            run.run_metadata = None
            await session.commit()

        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"max_run_duration": 60})
        )
        async with httpx.AsyncClient(transport=transport) as client:
            await runtime_policy.refresh_policy(client, config.service)
        assert resolve_automation_timeout_seconds(stored_timeout) == 60

        backend = _create_mock_backend(
            VerificationResult(verified=False, error="Command still running")
        )
        with patch("openhands.automation.watchdog.get_backend", return_value=backend):
            with patch(
                "openhands.automation.watchdog.utcnow",
                return_value=original_deadline + timedelta(seconds=300),
            ):
                assert await mark_stale_runs(async_session_factory, config.service) == 0
            backend.cleanup_after_verification.assert_not_awaited()
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                assert run.status == AutomationRunStatus.RUNNING

            with patch(
                "openhands.automation.watchdog.utcnow",
                return_value=hard_deadline + timedelta(seconds=1),
            ):
                assert await mark_stale_runs(async_session_factory, config.service) == 1
            backend.cleanup_after_verification.assert_awaited_once()
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                assert run.status == AutomationRunStatus.FAILED

    @pytest.mark.asyncio
    async def test_still_running_past_hard_cap_marks_timed_out(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """Exhausting the hard grace makes still-running a terminal timeout."""
        run_id = automation_with_run["run_id"]

        # Push the run's start far beyond ready-timeout + budget + hard grace.
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.started_at = utcnow() - timedelta(hours=2)
            await session.commit()

        verification = VerificationResult(
            verified=False,
            error="Command still running",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_called_once()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.completed_at is not None
            assert "Timed out" in run.error_detail
            assert "Command still running" in run.error_detail

    @pytest.mark.asyncio
    async def test_still_running_concurrent_callback_wins(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """A callback that lands mid-scan is preserved; the deferral is a no-op."""
        run_id = automation_with_run["run_id"]

        verification = VerificationResult(
            verified=False,
            error="Command still running",
        )

        mock_backend = _create_mock_backend(verification)
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                stale_timeout_at = run.timeout_at
                # Callback commits COMPLETED after the watchdog loaded the row.
                async with async_session_factory() as other_session:
                    other_run = await other_session.get(AutomationRun, run_id)
                    other_run.status = AutomationRunStatus.COMPLETED
                    await other_session.commit()
                result = await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        assert result is False

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED
            assert run.timeout_at == stale_timeout_at


def _make_event(age: timedelta, index: int = 0) -> IntegrationEvent:
    """An accepted event received `age` ago."""
    return IntegrationEvent(
        org_id=TEST_ORG_ID,
        source="github",
        provider_event_id=f"delivery-{index}",
        event_key="push",
        payload={"ref": "refs/heads/main"},
        received_at=utcnow() - age,
    )


class TestPruneIntegrationEvents:
    """Pruning keeps `integration_events` bounded without a loop of its own."""

    @pytest.mark.asyncio
    async def test_prunes_only_past_the_retention_window(self, async_session_factory):
        """Old rows go; anything inside the window stays deduplicable."""
        settings = Settings(integration_event_retention_days=14)

        async with async_session_factory() as session:
            session.add(_make_event(timedelta(days=15), index=1))
            session.add(_make_event(timedelta(days=13), index=2))
            await session.commit()

        assert await prune_integration_events(async_session_factory, settings) == 1

        async with async_session_factory() as session:
            surviving = (
                (await session.execute(select(IntegrationEvent.provider_event_id)))
                .scalars()
                .all()
            )
        assert list(surviving) == ["delivery-2"]

    @pytest.mark.asyncio
    async def test_is_a_no_op_when_nothing_has_expired(self, async_session_factory):
        """The common case costs one DELETE that matches nothing."""
        settings = Settings(integration_event_retention_days=14)

        async with async_session_factory() as session:
            session.add(_make_event(timedelta(hours=1)))
            await session.commit()

        assert await prune_integration_events(async_session_factory, settings) == 0

    @pytest.mark.asyncio
    async def test_deletes_at_most_one_batch_per_scan(
        self, async_session_factory, monkeypatch
    ):
        """A backlog drains over several scans rather than one long DELETE."""
        monkeypatch.setattr("openhands.automation.watchdog.PRUNE_BATCH_SIZE", 2)
        settings = Settings(integration_event_retention_days=1)

        async with async_session_factory() as session:
            for index in range(3):
                session.add(_make_event(timedelta(days=2), index=index))
            await session.commit()

        assert await prune_integration_events(async_session_factory, settings) == 2
        assert await prune_integration_events(async_session_factory, settings) == 1
        assert await prune_integration_events(async_session_factory, settings) == 0

    @pytest.mark.asyncio
    # A row held in share mode blocks the DELETE too, so the prune must skip it.
    @pytest.mark.parametrize(
        "other_lock", [{}, {"read": True}], ids=["for_update", "for_share"]
    )
    async def test_skips_rows_another_prune_holds(
        self, async_session_factory, other_lock
    ):
        """A prune skips rows another prune holds instead of waiting on them."""
        settings = Settings(integration_event_retention_days=1)

        async with async_session_factory() as session:
            session.add(_make_event(timedelta(days=2), index=1))
            session.add(_make_event(timedelta(days=2), index=2))
            await session.commit()

        async with async_session_factory() as other_prune:
            locked_id = (
                await other_prune.execute(
                    select(IntegrationEvent.id)
                    .where(IntegrationEvent.provider_event_id == "delivery-1")
                    .with_for_update(**other_lock)
                )
            ).scalar_one()

            pruned = await asyncio.wait_for(
                prune_integration_events(async_session_factory, settings), timeout=5
            )
            await other_prune.rollback()

        assert pruned == 1
        async with async_session_factory() as session:
            surviving = (await session.execute(select(IntegrationEvent.id))).scalars()
            assert list(surviving) == [locked_id]

    def test_batch_size_is_bounded(self):
        """An unbounded default is the bug this guards."""
        assert 0 < PRUNE_BATCH_SIZE <= 10_000


class TestDeferredSandboxCleanup:
    """With a cleanup delay the watchdog pauses now and deletes later."""

    @pytest.mark.asyncio
    async def test_verified_exit_pauses_and_books_deletion_instead_of_deleting(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """A verified terminal exit stamps the due time and pauses the sandbox."""
        run_id = automation_with_run["run_id"]
        settings = mock_settings.model_copy(
            update={"sandbox_cleanup_delay_seconds": 600}
        )
        verification = VerificationResult(
            verified=True, success=True, exit_code=0, stdout="ok", stderr=""
        )

        mock_backend = _create_mock_backend(verification)
        with (
            patch(
                "openhands.automation.watchdog.get_backend", return_value=mock_backend
            ),
            patch(
                "openhands.automation.watchdog.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_not_called()
        mock_pause.assert_awaited_once_with(
            api_url=settings.openhands_api_base_url,
            api_key="test-api-key",
            sandbox_id="test-sandbox-123",
            run_id=str(run_id),
        )

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED
            assert run.completed_at is not None
            assert run.sandbox_cleanup_due_at is not None
            delay = run.sandbox_cleanup_due_at - run.completed_at
            assert abs(delay - timedelta(seconds=600)) < timedelta(seconds=5)

    @pytest.mark.asyncio
    async def test_failed_verification_pauses_and_books_deletion_instead_of_deleting(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """A timed-out run is booked for deletion too, not deleted on the spot."""
        run_id = automation_with_run["run_id"]
        settings = mock_settings.model_copy(
            update={"sandbox_cleanup_delay_seconds": 600}
        )
        verification = VerificationResult(verified=False, error="Sandbox not available")

        mock_backend = _create_mock_backend(verification)
        with (
            patch(
                "openhands.automation.watchdog.get_backend", return_value=mock_backend
            ),
            patch(
                "openhands.automation.watchdog.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                result = await _verify_and_mark_run(session, run, settings)
                await session.commit()

        assert result is True
        mock_backend.cleanup_after_verification.assert_not_called()
        mock_pause.assert_awaited_once()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED
            assert run.sandbox_cleanup_due_at is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "verification",
        [
            VerificationResult(
                verified=True, success=True, exit_code=0, stdout="ok", stderr=""
            ),
            VerificationResult(verified=False, error="Sandbox not available"),
        ],
        ids=["verified-exit", "timed-out"],
    )
    async def test_a_shared_sandbox_is_neither_paused_nor_booked_for_deletion(
        self, async_session_factory, automation_with_run, mock_settings, verification
    ):
        """Other conversations use it: the backend stops the run's work instead."""
        run_id = automation_with_run["run_id"]
        settings = mock_settings.model_copy(
            update={"sandbox_cleanup_delay_seconds": 600}
        )
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.sandbox_shared = True
            await session.commit()

        mock_backend = _create_mock_backend(verification)
        with (
            patch(
                "openhands.automation.watchdog.get_backend", return_value=mock_backend
            ),
            patch(
                "openhands.automation.watchdog.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                await _verify_and_mark_run(session, run, settings)
                await session.commit()

        mock_pause.assert_not_awaited()
        mock_backend.cleanup_after_verification.assert_awaited_once_with(str(run_id))
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.sandbox_cleanup_due_at is None

    @pytest.mark.asyncio
    async def test_sweep_deletes_only_due_sandboxes_and_clears_their_stamp(
        self, async_session_factory, automation_with_run
    ):
        """A due row is deleted and released; a future row waits for its turn."""
        automation = automation_with_run["automation"]
        due_id = automation_with_run["run_id"]
        now = utcnow()
        async with async_session_factory() as session:
            due = await session.get(AutomationRun, due_id)
            due.status = AutomationRunStatus.COMPLETED
            due.sandbox_cleanup_due_at = now - timedelta(seconds=1)
            later = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.COMPLETED,
                sandbox_id="sandbox-later",
                sandbox_cleanup_due_at=now + timedelta(hours=1),
            )
            session.add(later)
            await session.commit()
            later_id = later.id

        mock_backend = MagicMock()
        mock_backend.cleanup_after_verification = AsyncMock()
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ) as mock_get_backend:
            assert await cleanup_due_sandboxes(async_session_factory) == 1

        assert mock_get_backend.call_args_list[0].args[0].id == due_id
        mock_backend.cleanup_after_verification.assert_awaited_once_with(str(due_id))

        async with async_session_factory() as session:
            due = await session.get(AutomationRun, due_id)
            later = await session.get(AutomationRun, later_id)
            assert due.sandbox_cleanup_due_at is None
            assert later.sandbox_cleanup_due_at is not None

    @pytest.mark.asyncio
    async def test_sweep_clears_the_stamp_even_when_deletion_fails(
        self, async_session_factory, automation_with_run
    ):
        """Best-effort like the immediate path: one attempt, then the TTL reaper."""
        run_id = automation_with_run["run_id"]
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.status = AutomationRunStatus.COMPLETED
            run.sandbox_cleanup_due_at = utcnow() - timedelta(seconds=1)
            await session.commit()

        mock_backend = MagicMock()
        mock_backend.cleanup_after_verification = AsyncMock(
            side_effect=RuntimeError("could not mint API key")
        )
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            assert await cleanup_due_sandboxes(async_session_factory) == 1

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.sandbox_cleanup_due_at is None


class TestSubjectOwningRunsKeepTheirSandbox:
    """A `continue_conversation` run's sandbox holds the live conversation.

    Creation forces `keep_alive` on such an automation, so the hold is the
    ordinary keep_alive one. The watchdog is the other way a run reaches a
    terminal state -- a lost completion callback is the ordinary reason -- and
    deleting the sandbox there loses the thread just as thoroughly.
    """

    def test_the_helper_holds_a_kept_sandbox(self):
        run = MagicMock(spec=AutomationRun)
        run.sandbox_id = "sbx-1"
        run.subject_key = "T06P212QSEA/C123/1755000000.000100"
        assert (
            _should_cleanup_after_terminal(
                run, keep_alive=True, backend=_cloud_backend()
            )
            is False
        )

    def test_an_ordinary_run_is_still_cleaned_up(self):
        run = MagicMock(spec=AutomationRun)
        run.sandbox_id = "sbx-1"
        run.subject_key = None
        assert (
            _should_cleanup_after_terminal(
                run, keep_alive=False, backend=_cloud_backend()
            )
            is True
        )

    @pytest.mark.asyncio
    async def test_watchdog_does_not_delete_the_conversations_sandbox(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        """The whole feature depends on that sandbox outliving the run."""
        run_id = automation_with_run["run_id"]
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.subject_key = "T06P212QSEA/C123/1755000000.000100"
            automation = await session.get(Automation, run.automation_id)
            automation.keep_alive = True
            await session.commit()

        mock_backend = _create_mock_backend(
            VerificationResult(
                verified=True, success=True, exit_code=0, stdout="ok", stderr=""
            )
        )
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                await _verify_and_mark_run(session, run, mock_settings)
                await session.commit()

        mock_backend.cleanup_after_verification.assert_not_called()

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.COMPLETED
            # The key stays on the row: it is the record of what this run was
            # about, and nothing has released it.
            assert run.subject_key == "T06P212QSEA/C123/1755000000.000100"
            assert run.subject_released_at is None


class TestLocalRunsReachTerminalCleanup:
    """#422: a local run has no sandbox id, so the sandbox test excluded it."""

    def test_a_local_run_without_a_sandbox_is_cleaned_up(self):
        assert (
            _should_cleanup_after_terminal(
                _sandboxless_run(), keep_alive=None, backend=_local_backend()
            )
            is True
        )

    def test_keep_alive_still_holds_a_local_workspace(self):
        assert (
            _should_cleanup_after_terminal(
                _sandboxless_run(), keep_alive=True, backend=_local_backend()
            )
            is False
        )

    @staticmethod
    async def _run_local(async_session_factory, run_id, settings, verification):
        backend = _create_mock_backend(verification)
        backend.is_local_mode = True
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            run.sandbox_id = None
            run.started_at = utcnow() - timedelta(hours=2)
            await session.commit()
        with patch("openhands.automation.watchdog.get_backend", return_value=backend):
            async with async_session_factory() as session:
                run = await session.get(AutomationRun, run_id)
                await _verify_and_mark_run(session, run, settings)
                await session.commit()
        return backend

    @pytest.mark.asyncio
    async def test_still_running_local_workspace_is_left_alone(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        run_id = automation_with_run["run_id"]
        backend = await self._run_local(
            async_session_factory,
            run_id,
            mock_settings,
            VerificationResult(verified=False, error="Command still running"),
        )

        backend.cleanup_after_verification.assert_not_called()
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.FAILED

    @pytest.mark.asyncio
    async def test_unverifiable_local_run_is_still_cleaned_up(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        backend = await self._run_local(
            async_session_factory,
            automation_with_run["run_id"],
            mock_settings,
            VerificationResult(verified=False, error="Sandbox not found"),
        )

        backend.cleanup_after_verification.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_delay_does_not_strand_a_local_workspace(
        self, async_session_factory, automation_with_run, mock_settings
    ):
        backend = await self._run_local(
            async_session_factory,
            automation_with_run["run_id"],
            mock_settings.model_copy(update={"sandbox_cleanup_delay_seconds": 600}),
            VerificationResult(
                verified=True, success=True, exit_code=0, stdout="ok", stderr=""
            ),
        )

        backend.cleanup_after_verification.assert_called_once()

    def test_a_cloud_run_without_a_sandbox_is_unchanged(self):
        assert (
            _should_cleanup_after_terminal(
                _sandboxless_run(), keep_alive=None, backend=_cloud_backend()
            )
            is False
        )


@pytest.mark.asyncio
class TestMarkStaleRunsAutoDisable:
    """The watchdog must re-check auto-disable after it authors a failure.

    Automations that only ever time out never reach the callback or dispatcher
    paths, so this wiring is the only thing that pauses them.
    """

    async def test_watchdog_timeout_disables_a_chronically_failing_automation(
        self, async_session_factory, mock_settings, monkeypatch
    ):
        monkeypatch.setenv("AUTOMATION_CONSECUTIVE_FAILURE_DISABLE_THRESHOLD", "10")
        monkeypatch.setenv("AUTOMATION_CONSECUTIVE_FAILURE_DISABLE_WINDOW_HOURS", "24")
        clear_config_cache()

        now = utcnow()
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Only ever times out",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=60,
            )
            session.add(automation)
            await session.flush()
            automation_id = automation.id

            for i in range(9):
                session.add(
                    AutomationRun(
                        automation_id=automation_id,
                        status=AutomationRunStatus.FAILED,
                        created_at=now - timedelta(hours=i + 1),
                        completed_at=now - timedelta(hours=i + 1),
                    )
                )
            # The 10th run is stale and RUNNING; the watchdog marks it FAILED.
            session.add(
                AutomationRun(
                    automation_id=automation_id,
                    status=AutomationRunStatus.RUNNING,
                    sandbox_id="sb-timeout",
                    started_at=now - timedelta(minutes=5),
                    timeout_at=now - timedelta(minutes=1),
                )
            )
            await session.commit()

        mock_backend = _create_mock_backend(
            VerificationResult(verified=False, error="Sandbox not available")
        )
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            marked = await mark_stale_runs(async_session_factory, mock_settings)

        assert marked == 1
        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation is not None
            assert automation.enabled is False
            assert automation.disabled_detail is not None
            assert automation.disabled_detail["rule"] == "consecutive_failures"

        clear_config_cache()

    async def test_watchdog_leaves_a_healthy_automation_enabled(
        self, async_session_factory, mock_settings, monkeypatch, automation_with_run
    ):
        """One timeout is not grounds to pause; the rule needs the streak."""
        monkeypatch.setenv("AUTOMATION_CONSECUTIVE_FAILURE_DISABLE_THRESHOLD", "10")
        clear_config_cache()

        automation_id = automation_with_run["automation"].id
        mock_backend = _create_mock_backend(
            VerificationResult(verified=False, error="Sandbox not available")
        )
        with patch(
            "openhands.automation.watchdog.get_backend", return_value=mock_backend
        ):
            marked = await mark_stale_runs(async_session_factory, mock_settings)

        assert marked == 1
        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation is not None
            assert automation.enabled is True

        clear_config_cache()


@pytest.mark.asyncio
async def test_watchdog_runs_local_workspace_purge_in_same_cycle(monkeypatch):
    """The watchdog owns workspace purge instead of starting another loop."""
    shutdown_event = asyncio.Event()
    calls = []

    async def mark_stale(*_args):
        calls.append("stale")
        return 0

    async def prune_events(*_args):
        calls.append("events")
        return 0

    async def purge_workspaces(*_args, **kwargs):
        calls.append("workspaces")
        assert kwargs["deferred_last_cycle"] == set()
        shutdown_event.set()
        return None

    monkeypatch.setattr("openhands.automation.watchdog.mark_stale_runs", mark_stale)
    monkeypatch.setattr(
        "openhands.automation.watchdog.prune_integration_events", prune_events
    )
    monkeypatch.setattr(
        "openhands.automation.watchdog.purge_terminal_workspaces", purge_workspaces
    )

    settings = Settings(
        agent_server_url="http://localhost:3000",
        watchdog_interval_seconds=60,
        workspace_retention_seconds=3600,
        workspace_base="/workspace",
    )
    await watchdog_loop(AsyncMock(), settings, shutdown_event)

    assert calls == ["stale", "events", "workspaces"]


@pytest.mark.asyncio
async def test_watchdog_sweeps_deferred_sandboxes_in_cloud_mode(monkeypatch):
    """Cloud mode adds the sandbox sweep to the same janitor cycle."""
    shutdown_event = asyncio.Event()
    calls = []

    async def mark_stale(*_args):
        calls.append("stale")
        return 0

    async def prune_events(*_args):
        calls.append("events")
        return 0

    async def cleanup_sandboxes(*_args):
        calls.append("sandboxes")
        shutdown_event.set()
        return 0

    monkeypatch.setattr("openhands.automation.watchdog.mark_stale_runs", mark_stale)
    monkeypatch.setattr(
        "openhands.automation.watchdog.prune_integration_events", prune_events
    )
    monkeypatch.setattr(
        "openhands.automation.watchdog.cleanup_due_sandboxes", cleanup_sandboxes
    )

    settings = Settings(agent_server_url="", watchdog_interval_seconds=60)
    await watchdog_loop(AsyncMock(), settings, shutdown_event)

    assert calls == ["stale", "events", "sandboxes"]


@pytest.mark.asyncio
async def test_watchdog_forwards_shutdown_event_to_workspace_purge(monkeypatch):
    """Without this the purge's own shutdown checks can never fire."""
    shutdown_event = asyncio.Event()
    seen = []

    async def mark_stale(*_args):
        return 0

    async def prune_events(*_args):
        return 0

    async def purge_workspaces(*_args, **kwargs):
        seen.append(kwargs.get("shutdown_event"))
        shutdown_event.set()
        return None

    monkeypatch.setattr("openhands.automation.watchdog.mark_stale_runs", mark_stale)
    monkeypatch.setattr(
        "openhands.automation.watchdog.prune_integration_events", prune_events
    )
    monkeypatch.setattr(
        "openhands.automation.watchdog.purge_terminal_workspaces", purge_workspaces
    )

    settings = Settings(
        agent_server_url="http://localhost:3000",
        watchdog_interval_seconds=60,
        workspace_retention_seconds=3600,
        workspace_base="/workspace",
    )
    await watchdog_loop(AsyncMock(), settings, shutdown_event)

    assert seen == [shutdown_event]


@pytest.mark.asyncio
async def test_watchdog_carries_workspace_deferred_state_between_cycles(monkeypatch):
    """Workspace ordering state survives from one janitor cycle to the next."""
    shutdown_event = asyncio.Event()
    deferred_id = uuid.uuid4()
    seen_states = []

    async def mark_stale(*_args):
        return 0

    async def prune_events(*_args):
        return 0

    async def purge_workspaces(*_args, **kwargs):
        deferred_last_cycle = kwargs["deferred_last_cycle"]
        seen_states.append(set(deferred_last_cycle))
        if len(seen_states) == 1:
            deferred_last_cycle.add(deferred_id)
        else:
            shutdown_event.set()
        return None

    monkeypatch.setattr("openhands.automation.watchdog.mark_stale_runs", mark_stale)
    monkeypatch.setattr(
        "openhands.automation.watchdog.prune_integration_events", prune_events
    )
    monkeypatch.setattr(
        "openhands.automation.watchdog.purge_terminal_workspaces", purge_workspaces
    )

    settings = Settings(
        agent_server_url="http://localhost:3000",
        watchdog_interval_seconds=1,
        workspace_retention_seconds=3600,
        workspace_base="/workspace",
    )
    await watchdog_loop(AsyncMock(), settings, shutdown_event)

    assert seen_states == [set(), {deferred_id}]
