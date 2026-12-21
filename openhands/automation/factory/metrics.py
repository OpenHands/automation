"""Factory metric card and outcome key declarations."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterable
from contextlib import suppress
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ColumnElement, exists
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.config import get_config
from openhands.automation.db import get_read_session_factory
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    Factory as FactoryRow,
    FactoryPage,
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
from openhands.automation.schemas import FactorySpecMetadata, OutcomeKeyDefinition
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
    # An unsaved preview: the settings someone is trying before saving. It wins
    # over the saved placement and the declaration, and is never stored.
    view: MetricCardDefaultView | None = None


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


def _resolve_window(label: str, until: UtcDatetime) -> MetricWindow:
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


class Grain(StrEnum):
    """Bucket and period sizes, finest first."""

    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"

    @property
    def rank(self) -> int:
        return list(Grain).index(self)


def _merge_view(
    view: MetricCardDefaultView, layer: MetricCardDefaultView | None
) -> MetricCardDefaultView:
    """A sparse layer replaces only the fields it sets."""
    if layer is None:
        return view
    return view.model_copy(update=layer.model_dump(exclude_none=True))


def _view_error(
    key: str, definition: OutcomeKeyDefinition, view: MetricCardDefaultView
) -> str | None:
    if view.rate_of is not None and (
        message := _operation_error(key, definition, view.rate_of)
    ):
        return message
    if view.headline == "rate" and definition.kind == "level":
        return f"A rate headline does not apply to outcome key {key!r}, a level"
    if (
        view.group_by not in (None, "none")
        and definition.grain is not None
        and Grain(view.group_by).rank < Grain(definition.grain).rank
    ):
        return (
            f"group_by {view.group_by} is finer than the {definition.grain} "
            f"periods of outcome key {key!r}"
        )
    return None


def _effective_view(
    card: MetricCardDeclaration,
    definition: OutcomeKeyDefinition,
    saved: MetricCardDefaultView | None,
    preview: MetricCardDefaultView | None,
) -> MetricCardDefaultView | CardReadError:
    """Declaration default, then the saved placement, then the preview.

    The merged view is what is checked, so a later layer can replace a field
    that no longer fits. If the merge does not fit, the saved placement is left
    out (the key changed since it was saved) and the card falls back to its
    declaration and the preview; if that does not fit either, it is an error
    for this card only.
    """
    declared = card.default_view or MetricCardDefaultView()
    key = card.query.key
    view = _merge_view(_merge_view(declared, saved), preview)
    if _view_error(key, definition, view) is None:
        return view
    view = _merge_view(declared, preview)
    if message := _view_error(key, definition, view):
        return CardReadError(code="view_not_supported", message=message)
    return view


def saved_view_error(
    factory: FactoryRow, card_id: str, view: MetricCardDefaultView
) -> str | None:
    """Why a view saved on the page does not fit its card's key, if it does not.

    Only the fields the view sets are checked: a card that is not declared, or
    whose key is not readable, is left to the read, which reports it.
    """
    card = None
    with suppress(ValueError):
        card = _card_by_id(_stored_metrics(factory)).get(card_id)
    key = card.query.key if card is not None else None
    if (
        key is None
        or unsupported_outcome_key_reason(factory, key)
        or key not in factory.outcome_key_types
    ):
        return None
    definition = OutcomeKeyDefinition.model_validate(factory.outcome_keys[key])
    return _view_error(key, definition, view)


def placed_card_view(view: dict[str, Any]) -> MetricCardDefaultView:
    """The card view in a placement's view. Placement-only fields (a title) are
    left out: they do not change what the card reads."""
    return MetricCardDefaultView.model_validate(
        {
            name: value
            for name, value in view.items()
            if name in MetricCardDefaultView.model_fields
        }
    )


async def _saved_placement_views(
    session: AsyncSession, factory_id: uuid.UUID
) -> dict[str, MetricCardDefaultView]:
    """The `view` of each card placed on the saved default page."""
    row = await session.get(FactoryPage, (factory_id, "default"))
    views: dict[str, MetricCardDefaultView] = {}
    for placement in (row.cards if row is not None else None) or []:
        # A view written by another release is left out: the card reads without it.
        with suppress(ValueError):
            view = placed_card_view(placement.get("view") or {})
            views.setdefault(placement.get("card_id", ""), view)
    return views


async def _read_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: MetricCardDeclaration,
    page_window: str,
    until: UtcDatetime,
    saved: MetricCardDefaultView | None,
    preview: MetricCardDefaultView | None,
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
    view = _effective_view(card, supported, saved, preview)
    if isinstance(view, CardReadError):
        return FactoryPageCardRead(card_id=card.id, as_of=as_of, error=view)
    # A card with no window of its own follows the page.
    window = _resolve_window(view.window or page_window, until)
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
    until = utcnow()
    saved = await _saved_placement_views(session, factory.id)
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
                page_window=body.window,
                until=until,
                saved=saved.get(card.id),
                preview=item.view,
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
        # Keep the label: a card's window can change while the stream is open
        # (a saved placement), and the number may happen to stay the same.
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
