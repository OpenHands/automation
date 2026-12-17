"""Service-to-service routes for Enterprise and other trusted callers.

The OpenHands server is the first caller.

Callers authenticate with the service key in ``X-Service-API-Key``, exactly like
``usage_router``: this service's ``AUTOMATION_SERVICE_KEY`` is the value
Enterprise holds as ``AUTOMATIONS_SERVICE_KEY``.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.config import get_config
from openhands.automation.db import get_session
from openhands.automation.models import Factory
from openhands.automation.schemas import FactoryLookupItem, FactoryLookupResponse
from openhands.automation.usage_router import require_service_key
from openhands.automation.utils.timeout import resolve_deployment_timeout_seconds


MAX_LOOKUP_FACTORY_IDS = 100

router = APIRouter(prefix="/v1/service", tags=["Service"])


class DeploymentTimeouts(BaseModel):
    default_run_duration: int
    max_run_duration: int


@router.get("/deployment-timeouts", dependencies=[Depends(require_service_key)])
async def get_deployment_timeouts() -> DeploymentTimeouts:
    """Report the inherited run times when no Super Admin overrides are set."""
    return DeploymentTimeouts(
        default_run_duration=resolve_deployment_timeout_seconds(None),
        max_run_duration=get_config().sandbox.max_run_duration,
    )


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
