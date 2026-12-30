"""A run is linked to its conversation as soon as the conversation exists.

Before, only the completion callback wrote ``automation_runs.conversation_id``,
so a RUNNING run showed no conversation and a run the watchdog ended never got
one (issue #330). When the app server starts the run's conversation the
service knows its id at dispatch, and records it then.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

from openhands.automation.models import Automation, AutomationRun, AutomationRunStatus
from openhands.automation.utils import utcnow
from openhands.automation.utils.run import record_run_conversation
from tests.test_dispatcher_agent_profile_sandbox import (
    ORG_ID,
    USER_ID,
    FakeOpenHandsApi,
    _dispatch,
    _run,
)


async def test_a_conversation_the_app_server_starts_is_linked_while_the_run_runs(
    async_session_factory, mock_settings
):
    """A run in a sandbox of its own, not only one in a shared sandbox."""
    api = FakeOpenHandsApi()
    run = await _run(async_session_factory, agent_profile_id=None)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert len(api.conversation_starts) == 1
    assert result.run.status == AutomationRunStatus.RUNNING
    assert result.run.sandbox_shared is None
    assert result.run.conversation_id == "c-1"
    env = result.execute.await_args.kwargs["env_vars"]
    assert env["AUTOMATION_CONVERSATION_ID"] == "c-1"


async def test_the_link_survives_an_entrypoint_that_fails_to_start(
    async_session_factory, mock_settings
):
    """The conversation was started before the entrypoint, so it is kept."""
    api = FakeOpenHandsApi()
    run = await _run(async_session_factory, agent_profile_id=None)
    failed = SimpleNamespace(
        success=False, sandbox_id="sb-1", error="boom", bash_command_id=None
    )

    result = await _dispatch(
        run, mock_settings, async_session_factory, api, executed=failed
    )

    assert result.run.status == AutomationRunStatus.FAILED
    assert result.run.conversation_id == "c-1"


async def test_a_run_whose_runner_creates_the_conversation_is_not_linked_at_dispatch(
    async_session_factory, mock_settings
):
    """A custom tarball creates its own conversation; its id is not known yet."""
    api = FakeOpenHandsApi()
    run = await _run(async_session_factory, agent_profile_id=None, preset_type=None)

    result = await _dispatch(run, mock_settings, async_session_factory, api)

    assert api.conversation_starts == []
    assert result.run.status == AutomationRunStatus.RUNNING
    assert result.run.conversation_id is None


async def _stored_run(session_factory, **values) -> uuid.UUID:
    async with session_factory() as session:
        automation = Automation(
            user_id=USER_ID,
            org_id=ORG_ID,
            name="Conversation link",
            trigger={"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
            tarball_path="https://tarballs.test/run.tar.gz",
            entrypoint="python main.py",
            enabled=True,
        )
        session.add(automation)
        await session.commit()
        run = AutomationRun(automation_id=automation.id, started_at=utcnow(), **values)
        session.add(run)
        await session.commit()
        return run.id


async def _conversation_of(session_factory, run_id) -> str | None:
    async with session_factory() as session:
        run = await session.get(AutomationRun, run_id)
        assert run is not None
        return run.conversation_id


async def test_recording_never_replaces_the_callbacks_id(async_session_factory):
    run_id = await _stored_run(
        async_session_factory,
        status=AutomationRunStatus.COMPLETED,
        conversation_id="from-callback",
    )

    await record_run_conversation(async_session_factory, run_id, "from-dispatch")

    assert await _conversation_of(async_session_factory, run_id) == "from-callback"


async def test_recording_links_a_run_that_already_ended(async_session_factory):
    """A run cancelled while its conversation started still started it."""
    run_id = await _stored_run(
        async_session_factory, status=AutomationRunStatus.CANCELLED
    )

    await record_run_conversation(async_session_factory, run_id, "c-1")

    assert await _conversation_of(async_session_factory, run_id) == "c-1"


async def test_a_failed_write_does_not_raise():
    broken = MagicMock(side_effect=RuntimeError("database down"))

    await record_run_conversation(broken, uuid.uuid4(), "c-1")
