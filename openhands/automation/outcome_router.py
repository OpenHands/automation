"""Automation outcome submission API."""

import logging
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.db import get_read_session, get_session
from openhands.automation.factory.router import get_org_factory
from openhands.automation.kv_router import KVAuthContext, get_kv_auth_context
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    AutomationRun,
    Factory,
)
from openhands.automation.outcome_aggregation import aggregate_points, aggregate_total
from openhands.automation.outcome_key_registry import unsupported_outcome_key_reason
from openhands.automation.outcome_parsers import parse_outcome_payload
from openhands.automation.outcome_periods import resolve_effective_at
from openhands.automation.outcome_schemas import (
    OutcomeAggregatePoint,
    OutcomeAggregateResponse,
    OutcomeValueResponse,
    OutcomeValuesResponse,
    SubmitOutcomeRequest,
    SubmitOutcomeResponse,
)
from openhands.automation.outcome_shapes import validate_shape_value
from openhands.automation.outcome_values import (
    MAX_OUTCOME_STREAM_NAME_LENGTH,
    OUTCOME_STREAM_NAME_PATTERN,
    OutcomeAggregation,
    check_aggregation,
    extract_outcome_value_columns,
    normalize_outcome_values,
)
from openhands.automation.utils import UtcInstant, utcnow
from openhands.automation.utils.visibility import visible_to


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Outcomes"])
StreamNameQuery = Annotated[
    str | None,
    Query(
        max_length=MAX_OUTCOME_STREAM_NAME_LENGTH, pattern=OUTCOME_STREAM_NAME_PATTERN
    ),
]
_require_view_automations = require_permission("view_automations")
MAX_OUTCOME_ROWS_PER_RUN = 1000


async def _get_automation(
    session: AsyncSession, automation_id: uuid.UUID
) -> Automation:
    result = await session.execute(
        select(Automation).where(Automation.id == automation_id)
    )
    automation = result.scalars().first()
    if automation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Automation not found",
        )
    return automation


async def _validated_run_id(
    session: AsyncSession,
    automation_id: uuid.UUID,
    run_id: uuid.UUID | None,
) -> uuid.UUID | None:
    if run_id is None:
        return None
    result = await session.execute(
        select(AutomationRun.id)
        .where(
            AutomationRun.id == run_id,
            AutomationRun.automation_id == automation_id,
        )
        .with_for_update()
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="run_id does not belong to the authenticated automation",
        )
    return run_id


@router.post("/outcomes", status_code=status.HTTP_201_CREATED)
async def submit_outcome(
    body: SubmitOutcomeRequest,
    auth: KVAuthContext = Depends(get_kv_auth_context),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> SubmitOutcomeResponse:
    automation = await _get_automation(session, auth.automation_id)
    if automation.factory_id is None:
        raise HTTPException(409, "Automation must belong to a factory")
    factory = await session.get(Factory, automation.factory_id)
    if factory is None or factory.org_id != automation.org_id:
        raise HTTPException(404, "Factory not found")

    if auth.auth_method == "kv_token":
        if auth.run_id is None:
            raise HTTPException(401, "Outcome submissions require a run-scoped token")
        if body.run_id not in (None, auth.run_id):
            raise HTTPException(403, "Run token scope mismatch")
    source = "agent" if auth.auth_method == "kv_token" else "user"
    run_id = auth.run_id if source == "agent" else body.run_id
    run_id = await _validated_run_id(session, automation.id, run_id)
    now = utcnow()
    location = ""
    try:
        if body.values is not None:
            columns_list = normalize_outcome_values(
                [
                    item.model_dump(mode="json", exclude_unset=True)
                    for item in body.values
                ]
            )
        elif body.payload is not None:
            if automation.outcome_parsers:
                columns_list = normalize_outcome_values(
                    parse_outcome_payload(body.payload, automation.outcome_parsers)
                )
            else:
                columns_list = extract_outcome_value_columns(body.payload)
        else:
            raise ValueError("An outcome submission needs values or payload")
        for index, columns in enumerate(columns_list):
            if body.values is not None:
                location = f"values[{index}] ({columns['key']!r}): "
            if reason := unsupported_outcome_key_reason(factory, columns["key"]):
                raise ValueError(
                    f"Outcome key {columns['key']!r} is not supported: {reason}"
                )
            if factory.outcome_key_types.get(columns["key"]) != columns["value_type"]:
                raise ValueError(
                    f"Outcome key {columns['key']!r} is not registered "
                    f"with type {columns['value_type']!r}"
                )
            shape, shape_columns = factory.outcome_shape(columns["key"])
            if shape is not None:
                validate_shape_value(
                    shape, shape_columns, columns["json_value"], columns["key"]
                )
            _, reporting, grain = factory.outcome_contract(columns["key"])
            metadata = body.metadata_for(index)
            columns["effective_at"] = resolve_effective_at(
                columns["key"],
                reporting,
                grain,
                period=metadata.period,
                effective_at=metadata.effective_at,
                dedupe_key=metadata.dedupe_key,
                now=now,
            )
            columns["dedupe_key"] = metadata.dedupe_key
            columns["dimensions"] = metadata.dimensions
    except ValueError as exc:
        raise HTTPException(422, f"{location}{exc}") from exc

    if run_id is not None:
        existing = await session.scalar(
            select(func.count())
            .select_from(AutomationOutcomeValue)
            .where(
                AutomationOutcomeValue.run_id == run_id,
            )
        )
        if (existing or 0) + len(columns_list) > MAX_OUTCOME_ROWS_PER_RUN:
            raise HTTPException(422, "Run outcome row limit exceeded")

    insert = (
        sqlite.insert
        if session.get_bind().dialect.name == "sqlite"
        else postgresql.insert
    )
    stored = 0
    for columns in columns_list:
        statement = insert(AutomationOutcomeValue).values(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            run_id=run_id,
            source=source,
            stream_name=automation.outcome_stream_name,
            created_at=now,
            **columns,
        )
        if columns["dedupe_key"] is not None:
            statement = statement.on_conflict_do_nothing(
                index_elements=[
                    AutomationOutcomeValue.factory_id,
                    AutomationOutcomeValue.key,
                    AutomationOutcomeValue.dedupe_key,
                ],
                index_where=AutomationOutcomeValue.dedupe_key.is_not(None),
            )
        inserted = await session.scalar(statement.returning(AutomationOutcomeValue.id))
        stored += inserted is not None
    duplicates = len(columns_list) - stored
    logger.info(
        "Stored %s outcome values for factory %s (%s duplicates)",
        stored,
        factory.id,
        duplicates,
    )
    return SubmitOutcomeResponse(stored=stored, duplicates=duplicates)


def _fact_conditions(
    user: AuthenticatedUser,
    factory_id: uuid.UUID,
    *,
    key: str | None,
    automation_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    source: str | None,
    since: datetime | None,
    until: datetime | None,
) -> list[ColumnElement[bool]]:
    # A private automation's facts are as hidden as the automation itself
    # (``visible_to``), so a hidden ``automation_id`` reads as no rows. Only an
    # automation that exists can hide a fact: soft-deleted visible automations
    # and facts with no automation row read as before. One primary-key probe
    # per fact.
    conditions = [
        AutomationOutcomeValue.factory_id == factory_id,
        AutomationOutcomeValue.org_id == user.org_id,
        ~exists().where(
            Automation.id == AutomationOutcomeValue.automation_id,
            ~visible_to(user),
        ),
    ]
    if key is not None:
        conditions.append(AutomationOutcomeValue.key == key)
    if automation_id is not None:
        conditions.append(AutomationOutcomeValue.automation_id == automation_id)
    if run_id is not None:
        conditions.append(AutomationOutcomeValue.run_id == run_id)
    if source is not None:
        conditions.append(AutomationOutcomeValue.source == source)
    if since is not None:
        conditions.append(AutomationOutcomeValue.effective_at >= since)
    if until is not None:
        conditions.append(AutomationOutcomeValue.effective_at < until)
    return conditions


@router.get("/factories/{factory_id}/outcomes/values")
async def list_factory_outcome_values(
    factory_id: uuid.UUID,
    automation_id: uuid.UUID | None = None,
    key: str | None = Query(default=None, min_length=1, max_length=100),
    run_id: uuid.UUID | None = None,
    source: Literal["agent", "user", "platform"] | None = None,
    stream_name: StreamNameQuery = None,
    since: UtcInstant | None = Query(
        default=None,
        description=(
            "Inclusive lower bound on the time a fact counts at: the start of its "
            "period, the time it happened, or the time it was received."
        ),
    ),
    until: UtcInstant | None = Query(
        default=None,
        description=(
            "Exclusive upper bound on the time a fact counts at, so adjacent windows "
            "never count the same row."
        ),
    ),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
    read_session: AsyncSession = Depends(get_read_session),
) -> OutcomeValuesResponse:
    await get_org_factory(session, user.org_id, factory_id)

    conditions = _fact_conditions(
        user,
        factory_id,
        key=key,
        automation_id=automation_id,
        run_id=run_id,
        source=source,
        since=since,
        until=until,
    )
    if stream_name is not None:
        conditions.append(AutomationOutcomeValue.stream_name == stream_name)

    total_result = await read_session.execute(
        select(func.count()).select_from(AutomationOutcomeValue).where(*conditions)
    )
    total = total_result.scalar_one()
    result = await read_session.execute(
        select(AutomationOutcomeValue)
        .where(*conditions)
        .order_by(
            AutomationOutcomeValue.created_at.desc(),
            AutomationOutcomeValue.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    return OutcomeValuesResponse(
        values=[
            OutcomeValueResponse.model_validate(value) for value in result.scalars()
        ],
        total=total,
    )


@router.get("/factories/{factory_id}/outcomes/aggregate")
async def aggregate_factory_outcome_values(
    factory_id: uuid.UUID,
    key: str = Query(..., min_length=1, max_length=100),
    operation: OutcomeAggregation = Query(...),
    automation_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    source: Literal["agent", "user", "platform"] | None = None,
    stream_name: StreamNameQuery = None,
    since: UtcInstant | None = Query(
        default=None,
        description=(
            "Inclusive lower bound on the time a fact counts at: the start of its "
            "period, the time it happened, or the time it was received."
        ),
    ),
    until: UtcInstant | None = Query(
        default=None,
        description=(
            "Exclusive upper bound on the time a fact counts at, so adjacent windows "
            "never count the same row."
        ),
    ),
    group_by: Literal["none", "hour", "day", "week", "month"] = "none",
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
    read_session: AsyncSession = Depends(get_read_session),
) -> OutcomeAggregateResponse:
    factory = await get_org_factory(session, user.org_id, factory_id)
    if reason := unsupported_outcome_key_reason(factory, key):
        raise HTTPException(422, f"Outcome key {key!r} is not supported: {reason}")
    kind, reporting, _ = factory.outcome_contract(key)
    value_type = factory.outcome_key_types.get(key)
    if value_type is not None:
        try:
            check_aggregation(key, value_type, kind, reporting, operation)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    conditions = _fact_conditions(
        user,
        factory_id,
        key=key,
        automation_id=automation_id,
        run_id=run_id,
        source=source,
        since=since,
        until=until,
    )
    if group_by == "none":
        total = await aggregate_total(
            read_session, conditions, operation, reporting, stream_name
        )
        return OutcomeAggregateResponse(
            key=key,
            operation=operation,
            value=total.value,
            count=total.count,
            since=since,
            until=until,
        )
    points = await aggregate_points(
        read_session, conditions, operation, group_by, reporting, stream_name
    )
    return OutcomeAggregateResponse(
        key=key,
        operation=operation,
        group_by=group_by,
        since=since,
        until=until,
        points=[
            OutcomeAggregatePoint(time=item.time, value=item.value, count=item.count)
            for item in points
        ],
    )
