"""Automation changes reach the enterprise Audit Log, and are sent until they do."""

import asyncio
import json
import logging
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openhands.automation import audit_forwarder
from openhands.automation.audit_forwarder import (
    audit_forward_loop,
    forward_pending_changes,
)
from openhands.automation.config import ServiceSettings, clear_config_cache
from openhands.automation.models import (
    Automation,
    AutomationChangeActorKind,
    AutomationChangeEvent,
    AutomationRunAsKind,
    AutomationState,
)
from openhands.automation.utils import ensure_utc, utcnow
from openhands.automation.utils.change_events import (
    SYSTEM_ACTOR,
    AuditActor,
    set_audit_actor,
)


ORG_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
USER_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
USER = AuditActor(AutomationChangeActorKind.USER, USER_ID)
OFF = {"enabled": False, "state": AutomationState.INACTIVE}
ON = {"enabled": True, "state": AutomationState.ACTIVE}


@pytest.fixture(autouse=True)
def cloud_mode(monkeypatch):
    monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
    monkeypatch.setenv("AUTOMATION_SERVICE_KEY", "test-service-key")
    monkeypatch.setenv("AUTOMATION_OPENHANDS_API_BASE_URL", "https://enterprise.test")
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture
def session_factory(dual_db_engine: AsyncEngine):
    return async_sessionmaker(
        dual_db_engine, class_=AsyncSession, expire_on_commit=False
    )


class AuditLog:
    """The enterprise server's ``POST /api/service/audit-events``.

    It answers the next requests with ``answers``, in order, and then 204.
    """

    def __init__(self, *answers: int):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.answers.pop(0) if self.answers else 204)

    @property
    def events(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


async def _create(session_factory, **overrides) -> uuid.UUID:
    async with session_factory() as session:
        set_audit_actor(session, USER)
        automation = Automation(
            user_id=USER_ID,
            org_id=ORG_ID,
            name="Daily digest",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run main.py",
            **overrides,
        )
        session.add(automation)
        await session.commit()
        return automation.id


async def _change(
    session_factory, automation_id, actor: AuditActor = USER, **values
) -> None:
    async with session_factory() as session:
        set_audit_actor(session, actor)
        automation = await session.get(Automation, automation_id)
        for column, value in values.items():
            setattr(automation, column, value)
        await session.commit()


async def _forward(session_factory, server) -> str | None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        return await forward_pending_changes(session_factory, client)


async def _pending(session_factory) -> int:
    async with session_factory() as session:
        result = await session.execute(
            select(func.count())
            .select_from(AutomationChangeEvent)
            .where(AutomationChangeEvent.audit_pending)
        )
        return result.scalar_one()


async def test_changes_are_sent_oldest_first_with_the_service_key(session_factory):
    automation_id = await _create(session_factory)
    await _change(session_factory, automation_id, name="Weekly digest")
    audit_log = AuditLog()

    problem = await _forward(session_factory, audit_log)

    assert problem is None
    assert [event["action"] for event in audit_log.events] == [
        "automation.created",
        "automation.updated",
    ]
    for request in audit_log.requests:
        assert str(request.url) == "https://enterprise.test/api/service/audit-events"
        assert request.headers["X-Service-API-Key"] == "test-service-key"
    assert await _pending(session_factory) == 0


async def test_an_edit_names_who_made_it_and_the_fields_that_changed(session_factory):
    automation_id = await _create(session_factory)
    await _change(session_factory, automation_id, name="Weekly digest")
    async with session_factory() as session:
        result = await session.execute(
            select(AutomationChangeEvent).where(
                AutomationChangeEvent.action == "update"
            )
        )
        change = result.scalar_one()
    audit_log = AuditLog()

    await _forward(session_factory, audit_log)

    event = audit_log.events[-1]
    occurred_at = datetime.fromisoformat(event.pop("occurred_at"))
    assert occurred_at == ensure_utc(change.created_at)
    assert event == {
        "event_id": str(change.id),
        "org_id": str(ORG_ID),
        "action": "automation.updated",
        "category": "automation",
        "actor_user_id": str(USER_ID),
        "target_type": "automation",
        "target_id": str(automation_id),
        "target_name": "Weekly digest",
        "changes": [{"field": "name"}],
    }


@pytest.mark.parametrize(
    ("start", "values", "action"),
    [
        ({}, OFF, "automation.disabled"),
        (OFF, ON, "automation.enabled"),
        ({}, {"deleted_at": utcnow()}, "automation.deleted"),
        ({}, {"run_as_kind": AutomationRunAsKind.SERVICE}, "automation.run_as_changed"),
    ],
)
async def test_any_other_action_is_sent_without_a_field_list(
    session_factory, start, values, action
):
    automation_id = await _create(session_factory, **start)
    await _change(session_factory, automation_id, **values)
    audit_log = AuditLog()

    await _forward(session_factory, audit_log)

    event = audit_log.events[-1]
    assert (event["action"], event["changes"]) == (action, [])


@pytest.mark.parametrize(
    ("actor", "actor_type"),
    [
        (AuditActor(AutomationChangeActorKind.GIT_SYNC), "git_sync"),
        (SYSTEM_ACTOR, "system"),
    ],
)
async def test_a_change_no_user_made_names_what_made_it(
    session_factory, actor, actor_type
):
    automation_id = await _create(session_factory)
    await _change(session_factory, automation_id, actor=actor, name="Weekly digest")
    audit_log = AuditLog()

    await _forward(session_factory, audit_log)

    event = audit_log.events[-1]
    assert (event["action"], event["actor_type"]) == ("automation.updated", actor_type)
    assert "actor_user_id" not in event


async def test_a_change_the_audit_log_has_is_not_sent_again(session_factory):
    await _create(session_factory)
    audit_log = AuditLog()
    await _forward(session_factory, audit_log)

    await _forward(session_factory, audit_log)

    assert len(audit_log.requests) == 1


# 404 is a server from before the route existed, 503 one that is restarting.
@pytest.mark.parametrize("status", [404, 503])
async def test_a_change_the_audit_log_did_not_take_is_sent_again(
    session_factory, status
):
    await _create(session_factory)
    audit_log = AuditLog(status)

    problem = await _forward(session_factory, audit_log)
    problem_after = await _forward(session_factory, audit_log)

    assert (problem, problem_after) == (f"HTTP {status}", None)
    first, again = audit_log.events
    assert first == again
    assert await _pending(session_factory) == 0


async def test_a_change_that_was_not_taken_holds_back_the_later_ones(session_factory):
    automation_id = await _create(session_factory)
    await _change(session_factory, automation_id, name="Weekly digest")
    audit_log = AuditLog(503)

    await _forward(session_factory, audit_log)

    assert [event["action"] for event in audit_log.events] == ["automation.created"]
    assert await _pending(session_factory) == 2


async def test_a_change_stays_pending_while_the_server_cannot_be_reached(
    session_factory,
):
    await _create(session_factory)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    problem = await _forward(session_factory, unreachable)

    assert problem == "ConnectError"
    assert await _pending(session_factory) == 1


async def test_a_change_refused_as_invalid_is_dropped_and_the_next_one_sent(
    session_factory, caplog
):
    automation_id = await _create(session_factory)
    await _change(session_factory, automation_id, name="Weekly digest")
    audit_log = AuditLog(422)

    problem = await _forward(session_factory, audit_log)

    assert problem is None
    assert [event["action"] for event in audit_log.events] == [
        "automation.created",
        "automation.updated",
    ]
    assert await _pending(session_factory) == 0
    assert "refused automation change" in caplog.text


async def test_a_change_to_an_automation_whose_row_is_gone_is_named_by_its_id(
    session_factory,
):
    automation_id = await _create(session_factory)
    async with session_factory() as session:
        await session.execute(delete(Automation).where(Automation.id == automation_id))
        await session.commit()
    audit_log = AuditLog()

    await _forward(session_factory, audit_log)

    (event,) = audit_log.events
    assert event["target_name"] == str(automation_id)


@pytest.mark.parametrize(
    "settings",
    [
        {
            "agent_server_url": "http://localhost:3000",
            "service_key": "test-service-key",
        },
        {"agent_server_url": "", "service_key": ""},
    ],
    ids=["local mode", "no service key"],
)
async def test_nothing_is_sent_in_local_mode_or_without_a_service_key(
    session_factory, settings
):
    await _create(session_factory)
    audit_log = AuditLog()

    async with httpx.AsyncClient(transport=httpx.MockTransport(audit_log)) as client:
        await asyncio.wait_for(
            audit_forward_loop(
                session_factory, client, ServiceSettings(**settings), asyncio.Event()
            ),
            timeout=2,
        )

    assert audit_log.requests == []
    assert await _pending(session_factory) == 1


async def test_the_loop_sends_a_change_until_the_audit_log_takes_it(
    session_factory, monkeypatch, caplog
):
    monkeypatch.setattr(audit_forwarder, "FORWARD_INTERVAL", 0.01)
    caplog.set_level(logging.INFO, logger=audit_forwarder.__name__)
    await _create(session_factory)
    audit_log = AuditLog(503, 503)
    shutdown = asyncio.Event()

    def server(request: httpx.Request) -> httpx.Response:
        response = audit_log(request)
        if response.status_code == 204:
            shutdown.set()
        return response

    settings = ServiceSettings(agent_server_url="", service_key="test-service-key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        await asyncio.wait_for(
            audit_forward_loop(session_factory, client, settings, shutdown), timeout=5
        )

    assert len(audit_log.requests) == 3
    assert await _pending(session_factory) == 0
    # An outage is logged when it starts and when it ends, not on every try.
    assert caplog.text.count("are not reaching the Audit Log") == 1
    assert "are reaching the Audit Log again" in caplog.text
