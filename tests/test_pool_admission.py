"""Concurrency-pool admission and race coverage for the dispatcher.

The tests use the production database fixture for both supported dialects
(PostgreSQL and the production-configured SQLite engine) and real dispatcher,
status and requeue transitions. Only the external execution backend is
isolated through an ``AsyncMock`` for ``_execute_run_safe``.
"""

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from openhands.automation.auth import AuthenticatedUser, AuthMethod
from openhands.automation.concurrency import lock_dispatch_admission, lock_pool_change
from openhands.automation.config import clear_config_cache
from openhands.automation.dispatcher import dispatch_pending_runs
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
    AutomationVisibility,
    ConcurrencyPool,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.run import (
    mark_run_status,
    requeue_deferred_run,
)
from openhands.automation.utils.time import ensure_utc


TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
OTHER_ORG_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")


@pytest.fixture(autouse=True)
def _clear_config_cache():
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture
def session_factory(dual_db_production_engine):
    return async_sessionmaker(
        dual_db_production_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


@pytest.fixture
def mock_client():
    return MagicMock()


def set_service_limits(
    monkeypatch,
    *,
    max_concurrent_runs: int = 0,
    defer_max_age_seconds: int = 86400,
) -> None:
    """Configure the service cap and deferral age for one dispatcher poll."""
    monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", str(max_concurrent_runs))
    monkeypatch.setenv("AUTOMATION_DEFER_MAX_AGE_SECONDS", str(defer_max_age_seconds))
    clear_config_cache()


def manager_user(org_id: uuid.UUID = TEST_ORG_ID) -> AuthenticatedUser:
    return AuthenticatedUser(
        user_id=TEST_USER_ID,
        org_id=org_id,
        email="test@example.com",
        role="owner",
        permissions=["view_automations", "manage_automations"],
        auth_method=AuthMethod.API_KEY,
        api_key="test-api-key",
    )


async def add_pool(
    session: AsyncSession,
    name: str,
    max_concurrent_runs: int,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
) -> ConcurrencyPool:
    pool = ConcurrencyPool(
        org_id=org_id,
        name=name,
        max_concurrent_runs=max_concurrent_runs,
    )
    session.add(pool)
    await session.flush()
    return pool


async def add_automation(
    session: AsyncSession,
    name: str,
    *,
    pool: ConcurrencyPool | None = None,
    pool_id: uuid.UUID | None = None,
    org_id: uuid.UUID = TEST_ORG_ID,
    enabled: bool = True,
    state: AutomationState = AutomationState.ACTIVE,
    visibility: AutomationVisibility = AutomationVisibility.ORGANIZATION,
    deleted_at=None,
) -> Automation:
    if pool is not None:
        pool_id = pool.id
    automation = Automation(
        user_id=TEST_USER_ID,
        org_id=org_id,
        name=name,
        trigger={"type": "cron", "schedule": "0 0 1 1 *", "timezone": "UTC"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="uv run main.py",
        enabled=enabled,
        state=state,
        visibility=visibility,
        deleted_at=deleted_at,
        concurrency_pool_id=pool_id,
    )
    session.add(automation)
    await session.flush()
    return automation


async def add_run(
    session: AsyncSession,
    automation: Automation,
    *,
    run_id: uuid.UUID | None = None,
    status: AutomationRunStatus = AutomationRunStatus.PENDING,
    created_at=None,
    trigger_source: str | None = "cron",
    deferred_until=None,
    event_payload=None,
    run_metadata=None,
) -> AutomationRun:
    run = AutomationRun(
        automation_id=automation.id,
        status=status,
        trigger_source=trigger_source,
        deferred_until=deferred_until,
        event_payload=event_payload,
        run_metadata=run_metadata,
    )
    if run_id is not None:
        run.id = run_id
    if created_at is not None:
        run.created_at = created_at
    if status == AutomationRunStatus.RUNNING:
        now = utcnow()
        run.started_at = now
        run.timeout_at = now + timedelta(hours=1)
    session.add(run)
    await session.flush()
    return run


async def read_runs(
    factory: async_sessionmaker[AsyncSession], run_ids
) -> dict[uuid.UUID, AutomationRun]:
    async with factory() as session:
        result = await session.execute(
            select(AutomationRun).where(AutomationRun.id.in_(list(run_ids)))
        )
        return {run.id: run for run in result.scalars().all()}


async def dispatch_and_drain(
    factory: async_sessionmaker[AsyncSession],
    settings,
    client,
    *,
    batch_size: int | None = None,
):
    """Run one real dispatcher poll while isolating only script execution."""
    with patch(
        "openhands.automation.dispatcher._execute_run_safe",
        new_callable=AsyncMock,
    ) as execute:
        dispatched = await dispatch_pending_runs(
            factory, settings, client, batch_size=batch_size
        )
        # Let the created `_execute_run_safe` tasks run against the mock.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    return dispatched, execute


async def end_running_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    status: AutomationRunStatus,
    *,
    status_detail: dict | None = None,
) -> None:
    """Advance a RUNNING run to a terminal state using the real transition."""
    async with factory() as session:
        run = await session.get(AutomationRun, run_id)
        assert run is not None
        assert run.status == AutomationRunStatus.RUNNING
        await mark_run_status(session, run, status, status_detail=status_detail)
        await session.commit()


class TestPoolAdmission:
    async def test_shared_pool_caps_two_automations_across_trigger_types(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "shared", 2)
            automation_a = await add_automation(session, "A", pool=pool)
            automation_b = await add_automation(session, "B", pool=pool)
            manual = await add_run(
                session,
                automation_a,
                created_at=now - timedelta(minutes=3),
                trigger_source="manual",
            )
            event_run = await add_run(
                session,
                automation_b,
                created_at=now - timedelta(minutes=2),
                trigger_source="event",
            )
            cron = await add_run(
                session,
                automation_a,
                created_at=now - timedelta(minutes=1),
                trigger_source="cron",
            )
            await session.commit()

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )

        assert [run.id for run in dispatched] == [manual.id, event_run.id]
        assert [call.args[0].id for call in execute.await_args_list] == [
            manual.id,
            event_run.id,
        ]

        rows = await read_runs(session_factory, [manual.id, event_run.id, cron.id])
        assert rows[manual.id].status == AutomationRunStatus.RUNNING
        assert rows[event_run.id].status == AutomationRunStatus.RUNNING
        excess = rows[cron.id]
        assert excess.status == AutomationRunStatus.PENDING
        assert excess.started_at is None
        assert excess.timeout_at is None
        assert excess.completed_at is None
        assert excess.deferred_until is None
        assert excess.deferral_count == 0
        assert excess.status_detail is None
        assert excess.current_phase is None

    async def test_overflow_run_keeps_event_payload_and_metadata_untouched(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "full", 1)
            automation = await add_automation(session, "A", pool=pool)
            running = await add_run(
                session, automation, status=AutomationRunStatus.RUNNING
            )
            overflow = await add_run(
                session,
                automation,
                created_at=now - timedelta(minutes=1),
                trigger_source="event",
                event_payload={"action": "opened", "number": 7},
                run_metadata={"note": "preserve me"},
            )
            await session.commit()
            overflow_id = overflow.id
            running_id = running.id

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )

        assert dispatched == []
        assert execute.await_count == 0
        row = (await read_runs(session_factory, [overflow_id]))[overflow_id]
        assert row.status == AutomationRunStatus.PENDING
        assert row.event_payload == {"action": "opened", "number": 7}
        assert row.run_metadata == {"note": "preserve me"}
        assert row.trigger_source == "event"
        assert row.deferred_until is None
        assert row.deferral_count == 0
        assert row.status_detail is None
        assert row.current_phase is None
        assert row.started_at is None
        assert row.timeout_at is None
        assert row.completed_at is None
        assert row.id == overflow_id
        running_row = (await read_runs(session_factory, [running_id]))[running_id]
        assert running_row.status == AutomationRunStatus.RUNNING

    async def test_same_pool_name_in_two_organizations_does_not_share_slots(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool_one = await add_pool(session, "shared", 1, org_id=TEST_ORG_ID)
            pool_two = await add_pool(session, "shared", 1, org_id=OTHER_ORG_ID)
            automation_one = await add_automation(
                session, "A", pool=pool_one, org_id=TEST_ORG_ID
            )
            automation_two = await add_automation(
                session, "A", pool=pool_two, org_id=OTHER_ORG_ID
            )
            run_one = await add_run(
                session,
                automation_one,
                created_at=now - timedelta(minutes=2),
            )
            run_two = await add_run(
                session,
                automation_two,
                created_at=now - timedelta(minutes=1),
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )

        assert [run.id for run in dispatched] == [run_one.id, run_two.id]
        rows = await read_runs(session_factory, [run_one.id, run_two.id])
        assert rows[run_one.id].status == AutomationRunStatus.RUNNING
        assert rows[run_two.id].status == AutomationRunStatus.RUNNING

    async def test_foreign_org_pool_reference_is_not_treated_as_unlimited(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            foreign_pool = await add_pool(session, "foreign", 10, org_id=OTHER_ORG_ID)
            own_pool = await add_pool(session, "own", 10, org_id=TEST_ORG_ID)
            mismatched = await add_automation(
                session, "mismatched", pool_id=foreign_pool.id, org_id=TEST_ORG_ID
            )
            valid = await add_automation(
                session, "valid", pool=own_pool, org_id=TEST_ORG_ID
            )
            mismatched_run = await add_run(
                session,
                mismatched,
                created_at=now - timedelta(minutes=2),
            )
            valid_run = await add_run(
                session,
                valid,
                created_at=now - timedelta(minutes=1),
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )

        assert [run.id for run in dispatched] == [valid_run.id]
        rows = await read_runs(session_factory, [mismatched_run.id, valid_run.id])
        assert rows[mismatched_run.id].status == AutomationRunStatus.PENDING
        assert rows[valid_run.id].status == AutomationRunStatus.RUNNING

    async def test_disabled_deleted_and_private_running_runs_still_occupy_slots(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool_deleted = await add_pool(session, "deleted", 1)
            automation_deleted = await add_automation(
                session,
                "deleted",
                pool=pool_deleted,
                visibility=AutomationVisibility.PRIVATE,
                deleted_at=now,
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            waiting_deleted_automation = await add_automation(
                session, "waiting-deleted", pool=pool_deleted
            )
            run_running_deleted = await add_run(
                session, automation_deleted, status=AutomationRunStatus.RUNNING
            )
            waiting_deleted = await add_run(
                session,
                waiting_deleted_automation,
                created_at=now - timedelta(minutes=4),
            )

            pool_disabled = await add_pool(session, "disabled", 1)
            automation_disabled = await add_automation(
                session,
                "disabled",
                pool=pool_disabled,
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            waiting_disabled_automation = await add_automation(
                session, "waiting-disabled", pool=pool_disabled
            )
            await add_run(
                session, automation_disabled, status=AutomationRunStatus.RUNNING
            )
            waiting_disabled = await add_run(
                session,
                waiting_disabled_automation,
                created_at=now - timedelta(minutes=3),
            )

            pool_active = await add_pool(session, "active", 1)
            automation_active = await add_automation(
                session, "active", pool=pool_active
            )
            waiting_active_automation = await add_automation(
                session, "waiting-active", pool=pool_active
            )
            await add_run(
                session, automation_active, status=AutomationRunStatus.RUNNING
            )
            waiting_active = await add_run(
                session,
                waiting_active_automation,
                created_at=now - timedelta(minutes=2),
            )
            await session.commit()

            run_running_deleted_id = run_running_deleted.id
            waiting_ids = [
                waiting_deleted.id,
                waiting_disabled.id,
                waiting_active.id,
            ]

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []
        rows = await read_runs(session_factory, waiting_ids)
        assert all(row.status == AutomationRunStatus.PENDING for row in rows.values())

        # Finishing the archived automation's active run frees its pool slot
        # again, and only the waiting run in that pool can proceed.
        await end_running_run(
            session_factory, run_running_deleted_id, AutomationRunStatus.COMPLETED
        )
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [waiting_deleted.id]
        rows = await read_runs(session_factory, waiting_ids)
        assert rows[waiting_deleted.id].status == AutomationRunStatus.RUNNING
        assert rows[waiting_disabled.id].status == AutomationRunStatus.PENDING
        assert rows[waiting_active.id].status == AutomationRunStatus.PENDING

    async def test_pool_budget_skips_exhausted_pool_for_newer_pools_same_pass(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        """A full pool with 2*batch_size+1 older runs must not stall others."""
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        batch_size = 2
        async with session_factory() as session:
            full_pool = await add_pool(session, "full", 1)
            second_pool = await add_pool(session, "second", 1)
            automation_full = await add_automation(session, "full", pool=full_pool)
            automation_second = await add_automation(
                session, "second", pool=second_pool
            )
            automation_unpooled = await add_automation(session, "unpooled")
            await add_run(session, automation_full, status=AutomationRunStatus.RUNNING)
            older_ids = []
            for minutes_ago in range(10, 5, -1):
                run = await add_run(
                    session,
                    automation_full,
                    created_at=now - timedelta(minutes=minutes_ago),
                )
                older_ids.append(run.id)
            assert len(older_ids) == 2 * batch_size + 1
            second_run = await add_run(
                session,
                automation_second,
                created_at=now - timedelta(minutes=4),
            )
            unpooled_run = await add_run(
                session,
                automation_unpooled,
                created_at=now - timedelta(minutes=3),
            )
            await session.commit()

        dispatched, execute = await dispatch_and_drain(
            session_factory,
            mock_settings,
            mock_client,
            batch_size=batch_size,
        )

        assert [run.id for run in dispatched] == [
            second_run.id,
            unpooled_run.id,
        ]
        assert execute.await_count == 2
        rows = await read_runs(
            session_factory, [*older_ids, second_run.id, unpooled_run.id]
        )
        assert all(
            rows[run_id].status == AutomationRunStatus.PENDING for run_id in older_ids
        )
        assert all(rows[run_id].deferral_count == 0 for run_id in older_ids)
        assert rows[second_run.id].status == AutomationRunStatus.RUNNING
        assert rows[unpooled_run.id].status == AutomationRunStatus.RUNNING

    async def test_pool_budget_exhausted_within_page_continues_to_next_page(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        """Only one slot remains in pool1, exhausted by the second candidate."""
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        batch_size = 2
        async with session_factory() as session:
            pool_one = await add_pool(session, "one", 2)
            pool_two = await add_pool(session, "two", 1)
            automation_one = await add_automation(session, "one", pool=pool_one)
            automation_two = await add_automation(session, "two", pool=pool_two)
            automation_unassigned = await add_automation(session, "unassigned")
            await add_run(session, automation_one, status=AutomationRunStatus.RUNNING)
            one_a = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=6)
            )
            one_b = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=5)
            )
            one_c = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=4)
            )
            two_run = await add_run(
                session, automation_two, created_at=now - timedelta(minutes=3)
            )
            unassigned = await add_run(
                session, automation_unassigned, created_at=now - timedelta(minutes=2)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory,
            mock_settings,
            mock_client,
            batch_size=batch_size,
        )

        assert [run.id for run in dispatched] == [one_a.id, two_run.id]
        rows = await read_runs(
            session_factory,
            [one_a.id, one_b.id, one_c.id, two_run.id, unassigned.id],
        )
        assert rows[one_a.id].status == AutomationRunStatus.RUNNING
        assert rows[two_run.id].status == AutomationRunStatus.RUNNING
        assert rows[one_b.id].status == AutomationRunStatus.PENDING
        assert rows[one_c.id].status == AutomationRunStatus.PENDING
        assert rows[unassigned.id].status == AutomationRunStatus.PENDING

    async def test_pagination_excludes_exhausted_pool_but_keeps_unassigned(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool_one = await add_pool(session, "one", 2)
            automation_one = await add_automation(session, "one", pool=pool_one)
            automation_free = await add_automation(session, "free")
            await add_run(session, automation_one, status=AutomationRunStatus.RUNNING)
            one_a = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=6)
            )
            one_b = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=5)
            )
            one_c = await add_run(
                session, automation_one, created_at=now - timedelta(minutes=4)
            )
            free_run = await add_run(
                session, automation_free, created_at=now - timedelta(minutes=3)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=2
        )

        assert [run.id for run in dispatched] == [one_a.id, free_run.id]
        rows = await read_runs(
            session_factory,
            [one_a.id, one_b.id, one_c.id, free_run.id],
        )
        assert rows[one_a.id].status == AutomationRunStatus.RUNNING
        assert rows[free_run.id].status == AutomationRunStatus.RUNNING
        assert rows[one_b.id].status == AutomationRunStatus.PENDING
        assert rows[one_c.id].status == AutomationRunStatus.PENDING

    async def test_equal_created_at_ties_break_by_id_across_pagination(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        tied = utcnow() - timedelta(minutes=1)
        async with session_factory() as session:
            pool_one = await add_pool(session, "one", 1)
            pool_two = await add_pool(session, "two", 1)
            automation_one = await add_automation(session, "one", pool=pool_one)
            automation_two = await add_automation(session, "two", pool=pool_two)
            automation_free = await add_automation(session, "free")
            one_a = await add_run(
                session,
                automation_one,
                run_id=uuid.UUID(int=1),
                created_at=tied,
            )
            one_b = await add_run(
                session,
                automation_one,
                run_id=uuid.UUID(int=2),
                created_at=tied,
            )
            two_run = await add_run(
                session,
                automation_two,
                run_id=uuid.UUID(int=3),
                created_at=tied,
            )
            free_run = await add_run(
                session,
                automation_free,
                run_id=uuid.UUID(int=4),
                created_at=tied,
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=2
        )

        assert [run.id for run in dispatched] == [one_a.id, two_run.id]
        rows = await read_runs(
            session_factory,
            [one_a.id, one_b.id, two_run.id, free_run.id],
        )
        assert rows[one_a.id].status == AutomationRunStatus.RUNNING
        assert rows[two_run.id].status == AutomationRunStatus.RUNNING
        assert rows[one_b.id].status == AutomationRunStatus.PENDING
        assert rows[free_run.id].status == AutomationRunStatus.PENDING

    async def test_no_pools_and_global_zero_preserves_existing_batch_behavior(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            automation = await add_automation(session, "plain")
            oldest = await add_run(
                session, automation, created_at=now - timedelta(minutes=3)
            )
            middle = await add_run(
                session, automation, created_at=now - timedelta(minutes=2)
            )
            newest = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=2
        )

        assert [run.id for run in dispatched] == [oldest.id, middle.id]
        rows = await read_runs(session_factory, [oldest.id, middle.id, newest.id])
        assert rows[oldest.id].status == AutomationRunStatus.RUNNING
        assert rows[middle.id].status == AutomationRunStatus.RUNNING
        assert rows[newest.id].status == AutomationRunStatus.PENDING

    @pytest.mark.parametrize("pooled_is_older", [True, False])
    async def test_global_cap_still_applies_with_free_pool_slots(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
        pooled_is_older,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=1)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "roomy", 5)
            pooled = await add_automation(session, "pooled", pool=pool)
            unpooled = await add_automation(session, "unpooled")
            if pooled_is_older:
                first = await add_run(
                    session, pooled, created_at=now - timedelta(minutes=2)
                )
                second = await add_run(
                    session, unpooled, created_at=now - timedelta(minutes=1)
                )
            else:
                first = await add_run(
                    session, unpooled, created_at=now - timedelta(minutes=2)
                )
                second = await add_run(
                    session, pooled, created_at=now - timedelta(minutes=1)
                )
            await session.commit()

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [first.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [first.id, second.id])
        assert rows[first.id].status == AutomationRunStatus.RUNNING
        assert rows[second.id].status == AutomationRunStatus.PENDING

        await end_running_run(session_factory, first.id, AutomationRunStatus.COMPLETED)
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [second.id]

    @pytest.mark.parametrize("running_is_pooled", [True, False])
    async def test_global_cap_counts_running_runs_with_and_without_pool(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
        running_is_pooled,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=1)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "roomy", 5)
            running_automation = (
                await add_automation(session, "running", pool=pool)
                if running_is_pooled
                else await add_automation(session, "running")
            )
            waiting_automation = (
                await add_automation(session, "waiting")
                if running_is_pooled
                else await add_automation(session, "waiting", pool=pool)
            )
            running = await add_run(
                session, running_automation, status=AutomationRunStatus.RUNNING
            )
            waiting = await add_run(session, waiting_automation, created_at=now)
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []

        await end_running_run(
            session_factory, running.id, AutomationRunStatus.COMPLETED
        )
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [waiting.id]

    async def test_pending_filters_with_pools(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "queue", 10)
            active = await add_automation(session, "active", pool=pool)
            inactive = await add_automation(
                session,
                "inactive",
                pool=pool,
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            deleted = await add_automation(
                session, "deleted", pool=pool, deleted_at=now
            )
            cancelled = await add_automation(session, "cancelled", pool=pool)

            active_cron = await add_run(
                session, active, created_at=now - timedelta(minutes=9)
            )
            inactive_manual = await add_run(
                session,
                inactive,
                created_at=now - timedelta(minutes=8),
                trigger_source="manual",
            )
            inactive_cron = await add_run(
                session,
                inactive,
                created_at=now - timedelta(minutes=7),
                trigger_source="cron",
            )
            deleted_manual = await add_run(
                session,
                deleted,
                created_at=now - timedelta(minutes=6),
                trigger_source="manual",
            )
            deleted_cron = await add_run(
                session,
                deleted,
                created_at=now - timedelta(minutes=5),
                trigger_source="cron",
            )
            future_deferred = await add_run(
                session,
                active,
                created_at=now - timedelta(minutes=4),
                deferred_until=now + timedelta(hours=1),
            )
            due_deferred = await add_run(
                session,
                active,
                created_at=now - timedelta(minutes=3),
                deferred_until=now - timedelta(seconds=1),
            )
            cancelled_run = await add_run(
                session,
                cancelled,
                status=AutomationRunStatus.CANCELLED,
                created_at=now - timedelta(minutes=2),
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [
            active_cron.id,
            inactive_manual.id,
            due_deferred.id,
        ]

        rows = await read_runs(
            session_factory,
            [
                active_cron.id,
                inactive_manual.id,
                inactive_cron.id,
                deleted_manual.id,
                deleted_cron.id,
                future_deferred.id,
                due_deferred.id,
                cancelled_run.id,
            ],
        )
        for run_id, status in (
            (active_cron.id, AutomationRunStatus.RUNNING),
            (inactive_manual.id, AutomationRunStatus.RUNNING),
            (due_deferred.id, AutomationRunStatus.RUNNING),
            (inactive_cron.id, AutomationRunStatus.PENDING),
            (deleted_manual.id, AutomationRunStatus.PENDING),
            (deleted_cron.id, AutomationRunStatus.PENDING),
            (future_deferred.id, AutomationRunStatus.PENDING),
            (cancelled_run.id, AutomationRunStatus.CANCELLED),
        ):
            assert rows[run_id].status == status
        assert rows[due_deferred.id].deferred_until is None
        assert ensure_utc(rows[future_deferred.id].deferred_until) == (
            now + timedelta(hours=1)
        )
        assert rows[future_deferred.id].deferral_count == 0
        assert rows[cancelled_run.id].started_at is None
        assert rows[deleted_manual.id].started_at is None


class TestPoolLimitChanges:
    async def test_limit_4_to_2_and_increase_apply_without_restart(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "changing", 4)
            automation = await add_automation(session, "A", pool=pool)
            runs = []
            for minutes_ago in range(6, 0, -1):
                runs.append(
                    await add_run(
                        session,
                        automation,
                        created_at=now - timedelta(minutes=minutes_ago),
                    )
                )
            await session.commit()
            pool_id = pool.id
            run_ids = [run.id for run in runs]

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == run_ids[:4]

        async with session_factory() as session:
            await session.execute(
                update(ConcurrencyPool)
                .where(ConcurrencyPool.id == pool_id)
                .values(max_concurrent_runs=2)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []
        rows = await read_runs(session_factory, run_ids)
        assert all(
            rows[run_id].status == AutomationRunStatus.RUNNING for run_id in run_ids[:4]
        )
        assert all(
            rows[run_id].status == AutomationRunStatus.PENDING for run_id in run_ids[4:]
        )

        async with session_factory() as session:
            await session.execute(
                update(ConcurrencyPool)
                .where(ConcurrencyPool.id == pool_id)
                .values(max_concurrent_runs=5)
            )
            await session.commit()
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [run_ids[4]]

        async with session_factory() as session:
            await session.execute(
                update(ConcurrencyPool)
                .where(ConcurrencyPool.id == pool_id)
                .values(max_concurrent_runs=6)
            )
            await session.commit()
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [run_ids[5]]

        rows = await read_runs(session_factory, run_ids)
        assert all(
            rows[run_id].status == AutomationRunStatus.RUNNING for run_id in run_ids
        )


class TestPoolConcurrencyAndRaces:
    async def test_pool_limit_change_under_admission_lock_is_observed(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "changing", 2)
            automation = await add_automation(session, "A", pool=pool)
            first = await add_run(
                session, automation, created_at=now - timedelta(minutes=2)
            )
            second = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()
            pool_id = pool.id

        async with session_factory() as writer:
            await lock_dispatch_admission(writer)
            await writer.execute(
                update(ConcurrencyPool)
                .where(ConcurrencyPool.id == pool_id)
                .values(max_concurrent_runs=1)
            )

            with patch(
                "openhands.automation.dispatcher._execute_run_safe",
                new_callable=AsyncMock,
            ) as execute:
                dispatch_task = asyncio.create_task(
                    dispatch_pending_runs(
                        session_factory, mock_settings, mock_client, batch_size=10
                    )
                )
                await asyncio.sleep(0.2)
                assert dispatch_task.done() is False
                await writer.commit()
                dispatched = await asyncio.wait_for(dispatch_task, timeout=15)
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        assert [run.id for run in dispatched] == [first.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [first.id, second.id])
        assert rows[first.id].status == AutomationRunStatus.RUNNING
        assert rows[second.id].status == AutomationRunStatus.PENDING

    async def test_two_independent_dispatchers_admit_one_run_for_last_slot(
        self,
        dual_db_production_engine,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation_a = await add_automation(session, "A", pool=pool)
            automation_b = await add_automation(session, "B", pool=pool)
            older = await add_run(
                session, automation_a, created_at=now - timedelta(minutes=2)
            )
            newer = await add_run(
                session, automation_b, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        second_factory = async_sessionmaker(
            dual_db_production_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

        with patch(
            "openhands.automation.dispatcher._execute_run_safe",
            new_callable=AsyncMock,
        ) as execute:
            first, second = await asyncio.gather(
                dispatch_pending_runs(
                    session_factory, mock_settings, mock_client, batch_size=10
                ),
                dispatch_pending_runs(
                    second_factory, mock_settings, mock_client, batch_size=10
                ),
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        dispatched_ids = [run.id for run in first] + [run.id for run in second]
        assert dispatched_ids == [older.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [older.id, newer.id])
        assert rows[older.id].status == AutomationRunStatus.RUNNING
        assert rows[newer.id].status == AutomationRunStatus.PENDING
        assert rows[newer.id].id == newer.id
        assert rows[newer.id].started_at is None

    async def test_precommit_failure_rolls_back_and_next_poll_recovers(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation = await add_automation(session, "A", pool=pool)
            older = await add_run(
                session, automation, created_at=now - timedelta(minutes=2)
            )
            newer = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        commit_error = RuntimeError("injected pre-commit failure")

        def fail_commit(_session):
            raise commit_error

        event.listen(Session, "before_commit", fail_commit)
        try:
            with patch(
                "openhands.automation.dispatcher._execute_run_safe",
                new_callable=AsyncMock,
            ) as execute:
                with pytest.raises(RuntimeError, match="injected pre-commit failure"):
                    await dispatch_pending_runs(
                        session_factory, mock_settings, mock_client, batch_size=10
                    )
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert execute.await_count == 0
        finally:
            event.remove(Session, "before_commit", fail_commit)

        rows = await read_runs(session_factory, [older.id, newer.id])
        assert rows[older.id].status == AutomationRunStatus.PENDING
        assert rows[older.id].started_at is None
        assert rows[older.id].timeout_at is None
        assert rows[older.id].deferral_count == 0
        assert rows[newer.id].status == AutomationRunStatus.PENDING

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [older.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [older.id, newer.id])
        assert rows[older.id].status == AutomationRunStatus.RUNNING
        assert rows[newer.id].status == AutomationRunStatus.PENDING
        assert rows[newer.id].deferral_count == 0

    async def test_restart_with_new_session_factory_keeps_pool_occupancy(
        self,
        dual_db_production_engine,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation = await add_automation(session, "A", pool=pool)
            first = await add_run(
                session, automation, created_at=now - timedelta(minutes=2)
            )
            second = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [first.id]

        restarted_factory = async_sessionmaker(
            dual_db_production_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        dispatched, _ = await dispatch_and_drain(
            restarted_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []
        rows = await read_runs(restarted_factory, [first.id, second.id])
        assert rows[first.id].status == AutomationRunStatus.RUNNING
        assert rows[second.id].status == AutomationRunStatus.PENDING

        await end_running_run(
            restarted_factory, first.id, AutomationRunStatus.COMPLETED
        )
        dispatched, _ = await dispatch_and_drain(
            restarted_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [second.id]

    @pytest.mark.parametrize(
        ("terminal_status", "status_detail"),
        [
            (AutomationRunStatus.COMPLETED, None),
            (AutomationRunStatus.FAILED, {"kind": "execution_error"}),
            (AutomationRunStatus.CANCELLED, None),
            (AutomationRunStatus.FAILED, {"kind": "timeout"}),
        ],
        ids=["completion", "failure", "cancel", "timeout"],
    )
    async def test_termination_paths_release_pool_slot_once(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
        terminal_status,
        status_detail,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation = await add_automation(session, "A", pool=pool)
            first = await add_run(
                session, automation, created_at=now - timedelta(minutes=2)
            )
            second = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [first.id]
        assert execute.await_count == 1

        await end_running_run(
            session_factory, first.id, terminal_status, status_detail=status_detail
        )

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [second.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [first.id, second.id])
        assert rows[first.id].status == terminal_status
        assert rows[second.id].status == AutomationRunStatus.RUNNING
        assert rows[second.id].started_at is not None
        assert rows[second.id].deferred_until is None
        assert rows[second.id].deferral_count == 0

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []
        assert execute.await_count == 0

    async def test_cloud_requeue_frees_slot_and_waits_for_its_own_deadline(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation_a = await add_automation(session, "A", pool=pool)
            automation_b = await add_automation(session, "B", pool=pool)
            requeued = await add_run(
                session, automation_a, created_at=now - timedelta(minutes=2)
            )
            follower = await add_run(
                session, automation_b, created_at=now - timedelta(minutes=1)
            )
            await session.commit()

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [requeued.id]

        deferred_until = now + timedelta(hours=1)
        async with session_factory() as session:
            run = await session.get(AutomationRun, requeued.id)
            assert run is not None
            requeued_ok = await requeue_deferred_run(
                session_factory,
                run,
                deferred_until=deferred_until,
                status_detail={"kind": "concurrency_limit", "detail": "Limit"},
            )
        assert requeued_ok is True

        rows = await read_runs(session_factory, [requeued.id])
        assert rows[requeued.id].status == AutomationRunStatus.PENDING
        assert rows[requeued.id].started_at is None
        assert rows[requeued.id].timeout_at is None
        assert rows[requeued.id].deferral_count == 1
        assert ensure_utc(rows[requeued.id].deferred_until) == deferred_until

        # The requeued run no longer holds the pool slot, so the follower can
        # start while the deferred run's own deadline is still in the future.
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [follower.id]
        rows = await read_runs(session_factory, [requeued.id, follower.id])
        assert rows[requeued.id].status == AutomationRunStatus.PENDING
        assert rows[requeued.id].deferral_count == 1
        assert ensure_utc(rows[requeued.id].deferred_until) == deferred_until
        assert rows[follower.id].status == AutomationRunStatus.RUNNING

        await end_running_run(
            session_factory, follower.id, AutomationRunStatus.COMPLETED
        )

        # The pool has capacity again, but the deferred run must not start
        # before its own deferred_until.
        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []

        async with session_factory() as session:
            await session.execute(
                update(AutomationRun)
                .where(AutomationRun.id == requeued.id)
                .values(deferred_until=utcnow() - timedelta(seconds=1))
            )
            await session.commit()

        dispatched, execute = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [requeued.id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [requeued.id])
        assert rows[requeued.id].status == AutomationRunStatus.RUNNING
        assert rows[requeued.id].started_at is not None
        assert rows[requeued.id].deferred_until is None
        assert rows[requeued.id].deferral_count == 1

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert dispatched == []

    async def test_expire_aged_deferred_runs_still_sweeps_when_pool_is_full(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(
            monkeypatch, max_concurrent_runs=0, defer_max_age_seconds=21600
        )
        now = utcnow()
        async with session_factory() as session:
            pool = await add_pool(session, "single", 1)
            automation = await add_automation(session, "A", pool=pool)
            running = await add_run(
                session, automation, status=AutomationRunStatus.RUNNING
            )
            aged = await add_run(
                session,
                automation,
                created_at=now - timedelta(hours=7),
                deferred_until=now - timedelta(minutes=5),
            )
            await session.commit()

        with patch(
            "openhands.automation.utils.run.capture_automation_event",
            new_callable=AsyncMock,
        ) as capture_event:
            dispatched, _ = await dispatch_and_drain(
                session_factory, mock_settings, mock_client, batch_size=10
            )
        assert dispatched == []
        rows = await read_runs(session_factory, [aged.id, running.id])
        assert rows[aged.id].status == AutomationRunStatus.SKIPPED
        assert rows[aged.id].status_detail["kind"] == "defer_expired"
        assert rows[running.id].status == AutomationRunStatus.RUNNING
        capture_event.assert_awaited_once()


class TestAssignmentAgainstDispatch:
    async def test_reassignment_committed_before_admission_is_observed(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            full_pool = await add_pool(session, "full", 1)
            target_pool = await add_pool(session, "target", 1)
            blocker_automation = await add_automation(
                session, "blocker", pool=full_pool
            )
            await add_run(
                session,
                blocker_automation,
                status=AutomationRunStatus.RUNNING,
            )
            moving = await add_automation(session, "moving", pool=full_pool)
            pending = await add_run(
                session, moving, created_at=now - timedelta(minutes=1)
            )
            await session.commit()
            moving_id = moving.id
            pending_id = pending.id
            target_pool_id = target_pool.id

        user = manager_user()
        async with session_factory() as writer:
            automation = await writer.get(Automation, moving_id)
            assert automation is not None
            should_write = await lock_pool_change(
                writer, user, automation, target_pool_id
            )
            assert should_write is True
            await writer.execute(
                update(Automation)
                .where(Automation.id == moving_id)
                .values(concurrency_pool_id=target_pool_id)
            )

            with patch(
                "openhands.automation.dispatcher._execute_run_safe",
                new_callable=AsyncMock,
            ) as execute:
                dispatch_task = asyncio.create_task(
                    dispatch_pending_runs(
                        session_factory, mock_settings, mock_client, batch_size=10
                    )
                )
                # The dispatcher must wait on the same admission lock before
                # deciding which pool this pending run belongs to.
                await asyncio.sleep(0.2)
                assert dispatch_task.done() is False
                await writer.commit()
                dispatched = await asyncio.wait_for(dispatch_task, timeout=15)
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        assert [run.id for run in dispatched] == [pending_id]
        assert execute.await_count == 1
        rows = await read_runs(session_factory, [pending_id])
        assert rows[pending_id].status == AutomationRunStatus.RUNNING

    async def test_assignment_change_after_dispatch_start_is_rejected(
        self,
        session_factory,
        mock_settings,
        mock_client,
        monkeypatch,
    ):
        set_service_limits(monkeypatch, max_concurrent_runs=0)
        now = utcnow()
        async with session_factory() as session:
            source_pool = await add_pool(session, "source", 2)
            target_pool = await add_pool(session, "target", 2)
            automation = await add_automation(session, "moving", pool=source_pool)
            pending = await add_run(
                session, automation, created_at=now - timedelta(minutes=1)
            )
            await session.commit()
            automation_id = automation.id
            pending_id = pending.id
            source_pool_id = source_pool.id
            target_pool_id = target_pool.id

        dispatched, _ = await dispatch_and_drain(
            session_factory, mock_settings, mock_client, batch_size=10
        )
        assert [run.id for run in dispatched] == [pending_id]

        async with session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation is not None
            with pytest.raises(HTTPException) as excinfo:
                await lock_pool_change(
                    session, manager_user(), automation, target_pool_id
                )
            assert excinfo.value.status_code == 409
            await session.rollback()

        async with session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation is not None
            assert automation.concurrency_pool_id == source_pool_id
        rows = await read_runs(session_factory, [pending_id])
        assert rows[pending_id].status == AutomationRunStatus.RUNNING
