"""The sandbox a ``reuse`` automation's runs share.

Two bookkeeping columns on the automation carry it:

- ``reusable_sandbox_id``: the sandbox the runs share (the pointer).
- ``reusable_sandbox_run_id``: the run holding it (the holder). The holder
  keeps it while RUNNING, so its terminal status is the release and no exit
  path has to remember one. A run that cannot become the holder overlaps
  another and takes an ordinary sandbox of its own.

The next holder runs in the same sandbox id, so the id alone cannot tell the
run that owns the sandbox from a stale one that used to. Every step that can
end in deleting it therefore checks the pointer and the holder in one
conditional UPDATE.

Only this module reads or writes the two columns.
"""

import enum
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.config import get_settings
from openhands.automation.db import using_sqlite
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationSandboxPolicy,
)
from openhands.automation.utils.log_context import log_extra
from openhands.automation.utils.sandbox import cleanup_sandbox, get_sandbox_status


logger = logging.getLogger(__name__)


def reuses_sandbox(automation: Automation) -> bool:
    """Whether the automation's runs share one sandbox.

    ``keep_alive`` wins: the API refuses the pair, but Git sync, which does not
    carry the policy, can still import a trigger that forces ``keep_alive``.
    """
    return (
        automation.sandbox_policy == AutomationSandboxPolicy.REUSE
        and automation.keep_alive is not True
    )


@dataclass(frozen=True)
class ReusableSandboxClaim:
    """A run became the holder of its automation's reusable sandbox."""

    # The sandbox to resume. None when the automation has none yet.
    sandbox_id: str | None


class RunSandbox(enum.Enum):
    """What became of a run's sandbox when the run ended abnormally."""

    # Not the automation's reusable sandbox: the usual teardown applies.
    ORDINARY = "ordinary"
    # The reusable sandbox, left for the next run.
    KEPT = "kept"
    # The reusable sandbox, forgotten and deleted.
    DISCARDED = "discarded"


def _other_holder_is_running(run_id: uuid.UUID | None = None):
    """EXISTS: the automation's holder is RUNNING (and is not ``run_id``)."""
    holder = select(AutomationRun.id).where(
        AutomationRun.id == Automation.reusable_sandbox_run_id,
        AutomationRun.status == AutomationRunStatus.RUNNING,
    )
    if run_id is not None:
        # A run returned to the queue by a limit claims again when it restarts.
        holder = holder.where(AutomationRun.id != run_id)
    return holder.exists()


async def claim_reusable_sandbox(
    session_factory: async_sessionmaker[AsyncSession],
    automation_id: uuid.UUID,
    run_id: uuid.UUID,
) -> ReusableSandboxClaim | None:
    """Make the run the holder of its automation's reusable sandbox.

    None when another run of the automation that is still RUNNING holds it:
    this run overlaps it and must not share its sandbox. One statement checks
    and claims, so two dispatchers cannot both win.
    """
    async with session_factory() as session:
        result = await session.execute(
            update(Automation)
            .where(
                Automation.id == automation_id,
                Automation.sandbox_policy == AutomationSandboxPolicy.REUSE,
                ~_other_holder_is_running(run_id),
            )
            .values(reusable_sandbox_run_id=run_id)
            .returning(Automation.reusable_sandbox_id)
            .execution_options(synchronize_session=False)
        )
        row = result.first()
        await session.commit()
    return None if row is None else ReusableSandboxClaim(sandbox_id=row[0])


async def record_reusable_sandbox(
    session_factory: async_sessionmaker[AsyncSession],
    automation_id: uuid.UUID,
    run_id: uuid.UUID,
    sandbox_id: str,
) -> bool:
    """Make the sandbox the holder started the automation's reusable sandbox.

    False when the run is no longer the holder (a reset or a policy change
    landed while the sandbox was starting): its sandbox is then an ordinary one.
    """
    async with session_factory() as session:
        result: CursorResult = await session.execute(  # type: ignore[assignment]
            update(Automation)
            .where(
                Automation.id == automation_id,
                Automation.sandbox_policy == AutomationSandboxPolicy.REUSE,
                Automation.reusable_sandbox_run_id == run_id,
            )
            .values(reusable_sandbox_id=sandbox_id)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    return result.rowcount > 0


async def is_reusable_sandbox(
    session: AsyncSession,
    automation_id: uuid.UUID,
    sandbox_id: str | None,
    *,
    lock: bool = True,
) -> bool:
    """Whether ``sandbox_id`` is the automation's reusable sandbox.

    A run that ended normally keeps it. ``lock`` holds the automation row
    until the caller commits, so a reset cannot land between this read and the
    run's terminal write and leave a sandbox that neither deletes; pass False
    for a look that slow work follows. SQLite has no row locks; there that
    race only leaves the sandbox to the runtime's own reaper.
    """
    if not sandbox_id:
        return False
    query = select(Automation.reusable_sandbox_id).where(Automation.id == automation_id)
    if lock and not using_sqlite():
        query = query.with_for_update()
    return await session.scalar(query) == sandbox_id


async def _reusable_sandbox_of(
    session: AsyncSession, run: AutomationRun, sandbox_id: str
) -> RunSandbox | None:
    """ORDINARY or KEPT when that settles the run's sandbox; None if it holds it."""
    pointer, holder = (
        await session.execute(
            select(
                Automation.reusable_sandbox_id, Automation.reusable_sandbox_run_id
            ).where(Automation.id == run.automation_id)
        )
    ).one()
    if pointer != sandbox_id:
        return RunSandbox.ORDINARY
    return None if holder == run.id else RunSandbox.KEPT


async def release_reusable_sandbox(
    session: AsyncSession,
    run: AutomationRun,
    sandbox_id: str | None,
    get_api_key: Callable[[], Awaitable[str]],
) -> RunSandbox:
    """Settle the sandbox of a run that ended abnormally.

    A run that was cancelled, timed out or failed to dispatch may have left
    processes behind, so its holder forgets the reusable sandbox and deletes
    it: the next run then starts a new one. A sandbox the platform has paused
    is kept instead, because nothing runs in it. A stale run, whose sandbox
    another run now holds, leaves it alone.

    ``get_api_key`` must return the key of the identity the automation runs as:
    the API shows a sandbox only to its owner. Commits ``session`` when it
    forgets the sandbox, so no row lock is held across the delete.
    """
    if not sandbox_id:
        return RunSandbox.ORDINARY
    extra = log_extra(
        run_id=str(run.id), automation_id=str(run.automation_id), sandbox_id=sandbox_id
    )
    settled = await _reusable_sandbox_of(session, run, sandbox_id)
    if settled is not None:
        return settled

    api_url = get_settings().openhands_api_base_url
    try:
        api_key: str | None = await get_api_key()
    except Exception as e:
        # Without a key the sandbox can be neither checked nor deleted, but it
        # must still stop being the one the next run resumes.
        logger.warning("No API key to settle the reusable sandbox: %s", e, extra=extra)
        api_key = None
    if api_key and await get_sandbox_status(api_url, api_key, sandbox_id) == "PAUSED":
        logger.info("Reusable sandbox is paused; keeping it", extra=extra)
        return RunSandbox.KEPT

    result: CursorResult = await session.execute(  # type: ignore[assignment]
        update(Automation)
        .where(
            Automation.id == run.automation_id,
            Automation.reusable_sandbox_id == sandbox_id,
            Automation.reusable_sandbox_run_id == run.id,
        )
        .values(reusable_sandbox_id=None, reusable_sandbox_run_id=None)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        # A reset or the next run's claim landed since the read above.
        return await _reusable_sandbox_of(session, run, sandbox_id) or RunSandbox.KEPT
    await session.commit()
    logger.info("Discarding reusable sandbox after an abnormal run end", extra=extra)
    if api_key:
        await cleanup_sandbox(api_url, api_key, sandbox_id, run_id=str(run.id))
    return RunSandbox.DISCARDED


async def clear_reusable_sandbox(
    session: AsyncSession,
    automation_id: uuid.UUID,
) -> str | None:
    """Forget the automation's reusable sandbox; return it if it can be deleted.

    For a reset, a policy change, a delete and a run-as change. Returns None
    when there is no sandbox, or when a RUNNING run holds it: that run's
    sandbox is then an ordinary one, and the run's own teardown deletes it.
    The caller commits.
    """
    query = select(Automation.reusable_sandbox_id).where(Automation.id == automation_id)
    if not using_sqlite():
        query = query.with_for_update()
    sandbox_id = await session.scalar(query)

    idle: CursorResult | None = None
    if sandbox_id is not None:
        # One statement checks for a live holder and clears, so on SQLite a
        # claim cannot commit between the two.
        idle = await session.execute(  # type: ignore[assignment]
            update(Automation)
            .where(
                Automation.id == automation_id,
                Automation.reusable_sandbox_id == sandbox_id,
                ~_other_holder_is_running(),
            )
            .values(reusable_sandbox_id=None, reusable_sandbox_run_id=None)
            .execution_options(synchronize_session=False)
        )
    if idle is not None and idle.rowcount > 0:
        return sandbox_id
    await session.execute(
        update(Automation)
        .where(Automation.id == automation_id)
        .values(reusable_sandbox_id=None, reusable_sandbox_run_id=None)
        .execution_options(synchronize_session=False)
    )
    return None
