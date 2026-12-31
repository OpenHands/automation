"""Service-to-service routes for services that store a factory id, or own the
conversation an automation run started.

The OpenHands server is the first caller.

Callers authenticate with the service key in ``X-Service-API-Key``, exactly like
``usage_router``: this service's ``AUTOMATION_SERVICE_KEY`` is the value
Enterprise holds as ``AUTOMATIONS_SERVICE_KEY``.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.db import get_session
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
    Factory,
)
from openhands.automation.schemas import (
    AllHandsLookupResponse,
    FactoryLookupItem,
    FactoryLookupResponse,
)
from openhands.automation.usage_router import require_service_key


MAX_LOOKUP_FACTORY_IDS = 100

router = APIRouter(prefix="/v1/service", tags=["Service"])


@router.get("/factories", dependencies=[Depends(require_service_key)])
async def lookup_factories(
    org_id: uuid.UUID,
    ids: Annotated[
        list[uuid.UUID],
        Query(alias="id", min_length=1, max_length=MAX_LOOKUP_FACTORY_IDS),
    ],
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryLookupResponse:
    """The requested factory ids that exist in ``org_id``.

    An id that does not exist, or belongs to another org, is absent from the
    answer. It is for services that store a factory id, so they can confirm a
    factory exists and find the ids of factories that are gone.
    """
    rows = await session.execute(
        select(Factory.id, Factory.org_id).where(
            Factory.org_id == org_id, Factory.id.in_(ids)
        )
    )
    return FactoryLookupResponse(
        factories=[FactoryLookupItem(id=row.id, org_id=row.org_id) for row in rows]
    )


@router.get("/all-hands", dependencies=[Depends(require_service_key)])
async def lookup_all_hands(
    org_id: uuid.UUID,
    automation_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AllHandsLookupResponse:
    """Whether members may follow up on the conversation a run started.

    It is for the service that owns the conversation, which reads the
    automation and run ids from the conversation's tags. ``enabled`` is false
    unless the run belongs to a live automation of ``org_id`` that runs as a
    service account and has All Hands Mode on. The caller compares
    ``run_as_user_id`` with the conversation's owner, and waits while
    ``run_active`` is true: the run's own runner still drives the conversation.
    """
    row = (
        await session.execute(
            select(Automation.user_id, AutomationRun.status)
            .join(AutomationRun, AutomationRun.automation_id == Automation.id)
            .where(
                Automation.id == automation_id,
                Automation.org_id == org_id,
                Automation.deleted_at.is_(None),
                Automation.run_as_kind == AutomationRunAsKind.SERVICE,
                Automation.all_hands_mode.is_(True),
                AutomationRun.id == run_id,
            )
        )
    ).one_or_none()
    if row is None:
        return AllHandsLookupResponse(enabled=False)
    return AllHandsLookupResponse(
        enabled=True,
        run_as_user_id=row.user_id,
        run_active=row.status
        in (AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING),
    )
