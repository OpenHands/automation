"""Tests for the dispatcher module.

The dispatcher polls for PENDING automation runs and marks them as RUNNING.
"""

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.dml import Update

from openhands.automation import runtime_policy
from openhands.automation.backends import CloudSandboxBackend
from openhands.automation.config import clear_config_cache, get_config
from openhands.automation.conversations import COALESCED_TURNS_KEY
from openhands.automation.dispatcher import (
    _build_event_payload,
    _execute_run,
    _execute_run_safe,
    _fetch_plugins_on_agent_server,
    _lock_dispatch_admission,
    _validate_plugin_run_agent_profile,
    dispatch_pending_runs,
    dispatcher_loop,
)
from openhands.automation.exceptions import (
    ConcurrencyLimitReachedError,
    DailySandboxLimitReachedError,
    LicenseLimitReachedError,
    SandboxProvisioningError,
)
from openhands.automation.models import (
    Automation,
    AutomationChangeEvent,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
    AutomationState,
    Factory,
)
from openhands.automation.subjects import conversation_id_for
from openhands.automation.utils import utcnow
from openhands.automation.utils.run import (
    DeferredRunRequeueError,
    count_running_runs,
    expire_aged_deferred_runs,
    mark_run_status,
    mark_run_terminal,
    requeue_deferred_run,
    update_run_current_phase,
    update_run_timeout_at,
)
from openhands.automation.utils.tarball_validation import is_http_url
from openhands.automation.utils.time import ensure_utc
from openhands.automation.watchdog import _defer_still_running


# Test UUIDs
TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")


@pytest.fixture
def mock_client():
    """Mock httpx.AsyncClient for tests."""
    return MagicMock()


@pytest.mark.asyncio
async def test_fetch_plugins_on_agent_server_posts_pinned_sources():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "path": "/tmp/plugin-cache/abc123",
                "resolved_ref": "abc123",
                "source": "github:org/plugin",
                "repo_path": None,
                "manifest": {"name": "plugin"},
                "skills": [],
                "commands": ["run"],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetched = await _fetch_plugins_on_agent_server(
            client=client,
            agent_url="http://agent-server",
            session_key="session-key",
            plugin_fetches=[
                {
                    "source": "github:org/plugin",
                    "ref": "abc123",
                    "repo_path": None,
                    "resolved_ref": "ignored-runtime-only-field",
                }
            ],
        )

    assert fetched[0]["path"] == "/tmp/plugin-cache/abc123"
    assert requests[0].url == "http://agent-server/api/plugins/fetch"
    assert requests[0].headers["x-session-api-key"] == "session-key"
    assert json.loads(requests[0].content) == {
        "source": "github:org/plugin",
        "ref": "abc123",
        "repo_path": None,
    }


@pytest.mark.asyncio
async def test_dispatch_plugin_profile_validation_rejects_drift(monkeypatch):
    from openhands.automation.config import clear_config_cache
    from openhands.automation.plugin_specs import PluginSpecError

    profile_id = uuid.UUID("0a1b2c3d-0000-4000-8000-000000000011")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/agent-profiles":
            return httpx.Response(
                200,
                json={"profiles": [{"id": str(profile_id), "name": "plugin-agent"}]},
            )
        if request.url.path == "/api/agent-profiles/plugin-agent":
            return httpx.Response(
                200,
                json={
                    "profile": {
                        "id": str(profile_id),
                        "name": "plugin-agent",
                        "llm_profile_ref": "default",
                        "tools": [
                            {"name": "terminal", "params": {}},
                            {"name": "file_editor", "params": {}},
                        ],
                    }
                },
            )
        return httpx.Response(404)

    monkeypatch.setenv("AUTOMATION_OPENHANDS_API_BASE_URL", "http://openhands-api")
    clear_config_cache()
    automation = SimpleNamespace(
        agent_profile_id=profile_id,
        org_id=TEST_ORG_ID,
    )
    backend = SimpleNamespace(
        is_local_mode=False,
        get_api_key=AsyncMock(return_value="run-api-key"),
    )
    resolved_runtime = {
        "manifest": {
            "runtime": {
                "agent_profile": {
                    "required": True,
                    "allowed_tools": ["terminal"],
                }
            }
        }
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(PluginSpecError, match="file_editor"):
            await _validate_plugin_run_agent_profile(
                client=client,
                backend=backend,
                automation=cast(Automation, automation),
                resolved_runtime=resolved_runtime,
            )

    clear_config_cache()
    assert requests[0].headers["authorization"] == "Bearer run-api-key"
    assert requests[0].headers["x-org-id"] == str(TEST_ORG_ID)


@pytest.mark.asyncio
async def test_plugin_profile_validation_preserves_transient_api_failures(monkeypatch):
    from openhands.automation.config import clear_config_cache

    profile_id = uuid.UUID("0a1b2c3d-0000-4000-8000-000000000011")

    def fail_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setenv("AUTOMATION_OPENHANDS_API_BASE_URL", "http://openhands-api")
    clear_config_cache()
    automation = SimpleNamespace(agent_profile_id=profile_id, org_id=TEST_ORG_ID)
    backend = SimpleNamespace(
        is_local_mode=False,
        get_api_key=AsyncMock(return_value="run-api-key"),
    )
    resolved_runtime = {"manifest": {"runtime": {"agent_profile": {"required": True}}}}

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_connect)) as client:
        with pytest.raises(HTTPException) as exc_info:
            await _validate_plugin_run_agent_profile(
                client=client,
                backend=backend,
                automation=cast(Automation, automation),
                resolved_runtime=resolved_runtime,
            )

    clear_config_cache()
    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_fetch_plugins_on_agent_server_surfaces_structured_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": {"code": "missing_secret", "message": "Missing secret"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Exception, match="missing_secret"):
            await _fetch_plugins_on_agent_server(
                client=client,
                agent_url="http://agent-server",
                session_key="session-key",
                plugin_fetches=[{"source": "github:org/plugin"}],
            )


@pytest.mark.asyncio
async def test_fetch_plugins_on_agent_server_preserves_retryable_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "agent server unavailable"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await _fetch_plugins_on_agent_server(
                client=client,
                agent_url="http://agent-server",
                session_key="session-key",
                plugin_fetches=[{"source": "github:org/plugin"}],
            )

    assert exc_info.value.response.status_code == 503


@pytest.mark.asyncio
async def test_execute_run_safe_resumes_triggering_event_trace():
    automation_id = uuid.uuid4()
    parent_context = "serialized-event-context"
    run = SimpleNamespace(
        id=uuid.uuid4(),
        automation_id=automation_id,
        status=AutomationRunStatus.RUNNING,
        trigger_source="event",
        trigger_event_id=uuid.uuid4(),
        observability_parent_span_context=parent_context,
        conversation_id=None,
        sandbox_id=None,
        bash_command_id=None,
        automation=SimpleNamespace(
            id=automation_id,
            name="Event Automation",
            org_id=TEST_ORG_ID,
            user_id=TEST_USER_ID,
            trigger={"type": "event", "source": "local-test", "on": "ping.created"},
        ),
    )

    with (
        patch("openhands.automation.dispatcher.span") as mock_span,
        patch("openhands.automation.dispatcher._execute_run", new_callable=AsyncMock),
    ):
        mock_span.return_value = contextlib.nullcontext(None)
        await _execute_run_safe(
            run,  # type: ignore[arg-type]
            MagicMock(),
            MagicMock(),
            MagicMock(),
        )

    mock_span.assert_called_once()
    assert mock_span.call_args.args[0] == "automation.run.dispatch"
    assert mock_span.call_args.kwargs["parent_span_context"] == parent_context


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


@pytest.mark.asyncio
async def test_execute_run_safe_emits_categorized_failure_telemetry(
    async_session_factory, mock_settings, mock_client, monkeypatch
):
    """A last-resort dispatcher failure still emits a terminal failed event."""
    from openhands.automation import telemetry
    from openhands.automation.config import clear_config_cache

    monkeypatch.setenv("AUTOMATION_POSTHOG_API_KEY", "ph_test")
    monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
    clear_config_cache()
    fake_client = _FakeTelemetryClient()
    monkeypatch.setattr(telemetry, "_telemetry_http_client", fake_client)
    try:
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Dispatcher Telemetry Automation",
                trigger={"type": "cron", "schedule": "* * * * *"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=60,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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

        with patch(
            "openhands.automation.dispatcher._execute_run",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom token=sekrit"),
        ):
            await _execute_run_safe(
                run, mock_settings, async_session_factory, mock_client
            )

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED

        assert len(fake_client.posts) == 1
        _, payload = fake_client.posts[0]
        assert payload["event"] == "automation_run_failed"
        assert payload["distinct_id"] == str(TEST_USER_ID)
        properties = payload["properties"]
        assert properties["failure_kind"] == "dispatch_error"
        assert properties["failure_stage"] == "dispatch"
        assert properties["trigger_source"] == "dispatcher"
        assert properties["run_status"] == "FAILED"
        assert "sekrit" not in str(properties)
    finally:
        clear_config_cache()


class TestIsHttpUrl:
    """Tests for is_http_url helper function."""

    def test_https_url_is_http(self):
        """HTTPS URLs are HTTP URLs (downloadable with curl in sandbox)."""
        assert is_http_url("https://example.com/file.tar.gz") is True
        github_url = "https://github.com/user/repo/archive/main.tar.gz"
        assert is_http_url(github_url) is True

    def test_http_url_is_http(self):
        """HTTP URLs are HTTP URLs (downloadable with curl in sandbox)."""
        assert is_http_url("http://example.com/file.tar.gz") is True

    def test_internal_url_is_not_http(self):
        """Internal URLs (oh-internal://) are not HTTP URLs."""
        internal_url = "oh-internal://uploads/12345678-1234-5678-1234-567812345678"
        assert is_http_url(internal_url) is False

    def test_s3_url_is_not_http(self):
        """S3 URLs are not HTTP URLs (need special handling, not curl)."""
        assert is_http_url("s3://bucket/key.tar.gz") is False

    def test_gs_url_is_not_http(self):
        """GCS URLs are not HTTP URLs (need special handling, not curl)."""
        assert is_http_url("gs://bucket/key.tar.gz") is False


async def test_download_internal_tarball_ignores_other_org_upload(
    async_session_factory,
):
    """An upload outside the automation's org is treated as missing."""
    from openhands.automation.dispatcher import _download_internal_tarball
    from openhands.automation.exceptions import TarballNotFoundError
    from openhands.automation.models import TarballUpload, UploadStatus

    upload_id = uuid.uuid4()
    async with async_session_factory() as session:
        session.add(
            TarballUpload(
                id=upload_id,
                user_id=TEST_USER_ID,
                org_id=uuid.uuid4(),
                name="other-org-upload",
                status=UploadStatus.COMPLETED,
                storage_path=f"uploads/other/{upload_id}.tar",
            )
        )
        await session.commit()
    store = MagicMock()
    store.read.return_value = b"other org tarball"

    with patch("openhands.automation.storage.get_file_store", return_value=store):
        async with async_session_factory() as session:
            with pytest.raises(TarballNotFoundError):
                await _download_internal_tarball(upload_id, TEST_ORG_ID, session)

    store.read.assert_not_called()


class TestMarkRunStatus:
    """Tests for mark_run_status function."""

    async def test_marks_run_as_running(self, async_session_factory):
        """Run status is changed to RUNNING."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

            await mark_run_status(session, run, AutomationRunStatus.RUNNING)
            await session.commit()

        # Verify status changed
        async with async_session_factory() as session:
            result = await session.execute(
                select(AutomationRun).where(AutomationRun.id == run_id)
            )
            updated = result.scalars().first()
            assert updated.status == AutomationRunStatus.RUNNING
            assert updated.started_at is not None

    async def test_sets_started_at_timestamp(self, async_session_factory):
        """started_at is set to current time when transitioning to RUNNING."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()

            before = utcnow()
            await mark_run_status(session, run, AutomationRunStatus.RUNNING)
            await session.commit()
            after = utcnow()

            assert run.started_at is not None
            # started_at should be between before and after
            assert before <= run.started_at <= after

    async def test_sets_completed_at_on_completed(self, async_session_factory):
        """completed_at is set when transitioning to COMPLETED."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

            before = utcnow()
            await mark_run_status(session, run, AutomationRunStatus.COMPLETED)
            await session.commit()
            after = utcnow()

        async with async_session_factory() as session:
            result = await session.execute(
                select(AutomationRun).where(AutomationRun.id == run_id)
            )
            updated = result.scalars().first()
            assert updated.status == AutomationRunStatus.COMPLETED
            assert updated.completed_at is not None
            assert before <= updated.completed_at <= after

    async def test_sets_completed_at_on_failed(self, async_session_factory):
        """completed_at is set when transitioning to FAILED."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

            before = utcnow()
            await mark_run_status(session, run, AutomationRunStatus.FAILED)
            await session.commit()
            after = utcnow()

        async with async_session_factory() as session:
            result = await session.execute(
                select(AutomationRun).where(AutomationRun.id == run_id)
            )
            updated = result.scalars().first()
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.completed_at is not None
            assert before <= updated.completed_at <= after


class TestUpdateRunTimeoutAt:
    """Tests for the RUNNING-guarded watchdog-deadline reset."""

    async def test_does_not_resurrect_terminal_run_deadline(
        self, async_session_factory
    ):
        """A run that reached a terminal state keeps its original deadline."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            original_timeout_at = utcnow() + timedelta(minutes=5)
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.COMPLETED,
                started_at=utcnow(),
                completed_at=utcnow(),
                timeout_at=original_timeout_at,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        await update_run_timeout_at(
            async_session_factory, run_id, utcnow() + timedelta(hours=1)
        )

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.timeout_at == original_timeout_at


class TestUpdateRunCurrentPhase:
    """Tests for the best-effort live phase write."""

    async def test_database_failure_is_logged_not_raised(self, caplog):
        """A failing session is logged and swallowed — phases are cosmetic."""
        session_factory = MagicMock(side_effect=RuntimeError("db down"))

        with caplog.at_level(logging.ERROR, logger="openhands.automation.utils.run"):
            await update_run_current_phase(session_factory, uuid.uuid4(), "Cloning")

        assert any(
            "Failed to update current_phase" in record.message
            for record in caplog.records
        )


class TestMarkRunTerminalFirstRunOutcome:
    """First-run outcome recording when the dispatcher terminates a run."""

    async def _seed_template_run(self, async_session_factory):
        """A RUNNING run on an automation created from an extension template."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Template Automation",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                preset_metadata={
                    "preset_type": "prompt",
                    "prompt": "p",
                    "template": {"id": "tpl", "version": "1.0.0"},
                },
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
            )
            session.add(run)
            await session.commit()
            return automation.id, run

    async def test_dispatch_failure_records_dispatch_stage(self, async_session_factory):
        """A run failed at dispatch records the dispatch failure stage."""
        automation_id, run = await self._seed_template_run(async_session_factory)

        await mark_run_terminal(
            async_session_factory,
            run,
            AutomationRunStatus.FAILED,
            "sandbox creation failed",
        )

        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            first_run = automation.preset_metadata["first_run"]
            assert first_run["status"] == "failure"
            assert first_run["failure_stage"] == "dispatch"

    async def test_dispatch_failure_first_run_write_has_an_audit_actor(
        self, async_session_factory, monkeypatch
    ):
        """The dispatcher's own session names SYSTEM, so strict mode does not
        raise (and lose the write) when it records the first run."""
        from openhands.automation.utils import change_events

        automation_id, run = await self._seed_template_run(async_session_factory)
        monkeypatch.setattr(change_events, "STRICT", True)

        await mark_run_terminal(
            async_session_factory,
            run,
            AutomationRunStatus.FAILED,
            "sandbox creation failed",
        )

        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.preset_metadata["first_run"]["status"] == "failure"
            (change,) = await session.scalars(
                select(AutomationChangeEvent).where(
                    AutomationChangeEvent.automation_id == automation_id,
                    AutomationChangeEvent.action != "create",
                )
            )
        assert (change.actor_kind, change.changed_fields) == (
            "system",
            ["preset_metadata"],
        )

    async def test_skipped_run_does_not_consume_the_first_run_slot(
        self, async_session_factory
    ):
        """A skipped run records nothing, so a later real run still can."""
        automation_id, run = await self._seed_template_run(async_session_factory)

        await mark_run_terminal(async_session_factory, run, AutomationRunStatus.SKIPPED)

        async with async_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert "first_run" not in automation.preset_metadata


class TestDispatchPendingRuns:
    """Tests for dispatch_pending_runs function."""

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatches_pending_runs(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Pending runs are dispatched and marked as RUNNING."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )

        assert len(dispatched) == 1
        assert dispatched[0].id == run_id

        # Verify status changed in DB
        async with async_session_factory() as session:
            result = await session.execute(
                select(AutomationRun).where(AutomationRun.id == run_id)
            )
            updated = result.scalars().first()
            assert updated.status == AutomationRunStatus.RUNNING

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatch_sets_initial_phase(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """The RUNNING transition records the initial live progress phase."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        await dispatch_pending_runs(async_session_factory, mock_settings, mock_client)

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.current_phase == "Preparing environment"

    @patch(
        "openhands.automation.dispatcher.capture_automation_event",
        new_callable=AsyncMock,
    )
    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatch_emits_no_telemetry_events(
        self,
        mock_execute,
        mock_capture_event,
        async_session_factory,
        mock_settings,
        mock_client,
    ):
        """Dispatch no longer emits its own telemetry event; lifecycle events
        come from execution and the watchdog."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()

        await dispatch_pending_runs(async_session_factory, mock_settings, mock_client)

        emitted_events = [call.args[0] for call in mock_capture_event.await_args_list]
        assert emitted_events == []

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_ignores_running_runs(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Runs already in RUNNING status are not dispatched."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )

        assert len(dispatched) == 0

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_ignores_completed_runs(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Completed runs are not dispatched."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.COMPLETED,
                started_at=utcnow(),
                completed_at=utcnow(),
            )
            session.add(run)
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )

        assert len(dispatched) == 0

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_ignores_pending_runs_for_disabled_automations(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Pending runs are not dispatched once their automation is disabled."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=False,
                disabled_reason="auth: Invalid API key",
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )

        assert dispatched == []
        mock_execute.assert_not_awaited()

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatches_manual_run_for_disabled_automation(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Manual pending runs are dispatched even when automation is inactive."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                trigger_source="manual",
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )

        assert [run.id for run in dispatched] == [run_id]
        mock_execute.assert_awaited_once()

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_respects_batch_size(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Only batch_size runs are dispatched at once."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            # Create 5 pending runs
            for _ in range(5):
                run = AutomationRun(
                    automation_id=automation.id,
                    status=AutomationRunStatus.PENDING,
                )
                session.add(run)
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client, batch_size=2
        )

        assert len(dispatched) == 2

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_orders_by_created_at(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Oldest pending runs are dispatched first."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            now = utcnow()
            old_run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=now - timedelta(hours=1),
            )
            new_run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=now,
            )
            session.add_all([new_run, old_run])  # Add in reverse order
            await session.commit()
            old_run_id = old_run.id

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client, batch_size=1
        )

        assert len(dispatched) == 1
        assert dispatched[0].id == old_run_id  # Old run should be first


class TestDispatcherLoop:
    """Tests for dispatcher_loop function."""

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatcher_loop_exits_on_shutdown(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Dispatcher exits gracefully when shutdown event is set."""
        shutdown_event = asyncio.Event()

        task = asyncio.create_task(
            dispatcher_loop(
                async_session_factory,
                mock_settings,
                interval_seconds=1,
                shutdown_event=shutdown_event,
            )
        )

        await asyncio.sleep(0.1)
        shutdown_event.set()

        try:
            await asyncio.wait_for(task, timeout=2.0)
        except TimeoutError:
            task.cancel()
            pytest.fail("Dispatcher did not exit on shutdown signal")

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_dispatcher_loop_dispatches_runs(
        self, mock_execute, async_session_factory, mock_settings, caplog
    ):
        """Dispatcher polls and dispatches pending runs."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test Automation",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        shutdown_event = asyncio.Event()

        import logging

        with caplog.at_level(logging.INFO, logger="openhands.automation.dispatcher"):
            task = asyncio.create_task(
                dispatcher_loop(
                    async_session_factory,
                    mock_settings,
                    interval_seconds=60,
                    shutdown_event=shutdown_event,
                )
            )

            await asyncio.sleep(0.2)

            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        # Check logs
        assert any(
            "Dispatching automation run" in record.message for record in caplog.records
        )
        assert any("Dispatched 1 run" in record.message for record in caplog.records)

        # Verify run status changed
        async with async_session_factory() as session:
            result = await session.execute(
                select(AutomationRun).where(AutomationRun.id == run_id)
            )
            updated = result.scalars().first()
            assert updated.status == AutomationRunStatus.RUNNING


class TestEffectiveTimeout:
    """Tests for effective timeout calculation in dispatcher."""

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_uses_automation_timeout_when_set(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Dispatcher uses automation's timeout when set, even above default."""

        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="With Timeout",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=1200,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        await dispatch_pending_runs(async_session_factory, mock_settings, mock_client)

        # Verify _execute_run_safe was called
        mock_execute.assert_called_once()
        # The automation passed should have timeout=1200
        call_args = mock_execute.call_args
        run_arg = call_args[0][0]
        assert run_arg.automation.timeout == 1200

        async with async_session_factory() as session:
            updated_run = await session.get(AutomationRun, run_id)
            assert updated_run is not None
            assert updated_run.timeout_at is not None
            assert updated_run.started_at is not None
            # Phase-1 provisioning deadline: run budget padded with the
            # sandbox-ready budget and margin (reset at bash start).
            sandbox_cfg = get_config().sandbox
            assert (
                updated_run.timeout_at - updated_run.started_at
            ).total_seconds() == (
                1200
                + sandbox_cfg.sandbox_ready_timeout
                + sandbox_cfg.run_timeout_margin
            )

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_uses_default_timeout_when_not_set(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Dispatcher uses default_run_duration when automation timeout is None."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="No Timeout",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=None,  # No custom timeout
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        await dispatch_pending_runs(async_session_factory, mock_settings, mock_client)

        # Verify _execute_run_safe was called
        mock_execute.assert_called_once()
        # The automation passed should have timeout=None
        call_args = mock_execute.call_args
        run_arg = call_args[0][0]
        assert run_arg.automation.timeout is None

        async with async_session_factory() as session:
            updated_run = await session.get(AutomationRun, run_id)
            assert updated_run is not None
            assert updated_run.timeout_at is not None
            assert updated_run.started_at is not None
            # Phase-1 provisioning deadline: default run budget padded with
            # the sandbox-ready budget and margin (reset at bash start).
            sandbox_cfg = get_config().sandbox
            assert (
                updated_run.timeout_at - updated_run.started_at
            ).total_seconds() == (
                sandbox_cfg.default_run_duration
                + sandbox_cfg.sandbox_ready_timeout
                + sandbox_cfg.run_timeout_margin
            )

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_successful_dispatch_resets_timeout_to_bash_start(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Once the bash command starts, timeout_at is re-anchored to bash
        start + run budget + margin, dropping the provisioning padding."""
        sandbox_cfg = get_config().sandbox
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Reset Timeout",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=None,
            )
            session.add(automation)
            await session.commit()

            now = utcnow()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=now,
                timeout_at=now
                + timedelta(
                    seconds=sandbox_cfg.default_run_duration
                    + sandbox_cfg.sandbox_ready_timeout
                    + sandbox_cfg.run_timeout_margin
                ),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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

        backend = MagicMock()
        ctx = MagicMock(
            agent_url="http://agent.test",
            sandbox_id="sbx-1",
            session_key="sk-1",
            api_key=None,
        )
        backend.get_execution_context = AsyncMock(return_value=ctx)
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.RUNNING
            # Re-anchored to bash start: provisioning padding dropped.
            remaining = (updated.timeout_at - utcnow()).total_seconds()
            expected = sandbox_cfg.default_run_duration + sandbox_cfg.run_timeout_margin
            assert expected - 30 < remaining <= expected

    @pytest.mark.parametrize("has_initial_policy", [False, True])
    async def test_dispatched_timeout_survives_policy_refresh(
        self,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
        has_initial_policy,
    ):
        """A refreshed ceiling cannot change bash or watchdog time for a claimed run."""
        config = get_config()
        monkeypatch.setattr(config.service, "service_key", mock_settings.service_key)
        assert config.service.uses_runtime_timeout_policy
        monkeypatch.setattr(config.sandbox, "max_run_duration", 120)
        monkeypatch.setattr(
            runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
        )
        policy_settings = config.service
        initial_policy = (
            {"max_run_duration": 90_000, "default_run_duration": 90}
            if has_initial_policy
            else {}
        )
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json=initial_policy)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            await runtime_policy.refresh_policy(client, policy_settings)
        assert runtime_policy._policy.has_overrides is has_initial_policy
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Timeout snapshot",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
                timeout=180,
            )
            session.add(automation)
            await session.flush()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                run_metadata={"unrelated": "preserved"},
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        # Hold the background execution so the worker can read a new ceiling
        # after dispatch commits the timeout snapshot but before bash starts.
        with patch(
            "openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock
        ):
            dispatched = await dispatch_pending_runs(
                async_session_factory, mock_settings, mock_client
            )
            await asyncio.sleep(0)
        assert [run.id for run in dispatched] == [run_id]

        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"max_run_duration": 30})
        )
        async with httpx.AsyncClient(transport=transport) as client:
            await runtime_policy.refresh_policy(
                client,
                mock_settings.model_copy(
                    update={"runtime_timeout_policy_enabled": True}
                ),
            )
        assert runtime_policy.runtime_setting("max_run_duration", 180) == 30

        async with async_session_factory() as session:
            run = await session.get(
                AutomationRun, run_id, options=[selectinload(AutomationRun.automation)]
            )
            assert run is not None
            assert run.run_metadata == {
                "unrelated": "preserved",
                runtime_policy.RUN_TIMEOUT_METADATA_KEY: 120,
            }

        backend = MagicMock()
        backend.get_execution_context = AsyncMock(
            return_value=MagicMock(
                agent_url="http://agent.test",
                sandbox_id="sbx-1",
                session_key="synthetic",
                api_key=None,
            )
        )
        backend.build_env_vars.return_value = {}
        backend.get_work_dir.return_value = "/workspace"
        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.execution._download_in_sandbox",
                new_callable=AsyncMock,
            ),
            patch("openhands.automation.execution._upload", new_callable=AsyncMock),
            patch(
                "openhands.automation.execution._start_bash",
                new_callable=AsyncMock,
                return_value="cmd-1",
            ) as start_bash,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)
        bash_call = start_bash.await_args
        assert bash_call is not None
        assert bash_call.kwargs["timeout"] == 120

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run is not None
            assert run.started_at is not None
            # 90 seconds into the hard-cap window is beyond the refreshed
            # 30-second budget, but still within the original 120 seconds.
            now = run.started_at + timedelta(
                seconds=config.sandbox.sandbox_ready_timeout
                + config.sandbox.run_timeout_hard_grace
                + 90
            )
            assert await _defer_still_running(session, run, mock_settings, now)
            assert not await _defer_still_running(
                session, run, mock_settings, now + timedelta(seconds=30)
            )
            await session.commit()

        assert await requeue_deferred_run(
            async_session_factory, run, deferred_until=utcnow() - timedelta(seconds=1)
        )
        monkeypatch.setattr(config.service, "runtime_timeout_policy_enabled", False)
        monkeypatch.setattr(config.sandbox, "max_run_duration", 60)
        with patch(
            "openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock
        ):
            redispatched = await dispatch_pending_runs(
                async_session_factory, mock_settings, mock_client
            )
            await asyncio.sleep(0)

        assert [claimed.id for claimed in redispatched] == [run_id]
        async with async_session_factory() as session:
            new_claim = await session.get(AutomationRun, run_id)
            assert new_claim is not None
            assert new_claim.run_metadata == {"unrelated": "preserved"}
            assert new_claim.timeout_at is not None and new_claim.started_at is not None
            assert (new_claim.timeout_at - new_claim.started_at).total_seconds() == (
                60
                + config.sandbox.sandbox_ready_timeout
                + config.sandbox.run_timeout_margin
            )


class TestExecuteRunSetupScriptPath:
    @pytest.mark.parametrize("setup_script_path", ["scripts/install.sh", None])
    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_stored_setup_script_path_reaches_execution(
        self,
        mock_execute,
        setup_script_path,
        async_session_factory,
        mock_settings,
        mock_client,
    ):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Custom setup path",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="python3 main.py",
                setup_script_path=setup_script_path,
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
            run = (
                await session.execute(
                    select(AutomationRun)
                    .options(selectinload(AutomationRun.automation))
                    .where(AutomationRun.id == run_id)
                )
            ).scalar_one()

        backend = MagicMock()
        backend.get_execution_context = AsyncMock(
            return_value=MagicMock(
                agent_url="http://agent.test",
                sandbox_id="sbx-1",
                session_key="sk-1",
                api_key=None,
            )
        )
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        mock_execute.assert_awaited_once()
        assert mock_execute.await_args.kwargs["setup_script_path"] == setup_script_path


class TestExecuteRunPhaseReporting:
    """Phase-reporting wiring in _execute_run."""

    async def _run_successful_execution(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        backend_env: dict[str, str] | None = None,
    ):
        """Drive _execute_run through a successful dispatch; returns run_id."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Phase Wiring",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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

        backend = MagicMock()
        ctx = MagicMock(
            agent_url="http://agent.test",
            sandbox_id="sbx-1",
            session_key="sk-1",
            api_key="cloud-api-key",
        )
        backend.get_execution_context = AsyncMock(return_value=ctx)
        backend.build_env_vars = MagicMock(return_value=dict(backend_env or {}))
        backend.get_work_dir = MagicMock(return_value="/workspace")
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        return run_id

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_exposes_phase_url_to_sandbox(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """The sandbox env carries the per-run phase reporting endpoint."""
        run_id = await self._run_successful_execution(
            mock_execute, async_session_factory, mock_settings, mock_client
        )

        env_vars = mock_execute.await_args.kwargs["env_vars"]
        assert env_vars["AUTOMATION_PHASE_URL"].endswith(f"/v1/runs/{run_id}/phase")

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_injects_callback_key_but_not_agent_server_url(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Cloud-mode runs inject AUTOMATION_CALLBACK_API_KEY so scripts can sign
        their completion callback (see issue #679), but never AGENT_SERVER_URL:
        stored scripts read it as running on a local Agent Canvas."""
        await self._run_successful_execution(
            mock_execute, async_session_factory, mock_settings, mock_client
        )

        env_vars = mock_execute.await_args.kwargs["env_vars"]
        assert "AGENT_SERVER_URL" not in env_vars
        assert env_vars["AUTOMATION_CALLBACK_API_KEY"] == "cloud-api-key"
        assert env_vars["SANDBOX_ID"] == "sbx-1"
        assert env_vars["SESSION_API_KEY"] == "sk-1"

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_cloud_sandbox_env_names_its_mode(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """The presets pick cloud mode from an explicit signal (#688). The real
        cloud backend's env must carry it next to the sandbox identity, and no
        AGENT_SERVER_URL."""
        backend = CloudSandboxBackend(api_url="https://app.test", run=MagicMock())
        with patch(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run",
            new_callable=AsyncMock,
            return_value="cloud-api-key",
        ):
            await backend.get_api_key()

        await self._run_successful_execution(
            mock_execute,
            async_session_factory,
            mock_settings,
            mock_client,
            backend_env=backend.build_env_vars(),
        )

        env_vars = mock_execute.await_args.kwargs["env_vars"]
        assert env_vars["AUTOMATION_RUN_MODE"] == "cloud"
        assert "AGENT_SERVER_URL" not in env_vars
        assert env_vars["SANDBOX_ID"] == "sbx-1"
        assert env_vars["SESSION_API_KEY"] == "sk-1"
        assert env_vars["OPENHANDS_API_KEY"] == "cloud-api-key"

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_marks_starting_automation_phase_after_bash_dispatch(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """A successful bash dispatch advances the phase past provisioning."""
        run_id = await self._run_successful_execution(
            mock_execute, async_session_factory, mock_settings, mock_client
        )

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.current_phase == "Starting automation"


class TestBuildEventPayload:
    """Tests for _build_event_payload — ensures generated payloads produce
    tag-safe trigger values (≤256 chars) while preserving the full trigger
    dict in trigger_payload for downstream consumers.

    See: https://github.com/OpenHands/automation/issues/111
    """

    def _make_automation(self, trigger: dict[str, Any] | None, **kw: Any) -> Automation:
        defaults = dict(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run main.py",
            enabled=True,
        )
        defaults.update(kw)
        return Automation(trigger=cast(Any, trigger), **defaults)

    def _make_run(self, automation: Automation, **kw) -> AutomationRun:
        return AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.PENDING,
            **kw,
        )

    def test_turns_parked_on_a_queued_run_are_lifted_out_of_the_event(self):
        """The script reads the provider's payload exactly as it arrived.

        Events that landed while the run was queued are stored on the same
        JSON column, so they have to come back out -- otherwise a webhook
        payload reaches the automation with a key the provider never sent.
        """
        automation = self._make_automation({"type": "event", "source": "slack"})
        run = self._make_run(
            automation,
            event_payload={
                "action": "opened",
                COALESCED_TURNS_KEY: ["@bob commented on org/repo#1"],
            },
        )

        payload = _build_event_payload(automation, run)

        assert payload["event"] == {"action": "opened"}
        assert payload["follow_up_turns"] == ["@bob commented on org/repo#1"]

    def test_a_run_carrying_only_parked_turns_has_no_event(self):
        """Lifting the key must not leave an empty dict behind as the event."""
        automation = self._make_automation({"type": "event", "source": "slack"})
        run = self._make_run(automation, event_payload={COALESCED_TURNS_KEY: ["ping"]})

        payload = _build_event_payload(automation, run)

        assert "event" not in payload
        assert payload["follow_up_turns"] == ["ping"]

    def test_cron_trigger_uses_type_string(self):
        """Cron trigger → payload['trigger'] == 'cron' (not the full dict)."""
        trigger = {"type": "cron", "schedule": "0 9 * * 5", "timezone": "UTC"}
        automation = self._make_automation(trigger)
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        assert payload["trigger"] == "cron"
        assert payload["trigger_payload"] == trigger
        assert payload["automation_name"] == "Test"

    def test_event_trigger_uses_type_string(self):
        """Event trigger preserves full dict in trigger_payload."""
        trigger = {
            "type": "event",
            "source": "github",
            "on": ["pull_request.labeled", "issues.labeled"],
            "filter": (
                "repository.full_name == 'OpenHands/software-agent-sdk' "
                "&& label.name == 'oh-cloud-review' "
                "&& (pull_request.number != null || issue.pull_request.url != null)"
            ),
        }
        automation = self._make_automation(trigger)
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        assert payload["trigger"] == "event"
        assert payload["trigger_payload"] == trigger
        assert payload["trigger_payload"]["source"] == "github"
        assert payload["trigger_payload"]["filter"] == trigger["filter"]
        # The trigger value must fit in a 256-char tag
        assert len(str(payload["trigger"])) <= 256

    def test_long_filter_does_not_exceed_tag_limit(self):
        """A very long filter still produces a short tag value."""
        long_filter = " && ".join([f"field_{i} == 'value_{i}'" for i in range(50)])
        trigger = {
            "type": "event",
            "source": "github",
            "on": "issue_comment.created",
            "filter": long_filter,
        }
        automation = self._make_automation(trigger)
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        # The full trigger dict string would be >256 chars
        assert len(str(trigger)) > 256
        # But payload['trigger'] is just the type string
        assert payload["trigger"] == "event"
        assert len(payload["trigger"]) <= 256
        # Full dict is still available in trigger_payload
        assert payload["trigger_payload"] == trigger

    def test_event_payload_included_when_present(self):
        """Run event_payload is passed through as 'event' key."""
        trigger = {"type": "event", "source": "github", "on": "push"}
        automation = self._make_automation(trigger)
        event_data = {"action": "push", "ref": "refs/heads/main"}
        run = self._make_run(automation, event_payload=event_data)

        payload = _build_event_payload(automation, run)

        assert payload["event"] == event_data

    def test_event_payload_omitted_when_none(self):
        """No 'event' key when run has no event_payload."""
        trigger = {"type": "cron", "schedule": "0 0 * * *", "timezone": "UTC"}
        automation = self._make_automation(trigger)
        run = self._make_run(automation, event_payload=None)

        payload = _build_event_payload(automation, run)

        assert "event" not in payload

    def test_model_included_when_present(self):
        """Automation model is passed through for preset scripts."""
        trigger = {"type": "cron", "schedule": "0 0 * * *", "timezone": "UTC"}
        automation = self._make_automation(trigger, model="fast-profile")
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        assert payload["model"] == "fast-profile"

    def test_none_trigger_defaults_to_unknown(self):
        """None trigger → 'unknown' type, trigger_payload is None."""
        automation = self._make_automation(trigger=None)
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        assert payload["trigger"] == "unknown"
        assert payload["trigger_payload"] is None

    def test_empty_dict_trigger(self):
        """Empty dict trigger → 'unknown' type, trigger_payload is empty dict."""
        automation = self._make_automation(trigger={})
        automation.trigger = {}
        run = self._make_run(automation)

        payload = _build_event_payload(automation, run)

        assert payload["trigger"] == "unknown"
        assert payload["trigger_payload"] == {}


class TestExecuteRunConcurrencyLimit:
    """Quota-limited runs are skipped without disabling their automation."""

    @pytest.fixture(autouse=True)
    def _fast_retries(self, monkeypatch):
        sandbox_cfg = get_config().sandbox
        monkeypatch.setattr(sandbox_cfg, "sandbox_provision_retry_delay", 0)
        monkeypatch.setattr(sandbox_cfg, "sandbox_provision_max_attempts", 3)

    async def _make_running_run(self, async_session_factory):
        """Create an automation + a RUNNING run (as the dispatcher leaves it
        right before calling get_execution_context), with the automation
        relationship eagerly loaded for _execute_run."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id
            automation_id = automation.id

        async with async_session_factory() as session:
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
        return run, run_id, automation_id

    async def test_concurrency_limit_defers_run_and_keeps_enabled(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A concurrency-blocked run is returned to PENDING with a retry
        deadline, not dropped, and its automation is left enabled."""
        run, run_id, automation_id = await self._make_running_run(async_session_factory)

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            side_effect=ConcurrencyLimitReachedError("Sandbox quota reached.")
        )
        backend.release_context = AsyncMock()

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = (
                (
                    await session.execute(
                        select(AutomationRun).where(AutomationRun.id == run_id)
                    )
                )
                .scalars()
                .first()
            )
            assert updated.status == AutomationRunStatus.PENDING
            assert updated.deferred_until is not None
            assert updated.deferral_count == 1
            assert updated.started_at is None  # claim rolled back
            assert updated.completed_at is None
            assert updated.timeout_at is None
            assert updated.status_detail is not None
            assert updated.status_detail["phase"] == "dispatch"
            assert updated.status_detail["kind"] == "concurrency_limit"
            assert updated.status_detail["transient"] is True
            assert updated.status_detail["detail"] == "Sandbox quota reached."
            assert updated.status_detail["source"] == "sandbox_api"
            assert updated.status_detail["operation"] == "get_execution_context"
            assert updated.status_detail["deferral_attempts"] == 1
            assert updated.error_detail is None  # deferral is not a failure

            auto = (
                (
                    await session.execute(
                        select(Automation).where(Automation.id == automation_id)
                    )
                )
                .scalars()
                .first()
            )
            assert auto.enabled is True  # transient org-level condition: not disabled

        capture_event.assert_awaited_once()
        call_args = capture_event.await_args
        assert call_args is not None
        args, kwargs = call_args
        assert args[0] == "automation_run_deferred"
        assert kwargs["properties"]["defer_reason"] == "concurrency_limit"
        assert kwargs["properties"]["deferral_attempts"] == 1

        # No execution context was acquired, so there is nothing to release.
        backend.release_context.assert_not_called()

    async def test_daily_sandbox_limit_skips_run_and_keeps_enabled(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A daily-quota-blocked run is SKIPPED at once, not deferred, and its
        automation is left enabled."""
        run, run_id, automation_id = await self._make_running_run(async_session_factory)

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            side_effect=DailySandboxLimitReachedError("Daily sandbox limit reached.")
        )
        backend.release_context = AsyncMock()

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.SKIPPED
            assert updated.deferred_until is None
            assert not updated.deferral_count
            assert updated.completed_at is not None
            assert updated.status_detail["kind"] == "daily_sandbox_limit"
            assert updated.status_detail["transient"] is False
            assert "blocked_by" not in updated.status_detail
            assert updated.error_detail is None

            auto = await session.get(Automation, automation_id)
            assert auto.enabled is True

        capture_event.assert_awaited_once()
        call_args = capture_event.await_args
        assert call_args is not None
        args, kwargs = call_args
        assert args[0] == "automation_run_skipped"
        assert kwargs["properties"]["skip_reason"] == "daily_sandbox_limit"
        backend.release_context.assert_not_called()

    async def test_license_limit_marks_skipped_and_keeps_enabled(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A run the install's license does not allow is skipped at once, not
        deferred: it stays refused until the install has a license."""
        run, run_id, automation_id = await self._make_running_run(async_session_factory)
        message = "Only the first Super Admin can start conversations."

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            side_effect=LicenseLimitReachedError(message)
        )
        backend.release_context = AsyncMock()

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = (
                (
                    await session.execute(
                        select(AutomationRun).where(AutomationRun.id == run_id)
                    )
                )
                .scalars()
                .first()
            )
            assert updated.status == AutomationRunStatus.SKIPPED
            assert updated.deferred_until is None
            assert updated.completed_at is not None
            assert updated.status_detail is not None
            assert updated.status_detail["phase"] == "dispatch"
            assert updated.status_detail["kind"] == "license_limit"
            assert updated.status_detail["transient"] is False
            assert updated.status_detail["detail"] == message
            assert updated.status_detail["source"] == "sandbox_api"
            assert updated.status_detail["operation"] == "get_execution_context"
            assert updated.error_detail is None  # SKIPPED is not a failure

            auto = (
                (
                    await session.execute(
                        select(Automation).where(Automation.id == automation_id)
                    )
                )
                .scalars()
                .first()
            )
            assert auto.enabled is True  # a limit, not a fault in the job: not disabled

        capture_event.assert_awaited_once_with(
            "automation_run_skipped",
            automation=run.automation,
            run=run,
            session_factory=async_session_factory,
            properties={"trigger_source": "dispatcher", "skip_reason": "license_limit"},
        )

        # No execution context was acquired, so there is nothing to release.
        backend.release_context.assert_not_called()

    async def test_generic_context_failure_still_marks_failed(
        self, async_session_factory, mock_settings, mock_client
    ):
        """Regression: a non-concurrency failure in get_execution_context still
        marks the run FAILED — the new SKIPPED branch must not swallow it."""
        run, run_id, _ = await self._make_running_run(async_session_factory)

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(side_effect=RuntimeError("boom"))
        backend.release_context = AsyncMock()

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = (
                (
                    await session.execute(
                        select(AutomationRun).where(AutomationRun.id == run_id)
                    )
                )
                .scalars()
                .first()
            )
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.error_detail == "Failed to get execution context"
            assert updated.status_detail is not None
            assert updated.status_detail["phase"] == "dispatch"
            assert updated.status_detail["kind"] == "unknown"
            assert updated.status_detail["source"] == "sandbox_api"
            assert updated.status_detail["operation"] == "get_execution_context"
            assert updated.status_detail["transient"] is False

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_cancel_mid_provisioning_releases_sandbox_without_recording(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """A run cancelled while provisioning must not gain a sandbox.

        Simulates cancel landing between sandbox creation and the sandbox-id
        record: the provisioned sandbox is released instead of being
        attached to the terminal row, so it cannot leak or fork the subject.
        """
        from sqlalchemy import update

        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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

        async def _cancel_mid_flight(*args, **kwargs):
            async with async_session_factory() as session:
                await session.execute(
                    update(AutomationRun)
                    .where(AutomationRun.id == run_id)
                    .values(
                        status=AutomationRunStatus.CANCELLED,
                        completed_at=utcnow(),
                        subject_released_at=utcnow(),
                    )
                )
                await session.commit()
            return MagicMock(success=True, bash_command_id="cmd-1", error=None)

        mock_execute.side_effect = _cancel_mid_flight

        backend = MagicMock()
        backend.is_local_mode = False
        ctx = MagicMock(
            agent_url="http://agent.test", sandbox_id="sbx-1", session_key="sk-1"
        )
        backend.get_execution_context = AsyncMock(return_value=ctx)
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        backend.release_context = AsyncMock()

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.release_context.assert_called_once()
        async with async_session_factory() as session:
            updated = (
                (
                    await session.execute(
                        select(AutomationRun).where(AutomationRun.id == run_id)
                    )
                )
                .scalars()
                .first()
            )
            assert updated.status == AutomationRunStatus.CANCELLED
            assert updated.sandbox_id is None

    @pytest.mark.parametrize("failure_at", ["execute", "commit"])
    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_sandbox_record_error_keeps_running_execution(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        caplog,
        failure_at,
    ):
        """A failed sandbox write must not cancel a successful dispatch."""
        run, run_id, _ = await self._make_running_run(async_session_factory)
        run.automation.tarball_path = "https://example.com/code.tar.gz"
        run.automation.timeout = 600
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            return_value=MagicMock(
                agent_url="http://agent.test", sandbox_id="sbx-1", session_key="sk-1"
            )
        )
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        backend.release_context = AsyncMock()

        original_execute = AsyncSession.execute
        original_commit = AsyncSession.commit
        sandbox_session: AsyncSession | None = None
        write_error = OperationalError(
            "UPDATE automation_runs", {}, RuntimeError("temporary database failure")
        )

        async def fail_sandbox_execute(session, statement, *args, **kwargs):
            nonlocal sandbox_session
            if isinstance(statement, Update) and "sandbox_id" in (
                statement.compile().params or {}
            ):
                sandbox_session = session
                if failure_at == "execute":
                    raise write_error
            return await original_execute(session, statement, *args, **kwargs)

        async def fail_sandbox_commit(session):
            if failure_at == "commit" and session is sandbox_session:
                raise write_error
            await original_commit(session)

        dispatched_at = utcnow()
        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch.object(AsyncSession, "execute", new=fail_sandbox_execute),
            patch.object(AsyncSession, "commit", new=fail_sandbox_commit),
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert sandbox_session is not None
        assert "Failed to update sandbox_id" in caplog.text
        backend.release_context.assert_not_awaited()
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated is not None
            assert updated.status == AutomationRunStatus.RUNNING
            assert updated.completed_at is None
            assert updated.sandbox_id is None
            assert updated.bash_command_id == "cmd-1"
            assert updated.timeout_at is not None
            assert ensure_utc(updated.timeout_at) >= dispatched_at + timedelta(
                seconds=600 + get_config().sandbox.run_timeout_margin
            )

    async def test_retryable_plugin_preflight_failure_stays_enabled(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A transient plugin-source outage is not permanent."""
        from openhands.automation.plugin_specs import PluginSpecError

        run, run_id, automation_id = await self._make_running_run(async_session_factory)
        run.automation.plugin_spec = {
            "plugin": {"source": "github:org/plugin"},
            "config": {},
        }
        run.automation.tarball_path = "plugin-spec://runtime"

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_work_dir = MagicMock(return_value="/workspace")

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.build_execution_payload",
                side_effect=PluginSpecError(
                    "Failed to preflight automation plugin: source unavailable",
                    code="source_unavailable",
                    status_code=502,
                ),
            ),
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.get_execution_context.assert_not_called()
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.status_detail is not None
            assert updated.status_detail["operation"] == "preflight_plugin"
            assert updated.status_detail["kind"] == "server_error"
            assert updated.status_detail["status_code"] == 502
            assert updated.status_detail["code"] == "source_unavailable"
            assert updated.status_detail["transient"] is True
            auto = await session.get(Automation, automation_id)
            assert auto.enabled is True

    async def test_plugin_preflight_api_key_error_fails_run_with_dispatch_detail(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A failed owner key mint in the plugin preflight fails the run as a
        dispatch error, runs the unhealthy check, and creates no sandbox."""
        from openhands.automation.utils.api_key import APIKeyError

        run, run_id, automation_id = await self._make_running_run(async_session_factory)
        run.automation.plugin_spec = {
            "plugin": {"source": "github:org/plugin"},
            "config": {},
        }
        run.automation.tarball_path = "plugin-spec://runtime"
        run.automation.agent_profile_id = uuid.UUID(
            "0a1b2c3d-0000-4000-8000-000000000012"
        )

        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_work_dir = MagicMock(return_value="/workspace")
        backend.get_api_key = AsyncMock(
            side_effect=APIKeyError("HTTP 403: user is not a member of the org")
        )
        payload = (
            b"tarball",
            {},
            {
                "kind": "plugin_spec",
                "entrypoint": "python main.py",
                "manifest": {"runtime": {"agent_profile": {"required": True}}},
            },
            [{"source": "github:org/plugin"}],
        )

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.build_execution_payload",
                return_value=payload,
            ),
            patch(
                "openhands.automation.dispatcher.maybe_disable_unhealthy_automation_after_run",
                new_callable=AsyncMock,
                return_value=False,
            ) as maybe_disable,
            patch(
                "openhands.automation.dispatcher.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.get_execution_context.assert_not_called()
        maybe_disable.assert_awaited_once_with(async_session_factory, automation_id)
        capture_event.assert_awaited_once_with(
            "automation_run_failed",
            automation=run.automation,
            run=run,
            session_factory=async_session_factory,
            properties={
                "trigger_source": "dispatcher",
                "failure_kind": "dispatch_error",
                "automation_disabled": False,
            },
        )
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert "API key" in updated.error_detail
            assert "HTTP 403" in updated.error_detail
            assert updated.status_detail is not None
            assert updated.status_detail["phase"] == "dispatch"
            assert updated.status_detail["operation"] == "preflight_plugin"
            assert updated.status_detail["source"] == "openhands_api"
            assert updated.status_detail["code"] == "APIKeyError"
            assert updated.status_detail["kind"] == "unknown"
            assert updated.status_detail["transient"] is False
            auto = await session.get(Automation, automation_id)
            assert auto.enabled is True

    @pytest.mark.parametrize(
        ("status_code", "transient", "kind"),
        [
            (401, False, "unknown"),
            (403, False, "auth"),
            (404, False, "auth"),
            (500, True, "server_error"),
            (503, True, "server_error"),
            (429, True, "rate_limited"),
            (None, False, "unknown"),
        ],
    )
    async def test_run_as_key_mint_failure_is_classified_by_status_code(
        self,
        async_session_factory,
        mock_settings,
        mock_client,
        status_code,
        transient,
        kind,
    ):
        """A 401/403/404 from the key mint is a permanent run failure; a 5xx or
        429 is transient and retried before the run fails. No sandbox is created
        either way. A 403/404 is kind ``auth`` (the run-as identity), which the
        unhealthy check counts; a 401 (the shared service key) stays
        ``unknown``."""
        from openhands.automation.utils.api_key import APIKeyError

        run, run_id, automation_id = await self._make_running_run(async_session_factory)
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_work_dir = MagicMock(return_value="/workspace")
        backend.get_execution_context = AsyncMock(
            side_effect=APIKeyError("HTTP error: body", status_code=status_code)
        )
        backend.release_context = AsyncMock()

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.release_context.assert_not_called()
        assert backend.get_execution_context.await_count == (3 if transient else 1)
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.status_detail is not None
            assert updated.status_detail["operation"] == "get_execution_context"
            assert updated.status_detail["source"] == "openhands_api"
            assert updated.status_detail["code"] == "APIKeyError"
            assert updated.status_detail["kind"] == kind
            assert updated.status_detail["transient"] is transient
            assert updated.status_detail.get("status_code") == status_code
            if status_code == 401:
                assert "service key" in updated.error_detail
                assert "runs as may be disabled" not in updated.error_detail
            if status_code in (403, 404):
                assert "runs as may be disabled" in updated.error_detail
            auto = await session.get(Automation, automation_id)
            assert auto.enabled is True

    async def test_run_as_key_mint_network_error_is_transient(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A network failure reaching the key mint has no status, is transient
        and is retried before the run fails."""
        import httpx

        from openhands.automation.utils.api_key import APIKeyError

        run, run_id, _ = await self._make_running_run(async_session_factory)
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_work_dir = MagicMock(return_value="/workspace")
        error = APIKeyError("Request failed: connect error")
        error.__cause__ = httpx.ConnectError("connect failed")
        backend.get_execution_context = AsyncMock(side_effect=error)
        backend.release_context = AsyncMock()

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        attempts = backend.get_execution_context.await_count
        assert attempts == 3, f"key mint attempts: {attempts}"
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.status_detail["kind"] == "transport"
            assert updated.status_detail["transient"] is True

    @pytest.mark.parametrize(("status_code", "transient"), [(403, False), (503, True)])
    async def test_plugin_preflight_key_mint_failure_uses_status_code(
        self, async_session_factory, mock_settings, mock_client, status_code, transient
    ):
        """The plugin preflight path classifies the key mint the same way."""
        from openhands.automation.utils.api_key import APIKeyError

        run, run_id, _ = await self._make_running_run(async_session_factory)
        run.automation.plugin_spec = {
            "plugin": {"source": "github:org/plugin"},
            "config": {},
        }
        run.automation.tarball_path = "plugin-spec://runtime"
        run.automation.agent_profile_id = uuid.UUID(
            "0a1b2c3d-0000-4000-8000-000000000012"
        )
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_work_dir = MagicMock(return_value="/workspace")
        backend.get_api_key = AsyncMock(
            side_effect=APIKeyError("HTTP error", status_code=status_code)
        )
        payload = (
            b"tarball",
            {},
            {
                "kind": "plugin_spec",
                "entrypoint": "python main.py",
                "manifest": {"runtime": {"agent_profile": {"required": True}}},
            },
            [{"source": "github:org/plugin"}],
        )

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.build_execution_payload",
                return_value=payload,
            ),
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.get_execution_context.assert_not_called()
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.status_detail["operation"] == "preflight_plugin"
            assert updated.status_detail["transient"] is transient
            assert updated.status_detail["status_code"] == status_code

    async def test_plugin_fetch_transport_failure_releases_context(
        self, async_session_factory, mock_settings
    ):
        """A transient agent-server plugin fetch error must not leak a sandbox."""
        run, run_id, automation_id = await self._make_running_run(async_session_factory)
        run.automation.plugin_spec = {
            "plugin": {"source": "github:org/plugin"},
            "config": {},
        }
        run.automation.tarball_path = "plugin-spec://runtime"

        backend = MagicMock()
        backend.is_local_mode = False
        ctx = MagicMock(
            agent_url="http://agent.test",
            sandbox_id="sbx-1",
            session_key="sk-1",
            api_key=None,
        )
        backend.get_execution_context = AsyncMock(return_value=ctx)
        backend.release_context = AsyncMock()
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")

        def fail_connect(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("agent server down", request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(fail_connect))
        payload = (
            b"tarball",
            {},
            {"kind": "plugin_spec", "entrypoint": "python main.py", "manifest": {}},
            [{"source": "github:org/plugin"}],
        )

        try:
            with (
                patch(
                    "openhands.automation.dispatcher.get_backend", return_value=backend
                ),
                patch(
                    "openhands.automation.dispatcher.build_execution_payload",
                    return_value=payload,
                ),
            ):
                await _execute_run(run, mock_settings, async_session_factory, client)
        finally:
            await client.aclose()

        backend.release_context.assert_awaited_once_with(client, ctx)
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.status_detail is not None
            assert updated.status_detail["operation"] == "fetch_plugin"
            assert updated.status_detail["transient"] is True
            auto = await session.get(Automation, automation_id)
            assert auto.enabled is True


class TestExecuteRunDeferralExpiry:
    """A run blocked by a transient limit past its max deferral age is dropped.

    Deferral is bounded: an automation that can never get a slot must not
    queue forever, so past `defer_max_age_seconds` the run is marked SKIPPED
    with a `defer_expired` status detail.
    """

    async def _make_running_run(self, async_session_factory, *, age_seconds: int):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()

            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
                created_at=utcnow() - timedelta(seconds=age_seconds),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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
        return run, run_id

    async def test_run_past_max_defer_age_is_skipped(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A run older than defer_max_age_seconds is terminal SKIPPED, not requeued."""
        # Older than the default 6h max deferral age.
        run, run_id = await self._make_running_run(
            async_session_factory, age_seconds=7 * 3600
        )
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            side_effect=ConcurrencyLimitReachedError("limit")
        )
        backend.release_context = AsyncMock()

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event,
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.SKIPPED
            assert updated.deferred_until is None
            assert updated.completed_at is not None
            assert updated.status_detail is not None
            assert updated.status_detail["kind"] == "defer_expired"
            assert updated.status_detail["transient"] is False
            assert updated.status_detail["blocked_by"] == "concurrency_limit"

        call_args = capture_event.await_args
        assert call_args is not None
        args, kwargs = call_args
        assert args[0] == "automation_run_skipped"
        assert kwargs["properties"]["skip_reason"] == "defer_expired"

    async def test_deferral_disabled_skips_immediately(
        self, async_session_factory, mock_settings, mock_client, monkeypatch
    ):
        """With defer_max_age_seconds=0 a blocked run is skipped at once.

        The original limit reason is preserved (not rewritten to
        ``defer_expired``), so consumers of the status kind and telemetry
        ``skip_reason`` see the same values as before deferral existed.
        """
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_DEFER_MAX_AGE_SECONDS", "0")
        clear_config_cache()
        try:
            run, run_id = await self._make_running_run(
                async_session_factory, age_seconds=1
            )
            backend = MagicMock()
            backend.is_local_mode = False
            backend.get_execution_context = AsyncMock(
                side_effect=ConcurrencyLimitReachedError("limit")
            )
            backend.release_context = AsyncMock()

            with (
                patch(
                    "openhands.automation.dispatcher.get_backend", return_value=backend
                ),
                patch(
                    "openhands.automation.dispatcher.capture_automation_event",
                    new_callable=AsyncMock,
                ) as capture_event,
            ):
                await _execute_run(
                    run, mock_settings, async_session_factory, mock_client
                )

            async with async_session_factory() as session:
                updated = await session.get(AutomationRun, run_id)
                assert updated.status == AutomationRunStatus.SKIPPED
                assert updated.deferred_until is None
                assert updated.status_detail["kind"] == "concurrency_limit"
                assert "blocked_by" not in updated.status_detail

            call_args = capture_event.await_args
            assert call_args is not None
            args, kwargs = call_args
            assert args[0] == "automation_run_skipped"
            assert kwargs["properties"]["skip_reason"] == "concurrency_limit"
        finally:
            clear_config_cache()

    async def test_backoff_bounded_by_remaining_age(
        self, async_session_factory, mock_settings, mock_client, monkeypatch
    ):
        """A run near the max age is not given another full backoff.

        The retry delay is capped at the time left before the deadline, so the
        run cannot be rescheduled to start after its max age.
        """
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_DEFER_MAX_AGE_SECONDS", "1000")
        monkeypatch.setenv("AUTOMATION_DEFER_BACKOFF_BASE_SECONDS", "1000")
        clear_config_cache()
        try:
            run, run_id = await self._make_running_run(
                async_session_factory, age_seconds=900
            )
            backend = MagicMock()
            backend.is_local_mode = False
            backend.get_execution_context = AsyncMock(
                side_effect=ConcurrencyLimitReachedError("limit")
            )
            backend.release_context = AsyncMock()

            before = utcnow()
            with patch(
                "openhands.automation.dispatcher.get_backend", return_value=backend
            ):
                await _execute_run(
                    run, mock_settings, async_session_factory, mock_client
                )

            async with async_session_factory() as session:
                updated = await session.get(AutomationRun, run_id)
            delay = (updated.deferred_until - before).total_seconds()
            # Remaining age is ~100s, far below the 1000s base backoff.
            assert 90 <= delay <= 110
        finally:
            clear_config_cache()


class TestDispatchConcurrencyGate:
    """The optional max_concurrent_runs cap admits only up to the limit.

    The table is the queue: over-cap PENDING runs stay PENDING and are picked
    up by a later poll as slots free.
    """

    async def _seed_pending(
        self, async_session_factory, count: int, *, running: int = 0
    ):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            automation_id = automation.id

            for _ in range(running):
                session.add(
                    AutomationRun(
                        automation_id=automation_id,
                        status=AutomationRunStatus.RUNNING,
                        started_at=utcnow(),
                    )
                )
            pending_ids = []
            for _ in range(count):
                run = AutomationRun(
                    automation_id=automation_id,
                    status=AutomationRunStatus.PENDING,
                )
                session.add(run)
                await session.flush()
                pending_ids.append(run.id)
            await session.commit()
        return pending_ids

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_gate_admits_only_up_to_capacity(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "2")
        clear_config_cache()
        try:
            await self._seed_pending(async_session_factory, 3)
            dispatched = await dispatch_pending_runs(
                async_session_factory, mock_settings, mock_client
            )
            assert len(dispatched) == 2

            async with async_session_factory() as session:
                remaining = (
                    (
                        await session.execute(
                            select(AutomationRun).where(
                                AutomationRun.status == AutomationRunStatus.PENDING
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(remaining) == 1
        finally:
            clear_config_cache()

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_gate_counts_existing_running_runs(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "2")
        clear_config_cache()
        try:
            # One slot already taken by a RUNNING run: only one more admitted.
            await self._seed_pending(async_session_factory, 3, running=1)
            dispatched = await dispatch_pending_runs(
                async_session_factory, mock_settings, mock_client
            )
            assert len(dispatched) == 1
        finally:
            clear_config_cache()

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_gate_returns_empty_at_capacity(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "1")
        clear_config_cache()
        try:
            await self._seed_pending(async_session_factory, 2, running=1)
            dispatched = await dispatch_pending_runs(
                async_session_factory, mock_settings, mock_client
            )
            assert dispatched == []
        finally:
            clear_config_cache()

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_gate_skips_deferred_pending_runs(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """A PENDING run whose deferred_until is in the future is not admitted."""
        ids = await self._seed_pending(async_session_factory, 1)
        async with async_session_factory() as session:
            await session.execute(
                update(AutomationRun)
                .where(AutomationRun.id == ids[0])
                .values(deferred_until=utcnow() + timedelta(minutes=5))
            )
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )
        assert dispatched == []

        # Once the deferral elapses it becomes eligible again.
        async with async_session_factory() as session:
            await session.execute(
                update(AutomationRun)
                .where(AutomationRun.id == ids[0])
                .values(deferred_until=utcnow() - timedelta(seconds=1))
            )
            await session.commit()

        dispatched = await dispatch_pending_runs(
            async_session_factory, mock_settings, mock_client
        )
        assert len(dispatched) == 1

    @patch("openhands.automation.dispatcher._execute_run_safe", new_callable=AsyncMock)
    async def test_expires_aged_deferred_run_even_at_capacity(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        """An aged deferred run is expired on a poll that admits nothing.

        The poll is at capacity, so it would return before claiming; the sweep
        must still reap the aged deferred row instead of leaving it PENDING,
        and must emit the ``automation_run_skipped`` event the dispatcher's own
        skip handler would have emitted had it been reached.
        """
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "1")
        monkeypatch.setenv("AUTOMATION_DEFER_MAX_AGE_SECONDS", "21600")
        clear_config_cache()
        try:
            # One slot taken, and an aged deferred run stuck behind it.
            ids = await self._seed_pending(async_session_factory, 1, running=1)
            async with async_session_factory() as session:
                await session.execute(
                    update(AutomationRun)
                    .where(AutomationRun.id == ids[0])
                    .values(
                        created_at=utcnow() - timedelta(hours=7),
                        # Due long enough ago that the claim grace has passed.
                        deferred_until=utcnow() - timedelta(minutes=5),
                    )
                )
                await session.commit()

            with patch(
                "openhands.automation.utils.run.capture_automation_event",
                new_callable=AsyncMock,
            ) as capture_event:
                dispatched = await dispatch_pending_runs(
                    async_session_factory, mock_settings, mock_client
                )
            assert dispatched == []

            async with async_session_factory() as session:
                updated = await session.get(AutomationRun, ids[0])
                assert updated.status == AutomationRunStatus.SKIPPED
                assert updated.status_detail["kind"] == "defer_expired"

            # The capacity gate returns before the dispatcher's skip handler,
            # so the sweep is the only emitter for this run.
            capture_event.assert_awaited_once()
            call_args = capture_event.await_args
            assert call_args is not None
            args, kwargs = call_args
            assert args[0] == "automation_run_skipped"
            assert kwargs["run"].id == ids[0]
            assert kwargs["properties"]["skip_reason"] == "defer_expired"
        finally:
            clear_config_cache()


class TestDispatchAdmissionLock:
    """The admission step is serialized across replicas.

    Under read-committed isolation, two replicas each read the same RUNNING
    count and then claim distinct pending rows, so their combined admissions
    exceed the cap. The admission lock must make the second replica block until
    the first commits its RUNNING rows.
    """

    async def test_admission_lock_serializes_two_holders(self, async_session_factory):
        # The invariant under test is: the second holder cannot acquire the lock
        # until the first has released it. Assert that directly instead of
        # comparing append order from two concurrent tasks, which is racy --
        # the first task's post-commit append and the second task's resume are
        # both scheduled after the same lock release and can interleave either
        # way.
        holder_marked_release = False
        holder_ready = asyncio.Event()
        # What the holder's release flag was when the second holder acquired.
        # True  => it waited for the release (lock works).
        # False => it acquired while the first still held the lock (no-op lock).
        release_flag_at_second_acquire: bool | None = None

        async def holder():
            nonlocal holder_marked_release
            async with async_session_factory() as session:
                await _lock_dispatch_admission(session)
                holder_ready.set()
                # Hold the lock while the second holder tries to acquire it.
                await asyncio.sleep(0.3)
                # Set the flag while still inside the transaction, i.e. still
                # holding the lock. A second holder that acquires before the
                # commit would observe False and prove the lock is a no-op.
                holder_marked_release = True
                await session.commit()

        async def waiter():
            nonlocal release_flag_at_second_acquire
            async with async_session_factory() as session:
                await holder_ready.wait()
                await _lock_dispatch_admission(session)
                release_flag_at_second_acquire = holder_marked_release
                await session.commit()

        await asyncio.gather(holder(), waiter())

        # The second holder acquired only after the first released the lock.
        assert release_flag_at_second_acquire is True

    async def test_two_polls_never_admit_more_than_capacity(
        self, async_session_factory, mock_settings, mock_client, monkeypatch
    ):
        """Two polls racing on the same batch still respect the cap.

        Both polls are made to see the same pending batch (the row lock cannot
        serialize an in-process race). Without the admission lock each poll
        counts the same zero RUNNING rows and admits the full capacity, so the
        combined admissions double the cap; with the lock the second poll's
        count sees the first poll's committed RUNNING rows.
        """
        from openhands.automation import dispatcher
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "2")
        clear_config_cache()

        real_poll = dispatcher._poll_pending_runs
        shared: dict = {}

        async def shared_poll(session, batch_size):
            if "runs" not in shared:
                shared["runs"] = await real_poll(session, batch_size)
            return shared["runs"]

        monkeypatch.setattr(dispatcher, "_poll_pending_runs", shared_poll)
        try:
            async with async_session_factory() as session:
                automation = Automation(
                    user_id=TEST_USER_ID,
                    org_id=TEST_ORG_ID,
                    name="Test",
                    trigger={
                        "type": "cron",
                        "schedule": "* * * * *",
                        "timezone": "UTC",
                    },
                    tarball_path="s3://bucket/code.tar.gz",
                    entrypoint="uv run main.py",
                    enabled=True,
                )
                session.add(automation)
                await session.commit()
                for _ in range(2):
                    session.add(
                        AutomationRun(
                            automation_id=automation.id,
                            status=AutomationRunStatus.PENDING,
                        )
                    )
                await session.commit()

            with patch(
                "openhands.automation.dispatcher._execute_run_safe",
                new_callable=AsyncMock,
            ):
                first, second = await asyncio.gather(
                    dispatch_pending_runs(
                        async_session_factory, mock_settings, mock_client, batch_size=2
                    ),
                    dispatch_pending_runs(
                        async_session_factory, mock_settings, mock_client, batch_size=2
                    ),
                )
            assert len(first) + len(second) <= 2

            async with async_session_factory() as session:
                running = (
                    (
                        await session.execute(
                            select(AutomationRun).where(
                                AutomationRun.status == AutomationRunStatus.RUNNING
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(running) <= 2
        finally:
            clear_config_cache()


class TestRequeueDeferredRun:
    """The requeue write is guarded and drives the backoff counter."""

    async def _make_running_run(self, async_session_factory):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
                timeout_at=utcnow() + timedelta(hours=1),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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
        return run, run_id

    async def test_requeue_returns_run_to_pending(self, async_session_factory):
        run, run_id = await self._make_running_run(async_session_factory)
        when = utcnow() + timedelta(minutes=2)

        ok = await requeue_deferred_run(
            async_session_factory,
            run,
            deferred_until=when,
            status_detail={"kind": "concurrency_limit"},
        )
        assert ok is True

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.PENDING
            assert updated.started_at is None
            assert updated.timeout_at is None
            assert updated.completed_at is None
            assert updated.deferred_until is not None
            assert updated.deferral_count == 1
            assert updated.status_detail == {"kind": "concurrency_limit"}

    async def test_requeue_is_idempotent_and_never_resurrects_terminal(
        self, async_session_factory
    ):
        """A second requeue after the run left RUNNING is a no-op."""
        run, run_id = await self._make_running_run(async_session_factory)
        await requeue_deferred_run(
            async_session_factory, run, deferred_until=utcnow() + timedelta(minutes=1)
        )

        # The run is now PENDING; a stale requeue must not move it again.
        ok = await requeue_deferred_run(
            async_session_factory, run, deferred_until=utcnow() + timedelta(minutes=5)
        )
        assert ok is False

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.PENDING
            assert updated.deferral_count == 1  # not double-incremented

    async def test_requeue_leaves_terminal_run_untouched(self, async_session_factory):
        """A run that completed (callback) while deferred is not resurrected."""
        run, run_id = await self._make_running_run(async_session_factory)
        async with async_session_factory() as session:
            await session.execute(
                update(AutomationRun)
                .where(AutomationRun.id == run_id)
                .values(status=AutomationRunStatus.COMPLETED, completed_at=utcnow())
            )
            await session.commit()

        ok = await requeue_deferred_run(
            async_session_factory, run, deferred_until=utcnow() + timedelta(minutes=1)
        )
        assert ok is False

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.COMPLETED

    async def test_backoff_delay_grows_per_attempt(
        self, async_session_factory, mock_settings, mock_client, monkeypatch
    ):
        """Consecutive deferrals wait progressively longer (bounded).

        Drives the real dispatch path twice so the delay is read from the
        run's persisted deferral_count, not re-derived from the formula.
        """
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_DEFER_BACKOFF_BASE_SECONDS", "10")
        clear_config_cache()
        try:
            _, run_id = await self._make_running_run(async_session_factory)
            backend = MagicMock()
            backend.is_local_mode = False
            backend.get_execution_context = AsyncMock(
                side_effect=ConcurrencyLimitReachedError("limit")
            )
            backend.release_context = AsyncMock()

            delays = []
            for _ in range(3):
                async with async_session_factory() as session:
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
                before = utcnow()
                with (
                    patch(
                        "openhands.automation.dispatcher.get_backend",
                        return_value=backend,
                    ),
                    patch(
                        "openhands.automation.dispatcher.random.uniform",
                        return_value=1.0,
                    ),
                ):
                    await _execute_run(
                        run, mock_settings, async_session_factory, mock_client
                    )
                async with async_session_factory() as session:
                    current = await session.get(AutomationRun, run_id)
                    delays.append((current.deferred_until - before).total_seconds())
                    # Put the run back in RUNNING so it can be deferred again.
                    await session.execute(
                        update(AutomationRun)
                        .where(AutomationRun.id == run_id)
                        .values(status=AutomationRunStatus.RUNNING, deferred_until=None)
                    )
                    await session.commit()

            assert delays[0] < delays[1] < delays[2]
        finally:
            clear_config_cache()

    @pytest.mark.parametrize("factor", [0.5, 1.5])
    async def test_backoff_delay_is_jittered(
        self, async_session_factory, mock_settings, mock_client, monkeypatch, factor
    ):
        """The deferral delay is the backoff scaled by a random factor in
        [0.5, 1.5], so runs blocked together do not retry together."""
        from openhands.automation.config import clear_config_cache

        monkeypatch.setenv("AUTOMATION_DEFER_BACKOFF_BASE_SECONDS", "100")
        clear_config_cache()
        try:
            run, run_id = await self._make_running_run(async_session_factory)
            backend = MagicMock()
            backend.is_local_mode = False
            backend.get_execution_context = AsyncMock(
                side_effect=ConcurrencyLimitReachedError("limit")
            )
            backend.release_context = AsyncMock()

            before = utcnow()
            with (
                patch(
                    "openhands.automation.dispatcher.get_backend", return_value=backend
                ),
                patch(
                    "openhands.automation.dispatcher.random.uniform",
                    return_value=factor,
                ) as uniform,
            ):
                await _execute_run(
                    run, mock_settings, async_session_factory, mock_client
                )

            uniform.assert_called_once_with(0.5, 1.5)
            async with async_session_factory() as session:
                updated = await session.get(AutomationRun, run_id)
            delay = (updated.deferred_until - before).total_seconds()
            assert 100 * factor - 5 <= delay <= 100 * factor + 5
        finally:
            clear_config_cache()

    async def test_count_running_runs_counts_only_running(self, async_session_factory):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            for status in (
                AutomationRunStatus.RUNNING,
                AutomationRunStatus.RUNNING,
                AutomationRunStatus.PENDING,
                AutomationRunStatus.COMPLETED,
            ):
                session.add(AutomationRun(automation_id=automation.id, status=status))
            await session.commit()

            assert await count_running_runs(session) == 2


class _BrokenSessionContext:
    async def __aenter__(self):
        raise RuntimeError("database unreachable")

    async def __aexit__(self, *exc_info):
        return False


def _broken_session_factory() -> Any:
    return _BrokenSessionContext()


class TestDeferredRunRequeueFailure:
    """A failed requeue write must not leave the run stranded as RUNNING.

    ``requeue_deferred_run`` returns False only when the guarded update matched
    no row. A write failure raises so the caller records the failure instead of
    treating it as a lost race and leaving the run RUNNING with no sandbox.
    """

    async def _make_running_run(self, async_session_factory):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
                timeout_at=utcnow() + timedelta(hours=1),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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
        return run, run_id

    async def test_requeue_write_failure_raises(self, async_session_factory):
        run, _ = await self._make_running_run(async_session_factory)

        with pytest.raises(DeferredRunRequeueError):
            await requeue_deferred_run(
                cast(Any, _broken_session_factory),
                run,
                deferred_until=utcnow() + timedelta(minutes=1),
            )

    async def test_failed_requeue_marks_run_failed(
        self, async_session_factory, mock_settings, mock_client
    ):
        """A requeue write failure fails the run instead of stranding it."""
        run, run_id = await self._make_running_run(async_session_factory)
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(
            side_effect=ConcurrencyLimitReachedError("limit")
        )
        backend.release_context = AsyncMock()

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.requeue_deferred_run",
                new_callable=AsyncMock,
                side_effect=DeferredRunRequeueError("write failed"),
            ),
        ):
            await _execute_run_safe(
                run, mock_settings, async_session_factory, mock_client
            )

        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.FAILED
            assert updated.error_detail == "Internal error"


class TestExpireAgedDeferredRuns:
    """The sweep terminally skips aged deferred runs without any capacity check.

    A deferred run is normally expired by its next dispatch attempt, but a poll
    that finds every slot occupied returns before claiming, so the sweep must
    reap those rows independently.
    """

    async def _seed_deferred_run(
        self,
        async_session_factory,
        *,
        age_seconds: int,
        retry_in_seconds: int,
        subject_key: str | None = None,
    ):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=utcnow() - timedelta(seconds=age_seconds),
                deferred_until=utcnow() + timedelta(seconds=retry_in_seconds),
                subject_key=subject_key,
            )
            session.add(run)
            await session.commit()
            return run.id

    async def test_expires_run_past_age_and_retry(self, async_session_factory):
        run_id = await self._seed_deferred_run(
            async_session_factory, age_seconds=7 * 3600, retry_in_seconds=-1
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 1
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.SKIPPED
            assert updated.deferred_until is None
            assert updated.completed_at is not None
            assert updated.status_detail == {"kind": "defer_expired"}

    async def test_expiring_a_subject_run_releases_its_subject(
        self, async_session_factory
    ):
        """A run that owns a subject must not keep routing events once dead.

        The run has no ``started_at`` (the requeue clears it), so a terminal
        run that kept its subject would still answer ``continue_conversation``
        and swallow later events into a run that never dispatches.
        """
        run_id = await self._seed_deferred_run(
            async_session_factory,
            age_seconds=7 * 3600,
            retry_in_seconds=-1,
            subject_key="TEAM/C123/1.1",
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 1
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.SKIPPED
            assert updated.subject_released_at is not None

    async def test_expiring_a_non_subject_run_leaves_release_unset(
        self, async_session_factory
    ):
        """Only a run that owns a subject gets a release stamp."""
        run_id = await self._seed_deferred_run(
            async_session_factory, age_seconds=7 * 3600, retry_in_seconds=-1
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 1
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.subject_released_at is None

    @patch(
        "openhands.automation.utils.run.capture_automation_event",
        new_callable=AsyncMock,
    )
    async def test_expiring_emits_skip_event_per_run(
        self, capture_event, async_session_factory
    ):
        """The sweep is the only path that skips a capacity-blocked run, so it
        must emit the same ``automation_run_skipped`` event the dispatcher
        does, with ``skip_reason: defer_expired`` and run attribution."""
        run_id = await self._seed_deferred_run(
            async_session_factory, age_seconds=7 * 3600, retry_in_seconds=-1
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 1

        capture_event.assert_awaited_once()
        call_args = capture_event.await_args
        assert call_args is not None
        args, kwargs = call_args
        assert args[0] == "automation_run_skipped"
        assert kwargs["run"].id == run_id
        assert kwargs["automation"].id == kwargs["run"].automation_id
        assert kwargs["properties"]["skip_reason"] == "defer_expired"
        assert kwargs["properties"]["trigger_source"] == "dispatcher"

    async def test_keeps_run_within_age(self, async_session_factory):
        run_id = await self._seed_deferred_run(
            async_session_factory, age_seconds=3600, retry_in_seconds=-1
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 0
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.PENDING

    async def test_keeps_run_not_yet_due(self, async_session_factory):
        run_id = await self._seed_deferred_run(
            async_session_factory, age_seconds=7 * 3600, retry_in_seconds=300
        )
        skipped = await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
        )
        assert skipped == 0
        async with async_session_factory() as session:
            updated = await session.get(AutomationRun, run_id)
            assert updated.status == AutomationRunStatus.PENDING


class TestExpireAgedDeferredRunsClaimGrace:
    """The sweep leaves a just-due run to the dispatch claim for a grace period."""

    async def _seed(self, async_session_factory, *, due_seconds_ago: int):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=utcnow() - timedelta(hours=7),
                deferred_until=utcnow() - timedelta(seconds=due_seconds_ago),
            )
            session.add(run)
            await session.commit()
            return run.id

    @pytest.mark.parametrize(
        ("due_seconds_ago", "expected_status"),
        [(5, AutomationRunStatus.PENDING), (30, AutomationRunStatus.SKIPPED)],
    )
    async def test_grace_delays_only_just_due_runs(
        self, async_session_factory, due_seconds_ago, expected_status
    ):
        run_id = await self._seed(
            async_session_factory, due_seconds_ago=due_seconds_ago
        )

        await expire_aged_deferred_runs(
            async_session_factory,
            max_age_seconds=6 * 3600,
            status_detail={"kind": "defer_expired"},
            claim_grace_seconds=20,
        )

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == expected_status


class TestDeferredRunFinalAttempt:
    """A run whose last deferral is capped at the max age still gets that attempt.

    Runs the real ``dispatch_pending_runs``, ``_execute_run``, deferral and
    expiry sweep with the default deferral settings. Only the sandbox API and
    the key mint are stubbed. "Time passing" moves the run's timestamps back.
    """

    @pytest.fixture
    def sandbox_api(self, monkeypatch):
        state = {"capacity": False, "creates": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/api/v1/sandboxes":
                state["creates"] += 1
                if not state["capacity"]:
                    return httpx.Response(
                        429,
                        json={
                            "detail": {
                                "error": "CONCURRENCY_LIMIT_REACHED",
                                "message": "Concurrency limit reached",
                            }
                        },
                    )
                return httpx.Response(200, json={"id": "sb-ok"})
            if request.method == "GET" and request.url.path == "/api/v1/sandboxes":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "sb-ok",
                            "status": "RUNNING",
                            "session_api_key": "sess",
                            "exposed_urls": [
                                {"name": "AGENT_SERVER", "url": "http://agent.test"}
                            ],
                        }
                    ],
                )
            return httpx.Response(200, json={})

        async def mint(_run):
            return "sk-user"

        monkeypatch.setattr(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run", mint
        )
        monkeypatch.setattr(get_config().sandbox, "sandbox_poll_interval", 0)
        monkeypatch.setattr(
            "openhands.automation.dispatcher.get_backend",
            lambda run: CloudSandboxBackend(api_url="https://api.test", run=run),
        )
        state["transport"] = httpx.MockTransport(handler)
        return state

    async def _poll(self, async_session_factory, mock_settings, transport):
        async with httpx.AsyncClient(transport=transport) as client:
            await dispatch_pending_runs(async_session_factory, mock_settings, client)
            tasks = [
                t
                for t in asyncio.all_tasks()
                if t.get_name().startswith("execute-run-")
            ]
            await asyncio.gather(*tasks)

    async def _seed_late_run(self, async_session_factory, max_age: int):
        """A run blocked for most of its window: its next backoff is past the
        deadline, so this deferral is capped at it."""
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=utcnow() - timedelta(seconds=max_age - 600),
                deferral_count=8,
            )
            session.add(run)
            await session.commit()
            return run.id

    async def _defer_to_deadline_then_let_it_pass(
        self, async_session_factory, mock_settings, sandbox_api
    ):
        max_age = get_config().service.defer_max_age_seconds
        run_id = await self._seed_late_run(async_session_factory, max_age)

        await self._poll(async_session_factory, mock_settings, sandbox_api["transport"])

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.PENDING
            assert run.status_detail["kind"] == "concurrency_limit"
            deadline = run.created_at + timedelta(seconds=max_age)
            assert abs(run.deferred_until - deadline) < timedelta(seconds=1)
            # The deadline passes: shift the run back as far as the clock moved.
            elapsed = run.deferred_until - utcnow() + timedelta(seconds=1)
            run.created_at -= elapsed
            run.deferred_until -= elapsed
            await session.commit()
        assert sandbox_api["creates"] == 1
        return run_id

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_run_starts_when_capacity_is_back_at_its_deadline(
        self, mock_execute, async_session_factory, mock_settings, sandbox_api
    ):
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )
        run_id = await self._defer_to_deadline_then_let_it_pass(
            async_session_factory, mock_settings, sandbox_api
        )
        sandbox_api["capacity"] = True

        await self._poll(async_session_factory, mock_settings, sandbox_api["transport"])

        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.RUNNING, run.status_detail["kind"]
            assert run.sandbox_id == "sb-ok"
        assert sandbox_api["creates"] == 2
        mock_execute.assert_awaited_once()

    async def test_still_blocked_final_attempt_expires_the_run(
        self, async_session_factory, mock_settings, sandbox_api
    ):
        run_id = await self._defer_to_deadline_then_let_it_pass(
            async_session_factory, mock_settings, sandbox_api
        )

        await self._poll(async_session_factory, mock_settings, sandbox_api["transport"])

        assert sandbox_api["creates"] == 2, "no final sandbox attempt was made"
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run.status == AutomationRunStatus.SKIPPED
            assert run.status_detail["kind"] == "defer_expired"


class TestExecuteRunProvisioningRetry:
    """A sandbox that fails to start before the entrypoint runs is retried with
    a fresh sandbox, as long as the run is still RUNNING."""

    @pytest.fixture(autouse=True)
    def _fast_retries(self, monkeypatch):
        sandbox_cfg = get_config().sandbox
        monkeypatch.setattr(sandbox_cfg, "sandbox_provision_retry_delay", 0)
        monkeypatch.setattr(sandbox_cfg, "sandbox_provision_max_attempts", 3)

    async def _make_running_run(self, async_session_factory):
        async with async_session_factory() as session:
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Test",
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
                timeout_at=utcnow() + timedelta(seconds=60),
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
            run = (
                await session.execute(
                    select(AutomationRun)
                    .options(selectinload(AutomationRun.automation))
                    .where(AutomationRun.id == run_id)
                )
            ).scalar_one()
        return run, run_id

    @staticmethod
    async def _load(async_session_factory, run_id) -> AutomationRun:
        async with async_session_factory() as session:
            return (
                await session.execute(
                    select(AutomationRun)
                    .options(selectinload(AutomationRun.automation))
                    .where(AutomationRun.id == run_id)
                )
            ).scalar_one()

    @staticmethod
    async def _set_status(async_session_factory, run_id, status, error=None):
        async with async_session_factory() as session:
            run = await session.get(AutomationRun, run_id)
            assert run is not None
            run.status = status
            run.error_detail = error
            await session.commit()

    @staticmethod
    def _provisioning_error() -> SandboxProvisioningError:
        return SandboxProvisioningError(
            "Sandbox failed to start: status=ERROR, "
            "status_detail=runtime_ingress:connection_error",
            sandbox_id="sb-failed",
            status="ERROR",
            reason="runtime_ingress:connection_error",
        )

    @staticmethod
    def _backend(side_effect) -> MagicMock:
        backend = MagicMock()
        backend.is_local_mode = False
        backend.get_execution_context = AsyncMock(side_effect=side_effect)
        backend.release_context = AsyncMock()
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        return backend

    @staticmethod
    def _ctx() -> MagicMock:
        return MagicMock(
            agent_url="http://agent.test",
            sandbox_id="sbx-ok",
            session_key="sk-1",
            api_key=None,
        )

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_retries_sandbox_that_failed_to_start(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        run, run_id = await self._make_running_run(async_session_factory)
        original_timeout_at = run.timeout_at
        deadlines = []
        ctx = self._ctx()

        async def acquire(_client):
            if not deadlines:
                deadlines.append(None)
                raise self._provisioning_error()
            # The retry must have pushed the watchdog deadline out first.
            deadlines.append(
                (await self._load(async_session_factory, run_id)).timeout_at
            )
            return ctx

        backend = self._backend(acquire)
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 2
        assert deadlines[1] > original_timeout_at + timedelta(
            seconds=get_config().sandbox.sandbox_ready_timeout
        )
        mock_execute.assert_awaited_once()
        backend.release_context.assert_not_called()
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.RUNNING
        assert updated.sandbox_id == "sbx-ok"

    async def test_exhausted_retries_fail_with_runtime_reason(
        self, async_session_factory, mock_settings, mock_client
    ):
        run, run_id = await self._make_running_run(async_session_factory)
        backend = self._backend(self._provisioning_error())

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 3
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.FAILED
        assert updated.error_detail is not None
        assert "runtime_ingress:connection_error" in updated.error_detail
        assert "attempts: 3" in updated.error_detail
        detail = updated.status_detail
        assert detail is not None
        assert detail["phase"] == "dispatch"
        assert detail["kind"] == "environment_unavailable"
        assert detail["transient"] is True
        assert detail["code"] == "sandbox_error"
        assert detail["sandbox_status"] == "ERROR"
        assert detail["sandbox_status_detail"] == "runtime_ingress:connection_error"
        assert detail["attempts"] == 3
        assert updated.automation.enabled is True
        backend.release_context.assert_not_called()

    async def test_single_attempt_disables_retry(
        self, async_session_factory, mock_settings, mock_client, monkeypatch
    ):
        monkeypatch.setattr(get_config().sandbox, "sandbox_provision_max_attempts", 1)
        run, run_id = await self._make_running_run(async_session_factory)
        backend = self._backend(self._provisioning_error())

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 1
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.FAILED
        assert updated.status_detail is not None
        assert updated.status_detail["attempts"] == 1

    @pytest.mark.parametrize(
        ("status", "error"),
        [
            (AutomationRunStatus.CANCELLED, "Cancelled by user"),
            (AutomationRunStatus.FAILED, "Timed out: watchdog"),
        ],
    )
    async def test_no_retry_once_run_is_terminal(
        self, async_session_factory, mock_settings, mock_client, status, error
    ):
        """Cancel or watchdog expiry during provisioning stops retries, and the
        dispatcher never overwrites that terminal state."""
        run, run_id = await self._make_running_run(async_session_factory)

        async def acquire(_client):
            await self._set_status(async_session_factory, run_id, status, error)
            raise self._provisioning_error()

        backend = self._backend(acquire)

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 1
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == status
        assert updated.error_detail == error
        assert updated.status_detail is None

    @pytest.mark.parametrize(
        "terminal_status", [AutomationRunStatus.CANCELLED, AutomationRunStatus.FAILED]
    )
    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_no_retry_if_run_becomes_terminal_during_backoff(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        terminal_status,
    ):
        run, run_id = await self._make_running_run(async_session_factory)
        request = httpx.Request("POST", "https://api.test/api/v1/sandboxes")
        unavailable = httpx.HTTPStatusError(
            "unavailable", request=request, response=httpx.Response(503)
        )
        backend = self._backend([unavailable, self._ctx()])

        async def backoff(_delay):
            await self._set_status(
                async_session_factory, run_id, terminal_status, "Stopped during backoff"
            )

        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.dispatcher.asyncio",
                SimpleNamespace(sleep=backoff),
            ),
        ):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.get_execution_context.assert_awaited_once()
        mock_execute.assert_not_awaited()
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == terminal_status
        assert updated.error_detail == "Stopped during backoff"
        assert updated.sandbox_id is None

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_cancel_during_provisioning_releases_sandbox(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """A sandbox that comes up after the run was cancelled is deleted and
        the entrypoint never starts."""
        run, run_id = await self._make_running_run(async_session_factory)
        ctx = self._ctx()

        async def acquire(_client):
            await self._set_status(
                async_session_factory,
                run_id,
                AutomationRunStatus.CANCELLED,
                "Cancelled by user",
            )
            return ctx

        backend = self._backend(acquire)

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        backend.release_context.assert_awaited_once_with(mock_client, ctx)
        mock_execute.assert_not_called()
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.CANCELLED
        assert updated.sandbox_id is None

    async def test_concurrency_limit_on_retry_is_deferred(
        self, async_session_factory, mock_settings, mock_client
    ):
        run, run_id = await self._make_running_run(async_session_factory)
        backend = self._backend(
            [self._provisioning_error(), ConcurrencyLimitReachedError("limit")]
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 2
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.PENDING
        assert updated.deferred_until is not None
        assert updated.status_detail is not None
        assert updated.status_detail["kind"] == "concurrency_limit"

    async def test_other_errors_are_not_retried(
        self, async_session_factory, mock_settings, mock_client
    ):
        run, run_id = await self._make_running_run(async_session_factory)
        backend = self._backend(RuntimeError("boom"))

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 1
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.FAILED
        assert updated.status_detail is not None
        assert updated.status_detail["kind"] == "unknown"

    async def test_client_error_from_sandbox_api_is_not_retried(
        self, async_session_factory, mock_settings, mock_client
    ):
        request = httpx.Request("POST", "https://api.test/api/v1/sandboxes")
        error = httpx.HTTPStatusError(
            "bad request", request=request, response=httpx.Response(400)
        )
        run, run_id = await self._make_running_run(async_session_factory)
        backend = self._backend(error)

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        assert backend.get_execution_context.await_count == 1
        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.FAILED

    @pytest.mark.parametrize("fault", ["create_503", "create_connect", "poll_502"])
    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_transient_sandbox_api_error_gets_a_fresh_sandbox(
        self, mock_execute, fault, async_session_factory, mock_settings, monkeypatch
    ):
        """One 5xx or dropped connection from the sandbox API before the
        entrypoint starts is retried through the real cloud backend."""
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            call = f"{request.method} {request.url.path}"
            calls.append(call)
            first = calls.count(call) == 1
            if call == "POST /api/v1/sandboxes":
                if first and fault == "create_503":
                    return httpx.Response(503, text="unavailable")
                if first and fault == "create_connect":
                    raise httpx.ConnectError("connection reset", request=request)
                return httpx.Response(200, json={"id": "sb-ok"})
            if call == "GET /api/v1/sandboxes":
                if first and fault == "poll_502":
                    return httpx.Response(502, text="bad gateway")
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "sb-ok",
                            "status": "RUNNING",
                            "session_api_key": "sess",
                            "exposed_urls": [
                                {"name": "AGENT_SERVER", "url": "http://agent.test"}
                            ],
                        }
                    ],
                )
            return httpx.Response(200, json={})

        async def mint(_run):
            return "sk-user"

        monkeypatch.setattr(
            "openhands.automation.backends.cloud.get_api_key_for_automation_run", mint
        )
        monkeypatch.setattr(get_config().sandbox, "sandbox_poll_interval", 0)
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )
        run, run_id = await self._make_running_run(async_session_factory)
        backend = CloudSandboxBackend(api_url="https://api.test", run=run)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch(
                "openhands.automation.dispatcher.get_backend", return_value=backend
            ):
                await _execute_run(run, mock_settings, async_session_factory, client)

        updated = await self._load(async_session_factory, run_id)
        assert updated.status == AutomationRunStatus.RUNNING, updated.error_detail
        assert updated.sandbox_id == "sb-ok"
        assert calls.count("POST /api/v1/sandboxes") == 2
        mock_execute.assert_awaited_once()


class TestExecuteRunDerivedConversationId:
    """A subject-owning run creates its conversation under the derived id."""

    async def _dispatch(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        *,
        trigger: dict,
        subject_key: str | None,
        agent_profile_id: uuid.UUID | None = None,
        run_as_kind: AutomationRunAsKind = AutomationRunAsKind.USER,
        factory: bool = False,
        outcome_parsers: list[dict] | None = None,
    ):
        """Drive _execute_run once; returns (env_vars, org_id, automation_id)."""
        async with async_session_factory() as session:
            factory_id = None
            if factory:
                factory_row = Factory(
                    org_id=TEST_ORG_ID,
                    name="Outcome factory",
                    outcome_keys={"score": {"type": "number"}},
                )
                session.add(factory_row)
                await session.flush()
                factory_id = factory_row.id
            automation = Automation(
                user_id=TEST_USER_ID,
                run_as_kind=run_as_kind,
                org_id=TEST_ORG_ID,
                name="Mention Responder",
                agent_profile_id=agent_profile_id,
                factory_id=factory_id,
                outcome_parsers=outcome_parsers,
                trigger=trigger,
                tarball_path="https://example.com/code.tar.gz",
                entrypoint="uv run main.py",
                enabled=True,
            )
            session.add(automation)
            await session.commit()
            automation_id = automation.id
            org_id = automation.org_id

            run = AutomationRun(
                automation_id=automation_id,
                status=AutomationRunStatus.RUNNING,
                started_at=utcnow(),
                subject_key=subject_key,
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with async_session_factory() as session:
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

        backend = MagicMock()
        ctx = MagicMock(
            agent_url="http://agent.test",
            sandbox_id="sbx-1",
            session_key="sk-1",
            api_key=None,
        )
        backend.get_execution_context = AsyncMock(return_value=ctx)
        backend.build_env_vars = MagicMock(return_value={})
        backend.get_work_dir = MagicMock(return_value="/workspace")
        mock_execute.return_value = MagicMock(
            success=True, bash_command_id="cmd-1", error=None
        )

        with patch("openhands.automation.dispatcher.get_backend", return_value=backend):
            await _execute_run(run, mock_settings, async_session_factory, mock_client)

        return mock_execute.await_args.kwargs["env_vars"], org_id, automation_id

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_outcome_env_only_for_factory_runs(
        self,
        mock_execute,
        async_session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        monkeypatch.setenv("AUTOMATION_KV_SECRET", "run-secret-for-testing-0123456789")
        clear_config_cache()
        trigger = {"type": "cron", "schedule": "0 9 * * *"}
        parser = {"key": "score", "expression": "result.score", "value_type": "number"}
        try:
            plain, _, _ = await self._dispatch(
                mock_execute,
                async_session_factory,
                mock_settings,
                mock_client,
                trigger=trigger,
                subject_key=None,
            )
            assert "AUTOMATION_KV_TOKEN" in plain
            assert "AUTOMATION_OUTCOME_TOKEN" not in plain
            assert "AUTOMATION_OUTCOME_URL" not in plain
            assert "AUTOMATION_OUTCOME_SCHEMA" not in plain

            grouped, _, _ = await self._dispatch(
                mock_execute,
                async_session_factory,
                mock_settings,
                mock_client,
                trigger=trigger,
                subject_key=None,
                factory=True,
                outcome_parsers=[parser],
            )
            assert grouped["AUTOMATION_KV_TOKEN"]
            assert grouped["AUTOMATION_OUTCOME_TOKEN"]
            assert grouped["AUTOMATION_OUTCOME_TOKEN"] != grouped["AUTOMATION_KV_TOKEN"]
            assert grouped["AUTOMATION_OUTCOME_URL"].endswith("/v1/outcomes")
            assert json.loads(grouped["AUTOMATION_OUTCOME_SCHEMA"])["required"] == [
                "payload"
            ]
        finally:
            clear_config_cache()

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_subject_run_gets_the_id_continue_will_address(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """The env id is exactly what `continue_conversation` derives later.

        These two drifting apart is the whole failure: the script mints a
        random conversation, the follow-up turn POSTs to an id that does not
        exist, and `send_conversation_turn` swallows the 404 as an ordinary
        reaped sandbox -- so the thread silently restarts on every mention.
        """
        env_vars, org_id, automation_id = await self._dispatch(
            mock_execute,
            async_session_factory,
            mock_settings,
            mock_client,
            trigger={"type": "event", "source": "github-events", "on": "*"},
            subject_key="OpenHands/OpenHands/16997",
        )

        assert env_vars["AUTOMATION_CONVERSATION_ID"] == conversation_id_for(
            org_id, automation_id, "github-events", "OpenHands/OpenHands/16997", None
        )

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_run_as_service_subject_run_gets_an_account_keyed_id(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """A run-as-service run's id carries the account; a run-as change re-keys it."""
        env_vars, org_id, automation_id = await self._dispatch(
            mock_execute,
            async_session_factory,
            mock_settings,
            mock_client,
            trigger={"type": "event", "source": "github-events", "on": "*"},
            subject_key="OpenHands/OpenHands/16997",
            run_as_kind=AutomationRunAsKind.SERVICE,
        )

        user_owned_id = conversation_id_for(
            org_id, automation_id, "github-events", "OpenHands/OpenHands/16997", None
        )
        assert env_vars["AUTOMATION_CONVERSATION_ID"] == conversation_id_for(
            org_id,
            automation_id,
            "github-events",
            "OpenHands/OpenHands/16997",
            TEST_USER_ID,
        )
        assert env_vars["AUTOMATION_CONVERSATION_ID"] != user_owned_id

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_run_without_a_subject_gets_no_id(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        """Cron runs keep a server-generated id; nothing continues them."""
        env_vars, _, _ = await self._dispatch(
            mock_execute,
            async_session_factory,
            mock_settings,
            mock_client,
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            subject_key=None,
        )

        assert "AUTOMATION_CONVERSATION_ID" not in env_vars

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_dispatch_propagates_generic_observability_context(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        def inject_parent_context(env_vars: dict[str, str]) -> None:
            env_vars["LMNR_SPAN_CONTEXT"] = "serialized-parent-context"

        with patch(
            "openhands.automation.dispatcher.inject_trace_context",
            side_effect=inject_parent_context,
        ):
            env_vars, _, _ = await self._dispatch(
                mock_execute,
                async_session_factory,
                mock_settings,
                mock_client,
                trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
                subject_key=None,
            )

        assert (
            env_vars["OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT"]
            == "serialized-parent-context"
        )
        metadata = json.loads(env_vars["OPENHANDS_OBSERVABILITY_METADATA"])
        assert metadata["automation.run_id"] == env_vars["AUTOMATION_RUN_ID"]
        assert metadata["automation.id"] == env_vars["AUTOMATION_ID"]
        assert "automation" in env_vars["OPENHANDS_OBSERVABILITY_TAGS"].split(",")

    @patch("openhands.automation.dispatcher.execute_in_context", new_callable=AsyncMock)
    async def test_selected_agent_profile_is_available_to_the_command(
        self, mock_execute, async_session_factory, mock_settings, mock_client
    ):
        selected = uuid.uuid4()
        env_vars, _, _ = await self._dispatch(
            mock_execute,
            async_session_factory,
            mock_settings,
            mock_client,
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            subject_key=None,
            agent_profile_id=selected,
        )

        assert env_vars["AUTOMATION_AGENT_PROFILE_ID"] == str(selected)
