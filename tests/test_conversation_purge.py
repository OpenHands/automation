"""Tests for deleting an expired local run's conversation with its workspace."""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from openhands.automation.config import clear_config_cache
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    Base,
)
from openhands.automation.utils import conversation_cleanup, utcnow
from openhands.automation.watchdog import purge_terminal_workspaces


RETENTION = 7 * 24 * 3600
AGENT_SERVER = "http://agent-server.test:3000"
SESSION_KEY = "local-session-key"
OLD = timedelta(days=30)
RECENT = timedelta(days=1)

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def session_factory() -> AsyncGenerator[SessionFactory, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def automation_id(session_factory) -> uuid.UUID:
    automation = Automation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="test-auto",
        trigger={"type": "manual"},
        tarball_path="s3://test/tarball.tar.gz",
        entrypoint="echo hello",
    )
    async with session_factory() as session:
        session.add(automation)
        await session.commit()
    return automation.id


class FakeAgentServer:
    """One conversation's answers, plus a record of what was asked."""

    def __init__(self) -> None:
        self.get_status = 200
        self.delete_status = 200
        self.error: Exception | None = None
        self.error_on: str | None = None
        self.info: Any = {
            "execution_status": "finished",
            "updated_at": (utcnow() - OLD).isoformat(),
        }
        self.events_status = 200
        self.events: Any = {"items": [], "next_page_id": None}
        self.on_delete: Callable[[], None] | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None and self.error_on in (None, request.method):
            raise self.error
        if request.url.path.endswith("/events/search"):
            return httpx.Response(self.events_status, json=self.events)
        if request.method == "GET":
            return httpx.Response(self.get_status, json=self.info)
        assert request.method == "DELETE"
        if self.on_delete is not None:
            self.on_delete()
        return httpx.Response(self.delete_status, json={"success": True})

    @property
    def deleted(self) -> list[str]:
        return [
            request.url.path.rsplit("/", 1)[1]
            for request in self.requests
            if request.method == "DELETE"
        ]


@pytest.fixture
def agent_server(monkeypatch):
    monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", AGENT_SERVER)
    monkeypatch.setenv("AUTOMATION_AGENT_SERVER_API_KEY", SESSION_KEY)
    clear_config_cache()
    server = FakeAgentServer()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        conversation_cleanup.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(server), **kwargs),
    )
    yield server
    clear_config_cache()


@pytest.fixture
def add_run(session_factory, automation_id, tmp_path):
    """Create a run and its workspace; return both."""

    async def _add(
        *,
        age: timedelta | None = OLD,
        status: AutomationRunStatus = AutomationRunStatus.COMPLETED,
        workspace: bool = True,
        **values,
    ) -> tuple[AutomationRun, Path]:
        run = AutomationRun(
            id=uuid.uuid4(),
            automation_id=automation_id,
            status=status,
            completed_at=None if age is None else utcnow() - age,
            **values,
        )
        async with session_factory() as session:
            session.add(run)
            await session.commit()
        path = tmp_path / "automation-runs" / str(run.id)
        if workspace:
            path.mkdir(parents=True)
            (path / "output.txt").write_text("data", encoding="utf-8")
        return run, path

    return _add


@pytest.fixture
def purge(session_factory, tmp_path):
    async def _purge(**kwargs):
        return await purge_terminal_workspaces(
            session_factory, str(tmp_path), RETENTION, **kwargs
        )

    return _purge


def _conversation() -> str:
    return str(uuid.uuid4())


@pytest.mark.parametrize(
    "status",
    [
        AutomationRunStatus.COMPLETED,
        AutomationRunStatus.FAILED,
        AutomationRunStatus.CANCELLED,
    ],
)
async def test_expired_run_loses_its_conversation_and_workspace(
    agent_server, add_run, purge, status
):
    conversation_id = _conversation()
    _, path = await add_run(status=status, conversation_id=conversation_id)
    agent_server.on_delete = lambda: seen.append(path.exists())
    seen: list[bool] = []

    result = await purge()

    assert result.deleted == 1
    assert not path.exists()
    # The conversation goes first, so a failure can still be retried.
    assert seen == [True]
    url = f"{AGENT_SERVER}/api/conversations/{conversation_id}"
    assert [
        (request.method, str(request.url.copy_with(query=None)))
        for request in agent_server.requests
    ] == [("GET", url), ("GET", f"{url}/events/search"), ("DELETE", url)]
    for request in agent_server.requests:
        assert request.headers["X-Session-API-Key"] == SESSION_KEY


async def test_run_without_a_conversation_only_loses_its_workspace(
    agent_server, add_run, purge
):
    _, path = await add_run()

    assert (await purge()).deleted == 1
    assert not path.exists()
    assert agent_server.requests == []


@pytest.mark.parametrize(
    ("status", "age"),
    [
        (AutomationRunStatus.PENDING, None),
        (AutomationRunStatus.RUNNING, None),
        (AutomationRunStatus.COMPLETED, RECENT),
    ],
)
async def test_unexpired_run_keeps_everything(
    agent_server, add_run, purge, status, age
):
    _, path = await add_run(status=status, age=age, conversation_id=_conversation())

    assert (await purge()).deleted == 0
    assert path.exists()
    assert agent_server.requests == []


@pytest.mark.parametrize(
    "info",
    [
        {"execution_status": "finished", "updated_at": (utcnow() - RECENT).isoformat()},
        # An offset the database does not use, and a run that emits no events.
        {"execution_status": "idle", "updated_at": "2999-01-01T00:00:00+05:00"},
        {"execution_status": "running", "updated_at": (utcnow() - OLD).isoformat()},
    ],
    ids=["used-recently", "other-offset", "running"],
)
@pytest.mark.parametrize("subject_key", [None, "pr-1"])
async def test_conversation_in_use_keeps_everything(
    agent_server, add_run, purge, info, subject_key
):
    """Someone can go on in Canvas long after the run that opened it."""
    conversation_id = _conversation()
    _, path = await add_run(conversation_id=conversation_id, subject_key=subject_key)
    idle, agent_server.info = agent_server.info, info
    deferred: set[uuid.UUID] = set()

    result = await purge(deferred_last_cycle=deferred)

    assert (result.deleted, result.errors) == (0, 0)
    assert (path / "output.txt").exists()
    assert agent_server.deleted == []

    # Once nobody has used it for the whole period, it goes after all.
    agent_server.info = idle
    assert (await purge(deferred_last_cycle=deferred)).deleted == 1
    assert not path.exists()
    assert agent_server.deleted == ([] if subject_key else [conversation_id])


async def test_recent_event_outweighs_an_old_updated_at(agent_server, add_run, purge):
    """A Docker conversation's updated_at is stale while its container runs."""
    agent_server.events = {"items": [{"kind": "MessageEvent"}], "next_page_id": None}
    _, path = await add_run(conversation_id=_conversation())

    result = await purge()

    assert (result.deleted, result.errors) == (0, 0)
    assert path.exists()
    assert agent_server.deleted == []
    since = datetime.fromisoformat(
        agent_server.requests[-1].url.params["timestamp__gte"]
    )
    age = (utcnow() - since).total_seconds()
    assert RETENTION <= age < RETENTION + 60


@pytest.mark.parametrize(("status", "events"), [(500, {}), (200, {}), (200, [])])
async def test_unreadable_events_never_delete(
    agent_server, add_run, purge, status, events
):
    agent_server.events_status, agent_server.events = status, events
    _, path = await add_run(conversation_id=_conversation())

    assert (await purge()).errors == 1
    assert path.exists()
    assert agent_server.deleted == []


async def test_active_subject_keeps_its_conversation(agent_server, add_run, purge):
    """The next event on the subject still continues this conversation."""
    _, path = await add_run(conversation_id=_conversation(), subject_key="pr-1")

    assert (await purge()).deleted == 1
    assert not path.exists()
    assert agent_server.deleted == []


async def test_released_subject_loses_its_conversation(agent_server, add_run, purge):
    conversation_id = _conversation()
    await add_run(
        conversation_id=conversation_id,
        subject_key="pr-1",
        subject_released_at=utcnow() - OLD,
    )

    await purge()

    assert agent_server.deleted == [conversation_id]


@pytest.mark.parametrize(
    ("status", "age"),
    [
        (AutomationRunStatus.PENDING, None),
        (AutomationRunStatus.RUNNING, None),
        (AutomationRunStatus.COMPLETED, RECENT),
    ],
)
@pytest.mark.parametrize("reported", [True, False])
async def test_conversation_another_run_needs_is_kept(
    agent_server, add_run, purge, status, age, reported
):
    """Runs on one subject share a conversation; a new one may not report it yet."""
    conversation_id = _conversation()
    released = {"subject_key": "pr-1", "subject_released_at": utcnow() - OLD}
    _, old_path = await add_run(conversation_id=conversation_id, **released)
    await add_run(
        status=status,
        age=age,
        conversation_id=conversation_id if reported else None,
        **released,
    )

    await purge()

    assert agent_server.requests == []
    # The shared conversation works in the workspace of the run that opened it.
    assert old_path.exists()


async def test_unrelated_run_does_not_keep_a_conversation(agent_server, add_run, purge):
    conversation_id = _conversation()
    await add_run(conversation_id=conversation_id)
    await add_run(age=RECENT, conversation_id=_conversation())

    await purge()

    assert agent_server.deleted == [conversation_id]


async def test_missing_conversation_counts_as_cleaned(agent_server, add_run, purge):
    agent_server.get_status = agent_server.delete_status = 404
    _, path = await add_run(conversation_id=_conversation())

    result = await purge()

    assert (result.deleted, result.errors) == (1, 0)
    assert not path.exists()


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize(
    "failure",
    [500, 503, 401, httpx.ConnectError("refused"), httpx.ReadTimeout("slow")],
    ids=str,
)
async def test_failure_keeps_everything_and_is_retried(
    agent_server, add_run, purge, session_factory, failure, method
):
    if isinstance(failure, Exception):
        agent_server.error, agent_server.error_on = failure, method
    elif method == "GET":
        agent_server.get_status = failure
    else:
        agent_server.delete_status = failure
    conversation_id = _conversation()
    run, path = await add_run(conversation_id=conversation_id)
    deferred: set[uuid.UUID] = set()

    result = await purge(deferred_last_cycle=deferred)

    assert (result.deleted, result.errors) == (0, 1)
    assert (path / "output.txt").exists()
    async with session_factory() as session:
        stored = await session.get(AutomationRun, run.id)
        assert stored.conversation_id == conversation_id

    agent_server.error = None
    agent_server.get_status = agent_server.delete_status = 200
    assert (await purge(deferred_last_cycle=deferred)).deleted == 1
    assert not path.exists()
    assert agent_server.deleted[-1] == conversation_id


@pytest.mark.parametrize(
    "info",
    [{}, [], {"execution_status": "finished", "updated_at": "yesterday"}],
    ids=str,
)
async def test_unreadable_activity_never_deletes(agent_server, add_run, purge, info):
    agent_server.info = info
    _, path = await add_run(conversation_id=_conversation())

    assert (await purge()).errors == 1
    assert path.exists()
    assert agent_server.deleted == []


async def test_unreachable_server_is_asked_once_per_cycle(agent_server, add_run, purge):
    """Runs without a conversation are still purged meanwhile."""
    agent_server.error = httpx.ConnectTimeout("slow")
    kept = [(await add_run(conversation_id=_conversation()))[1] for _ in range(3)]
    _, plain = await add_run()

    result = await purge()

    assert (result.deleted, result.errors) == (1, 1)
    assert len(agent_server.requests) == 1
    assert all(path.exists() for path in kept)
    assert not plain.exists()


async def test_refused_deletion_does_not_stop_the_others(agent_server, add_run, purge):
    agent_server.delete_status = 500
    for _ in range(3):
        await add_run(conversation_id=_conversation())

    result = await purge()

    assert result.errors == 3
    assert len(agent_server.deleted) == 3


@pytest.mark.parametrize("conversation_id", ["../settings", "not-a-uuid"])
async def test_malformed_conversation_id_is_never_requested(
    agent_server, add_run, purge, conversation_id
):
    _, path = await add_run(conversation_id=conversation_id)

    assert (await purge()).deleted == 1
    assert not path.exists()
    assert agent_server.requests == []


async def test_shutdown_during_deletion_leaves_the_workspace(
    agent_server, add_run, purge
):
    shutdown = asyncio.Event()
    agent_server.on_delete = shutdown.set
    _, path = await add_run(conversation_id=_conversation())

    assert (await purge(shutdown_event=shutdown)).deleted == 0
    assert path.exists()


async def test_cloud_mode_never_deletes_a_conversation(monkeypatch, agent_server):
    monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL")
    clear_config_cache()

    with pytest.raises(ValueError, match="local mode"):
        await conversation_cleanup.delete_run_conversation(
            AutomationRun(id=uuid.uuid4()), _conversation()
        )
    assert agent_server.requests == []
