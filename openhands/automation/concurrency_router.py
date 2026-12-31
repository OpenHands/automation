"""Organization-local capacity limits and read-time queue information."""

import sqlite3
import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.concurrency import (
    get_org_pool,
    lock_dispatch_admission,
    running_by_pool,
)
from openhands.automation.db import get_session
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
    ConcurrencyPool,
)
from openhands.automation.schemas import (
    AutomationRunResponse,
    ConcurrencyPoolCreate,
    ConcurrencyPoolListResponse,
    ConcurrencyPoolResponse,
    ConcurrencyPoolUpdate,
    PoolWait,
)
from openhands.automation.utils.time import ensure_utc, utcnow


router = APIRouter(prefix="/v1/concurrency-pools", tags=["Concurrency pools"])
_manage = require_permission("manage_automations")


async def _flush_pool(session: AsyncSession) -> None:
    try:
        await session.flush()
    except IntegrityError as exc:
        # asyncpg wraps the original exception; SQLite reports the column list.
        original = exc.orig
        duplicate = (
            "UNIQUE constraint failed: concurrency_pools.org_id, concurrency_pools.name"
        )
        if original is not None and (
            getattr(original.__cause__, "constraint_name", None)
            == "uq_concurrency_pools_org_name"
            or (
                isinstance(original, sqlite3.IntegrityError)
                and str(original) == duplicate
            )
        ):
            raise HTTPException(409, "Concurrency pool name already exists") from exc
        raise


async def _pool_usage(
    session: AsyncSession, org_id: uuid.UUID, pool_id: uuid.UUID | None = None
) -> list[ConcurrencyPoolResponse]:
    member = Automation.concurrency_pool_id
    running = AutomationRun.status == AutomationRunStatus.RUNNING
    pending = AutomationRun.status == AutomationRunStatus.PENDING
    totals = (
        select(
            member.label("pool_id"),
            func.count().filter(running).label("running"),
            func.count().filter(pending).label("pending"),
        )
        .select_from(AutomationRun)
        .join(AutomationRun.automation)
        .where(Automation.org_id == org_id, member.is_not(None), or_(running, pending))
        .group_by(member)
    )
    if pool_id is not None:
        totals = totals.where(member == pool_id)
    counts = totals.subquery()
    query = (
        select(
            ConcurrencyPool.id,
            ConcurrencyPool.name,
            ConcurrencyPool.max_concurrent_runs,
            func.coalesce(counts.c.running, 0).label("running_count"),
            func.coalesce(counts.c.pending, 0).label("pending_count"),
        )
        .outerjoin(counts, counts.c.pool_id == ConcurrencyPool.id)
        .where(ConcurrencyPool.org_id == org_id)
        .order_by(ConcurrencyPool.name, ConcurrencyPool.id)
    )
    if pool_id is not None:
        query = query.where(ConcurrencyPool.id == pool_id)
    rows = await session.execute(query)
    return [ConcurrencyPoolResponse.model_validate(row) for row in rows.mappings()]


@router.get("")
async def list_concurrency_pools(
    user: AuthenticatedUser = Depends(_manage),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ConcurrencyPoolListResponse:
    return ConcurrencyPoolListResponse(items=await _pool_usage(session, user.org_id))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_concurrency_pool(
    data: ConcurrencyPoolCreate,
    user: AuthenticatedUser = Depends(_manage),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ConcurrencyPoolResponse:
    pool = ConcurrencyPool(org_id=user.org_id, **data.model_dump())
    session.add(pool)
    await _flush_pool(session)
    return ConcurrencyPoolResponse(
        id=pool.id, **data.model_dump(), running_count=0, pending_count=0
    )


@router.patch("/{pool_id}")
async def update_concurrency_pool(
    pool_id: uuid.UUID,
    data: ConcurrencyPoolUpdate,
    user: AuthenticatedUser = Depends(_manage),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ConcurrencyPoolResponse:
    await lock_dispatch_admission(session)
    pool = await get_org_pool(session, user.org_id, pool_id, lock=True)
    if data.name is not None:
        pool.name = data.name
    if data.max_concurrent_runs is not None:
        pool.max_concurrent_runs = data.max_concurrent_runs
    await _flush_pool(session)
    return (await _pool_usage(session, user.org_id, pool_id))[0]


@router.delete("/{pool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_concurrency_pool(
    pool_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_manage),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> Response:
    await lock_dispatch_admission(session)
    pool = await get_org_pool(session, user.org_id, pool_id, lock=True)
    running = select(AutomationRun.id).where(
        AutomationRun.automation_id == Automation.id,
        AutomationRun.status == AutomationRunStatus.RUNNING,
    )
    in_use = select(Automation.id).where(
        Automation.concurrency_pool_id == pool_id,
        or_(Automation.deleted_at.is_(None), running.exists()),
    )
    if await session.scalar(select(in_use.exists())):
        raise HTTPException(409, "Concurrency pool is in use")
    await session.delete(pool)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def run_responses(
    session: AsyncSession,
    user: AuthenticatedUser,
    automation: Automation,
    runs: Sequence[AutomationRun],
) -> list[AutomationRunResponse]:
    """Decorate one automation's eligible rows with a single occupancy read."""
    responses = [AutomationRunResponse.model_validate(run) for run in runs]
    pool_id = automation.concurrency_pool_id
    if pool_id is None or automation.deleted_at is not None:
        return responses
    now = utcnow()
    active = automation.enabled and automation.state == AutomationState.ACTIVE
    waiting = [
        response
        for run, response in zip(runs, responses, strict=True)
        if run.status == AutomationRunStatus.PENDING
        and (active or run.trigger_source == "manual")
        and (run.deferred_until is None or ensure_utc(run.deferred_until) <= now)
    ]
    if not waiting:
        return responses
    counts = running_by_pool(pool_id)
    row = (
        await session.execute(
            select(
                ConcurrencyPool.name,
                counts.c.running,
                ConcurrencyPool.max_concurrent_runs,
            )
            .join(counts, counts.c.pool_id == ConcurrencyPool.id)
            .where(
                ConcurrencyPool.id == pool_id,
                ConcurrencyPool.org_id == user.org_id,
                counts.c.running >= ConcurrencyPool.max_concurrent_runs,
            )
        )
    ).one_or_none()
    if row is not None:
        wait = PoolWait()
        if "manage_automations" in user.permissions:
            wait = PoolWait(
                name=row.name,
                running_count=row.running,
                max_concurrent_runs=row.max_concurrent_runs,
            )
        for response in waiting:
            response.pool_wait = wait
    return responses
