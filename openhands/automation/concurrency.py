"""Transactional admission and organization-local concurrency pool membership."""

import uuid

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from openhands.automation.auth import AuthenticatedUser
from openhands.automation.db import using_sqlite
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    ConcurrencyPool,
)


# Same key as pre-pool dispatchers, separate from conversation subject locks.
DISPATCH_ADMISSION_LOCK_ID = -0x4F48_4155_544F_0001


async def lock_dispatch_admission(session: AsyncSession) -> None:
    """Serialize capacity reads and claims until commit, before any row locks."""
    if using_sqlite():
        # Acquire the writer lock without changing a row (also across processes).
        await session.execute(text("UPDATE concurrency_pools SET name=name WHERE 1=0"))
    else:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)").bindparams(
                key=DISPATCH_ADMISSION_LOCK_ID
            )
        )


def running_by_pool(pool_id: uuid.UUID | None = None) -> Subquery:
    """Count actual work, including runs of archived or disabled automations."""
    member = Automation.concurrency_pool_id
    query = (
        select(member.label("pool_id"), func.count().label("running"))
        .select_from(AutomationRun)
        .join(AutomationRun.automation)
        .where(AutomationRun.status == AutomationRunStatus.RUNNING, member.is_not(None))
        .group_by(member)
    )
    if pool_id is not None:
        query = query.where(member == pool_id)
    return query.subquery()


async def get_org_pool(
    session: AsyncSession, org_id: uuid.UUID, pool_id: uuid.UUID, *, lock: bool = False
) -> ConcurrencyPool:
    query = select(ConcurrencyPool).where(
        ConcurrencyPool.org_id == org_id, ConcurrencyPool.id == pool_id
    )
    if lock and not using_sqlite():
        query = query.with_for_update()
    pool = await session.scalar(query.execution_options(populate_existing=True))
    if pool is None:
        raise HTTPException(404, "Concurrency pool not found")
    return pool


async def authorize_pool_change(
    session: AsyncSession, user: AuthenticatedUser, pool_id: uuid.UUID | None
) -> None:
    """Preflight before preparing a bundle. Null here means an explicit detach."""
    if "manage_automations" not in user.permissions:
        raise HTTPException(
            403, "Managing concurrency pools requires manage_automations"
        )
    if pool_id is not None:
        await get_org_pool(session, user.org_id, pool_id)


async def lock_pool_for_assignment(
    session: AsyncSession, org_id: uuid.UUID, pool_id: uuid.UUID | None
) -> None:
    """Recheck membership at insert, serializing with a concurrent DELETE."""
    if pool_id is not None:
        await lock_dispatch_admission(session)
        await get_org_pool(session, org_id, pool_id, lock=True)


async def lock_pool_change(
    session: AsyncSession,
    user: AuthenticatedUser,
    automation: Automation,
    pool_id: uuid.UUID | None,
) -> bool:
    """Return whether to write the field. Call before mutating the automation."""
    await lock_dispatch_admission(session)
    query = select(Automation).where(
        Automation.id == automation.id,
        Automation.org_id == user.org_id,
        Automation.deleted_at.is_(None),
    )
    if not using_sqlite():
        query = query.with_for_update()
    current = await session.scalar(query.execution_options(populate_existing=True))
    if current is None:
        raise HTTPException(404, "Automation not found")
    if current.concurrency_pool_id == pool_id:
        return False
    await authorize_pool_change(session, user, pool_id)
    # Separate statement: a first-pool race can wait on an unpooled dispatcher's
    # automation lock. Its RUNNING rows must be visible to this read.
    running = select(AutomationRun.id).where(
        AutomationRun.automation_id == current.id,
        AutomationRun.status == AutomationRunStatus.RUNNING,
    )
    if await session.scalar(select(running.exists())):
        raise HTTPException(
            409, "Cannot change concurrency pool while runs are running"
        )
    return True


def reject_pool_conflict(existing: Automation, pool_id: uuid.UUID | None) -> None:
    if pool_id is not None and existing.concurrency_pool_id != pool_id:
        raise HTTPException(
            409, "Template already enabled with a different concurrency pool"
        )
