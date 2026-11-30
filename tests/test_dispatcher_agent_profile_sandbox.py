"""A run's sandbox is started on its selected agent profile's sandbox spec.

The dispatcher runs with the real cloud backend against a fake OpenHands API,
so the sandbox start and the conversation start are the requests production
sends. The run's selected agent profile goes to both (PRD-197).
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from openhands.automation.backends import CloudSandboxBackend
from openhands.automation.dispatcher import _execute_run
from openhands.automation.models import Automation, AutomationRun, AutomationRunStatus
from openhands.automation.utils import utcnow


API = "https://app.test"
PROFILE_ID = "0a1b2c3d-0000-4000-8000-000000000197"
USER_ID = uuid.UUID("0a1b2c3d-0000-4000-8000-0000000000bb")
ORG_ID = uuid.UUID("0a1b2c3d-0000-4000-8000-0000000000aa")


class FakeOpenHandsApi:
    """The sandbox and app-conversation routes of an OpenHands API.

    ``sandbox_start`` is ``"current"`` (reports the profile it started for),
    ``"older"`` (predates ``agent_profile_id`` and ignores it) or a
    ``(status, detail)`` refusal.
    """

    def __init__(self, sandbox_start: str | tuple[int, dict] = "current"):
        self.sandbox_start = sandbox_start
        self.sandbox_starts: list[dict[str, str]] = []
        self.conversation_starts: list[dict] = []
        self.deleted: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/sandboxes":
            params = dict(request.url.params)
            self.sandbox_starts.append(params)
            if isinstance(self.sandbox_start, tuple):
                status, detail = self.sandbox_start
                return httpx.Response(status, json={"detail": detail})
            body: dict[str, str | None] = {
                "id": "sb-1",
                "status": "STARTING",
                "sandbox_spec_id": "spec",
            }
            if self.sandbox_start == "current":
                body["agent_profile_id"] = params.get("agent_profile_id")
            return httpx.Response(200, json=body)
        if request.method == "GET" and path == "/api/v1/sandboxes":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "sb-1",
                        "status": "RUNNING",
                        "session_api_key": "session",
                        "exposed_urls": [
                            {"name": "AGENT_SERVER", "url": "http://agent.test"}
                        ],
                    }
                ],
            )
        if request.method == "DELETE" and path.startswith("/api/v1/sandboxes/"):
            self.deleted.append(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path == "/api/v1/app-conversations":
            self.conversation_starts.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"id": "task-1", "status": "READY", "app_conversation_id": "c-1"},
            )
        if request.method == "GET" and path == "/api/v1/app-conversations":
            profile = (self.conversation_starts[-1] or {}).get("agent_profile_id")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "c-1",
                        "launched_agent_profile": (
                            {"agent_profile_id": profile} if profile else None
                        ),
                    }
                ],
            )
        return httpx.Response(404, json={"detail": "Not Found"})


async def _run(session_factory, *, agent_profile_id, preset_type="prompt"):
    async with session_factory() as session:
        automation = Automation(
            user_id=USER_ID,
            org_id=ORG_ID,
            name="Profile sandbox",
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            tarball_path="https://tarballs.test/run.tar.gz",
            entrypoint="python main.py",
            preset_metadata={"preset_type": preset_type} if preset_type else None,
            agent_profile_id=uuid.UUID(agent_profile_id) if agent_profile_id else None,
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
    async with session_factory() as session:
        return (
            await session.execute(
                select(AutomationRun)
                .options(selectinload(AutomationRun.automation))
                .where(AutomationRun.id == run_id)
            )
        ).scalar_one()


async def _dispatch(run, settings, session_factory, api: FakeOpenHandsApi):
    backend = CloudSandboxBackend(api_url=API, run=run)
    backend._poll_interval = 0
    executed = SimpleNamespace(
        success=True, sandbox_id="sb-1", error=None, bash_command_id="cmd-1"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle)) as client:
        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.backends.cloud.get_api_key_for_automation_run",
                new=AsyncMock(return_value="run-key"),
            ),
            patch("openhands.automation.dispatcher.upload_files", new=AsyncMock()),
            patch(
                "openhands.automation.dispatcher.execute_in_context",
                new=AsyncMock(return_value=executed),
            ) as execute,
        ):
            await _execute_run(run, settings, session_factory, client)
    async with session_factory() as session:
        updated = await session.get(AutomationRun, run.id)
    return updated, execute


@pytest.mark.parametrize("preset_type", ["prompt", None], ids=["preset", "custom"])
async def test_the_selected_profile_picks_the_sandbox_and_the_conversation(
    async_session_factory, mock_settings, preset_type
):
    api = FakeOpenHandsApi()
    run = await _run(
        async_session_factory, agent_profile_id=PROFILE_ID, preset_type=preset_type
    )

    updated, execute = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.sandbox_starts == [{"agent_profile_id": PROFILE_ID}]
    if preset_type:
        [start] = api.conversation_starts
        assert (start["sandbox_id"], start["agent_profile_id"]) == ("sb-1", PROFILE_ID)
    else:
        assert api.conversation_starts == []
    assert updated.status == AutomationRunStatus.RUNNING
    execute.assert_awaited_once()


async def test_without_a_profile_the_sandbox_start_is_unchanged(
    async_session_factory, mock_settings
):
    api = FakeOpenHandsApi(sandbox_start="older")
    run = await _run(async_session_factory, agent_profile_id=None)

    updated, execute = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.sandbox_starts == [{}]
    assert "agent_profile_id" not in api.conversation_starts[0]
    assert updated.status == AutomationRunStatus.RUNNING
    execute.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (
            422,
            "agent_profile_sandbox_spec_unavailable",
            "Sandbox spec 'gone' of the selected Agent Profile is not available.",
        ),
        (404, "agent_profile_not_found", None),
    ],
)
async def test_a_refused_profile_fails_the_run_before_any_sandbox(
    async_session_factory, mock_settings, status, code, message
):
    detail = {"code": code, **({"message": message} if message else {})}
    api = FakeOpenHandsApi(sandbox_start=(status, detail))
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    updated, execute = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.sandbox_starts) == 1  # not retried
    assert api.deleted == []
    assert api.conversation_starts == []
    execute.assert_not_awaited()
    assert updated.status == AutomationRunStatus.FAILED
    assert updated.error_detail == (
        message or f"Agent profile {PROFILE_ID} cannot start a sandbox ({code})"
    )
    assert updated.status_detail["code"] == code
    assert updated.status_detail["transient"] is False
    assert updated.status_detail["operation"] == "get_execution_context"


async def test_an_older_api_never_runs_the_profile_on_another_spec(
    async_session_factory, mock_settings
):
    api = FakeOpenHandsApi(sandbox_start="older")
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    updated, execute = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.sandbox_starts) == 1
    assert api.deleted == ["sb-1"]
    assert api.conversation_starts == []
    execute.assert_not_awaited()
    assert updated.status == AutomationRunStatus.FAILED
    assert "upgrade OpenHands" in updated.error_detail
    assert updated.status_detail["code"] == "agent_profile_sandbox_unsupported"
    assert updated.status_detail["transient"] is False
