"""Factory metric card declarations and scalar reads."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ColumnElement, exists
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.models import Automation, AutomationOutcomeValue, Factory
from openhands.automation.outcome_aggregation import Aggregate, aggregate_total
from openhands.automation.outcome_key_registry import unsupported_outcome_key_reason
from openhands.automation.outcome_shapes import TableColumn
from openhands.automation.outcome_values import (
    OutcomeAggregation,
    OutcomeGrain,
    OutcomeShape,
    OutcomeValueType,
    validate_outcome_key,
    validate_outcome_stream_name,
)
from openhands.automation.schemas import OutcomeKeyDefinition
from openhands.automation.utils import utcnow
from openhands.automation.utils.time import UtcDatetime
from openhands.automation.utils.visibility import visible_to


router = APIRouter(prefix="/v1/factories", tags=["Factory metrics"])
_require_view_automations = require_permission("view_automations")

CARD_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
METRIC_CARD_STREAM_POLL_SECONDS = 1.0


class AutomationOutcomeKeyDeclaration(BaseModel):
    """Outcome key metadata declared by an automation plugin manifest."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    value_type: OutcomeValueType = Field(alias="type")
    contract: int = Field(default=0, strict=True)
    kind: Literal["flow", "level"] = "flow"
    reporting: Literal["events", "periods"] = "events"
    grain: OutcomeGrain | None = None
    shape: OutcomeShape | None = None
    columns: list[TableColumn] | None = None

    @field_validator("contract")
    @classmethod
    def check_contract(cls, value: int) -> int:
        if value != 0:
            raise ValueError(f"This release does not support contract {value}")
        return value

    @model_validator(mode="after")
    def check_supported_contract(self) -> AutomationOutcomeKeyDeclaration:
        if self.kind != "flow" or self.reporting != "events":
            raise ValueError(
                "This release supports only flow outcome keys reported as events"
            )
        if self.grain is not None:
            raise ValueError("grain applies only to period-reported keys")
        self.to_factory_definition()
        return self

    def to_factory_definition(self) -> OutcomeKeyDefinition:
        payload: dict[str, Any] = {"type": self.value_type, "contract": self.contract}
        if self.shape is not None:
            payload["shape"] = self.shape
        if self.columns is not None:
            payload["columns"] = [column.model_dump() for column in self.columns]
        return OutcomeKeyDefinition.model_validate(payload)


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

    size: Literal["small", "medium", "large", "full"] | None = None
    chart: Literal["none", "sparkline"] | None = None
    window: Literal["24h", "7d", "30d", "all"] | None = None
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
    declaration: AutomationOutcomeKeyDeclaration,
) -> dict[str, Any]:
    return declaration.to_factory_definition().model_dump(
        by_alias=True, exclude_defaults=True
    )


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
    stream_name: str | None,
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
    if stream_name is not None:
        conditions.append(AutomationOutcomeValue.stream_name == stream_name)

    if until is not None:
        conditions.append(AutomationOutcomeValue.effective_at < until)
    return conditions


class FactoryPageCardReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)


class FactoryPageReadsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: Literal["24h", "7d", "30d", "all"]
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


def _stored_metrics(factory: Factory) -> FactoryMetricsDefinition:
    metadata = factory.spec_metadata or {}
    raw = metadata.get("metrics")
    if raw is None:
        manifest = metadata.get("manifest") if isinstance(metadata, dict) else None
        raw = manifest.get("metrics") if isinstance(manifest, dict) else None
    if raw is None:
        return FactoryMetricsDefinition()
    return FactoryMetricsDefinition.model_validate(raw)


def _card_by_id(metrics: FactoryMetricsDefinition) -> dict[str, MetricCardDeclaration]:
    return {card.id: card for card in metrics.cards}


def _operation_error(
    definition: OutcomeKeyDefinition, operation: OutcomeAggregation
) -> str | None:
    if operation in {"sum", "avg", "min", "max"} and definition.value_type != "number":
        return f"operation {operation!r} requires a number outcome key"
    if (
        operation in {"count_true", "count_false"}
        and definition.value_type != "boolean"
    ):
        return f"operation {operation!r} requires a boolean outcome key"
    return None


async def _read_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: Factory,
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
    if message := _operation_error(supported, card.query.operation):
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
            stream_name=card.query.stream_name,
            since=window.since,
            until=window.until,
        ),
        card.query.operation,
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
) -> Factory:
    factory = await session.get(Factory, factory_id)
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
    window = _resolve_window(body.window)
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
                window=window,
            )
        )
    return FactoryPageReadsResponse(cards=entries)


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.session_factory


def _read_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return getattr(
        request.app.state, "read_session_factory", request.app.state.session_factory
    )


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
    while not await is_disconnected():
        response = await _read_once_with_factories(
            session_factory=session_factory,
            read_session_factory=read_session_factory,
            user=user,
            factory_id=factory_id,
            body=body,
        )
        for entry in response.cards:
            comparable = json.dumps(
                entry.model_dump(exclude={"as_of"}, mode="json", exclude_none=True),
                sort_keys=True,
                separators=(",", ":"),
            )
            if previous.get(entry.card_id) != comparable:
                previous[entry.card_id] = comparable
                yield _sse_card(entry)
        await asyncio.sleep(METRIC_CARD_STREAM_POLL_SECONDS)


@router.post("/{factory_id}/pages/default/reads", response_model=None)
async def read_factory_default_page_cards(
    factory_id: uuid.UUID,
    body: FactoryPageReadsRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
) -> FactoryPageReadsResponse | StreamingResponse:
    session_factory = _session_factory(request)
    read_session_factory = _read_session_factory(request)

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
