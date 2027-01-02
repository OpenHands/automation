"""The audit hook: every ORM write of an automation records one change event."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from openhands.automation.models import (
    Automation,
    AutomationChangeActorKind,
    AutomationChangeEvent,
    AutomationRunAsKind,
    AutomationState,
    Base,
)
from openhands.automation.utils import change_events, utcnow
from openhands.automation.utils.change_events import AuditActor, set_audit_actor


ORG_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
ACTOR = AuditActor(AutomationChangeActorKind.USER, USER_ID)


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def strict(monkeypatch):
    """A flush with no actor raises, instead of logging and recording SYSTEM."""
    monkeypatch.setattr(change_events, "STRICT", True)


def _automation(**overrides) -> Automation:
    return Automation(
        user_id=USER_ID,
        org_id=ORG_ID,
        name="Audited",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="uv run main.py",
        **overrides,
    )


async def _create(session_factory) -> uuid.UUID:
    async with session_factory() as session:
        set_audit_actor(session, ACTOR)
        automation = _automation()
        session.add(automation)
        await session.commit()
        return automation.id


async def _events(session_factory, automation_id):
    async with session_factory() as session:
        result = await session.execute(
            select(AutomationChangeEvent).where(
                AutomationChangeEvent.automation_id == automation_id
            )
        )
        return result.scalars().all()


async def _last(session_factory, automation_id) -> AutomationChangeEvent:
    """The one event after the create."""
    (event,) = [
        e for e in await _events(session_factory, automation_id) if e.action != "create"
    ]
    return event


async def _update(
    session_factory, automation_id, actor: AuditActor | None = ACTOR, **values
) -> None:
    async with session_factory() as session:
        if actor is not None:
            set_audit_actor(session, actor)
        automation = await session.get(Automation, automation_id)
        for column, value in values.items():
            setattr(automation, column, value)
        await session.commit()


async def _existing(session_factory) -> uuid.UUID:
    """An automation older than broadcast events, as the migration leaves it."""
    async with session_factory() as session:
        set_audit_actor(session, ACTOR)
        automation = _automation(accepts_broadcast_events=False)
        session.add(automation)
        await session.commit()
        return automation.id


async def _accepts_broadcast_events(session_factory, automation_id) -> bool:
    async with session_factory() as session:
        automation = await session.get(Automation, automation_id)
        return automation.accepts_broadcast_events


async def test_insert_records_a_create_with_the_new_id(session_factory, strict):
    automation_id = await _create(session_factory)

    (event,) = await _events(session_factory, automation_id)
    assert event.action == "create"
    assert event.org_id == ORG_ID
    assert (event.actor_kind, event.actor_user_id) == ("user", USER_ID)
    assert "name" in event.changed_fields
    assert "updated_at" not in event.changed_fields


async def test_update_records_only_columns_whose_value_changed(session_factory, strict):
    automation_id = await _create(session_factory)

    # entrypoint is set to the value it already has.
    await _update(
        session_factory, automation_id, name="Renamed", entrypoint="uv run main.py"
    )

    event = await _last(session_factory, automation_id)
    assert (event.action, event.changed_fields) == ("update", ["name"])


async def test_same_value_or_bookkeeping_change_records_nothing(
    session_factory, strict
):
    automation_id = await _create(session_factory)

    await _update(session_factory, automation_id, name="Audited")
    await _update(session_factory, automation_id, last_polled_at=utcnow())

    assert len(await _events(session_factory, automation_id)) == 1


@pytest.mark.parametrize(
    ("values", "action"),
    [
        ({"enabled": False, "state": AutomationState.INACTIVE}, "disable"),
        ({"deleted_at": utcnow()}, "delete"),
        ({"run_as_kind": AutomationRunAsKind.SERVICE}, "run_as_change"),
    ],
)
async def test_action_follows_from_the_changed_columns(
    session_factory, strict, values, action
):
    automation_id = await _create(session_factory)

    await _update(session_factory, automation_id, **values)

    assert (await _last(session_factory, automation_id)).action == action


async def test_git_sync_actor_prefixes_the_action(session_factory, strict):
    automation_id = await _create(session_factory)

    await _update(
        session_factory,
        automation_id,
        actor=AuditActor(AutomationChangeActorKind.GIT_SYNC),
        name="From git",
    )

    event = await _last(session_factory, automation_id)
    assert (event.action, event.actor_kind, event.actor_user_id) == (
        "git_sync_update",
        "git_sync",
        None,
    )


async def test_folded_flushes_derive_the_action_from_all_their_fields(
    session_factory, strict
):
    # A code edit then an enable in one transaction is an update, not an enable
    # that hides the code change.
    automation_id = await _create(session_factory)
    await _update(
        session_factory,
        automation_id,
        enabled=False,
        state=AutomationState.INACTIVE,
    )

    async with session_factory() as session:
        set_audit_actor(session, ACTOR)
        automation = await session.get(Automation, automation_id)
        automation.entrypoint = "uv run other.py"
        await session.flush()
        automation.enabled = True
        automation.state = AutomationState.ACTIVE
        await session.commit()

    events = await _events(session_factory, automation_id)
    (folded,) = [e for e in events if e.action not in ("create", "disable")]
    assert folded.action == "update"
    assert {"entrypoint", "enabled", "state"} <= set(folded.changed_fields)


async def test_label_overrides_the_derived_action(session_factory, strict):
    automation_id = await _create(session_factory)

    async with session_factory() as session:
        set_audit_actor(session, ACTOR, action="regenerate")
        automation = await session.get(Automation, automation_id)
        automation.tarball_path = "s3://bucket/other.tar.gz"
        await session.commit()

    assert (await _last(session_factory, automation_id)).action == "regenerate"


async def test_flush_without_actor_raises_in_strict_mode(session_factory, strict):
    automation_id = await _create(session_factory)

    with pytest.raises(change_events.MissingAuditActorError):
        await _update(session_factory, automation_id, actor=None, name="No actor")


async def test_flush_without_actor_records_system_outside_strict_mode(
    session_factory, caplog
):
    automation_id = await _create(session_factory)

    await _update(session_factory, automation_id, actor=None, name="No actor")

    event = await _last(session_factory, automation_id)
    assert (event.actor_kind, event.actor_user_id) == ("system", None)
    assert "without an audit actor" in caplog.text


async def test_same_second_changes_list_newest_first_on_sqlite(session_factory, strict):
    # Issue #739: SQLite stored CURRENT_TIMESTAMP in whole seconds, so these
    # rows tied on created_at and the uuid4 tie-break shuffled them.
    automation_id = await _create(session_factory)
    columns = ["name", "description", "entrypoint", "timeout"]
    values = ["Renamed", "Described", "uv run other.py", 60]
    for column, value in zip(columns, values, strict=True):
        await _update(session_factory, automation_id, **{column: value})

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationChangeEvent)
            .where(AutomationChangeEvent.automation_id == automation_id)
            # The order GET /v1/{id}/changes uses.
            .order_by(
                AutomationChangeEvent.created_at.desc(),
                AutomationChangeEvent.id.desc(),
            )
        )
        events = result.scalars().all()

    assert [e.changed_fields for e in events[:4]] == [[c] for c in reversed(columns)]
    assert events[4].action == "create"


async def test_a_change_waits_for_the_audit_log(session_factory, strict):
    automation_id = await _create(session_factory)

    (event,) = await _events(session_factory, automation_id)
    assert event.audit_pending is True


async def test_a_core_disable_waits_for_the_audit_log(session_factory):
    automation_id = await _create(session_factory)

    async with session_factory() as session:
        automation = await session.get(Automation, automation_id)
        change_events.record_core_disable(session, automation)
        await session.commit()

    assert (await _last(session_factory, automation_id)).audit_pending is True


async def test_a_draft_is_kept_out_of_the_audit_log(session_factory, strict):
    async with session_factory() as session:
        set_audit_actor(session, ACTOR)
        draft = _automation(enabled=False, state=AutomationState.DRAFT)
        session.add(draft)
        await session.commit()

    await _update(session_factory, draft.id, name="Renamed")
    # The normal delete moves the automation out of DRAFT in the same flush.
    await _update(
        session_factory,
        draft.id,
        state=AutomationState.INACTIVE,
        deleted_at=utcnow(),
    )

    events = await _events(session_factory, draft.id)
    assert sorted(e.action for e in events) == ["create", "delete", "update"]
    assert not any(e.audit_pending for e in events)


async def test_a_new_automation_accepts_broadcast_events(session_factory, strict):
    automation_id = await _create(session_factory)

    assert await _accepts_broadcast_events(session_factory, automation_id) is True


@pytest.mark.parametrize(
    ("actor", "action"),
    [
        (ACTOR, "disable"),
        (AuditActor(AutomationChangeActorKind.SERVICE, USER_ID), "disable"),
        (change_events.GIT_SYNC_ACTOR, "git_sync_disable"),
    ],
)
async def test_a_change_someone_makes_turns_broadcast_events_on(
    session_factory, strict, actor, action
):
    automation_id = await _existing(session_factory)

    await _update(
        session_factory,
        automation_id,
        actor,
        enabled=False,
        state=AutomationState.INACTIVE,
    )

    assert await _accepts_broadcast_events(session_factory, automation_id) is True
    # It follows from the change and is not one itself: the action and the
    # fields are those of turning the automation off.
    event = await _last(session_factory, automation_id)
    assert event.action == action
    assert "accepts_broadcast_events" not in event.changed_fields


async def test_the_services_own_change_leaves_broadcast_events_off(
    session_factory, strict
):
    automation_id = await _existing(session_factory)

    await _update(
        session_factory,
        automation_id,
        change_events.SYSTEM_ACTOR,
        enabled=False,
        state=AutomationState.INACTIVE,
    )
    # Bookkeeping in a person's request (a manual run) changes nothing either.
    await _update(session_factory, automation_id, last_triggered_at=utcnow())

    assert await _accepts_broadcast_events(session_factory, automation_id) is False
