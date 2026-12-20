"""Factory metric card and outcome key declarations."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ColumnElement, exists
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.config import get_config
from openhands.automation.db import (
    get_read_session_factory,
    get_session,
    using_sqlite,
)
from openhands.automation.factory.router import (
    get_org_factory,
    lock_factory_for_assignment,
)
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    Factory as FactoryRow,
)
from openhands.automation.outcome_aggregation import Aggregate, aggregate_total
from openhands.automation.outcome_key_registry import unsupported_outcome_key_reason
from openhands.automation.outcome_shapes import TableColumn
from openhands.automation.outcome_values import (
    CURRENT_OUTCOME_CONTRACT,
    OutcomeAggregation,
    OutcomeGrain,
    OutcomeKind,
    OutcomeReporting,
    OutcomeShape,
    OutcomeValueType,
    check_aggregation,
    validate_outcome_key,
    validate_outcome_stream_name,
)
from openhands.automation.schemas import (
    FactoryMetricCardViewOverrides,
    FactoryMetricCardViewOverridesMetadata,
    FactorySpecMetadata,
    MetricWindowLabel,
    OutcomeKeyDefinition,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.time import UtcDatetime
from openhands.automation.utils.visibility import visible_to


CARD_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"

router = APIRouter(prefix="/v1/factories", tags=["Factory metrics"])


class AutomationOutcomeKeyDeclaration(OutcomeKeyDefinition):
    """Outcome key metadata declared by an automation plugin manifest."""

    value_type: OutcomeValueType = Field(alias="type")
    kind: OutcomeKind = "flow"
    reporting: OutcomeReporting = "events"
    grain: OutcomeGrain | None = None
    shape: OutcomeShape | None = None
    columns: list[TableColumn] | None = None


class MetricCardQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=100)
    stream_name: str | None = Field(default=None, min_length=1, max_length=50)
    operation: OutcomeAggregation

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        return validate_outcome_key(value)

    @field_validator("stream_name")
    @classmethod
    def validate_stream_name(cls, value: str | None) -> str | None:
        return validate_outcome_stream_name(value) if value is not None else None


class MetricCardDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["number", "currency", "percent", "duration"] | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=40)
    precision: int | None = Field(default=None, ge=0, le=6)
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class MetricCardDefaultView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: Literal["small", "tall", "large", "full"] | None = None
    chart: Literal["none", "sparkline"] | None = None
    window: MetricWindowLabel | None = None
    group_by: Literal["none", "hour", "day", "week"] | None = None
    headline: Literal["window_total", "rate", "last"] | None = None
    per: Literal["hour", "day", "week"] | None = None
    rate_of: OutcomeAggregation | None = None
    compare: Literal["previous_window"] | None = None


class MetricCardDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)
    type: Literal["metric"]
    title: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    query: MetricCardQuery
    display: MetricCardDisplay | None = None
    default_view: MetricCardDefaultView | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("title must not be blank")
        return stripped


class FactoryMetricsDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cards: list[MetricCardDeclaration] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_card_ids(self) -> FactoryMetricsDefinition:
        seen: set[str] = set()
        duplicates: list[str] = []
        for card in self.cards:
            if card.id in seen:
                duplicates.append(card.id)
            seen.add(card.id)
        if duplicates:
            raise ValueError(
                "Duplicate metric card id(s): " + ", ".join(sorted(set(duplicates)))
            )
        return self


def outcome_declaration_dump(
    declaration: OutcomeKeyDefinition,
) -> dict[str, Any]:
    return declaration.model_copy(
        update={"contract": CURRENT_OUTCOME_CONTRACT}
    ).model_dump(by_alias=True, exclude_defaults=True, exclude_none=True)


def outcome_declarations_for_manifest(manifest: Any) -> dict[str, dict[str, Any]]:
    outcomes = getattr(manifest, "outcomes", None)
    if outcomes is None:
        return {}
    return {
        key: outcome_declaration_dump(definition)
        for key, definition in outcomes.keys.items()
    }


def collect_factory_outcome_keys(members: Iterable[Any]) -> dict[str, dict[str, Any]]:
    keys: dict[str, dict[str, Any]] = {}
    for member in members:
        for key, definition in outcome_declarations_for_manifest(
            member.manifest
        ).items():
            keys.setdefault(key, definition)
    return keys


def _fact_conditions(
    user: AuthenticatedUser,
    factory_id: uuid.UUID,
    *,
    key: str,
    since: UtcDatetime | None,
    until: UtcDatetime | None,
) -> list[ColumnElement[bool]]:
    conditions = [
        AutomationOutcomeValue.factory_id == factory_id,
        AutomationOutcomeValue.org_id == user.org_id,
        AutomationOutcomeValue.key == key,
        ~exists().where(
            Automation.id == AutomationOutcomeValue.automation_id,
            ~visible_to(user),
        ),
    ]
    if since is not None:
        conditions.append(AutomationOutcomeValue.effective_at >= since)
    if until is not None:
        conditions.append(AutomationOutcomeValue.effective_at < until)
    return conditions


class FactoryPageCardReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)


class FactoryPageReadsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: MetricWindowLabel
    cards: list[FactoryPageCardReadRequest] = Field(..., min_length=1, max_length=20)


class MetricWindow(BaseModel):
    label: str
    since: UtcDatetime | None
    until: UtcDatetime


class ScalarMetricResult(BaseModel):
    type: Literal["scalar"] = "scalar"
    value: float | int | None
    count: int
    window: MetricWindow


class CardReadError(BaseModel):
    code: str
    message: str


class FactoryPageCardRead(BaseModel):
    card_id: str
    as_of: UtcDatetime
    result: ScalarMetricResult | None = None
    error: CardReadError | None = None


class FactoryPageReadsResponse(BaseModel):
    cards: list[FactoryPageCardRead]


def _resolve_window(label: str) -> MetricWindow:
    until = utcnow()
    since = {
        "24h": until - timedelta(hours=24),
        "7d": until - timedelta(days=7),
        "30d": until - timedelta(days=30),
        "all": None,
    }[label]
    return MetricWindow(label=label, since=since, until=until)


def _factory_spec_metadata(factory: FactoryRow) -> FactorySpecMetadata | None:
    if factory.spec_metadata is None:
        return None
    return FactorySpecMetadata.model_validate(factory.spec_metadata)


def _stored_metrics(factory: FactoryRow) -> FactoryMetricsDefinition:
    metadata = _factory_spec_metadata(factory)
    if metadata is None:
        return FactoryMetricsDefinition()
    if metadata.metrics is not None:
        return FactoryMetricsDefinition.model_validate(
            metadata.metrics.model_dump(mode="json")
        )
    raw = metadata.manifest.get("metrics")
    if raw is None:
        return FactoryMetricsDefinition()
    return FactoryMetricsDefinition.model_validate(raw)


def _card_by_id(metrics: FactoryMetricsDefinition) -> dict[str, MetricCardDeclaration]:
    return {card.id: card for card in metrics.cards}


def _stored_metric_view_overrides(
    factory: FactoryRow,
) -> FactoryMetricCardViewOverridesMetadata:
    metadata = _factory_spec_metadata(factory)
    if metadata is None:
        return FactoryMetricCardViewOverridesMetadata()
    return metadata.metric_view_overrides


def _set_metric_view_overrides(
    factory: FactoryRow, overrides: FactoryMetricCardViewOverridesMetadata
) -> None:
    metadata = _factory_spec_metadata(factory)
    if metadata is None:
        return
    factory.spec_metadata = metadata.model_copy(
        update={"metric_view_overrides": overrides}
    ).model_dump(mode="json", exclude_none=True)


def _resolve_card_window(
    body_window: str,
    card: MetricCardDeclaration,
    override: FactoryMetricCardViewOverrides | None,
) -> MetricWindow:
    view = card.default_view or MetricCardDefaultView()
    if override is not None:
        view = view.model_copy(update=override.model_dump(exclude_none=True))
    return _resolve_window(view.window or body_window)


def _operation_error(
    key: str, definition: OutcomeKeyDefinition, operation: OutcomeAggregation
) -> str | None:
    try:
        check_aggregation(
            key,
            definition.value_type,
            definition.kind,
            definition.reporting,
            operation,
        )
    except ValueError as exc:
        return str(exc)
    return None


async def _read_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: MetricCardDeclaration,
    window: MetricWindow,
) -> FactoryPageCardRead:
    as_of = utcnow()
    if reason := unsupported_outcome_key_reason(factory, card.query.key):
        return FactoryPageCardRead(
            card_id=card.id,
            as_of=as_of,
            error=CardReadError(
                code="unsupported_outcome_key",
                message=f"Outcome key {card.query.key!r} is not supported: {reason}",
            ),
        )
    if card.query.key not in factory.outcome_key_types:
        return FactoryPageCardRead(
            card_id=card.id,
            as_of=as_of,
            error=CardReadError(
                code="outcome_key_not_found",
                message=f"Outcome key {card.query.key!r} is not registered",
            ),
        )
    supported = OutcomeKeyDefinition.model_validate(
        factory.outcome_keys[card.query.key]
    )
    if message := _operation_error(card.query.key, supported, card.query.operation):
        return FactoryPageCardRead(
            card_id=card.id,
            as_of=as_of,
            error=CardReadError(code="operation_not_supported", message=message),
        )
    aggregate: Aggregate = await aggregate_total(
        session,
        _fact_conditions(
            user,
            factory.id,
            key=card.query.key,
            since=window.since,
            until=window.until,
        ),
        card.query.operation,
        supported.reporting,
        card.query.stream_name,
    )
    return FactoryPageCardRead(
        card_id=card.id,
        as_of=as_of,
        result=ScalarMetricResult(
            value=aggregate.value,
            count=aggregate.count,
            window=window,
        ),
    )


async def _get_org_factory(
    session: AsyncSession, org_id: uuid.UUID, factory_id: uuid.UUID
) -> FactoryRow:
    factory = await session.get(FactoryRow, factory_id)
    if factory is None or factory.org_id != org_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factory not found")
    return factory


async def read_factory_page_cards(
    *,
    session: AsyncSession,
    read_session: AsyncSession,
    user: AuthenticatedUser,
    factory_id: uuid.UUID,
    body: FactoryPageReadsRequest,
) -> FactoryPageReadsResponse:
    factory = await _get_org_factory(session, user.org_id, factory_id)
    try:
        cards = _card_by_id(_stored_metrics(factory))
    except ValueError as exc:
        as_of = utcnow()
        return FactoryPageReadsResponse(
            cards=[
                FactoryPageCardRead(
                    card_id=item.card_id,
                    as_of=as_of,
                    error=CardReadError(
                        code="metrics_declaration_invalid", message=str(exc)
                    ),
                )
                for item in body.cards
            ]
        )
    overrides = _stored_metric_view_overrides(factory)
    entries: list[FactoryPageCardRead] = []
    for item in body.cards:
        card = cards.get(item.card_id)
        if card is None:
            entries.append(
                FactoryPageCardRead(
                    card_id=item.card_id,
                    as_of=utcnow(),
                    error=CardReadError(
                        code="card_not_found",
                        message=f"Metric card {item.card_id!r} is not declared",
                    ),
                )
            )
            continue
        entries.append(
            await _read_metric_card(
                session=read_session,
                user=user,
                factory=factory,
                card=card,
                window=_resolve_card_window(
                    body.window, card, overrides.cards.get(item.card_id)
                ),
            )
        )
    return FactoryPageReadsResponse(cards=entries)


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.session_factory


async def _read_once_with_factories(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    read_session_factory: async_sessionmaker[AsyncSession],
    user: AuthenticatedUser,
    factory_id: uuid.UUID,
    body: FactoryPageReadsRequest,
) -> FactoryPageReadsResponse:
    async with session_factory() as session:
        async with read_session_factory() as read_session:
            try:
                return await read_factory_page_cards(
                    session=session,
                    read_session=read_session,
                    user=user,
                    factory_id=factory_id,
                    body=body,
                )
            finally:
                await read_session.rollback()
                await session.rollback()


def _sse_card(entry: FactoryPageCardRead) -> str:
    data = entry.model_dump_json(exclude_none=True)
    return f"event: card\ndata: {data}\n\n"


def _card_change_fingerprint(entry: FactoryPageCardRead) -> str:
    payload = entry.model_dump(mode="json", exclude_none=True)
    payload.pop("as_of", None)
    result = payload.get("result")
    if isinstance(result, dict):
        result["window"] = result["window"]["label"]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


async def stream_factory_page_card_reads(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    read_session_factory: async_sessionmaker[AsyncSession],
    user: AuthenticatedUser,
    factory_id: uuid.UUID,
    body: FactoryPageReadsRequest,
    is_disconnected,
):
    previous: dict[str, str] = {}
    config = get_config().service
    poll_seconds = config.metric_card_stream_poll_seconds
    heartbeat_seconds = config.metric_card_stream_heartbeat_seconds
    last_sent_at = time.monotonic()
    while not await is_disconnected():
        sent = False
        response = await _read_once_with_factories(
            session_factory=session_factory,
            read_session_factory=read_session_factory,
            user=user,
            factory_id=factory_id,
            body=body,
        )
        for entry in response.cards:
            fingerprint = _card_change_fingerprint(entry)
            if previous.get(entry.card_id) != fingerprint:
                previous[entry.card_id] = fingerprint
                sent = True
                yield _sse_card(entry)
        now = time.monotonic()
        if sent:
            last_sent_at = now
        elif now - last_sent_at >= heartbeat_seconds:
            last_sent_at = now
            yield ": ping\n\n"
        await asyncio.sleep(poll_seconds)


@router.put(
    "/{factory_id}/metrics/{metric_id}/view-overrides",
    response_model=FactoryMetricCardViewOverrides,
)
async def put_factory_metric_card_view_overrides(
    factory_id: uuid.UUID,
    body: FactoryMetricCardViewOverrides,
    metric_id: Annotated[
        str, Path(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)
    ],
    user: Annotated[
        AuthenticatedUser, Depends(require_permission("manage_automations"))
    ],
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryMetricCardViewOverrides:
    if using_sqlite():
        await lock_factory_for_assignment(session, user.org_id, factory_id)
    factory = await get_org_factory(session, user.org_id, factory_id, lock="update")
    try:
        cards = _card_by_id(_stored_metrics(factory))
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Factory metrics declaration is invalid: {exc}",
        ) from exc
    if metric_id not in cards:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Metric card {metric_id!r} is not declared",
        )

    overrides = _stored_metric_view_overrides(factory)
    cards_with_overrides = dict(overrides.cards)
    if body.model_dump(exclude_none=True):
        cards_with_overrides[metric_id] = body
    else:
        cards_with_overrides.pop(metric_id, None)
    _set_metric_view_overrides(
        factory, FactoryMetricCardViewOverridesMetadata(cards=cards_with_overrides)
    )
    await session.flush()
    return body


@router.post("/{factory_id}/pages/default/reads", response_model=None)
async def read_factory_default_page_cards(
    factory_id: uuid.UUID,
    body: FactoryPageReadsRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_permission("view_automations"))],
) -> FactoryPageReadsResponse | StreamingResponse:
    if not get_config().service.expensive_reads_enabled:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="Factory page reads are disabled"
        )
    session_factory = _session_factory(request)
    read_session_factory = get_read_session_factory(request)

    if "text/event-stream" not in request.headers.get("accept", ""):
        return await _read_once_with_factories(
            session_factory=session_factory,
            read_session_factory=read_session_factory,
            user=user,
            factory_id=factory_id,
            body=body,
        )

    return StreamingResponse(
        stream_factory_page_card_reads(
            session_factory=session_factory,
            read_session_factory=read_session_factory,
            user=user,
            factory_id=factory_id,
            body=body,
            is_disconnected=request.is_disconnected,
        ),
        media_type="text/event-stream",
    )
