"""Tests for the sandbox a ``reuse`` automation's runs share."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationSandboxPolicy,
)
from openhands.automation.utils import sandbox_reuse
from openhands.automation.utils.sandbox_reuse import (
    RunSandbox,
    claim_reusable_sandbox,
    clear_reusable_sandbox,
    record_reusable_sandbox,
    release_reusable_sandbox,
    reuses_sandbox,
)


TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")


@pytest.fixture
def session_factory(dual_db_engine):
    """A session factory on PostgreSQL and, in a second run, on SQLite."""
    return async_sessionmaker(
        dual_db_engine, class_=AsyncSession, expire_on_commit=False
    )


async def _automation(
    session_factory, policy=AutomationSandboxPolicy.REUSE
) -> Automation:
    async with session_factory() as session:
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Nightly build",
            trigger={"type": "cron", "schedule": "0 2 * * *", "timezone": "UTC"},
            tarball_path="https://example.com/code.tar.gz",
            entrypoint="uv run main.py",
            sandbox_policy=policy,
        )
        session.add(automation)
        await session.commit()
        return automation


async def _run(
    session_factory, automation, status=AutomationRunStatus.RUNNING
) -> AutomationRun:
    async with session_factory() as session:
        run = AutomationRun(automation_id=automation.id, status=status)
        session.add(run)
        await session.commit()
        return (
            await session.execute(
                select(AutomationRun)
                .options(selectinload(AutomationRun.automation))
                .where(AutomationRun.id == run.id)
            )
        ).scalar_one()


async def _finish(session_factory, run) -> None:
    async with session_factory() as session:
        stored = await session.get(AutomationRun, run.id)
        stored.status = AutomationRunStatus.COMPLETED
        await session.commit()


async def _holding(session_factory, automation, run, sandbox_id="sb-1") -> None:
    """Make ``run`` the holder of ``sandbox_id``, as a dispatch does."""
    assert await claim_reusable_sandbox(session_factory, automation.id, run.id)
    assert await record_reusable_sandbox(
        session_factory, automation.id, run.id, sandbox_id
    )


async def _reusable_sandbox(session_factory, automation) -> str | None:
    async with session_factory() as session:
        return await session.scalar(
            select(Automation.reusable_sandbox_id).where(Automation.id == automation.id)
        )


class TestClaimReusableSandbox:
    async def test_overlapping_run_gets_no_claim_until_the_holder_ends(
        self, session_factory
    ):
        # Arrange
        automation = await _automation(session_factory)
        holder = await _run(session_factory, automation)
        overlapping = await _run(session_factory, automation)
        await _holding(session_factory, automation, holder)

        # Act
        while_running = await claim_reusable_sandbox(
            session_factory, automation.id, overlapping.id
        )
        await _finish(session_factory, holder)
        after_it_ended = await claim_reusable_sandbox(
            session_factory, automation.id, overlapping.id
        )

        # Assert
        assert while_running is None
        assert after_it_ended is not None
        assert after_it_ended.sandbox_id == "sb-1"

    async def test_first_run_claims_with_no_sandbox_to_resume(self, session_factory):
        # Arrange
        automation = await _automation(session_factory)
        run = await _run(session_factory, automation)

        # Act
        claim = await claim_reusable_sandbox(session_factory, automation.id, run.id)

        # Assert
        assert claim is not None
        assert claim.sandbox_id is None

    async def test_run_returned_to_the_queue_claims_its_sandbox_again(
        self, session_factory
    ):
        # Arrange: a run deferred by a limit is RUNNING again when it restarts.
        automation = await _automation(session_factory)
        run = await _run(session_factory, automation)
        await _holding(session_factory, automation, run)

        # Act
        claim = await claim_reusable_sandbox(session_factory, automation.id, run.id)

        # Assert
        assert claim is not None
        assert claim.sandbox_id == "sb-1"

    async def test_automation_with_a_new_sandbox_per_run_has_nothing_to_claim(
        self, session_factory
    ):
        # Arrange
        automation = await _automation(
            session_factory, policy=AutomationSandboxPolicy.NEW
        )
        run = await _run(session_factory, automation)

        # Act
        claim = await claim_reusable_sandbox(session_factory, automation.id, run.id)

        # Assert
        assert claim is None

    def test_automation_that_keeps_sandboxes_alive_does_not_reuse_one(self):
        # Arrange: Git sync can still import this pair; the API refuses it.
        automation = MagicMock(
            sandbox_policy=AutomationSandboxPolicy.REUSE, keep_alive=True
        )

        # Act / Assert
        assert reuses_sandbox(automation) is False


class TestRecordReusableSandbox:
    async def test_run_that_lost_its_claim_to_a_reset_does_not_record_its_sandbox(
        self, session_factory
    ):
        # Arrange: the reset lands while the run's new sandbox is starting.
        automation = await _automation(session_factory)
        run = await _run(session_factory, automation)
        await claim_reusable_sandbox(session_factory, automation.id, run.id)
        async with session_factory() as session:
            await clear_reusable_sandbox(session, automation.id)
            await session.commit()

        # Act
        recorded = await record_reusable_sandbox(
            session_factory, automation.id, run.id, "sb-new"
        )

        # Assert
        assert recorded is False
        assert await _reusable_sandbox(session_factory, automation) is None


class TestReleaseReusableSandbox:
    """What an abnormal run end (cancel, timeout, failed dispatch) does."""

    @staticmethod
    async def _release(session_factory, run, sandbox_id, sandbox_status="RUNNING"):
        get_api_key = AsyncMock(return_value="run-as-key")
        with (
            patch.object(
                sandbox_reuse,
                "get_sandbox_status",
                AsyncMock(return_value=sandbox_status),
            ),
            patch.object(
                sandbox_reuse, "cleanup_sandbox", AsyncMock(return_value=True)
            ) as cleanup,
        ):
            async with session_factory() as session:
                outcome = await release_reusable_sandbox(
                    session, run, sandbox_id, get_api_key
                )
        return outcome, cleanup

    async def test_holder_discards_a_sandbox_that_may_still_run_its_processes(
        self, session_factory
    ):
        # Arrange
        automation = await _automation(session_factory)
        run = await _run(session_factory, automation)
        await _holding(session_factory, automation, run)

        # Act
        outcome, cleanup = await self._release(session_factory, run, "sb-1")

        # Assert
        assert outcome is RunSandbox.DISCARDED
        assert await _reusable_sandbox(session_factory, automation) is None
        cleanup.assert_awaited_once()
        assert cleanup.await_args_list[0].args[1:3] == ("run-as-key", "sb-1")

    async def test_holder_keeps_a_sandbox_the_platform_has_paused(
        self, session_factory
    ):
        # Arrange
        automation = await _automation(session_factory)
        run = await _run(session_factory, automation)
        await _holding(session_factory, automation, run)

        # Act
        outcome, cleanup = await self._release(
            session_factory, run, "sb-1", sandbox_status="PAUSED"
        )

        # Assert
        assert outcome is RunSandbox.KEPT
        assert await _reusable_sandbox(session_factory, automation) == "sb-1"
        cleanup.assert_not_awaited()

    async def test_stale_run_leaves_the_sandbox_the_next_run_now_holds(
        self, session_factory
    ):
        # Arrange
        automation = await _automation(session_factory)
        stale = await _run(session_factory, automation)
        await _holding(session_factory, automation, stale)
        await _finish(session_factory, stale)
        next_run = await _run(session_factory, automation)
        await claim_reusable_sandbox(session_factory, automation.id, next_run.id)

        # Act
        outcome, cleanup = await self._release(session_factory, stale, "sb-1")

        # Assert
        assert outcome is RunSandbox.KEPT
        assert await _reusable_sandbox(session_factory, automation) == "sb-1"
        cleanup.assert_not_awaited()

    async def test_overlapping_runs_sandbox_is_an_ordinary_one(self, session_factory):
        # Arrange
        automation = await _automation(session_factory)
        holder = await _run(session_factory, automation)
        await _holding(session_factory, automation, holder)
        overlapping = await _run(session_factory, automation)

        # Act
        outcome, cleanup = await self._release(session_factory, overlapping, "sb-temp")

        # Assert
        assert outcome is RunSandbox.ORDINARY
        assert await _reusable_sandbox(session_factory, automation) == "sb-1"
        cleanup.assert_not_awaited()


class TestClearReusableSandbox:
    """A reset, a change to ``new``, a delete and a run-as change."""

    @pytest.mark.parametrize(
        ("holder_status", "deletable"),
        [
            (AutomationRunStatus.COMPLETED, "sb-1"),
            (AutomationRunStatus.RUNNING, None),
        ],
        ids=["idle", "in-use"],
    )
    async def test_sandbox_can_be_deleted_only_when_no_run_is_using_it(
        self, session_factory, holder_status, deletable
    ):
        # Arrange
        automation = await _automation(session_factory)
        holder = await _run(session_factory, automation)
        await _holding(session_factory, automation, holder)
        if holder_status is AutomationRunStatus.COMPLETED:
            await _finish(session_factory, holder)

        # Act
        async with session_factory() as session:
            sandbox_id = await clear_reusable_sandbox(session, automation.id)
            await session.commit()

        # Assert: forgotten either way, so the next run starts a new sandbox.
        assert sandbox_id == deletable
        assert await _reusable_sandbox(session_factory, automation) is None
        next_run = await _run(session_factory, automation)
        claim = await claim_reusable_sandbox(
            session_factory, automation.id, next_run.id
        )
        assert claim is not None
        assert claim.sandbox_id is None
