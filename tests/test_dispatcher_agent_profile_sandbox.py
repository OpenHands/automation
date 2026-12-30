"""A run's sandbox is started on its selected agent profile's sandbox spec.

The dispatcher runs with the real cloud backend against a fake OpenHands API,
so the sandbox and conversation starts are the requests production sends
(PRD-197). A run that selects a profile starts its sandbox through
``POST /api/v1/sandboxes/start-with-agent-profile``; an app server without that
route answers 404/405 before allocating anything. A run without a profile
keeps the plain ``POST /api/v1/sandboxes``.

A run whose conversation the app server starts also follows the profile's
sandbox option (OHE-4321): the app server may answer with a sandbox the
owner's other conversations use.
"""

import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from openhands.automation import plugin_specs
from openhands.automation.app import app
from openhands.automation.backends import CloudSandboxBackend
from openhands.automation.dispatcher import _execute_run
from openhands.automation.models import Automation, AutomationRun, AutomationRunStatus
from openhands.automation.storage import get_file_store
from openhands.automation.storage.local import LocalFileStore
from openhands.automation.utils import utcnow
from openhands.automation.utils.tarball_validation import build_internal_url


API = "https://app.test"
PLAIN_START = "/api/v1/sandboxes"
PROFILE_START = "/api/v1/sandboxes/start-with-agent-profile"
PROFILE_ID = "0a1b2c3d-0000-4000-8000-000000000197"
PROFILE_NAME = "plugin-agent"
USER_ID = uuid.UUID("0a1b2c3d-0000-4000-8000-0000000000bb")
ORG_ID = uuid.UUID("0a1b2c3d-0000-4000-8000-0000000000aa")
EXTERNAL_TARBALL = "https://tarballs.test/run.tar.gz"
# A prompt preset the service stores; its runner is replaced at dispatch.
STORED_PRESET = (
    Path(__file__).parent / "fixtures" / "preset_tarballs" / "prompt-1.27.0.tar.gz"
).read_bytes()
# What the app server answers when the profile shares and a sandbox was running.
JOINED = {"shared": True, "reused": True}
CONVERSATION_FOLDER = "/workspace/project/0a1b2c3d000040008000000000000c01"


class FakeOpenHandsApi:
    """The sandbox, app-conversation and agent-profile routes of an OpenHands API.

    ``profile_start`` is how the profile route answers: ``"current"`` echoes
    the profile, ``"profiles_off"`` echoes null (Agent Profiles off),
    ``"older"`` is an app server
    without the route (FastAPI's plain 405), or a ``(status, detail)`` reply.
    ``sandbox_answer`` is what the profile route adds about the sandbox, and
    ``conversation_folder`` the folder the started conversation reports.
    """

    def __init__(
        self,
        profile_start: str | tuple[int, object] = "current",
        sandbox_answer: dict | None = None,
        conversation_folder: str | None = None,
    ):
        self.profile_start = profile_start
        self.sandbox_answer = sandbox_answer or {}
        self.conversation_folder = conversation_folder
        self.plain_starts: list[httpx.Request] = []
        self.profile_starts: list[dict] = []
        self.conversation_starts: list[dict] = []
        self.deleted: list[str] = []

    @staticmethod
    def _sandbox(**extra) -> dict:
        return {"id": "sb-1", "status": "STARTING", "sandbox_spec_id": "spec", **extra}

    def _profile_start(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.profile_starts.append(body)
        if self.profile_start == "older":
            return httpx.Response(405, json={"detail": "Method Not Allowed"})
        if isinstance(self.profile_start, tuple):
            status, detail = self.profile_start
            return httpx.Response(status, json={"detail": detail})
        echo = {
            "current": body["agent_profile_id"],
            "profiles_off": None,
        }[self.profile_start]
        return httpx.Response(
            200, json=self._sandbox(agent_profile_id=echo, **self.sandbox_answer)
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if method == "POST" and path == PROFILE_START:
            return self._profile_start(request)
        if method == "POST" and path == PLAIN_START:
            self.plain_starts.append(request)
            return httpx.Response(200, json=self._sandbox())
        if method == "GET" and path == PLAIN_START:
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
        if method == "DELETE" and path.startswith(f"{PLAIN_START}/"):
            self.deleted.append(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if method == "POST" and path == "/api/v1/app-conversations":
            self.conversation_starts.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"id": "task-1", "status": "READY", "app_conversation_id": "c-1"},
            )
        if method == "GET" and path == "/api/v1/app-conversations":
            profile = self.conversation_starts[-1].get("agent_profile_id")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "c-1",
                        "launched_agent_profile": (
                            {"agent_profile_id": profile} if profile else None
                        ),
                        "tags": (
                            {"archiveworkspacepath": self.conversation_folder}
                            if self.conversation_folder
                            else {}
                        ),
                    }
                ],
            )
        if method == "GET" and path == "/api/agent-profiles":
            return httpx.Response(
                200, json={"profiles": [{"id": PROFILE_ID, "name": PROFILE_NAME}]}
            )
        if method == "GET" and path == f"/api/agent-profiles/{PROFILE_NAME}":
            return httpx.Response(
                200,
                json={
                    "profile": {
                        "id": PROFILE_ID,
                        "name": PROFILE_NAME,
                        "llm_profile_ref": "default",
                    }
                },
            )
        return httpx.Response(404, json={"detail": "Not Found"})


async def _load_run(session_factory, run_id) -> AutomationRun:
    async with session_factory() as session:
        return (
            await session.execute(
                select(AutomationRun)
                .options(selectinload(AutomationRun.automation))
                .where(AutomationRun.id == run_id)
            )
        ).scalar_one()


async def _run(
    session_factory,
    *,
    agent_profile_id: str | None,
    preset_type: str | None = "prompt",
    plugin_spec: dict | None = None,
    tarball_path: str = EXTERNAL_TARBALL,
    subject_key: str | None = None,
):
    async with session_factory() as session:
        automation = Automation(
            user_id=USER_ID,
            org_id=ORG_ID,
            name="Profile sandbox",
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            tarball_path="plugin-spec://runtime" if plugin_spec else tarball_path,
            entrypoint="python main.py",
            preset_metadata={"preset_type": preset_type} if preset_type else None,
            plugin_spec=plugin_spec,
            agent_profile_id=uuid.UUID(agent_profile_id) if agent_profile_id else None,
            enabled=True,
        )
        session.add(automation)
        await session.commit()
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            started_at=utcnow(),
            subject_key=subject_key,
        )
        session.add(run)
        await session.commit()
        run_id = run.id
    return await _load_run(session_factory, run_id)


async def _dispatch(
    run,
    settings,
    session_factory,
    api: FakeOpenHandsApi,
    executed: SimpleNamespace | None = None,
):
    backend = CloudSandboxBackend(api_url=API, run=run)
    backend._poll_interval = 0
    executed = executed or SimpleNamespace(
        success=True, sandbox_id="sb-1", error=None, bash_command_id="cmd-1"
    )
    mint_key = AsyncMock(return_value="run-key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle)) as client:
        with (
            patch("openhands.automation.dispatcher.get_backend", return_value=backend),
            patch(
                "openhands.automation.backends.cloud.get_api_key_for_automation_run",
                new=mint_key,
            ),
            patch("openhands.automation.dispatcher.upload_files", new=AsyncMock()),
            patch(
                "openhands.automation.dispatcher._download_internal_tarball",
                new=AsyncMock(return_value=STORED_PRESET),
            ),
            patch(
                "openhands.automation.dispatcher.execute_in_context",
                new=AsyncMock(return_value=executed),
            ) as execute,
        ):
            await _execute_run(run, settings, session_factory, client)
    async with session_factory() as session:
        updated = await session.get(AutomationRun, run.id)
    return SimpleNamespace(run=updated, execute=execute)


def _assert_failed_before_allocation(api, result, *, code, status_code):
    assert api.plain_starts == []
    assert api.deleted == []
    assert api.conversation_starts == []
    result.execute.assert_not_awaited()
    assert result.run.status == AutomationRunStatus.FAILED
    assert result.run.sandbox_id is None
    detail = result.run.status_detail
    assert (detail["code"], detail["status_code"]) == (code, status_code)
    assert detail["transient"] is False
    assert detail["operation"] == "get_execution_context"


@pytest.mark.parametrize("preset_type", ["prompt", None], ids=["preset", "custom"])
async def test_the_selected_profile_picks_the_sandbox_and_the_conversation(
    async_session_factory, mock_settings, preset_type
):
    api = FakeOpenHandsApi()
    run = await _run(
        async_session_factory, agent_profile_id=PROFILE_ID, preset_type=preset_type
    )

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert [start["agent_profile_id"] for start in api.profile_starts] == [PROFILE_ID]
    assert api.plain_starts == []
    if preset_type:
        [start] = api.conversation_starts
        assert (start["sandbox_id"], start["agent_profile_id"]) == ("sb-1", PROFILE_ID)
    else:
        # A custom run starts no conversation through the app server.
        assert api.conversation_starts == []
    assert result.run.status == AutomationRunStatus.RUNNING
    result.execute.assert_awaited_once()


@pytest.mark.parametrize(
    ("preset_type", "subject_key", "follows"),
    [("prompt", None, True), (None, None, False), ("prompt", "acme/api/1", False)],
    ids=["preset", "custom", "continues-a-conversation"],
)
async def test_only_a_new_conversation_the_app_server_starts_follows_the_sandbox_option(
    async_session_factory, mock_settings, preset_type, subject_key, follows
):
    api = FakeOpenHandsApi()
    run = await _run(
        async_session_factory,
        agent_profile_id=PROFILE_ID,
        preset_type=preset_type,
        subject_key=subject_key,
    )

    await _dispatch(run, mock_settings, async_session_factory, api)

    [start] = api.profile_starts
    assert start.get("allow_shared_sandbox", False) is follows


async def test_a_run_in_a_shared_sandbox_keeps_to_folders_of_its_own(
    async_session_factory, mock_settings
):
    api = FakeOpenHandsApi(
        sandbox_answer=JOINED, conversation_folder=CONVERSATION_FOLDER
    )
    run = await _run(
        async_session_factory,
        agent_profile_id=PROFILE_ID,
        tarball_path=build_internal_url(uuid.uuid4()),
    )

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    started = result.execute.await_args.kwargs
    assert started["work_dir"] == f"/workspace/.automation/runs/{run.id}"
    assert started["remove_work_dir_on_exit"] is True
    assert started["env_vars"]["AUTOMATION_WORKSPACE_DIR"] == CONVERSATION_FOLDER


async def test_a_run_in_a_shared_sandbox_is_recorded_with_its_conversation(
    async_session_factory, mock_settings
):
    """Ending the run later stops its own work and leaves the sandbox."""
    api = FakeOpenHandsApi(
        sandbox_answer=JOINED, conversation_folder=CONVERSATION_FOLDER
    )
    run = await _run(
        async_session_factory,
        agent_profile_id=PROFILE_ID,
        tarball_path=build_internal_url(uuid.uuid4()),
    )

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    recorded = result.run
    assert (recorded.sandbox_id, recorded.sandbox_shared) == ("sb-1", True)
    assert recorded.conversation_id == "c-1"


@pytest.mark.parametrize(
    ("conversation_folder", "stored", "code"),
    [
        (None, True, "shared_sandbox_folder_missing"),
        (CONVERSATION_FOLDER, False, "shared_sandbox_runner_unsupported"),
    ],
    ids=["no-folder-reported", "runner-the-service-cannot-read"],
)
async def test_a_run_that_cannot_keep_to_its_own_folder_fails_and_the_sandbox_stays(
    async_session_factory, mock_settings, conversation_folder, stored, code
):
    api = FakeOpenHandsApi(
        sandbox_answer=JOINED, conversation_folder=conversation_folder
    )
    run = await _run(
        async_session_factory,
        agent_profile_id=PROFILE_ID,
        tarball_path=build_internal_url(uuid.uuid4()) if stored else EXTERNAL_TARBALL,
    )

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert result.run.status == AutomationRunStatus.FAILED
    assert result.run.status_detail["code"] == code
    assert api.deleted == []
    result.execute.assert_not_awaited()


async def test_an_app_server_that_ignores_the_option_gives_the_run_its_own_sandbox(
    async_session_factory, mock_settings
):
    """An earlier app server answers without ``shared``: nothing changes."""
    api = FakeOpenHandsApi()
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert result.execute.await_args.kwargs["work_dir"] == "/workspace/project"
    assert result.run.sandbox_shared is None


async def test_without_a_profile_the_sandbox_start_is_unchanged(
    async_session_factory, mock_settings
):
    api = FakeOpenHandsApi()
    run = await _run(async_session_factory, agent_profile_id=None)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    [start] = api.plain_starts
    assert (start.url.params, start.content) == (httpx.QueryParams(), b"")
    assert api.profile_starts == []
    assert "agent_profile_id" not in api.conversation_starts[0]
    assert result.run.status == AutomationRunStatus.RUNNING
    result.execute.assert_awaited_once()


async def test_profiles_off_keeps_the_usual_launch_and_logs_it(
    async_session_factory, mock_settings, caplog
):
    """A null echo is an app server with Agent Profiles off, not an old one."""
    caplog.set_level(logging.INFO, logger="openhands.automation.backends.cloud")
    api = FakeOpenHandsApi(profile_start="profiles_off")
    run = await _run(
        async_session_factory, agent_profile_id=PROFILE_ID, preset_type=None
    )

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.profile_starts == [{"agent_profile_id": PROFILE_ID}]
    assert api.deleted == []
    assert api.conversation_starts == []
    assert result.run.status == AutomationRunStatus.RUNNING
    result.execute.assert_awaited_once()
    assert "agent_profile_sandbox_not_applied" in caplog.text


@pytest.mark.parametrize(
    "reply",
    [(405, "Method Not Allowed"), (404, "Not Found")],
    ids=["405", "404"],
)
async def test_an_older_api_fails_the_run_before_allocating(
    async_session_factory, mock_settings, reply
):
    status, plain_detail = reply
    api = FakeOpenHandsApi(
        profile_start="older" if status == 405 else (status, plain_detail)
    )
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.profile_starts) == 1  # not retried
    _assert_failed_before_allocation(
        api, result, code="agent_profile_sandbox_unsupported", status_code=status
    )
    assert "upgrade OpenHands" in result.run.error_detail


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (404, {"code": "agent_profile_not_found"}),
        (
            422,
            {
                "code": "agent_profile_sandbox_spec_unavailable",
                "message": "Sandbox spec 'gone' of the selected Agent Profile "
                "is not available.",
            },
        ),
        (
            422,
            {
                "code": "unresolved_profile_references",
                "message": "LLM profile 'missing-llm' not found",
                "llm_profile_ref": "missing-llm",
            },
        ),
    ],
    ids=["profile-not-found", "spec-unavailable", "unresolved-reference"],
)
async def test_a_refused_profile_fails_with_the_servers_code_and_message(
    async_session_factory, mock_settings, status, detail
):
    api = FakeOpenHandsApi(profile_start=(status, detail))
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.profile_starts) == 1  # not retried
    _assert_failed_before_allocation(
        api, result, code=detail["code"], status_code=status
    )
    expected = (
        f"OpenHands refused to start a sandbox for agent profile {PROFILE_ID} "
        f"(HTTP {status}, {detail['code']})"
    )
    if "message" in detail:
        expected += f": {detail['message']}"
    assert result.run.error_detail == expected


async def test_a_server_error_stays_transient(async_session_factory, mock_settings):
    api = FakeOpenHandsApi(
        profile_start=(503, {"code": "agent_profile_store_unavailable"})
    )
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert result.run.status == AutomationRunStatus.FAILED
    assert result.run.error_detail == "Failed to get execution context"
    assert result.run.status_detail["transient"] is True
    assert api.plain_starts == []
    result.execute.assert_not_awaited()


async def test_the_daily_sandbox_quota_still_skips_the_run(
    async_session_factory, mock_settings
):
    api = FakeOpenHandsApi(
        profile_start=(
            429,
            {"error": "DAILY_SANDBOX_LIMIT_REACHED", "message": "Daily limit"},
        )
    )
    run = await _run(async_session_factory, agent_profile_id=PROFILE_ID)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.profile_starts) == 1
    assert result.run.status == AutomationRunStatus.SKIPPED
    assert result.run.status_detail["kind"] == "daily_sandbox_limit"


@pytest.fixture
def script_plugin(tmp_path: Path) -> str:
    """A script-runner plugin that requires an agent profile."""
    root = tmp_path / "plugin"
    (root / ".plugin").mkdir(parents=True)
    (root / ".plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "profiled-script",
                "version": "0.1.0",
                "automation": {
                    "schema_version": "openhands.automation.plugin.v1",
                    "entrypoint": {"runner": "script", "command": "bash run.sh"},
                    "runtime": {
                        "agent_profile": {
                            "required": True,
                            "default_name": PROFILE_NAME,
                        }
                    },
                },
            }
        )
    )
    (root / "run.sh").write_text("echo ran\n")
    return str(root)


async def test_a_plugin_spec_script_run_starts_on_its_resolved_profile(
    async_session_factory, mock_settings, script_plugin
):
    """The real preflight resolves the profile through the API; the sandbox
    start sends that id. Script runs start no app-server conversation."""
    from openhands.automation.utils.model_profiles import clear_agent_profile_cache

    clear_agent_profile_cache()
    real_build = plugin_specs.build_execution_payload

    async def build_with_a_local_source(**kwargs):
        # The plugin is a local directory, which only local mode accepts.
        return await real_build(**{**kwargs, "allow_local_sources": True})

    api = FakeOpenHandsApi()
    run = await _run(
        async_session_factory,
        agent_profile_id=PROFILE_ID,
        preset_type=None,
        plugin_spec={"plugin": {"source": script_plugin}, "config": {}},
    )

    with (
        patch(
            "openhands.automation.dispatcher.build_execution_payload",
            new=build_with_a_local_source,
        ),
        patch(
            "openhands.automation.dispatcher._fetch_plugins_on_agent_server",
            new=AsyncMock(return_value=[]),
        ),
    ):
        result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.profile_starts == [{"agent_profile_id": PROFILE_ID}]
    assert api.plain_starts == []
    assert api.conversation_starts == []
    assert result.run.status == AutomationRunStatus.RUNNING
    assert result.run.resolved_runtime["runner"] == "script"
    assert result.run.resolved_runtime["agent_profile_id"] == PROFILE_ID
    result.execute.assert_awaited_once()


async def test_a_draft_test_run_starts_on_the_drafts_profile(
    async_client,
    async_session,
    async_session_factory,
    mock_settings,
    agent_profiles_api,
    tmp_path,
):
    """A draft materialized and dispatched through the draft API."""
    app.dependency_overrides[get_file_store] = lambda: LocalFileStore(
        str(tmp_path / "storage")
    )
    try:
        created = await async_client.post(
            "/api/automation/v1/drafts",
            json={
                "endpoint": "/v1",
                "draft": {
                    "name": "Profiled custom draft",
                    "entrypoint": "python main.py",
                    "tarball_path": "https://tarballs.test/run.tar.gz",
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                    "agent_profile_id": agent_profiles_api.profile_id,
                },
            },
            headers=agent_profiles_api.caller_auth,
        )
        assert created.status_code == 201, created.text
        assert created.json()["dispatchable"] is True, created.text
        dispatched = await async_client.post(
            f"/api/automation/v1/drafts/{created.json()['id']}/dispatch",
            headers=agent_profiles_api.caller_auth,
        )
        assert dispatched.status_code == 201, dispatched.text
        # The API's request session; the dispatcher reads with its own.
        await async_session.commit()
    finally:
        app.dependency_overrides.pop(get_file_store, None)
    run = await _load_run(async_session_factory, uuid.UUID(dispatched.json()["id"]))
    async with async_session_factory() as session:
        claimed = await session.get(AutomationRun, run.id)
        claimed.status = AutomationRunStatus.RUNNING
        claimed.started_at = utcnow()
        await session.commit()
    run = await _load_run(async_session_factory, run.id)
    api = FakeOpenHandsApi()

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.profile_starts == [{"agent_profile_id": agent_profiles_api.profile_id}]
    assert api.plain_starts == []
    assert result.run.status == AutomationRunStatus.RUNNING
    result.execute.assert_awaited_once()
