"""Factory metric card and outcome key declarations."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.config import get_config
from openhands.automation.db import get_read_session_factory
from openhands.automation.factory.page_options import (
    placed_options,
    placement_key,
    saved_layout,
)
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    Factory as FactoryRow,
)
from openhands.automation.outcome_aggregation import (
    Aggregate,
    aggregate_points,
    aggregate_total,
    earliest_fact_time,
    in_reported_periods,
    reported_periods,
)
from openhands.automation.outcome_key_registry import unsupported_outcome_key_reason
from openhands.automation.outcome_shapes import (
    MAX_TABLE_ROWS,
    TableColumn,
    validate_table_value,
)
from openhands.automation.outcome_timeseries import (
    MAX_TIME_SERIES_POINTS,
    BucketState,
    TimeSeriesGroupBy,
    bucket_floor,
    cap_bucket_since,
    fill_events_points,
    fill_periods_points,
    generate_bucket_starts,
    group_by_finer_than_grain,
)
from openhands.automation.outcome_values import (
    CURRENT_OUTCOME_CONTRACT,
    OutcomeAggregation,
    OutcomeGrain,
    OutcomeKind,
    OutcomeReporting,
    OutcomeShape,
    OutcomeValueType,
    check_aggregation,
)
from openhands.automation.schemas import (
    CARD_ID_PATTERN,
    PLACED_CARD_ID_PATTERN,
    FactoryMetricCardDefaultView,
    FactorySpecAggregateMetricCardQueryMetadata,
    FactorySpecMetadata,
    FactorySpecMetricCardMetadata,
    FactorySpecMetricsMetadata,
    FactorySpecRatioMetricCardQueryMetadata,
    FactorySpecScalarMetricCardMetadata,
    FactorySpecTableMetricCardMetadata,
    FactorySpecTableMetricCardQueryMetadata,
    OutcomeKeyDefinition,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.time import UtcDatetime
from openhands.automation.utils.visibility import visible_to


router = APIRouter(prefix="/v1/factories", tags=["Factory metrics"])


class AutomationOutcomeKeyDeclaration(OutcomeKeyDefinition):
    """Outcome key metadata declared by an automation plugin manifest."""

    value_type: OutcomeValueType = Field(alias="type")
    kind: OutcomeKind = "flow"
    reporting: OutcomeReporting = "events"
    grain: OutcomeGrain | None = None
    shape: OutcomeShape | None = None
    columns: list[TableColumn] | None = None


# Declared in schemas.py, where the installed metadata and a page placement use
# it too. This subclass adds how a view is read and checked.
class MetricCardDefaultView(FactoryMetricCardDefaultView):
    @classmethod
    def from_placement_view(cls, view: dict[str, Any]) -> MetricCardDefaultView:
        """Return only the placement fields that affect metric reads."""
        return cls.model_validate(
            {name: value for name, value in view.items() if name in cls.model_fields}
        )

    def with_layer(self, layer: MetricCardDefaultView | None) -> MetricCardDefaultView:
        """Return this view with a sparse override layer applied."""
        if layer is None:
            return self
        update = layer.model_dump(exclude_none=True)
        if update.get("headline", "rate") != "rate":
            # per and rate_of belong to the rate headline that this layer left.
            update = {"per": None, "rate_of": None, **update}
        return self.model_copy(update=update)

    def unsupported_reason(
        self, key: str, definition: OutcomeKeyDefinition
    ) -> str | None:
        if self.rate_of is not None and (
            message := _operation_error(key, definition, self.rate_of)
        ):
            return message
        if self.headline == "rate" and definition.kind == "level":
            return f"A rate headline does not apply to outcome key {key!r}, a level"
        return self.grain_error(key, definition)

    def grain_error(self, key: str, definition: OutcomeKeyDefinition) -> str | None:
        if (
            self.group_by not in (None, "none")
            and definition.grain is not None
            and group_by_finer_than_grain(self.group_by, definition.grain)
        ):
            return (
                f"group_by {self.group_by} is finer than the {definition.grain} "
                f"periods of outcome key {key!r}"
            )
        return None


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


def _ratio_conditions(
    user: AuthenticatedUser,
    factory: FactoryRow,
    query: FactorySpecRatioMetricCardQueryMetadata,
    *,
    since: UtcDatetime | None,
    until: UtcDatetime | None,
) -> tuple[list[ColumnElement[bool]], list[ColumnElement[bool]]]:
    """The numerator's and the denominator's fact conditions.

    Keys reported by period count only the periods both operands reported. A
    period with one side alone would add to one total and not the other, and
    pull the ratio away from every period that has both.
    """
    numerator, denominator = (
        _fact_conditions(user, factory.id, key=op.key, since=since, until=until)
        for op in (query.numerator, query.denominator)
    )
    reporting = OutcomeKeyDefinition.model_validate(
        factory.outcome_keys[query.numerator.key]
    ).reporting
    if reporting != "periods":
        return numerator, denominator
    return (
        [*numerator, in_reported_periods(denominator, query.denominator.stream_name)],
        [*denominator, in_reported_periods(numerator, query.numerator.stream_name)],
    )


class FactoryPageCardReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)
    placement_id: str | None = Field(
        default=None, min_length=1, max_length=73, pattern=PLACED_CARD_ID_PATTERN
    )
    # An unsaved preview: the settings someone is trying before saving. It wins
    # over the saved placement and the declaration, and is never stored.
    view: MetricCardDefaultView | None = None

    @property
    def key(self) -> str:
        return self.placement_id or self.card_id


class FactoryPageReadsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: Literal["24h", "7d", "30d", "all"]
    cards: list[FactoryPageCardReadRequest] = Field(..., min_length=1, max_length=20)

    @field_validator("cards")
    @classmethod
    def each_placement_once(
        cls, value: list[FactoryPageCardReadRequest]
    ) -> list[FactoryPageCardReadRequest]:
        counts = Counter(item.key for item in value)
        # A card repeated with no placement id was always answered; keep that.
        if any(item.placement_id and counts[item.key] > 1 for item in value):
            raise ValueError("a placement id can be read only once per request")
        return value


class MetricWindow(BaseModel):
    label: str
    since: UtcDatetime | None
    until: UtcDatetime


RateUnit = Literal["hour", "day", "week"]


class RateResult(BaseModel):
    """A rate headline: the total of the whole buckets that ended in the window,
    divided by their length in the `per` unit. The open bucket is not counted.

    `since` to `until` is what was counted: `buckets` whole `bucket`s, so a
    canvas can say "last 7 full days" without doing any maths. `reported` of
    `expected` buckets, only for a key reported by period, say how many have a
    report. A missing one counts as zero. `value` is null only when no fact falls
    in the counted buckets ("no data"), never 0. `projected` is true when the
    unit is longer than what was counted ("per week" over a day).
    """

    value: float | None
    per: RateUnit
    bucket: RateUnit
    buckets: int
    since: UtcDatetime
    until: UtcDatetime
    projected: bool
    reported: int | None = None
    expected: int | None = None


class ScalarMetricResult(BaseModel):
    type: Literal["scalar"] = "scalar"
    value: float | int | None
    count: int
    window: MetricWindow
    rate: RateResult | None = None


class TimeSeriesMetricPoint(BaseModel):
    time: UtcDatetime
    value: float | int | None
    count: int
    state: Literal["complete", "partial", "missing"]
    # Only for a key reported by period: how many of the bucket's periods
    # have a report, out of how many the calendar expects.
    reported: int | None = None
    expected: int | None = None


class TimeSeriesMetricResult(BaseModel):
    type: Literal["time_series"] = "time_series"
    group_by: TimeSeriesGroupBy
    window: MetricWindow
    points: list[TimeSeriesMetricPoint]
    # Ratio cards only: the ratio of the totals over the window. Summing or
    # averaging the bucket ratios does not give it back.
    window_value: float | None = None
    rate: RateResult | None = None


class TableMetricResult(BaseModel):
    type: Literal["table"] = "table"
    columns: list[TableColumn]
    rows: list[list[Any]]
    total_rows: int
    snapshot_at: UtcDatetime | None = None
    headline: float | int | None = None
    window: MetricWindow


class CardReadError(BaseModel):
    code: str
    message: str


class FactoryPageCardRead(BaseModel):
    placement_id: str
    card_id: str
    as_of: UtcDatetime
    result: (
        Annotated[
            ScalarMetricResult | TimeSeriesMetricResult | TableMetricResult,
            Field(discriminator="type"),
        ]
        | None
    ) = None
    error: CardReadError | None = None


class FactoryPageReadsResponse(BaseModel):
    cards: list[FactoryPageCardRead]


def _resolve_window(label: str, until: UtcDatetime | None = None) -> MetricWindow:
    until = until or utcnow()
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


def _stored_metrics(factory: FactoryRow) -> FactorySpecMetricsMetadata:
    metadata = _factory_spec_metadata(factory)
    if metadata is None:
        return FactorySpecMetricsMetadata()
    if metadata.metrics is not None:
        return metadata.metrics
    raw = metadata.manifest.get("metrics")
    if raw is None:
        return FactorySpecMetricsMetadata()
    return FactorySpecMetricsMetadata.model_validate(raw)


def ratio_alignment_error(
    numerator: tuple[str, OutcomeKeyDefinition],
    denominator: tuple[str, OutcomeKeyDefinition],
) -> str | None:
    """Why the two operands of a ratio cover different time, if they do.

    A key reported by period counts at the start of its period, an events key
    at the time of each event, so over the same rolling window they cover
    different hours. A ratio only means something when both sides are reported
    the same way.
    """
    (num_key, num), (den_key, den) = numerator, denominator
    if num.reporting != den.reporting:
        return (
            f"outcome key {num_key!r} is reported by {num.reporting} but "
            f"{den_key!r} by {den.reporting}, so a ratio of them would cover "
            "different time"
        )
    if num.grain != den.grain:
        return (
            f"outcome key {num_key!r} has grain {num.grain} but {den_key!r} has "
            f"grain {den.grain}, so a ratio of them would cover different time"
        )
    return None


def _card_by_id(
    metrics: FactorySpecMetricsMetadata,
) -> dict[str, FactorySpecMetricCardMetadata]:
    return {card.id: card for card in metrics.cards}


def metric_card_queries(
    card: FactorySpecMetricCardMetadata,
) -> tuple[
    FactorySpecAggregateMetricCardQueryMetadata
    | FactorySpecTableMetricCardQueryMetadata,
    ...,
]:
    """Every key query a card reads: both operands of a ratio, else the one query."""
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        return card.query.numerator, card.query.denominator
    return (card.query,)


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


def _card_read_error(
    *, placement_id: str, card_id: str, as_of: UtcDatetime, code: str, message: str
) -> FactoryPageCardRead:
    return FactoryPageCardRead(
        placement_id=placement_id,
        card_id=card_id,
        as_of=as_of,
        error=CardReadError(code=code, message=message),
    )


def _outcome_key_read_error(
    factory: FactoryRow,
    card: FactorySpecMetricCardMetadata,
    placement_id: str,
    as_of: UtcDatetime,
) -> FactoryPageCardRead | None:
    for query in metric_card_queries(card):
        if reason := unsupported_outcome_key_reason(factory, query.key):
            return _card_read_error(
                placement_id=placement_id,
                card_id=card.id,
                as_of=as_of,
                code="unsupported_outcome_key",
                message=f"Outcome key {query.key!r} is not supported: {reason}",
            )
        if query.key not in factory.outcome_key_types:
            return _card_read_error(
                placement_id=placement_id,
                card_id=card.id,
                as_of=as_of,
                code="outcome_key_not_found",
                message=f"Outcome key {query.key!r} is not registered",
            )
    return None


# An empty bucket of these is 0. Any other operation has no value over no facts.
_ZERO_WHEN_EMPTY: frozenset[str] = frozenset(
    {"count", "count_true", "count_false", "sum"}
)


def _operand_total(
    total: Aggregate,
    operand: FactorySpecAggregateMetricCardQueryMetadata,
    reporting: str,
) -> Aggregate:
    """An operand's total, where no facts count as 0 only if they can.

    An events key that never fired is a real zero for a count or sum. A key
    reported by period, or `last`/`avg`/`min`/`max`, has no value over no
    reports, so a ratio over it is unknown, not 0%.
    """
    if (
        total.value is None
        and reporting == "events"
        and operand.operation in _ZERO_WHEN_EMPTY
    ):
        return Aggregate(value=0, count=total.count)
    return total


def _ratio(
    numerator: float | int | None, denominator: float | int | None
) -> float | None:
    if numerator is None or denominator is None or float(denominator) == 0:
        return None
    return float(numerator) / float(denominator)


async def _operand_series(
    session: AsyncSession,
    factory: FactoryRow,
    operand: FactorySpecAggregateMetricCardQueryMetadata,
    conditions: list[ColumnElement[bool]],
    *,
    bucket_starts: list[datetime],
    until: datetime,
    group_by: TimeSeriesGroupBy,
) -> list[TimeSeriesMetricPoint]:
    """One point per bucket for a single key query."""
    definition = OutcomeKeyDefinition.model_validate(factory.outcome_keys[operand.key])
    reports = await aggregate_points(
        session,
        conditions,
        operand.operation,
        group_by,
        definition.reporting,
        operand.stream_name,
    )
    if definition.reporting == "periods":
        # OutcomeKeyDefinition requires a grain on a key reported by period.
        assert definition.grain is not None
        points = fill_periods_points(
            bucket_starts,
            reports,
            await reported_periods(session, conditions, group_by, operand.stream_name),
            now=until,
            group_by=group_by,
            grain=definition.grain,
        )
    else:
        points = fill_events_points(
            bucket_starts,
            reports,
            now=until,
            group_by=group_by,
            operation=operand.operation,
        )
    return [TimeSeriesMetricPoint(**asdict(point)) for point in points]


_STATE_ORDER: tuple[BucketState, ...] = ("missing", "partial", "complete")


def _ratio_points(
    numerator: list[TimeSeriesMetricPoint], denominator: list[TimeSeriesMetricPoint]
) -> list[TimeSeriesMetricPoint]:
    return [
        TimeSeriesMetricPoint(
            time=den.time,
            value=_ratio(num.value, den.value),
            count=den.count,
            state=_STATE_ORDER[
                min(_STATE_ORDER.index(num.state), _STATE_ORDER.index(den.state))
            ],
            reported=den.reported,
            expected=den.expected,
        )
        for num, den in zip(numerator, denominator, strict=True)
    ]


def _aggregate_operands(
    card: FactorySpecScalarMetricCardMetadata,
) -> tuple[FactorySpecAggregateMetricCardQueryMetadata, ...]:
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        return card.query.numerator, card.query.denominator
    return (card.query,)


async def _earliest_card_fact(
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecScalarMetricCardMetadata,
    until: datetime,
) -> datetime | None:
    found = [
        await earliest_fact_time(
            session,
            _fact_conditions(user, factory.id, key=query.key, since=None, until=until),
            OutcomeKeyDefinition.model_validate(
                factory.outcome_keys[query.key]
            ).reporting,
            query.stream_name,
        )
        for query in _aggregate_operands(card)
    ]
    return min((at for at in found if at is not None), default=None)


async def _read_time_series_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecScalarMetricCardMetadata,
    window: MetricWindow,
    group_by: TimeSeriesGroupBy,
) -> TimeSeriesMetricResult:
    since = window.since
    if since is None:
        # `all` has no lower bound to generate buckets from; anchor on the
        # first fact instead of walking buckets back to year zero.
        since = await _earliest_card_fact(session, user, factory, card, window.until)
    if since is not None:
        since = cap_bucket_since(since, window.until, group_by)
    bucket_starts = (
        generate_bucket_starts(since, window.until, group_by)[-MAX_TIME_SERIES_POINTS:]
        if since is not None
        else []
    )
    if not bucket_starts:
        return TimeSeriesMetricResult(group_by=group_by, window=window, points=[])
    # Read whole buckets: a rolling window starts mid-bucket, and a periods
    # key's facts count at their period's start, before that cut.
    covered = window.model_copy(update={"since": bucket_starts[0]})
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        operand_conditions = _ratio_conditions(
            user, factory, card.query, since=bucket_starts[0], until=window.until
        )
    else:
        operand_conditions = (
            _fact_conditions(
                user,
                factory.id,
                key=card.query.key,
                since=bucket_starts[0],
                until=window.until,
            ),
        )
    series = [
        await _operand_series(
            session,
            factory,
            query,
            conditions,
            bucket_starts=bucket_starts,
            until=window.until,
            group_by=group_by,
        )
        for query, conditions in zip(
            _aggregate_operands(card), operand_conditions, strict=True
        )
    ]
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        numerator, denominator = series
        total = await _ratio_window_value(session, user, factory, card.query, covered)
        return TimeSeriesMetricResult(
            group_by=group_by,
            window=covered,
            points=_ratio_points(numerator, denominator),
            window_value=total.value,
        )
    return TimeSeriesMetricResult(group_by=group_by, window=covered, points=series[0])


def _card_definitions(
    factory: FactoryRow, card: FactorySpecMetricCardMetadata
) -> list[tuple[str, OutcomeKeyDefinition]]:
    return [
        (
            query.key,
            OutcomeKeyDefinition.model_validate(factory.outcome_keys[query.key]),
        )
        for query in metric_card_queries(card)
    ]


def _view_error(
    card: FactorySpecMetricCardMetadata,
    definitions: list[tuple[str, OutcomeKeyDefinition]],
    view: MetricCardDefaultView,
) -> str | None:
    """Why `view` does not fit the card's keys.

    A ratio has no rate headline (`rate_view_error` refuses it), but both of its
    operands are bucketed by `group_by`, so each must be able to take it.
    """
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        for key, definition in definitions:
            if message := view.grain_error(key, definition):
                return message
        return None
    [(key, definition)] = definitions
    return view.unsupported_reason(key, definition)


_UNIT_HOURS: dict[str, int] = {"hour": 1, "day": 24, "week": 24 * 7}


def rate_view_error(
    card: FactorySpecMetricCardMetadata,
    definitions: list[tuple[str, OutcomeKeyDefinition]],
    view: FactoryMetricCardDefaultView,
    window: str | None,
) -> str | None:
    """Why the rate settings of a whole view cannot be read for this card.

    `window` is the window the card will read, `None` when it follows a page
    whose window is not known yet.
    """
    if message := view.rate_error(window):
        return message
    if view.headline != "rate":
        return None
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        return "A ratio card has no rate headline: it is already a ratio of totals"
    [(key, definition)] = definitions
    if definition.kind == "level":
        return f"A rate headline does not apply to outcome key {key!r}, a level"
    if definition.grain == "month":
        return (
            f"A rate headline does not apply to outcome key {key!r}, reported by month"
        )
    if view.rate_of not in (None, "sum", "count"):
        return f"rate_of must be sum or count, not {view.rate_of}"
    return _operation_error(key, definition, view.rate_of or "sum")


async def _read_rate(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecScalarMetricCardMetadata,
    view: MetricCardDefaultView,
    window: MetricWindow,
) -> RateResult:
    """The rate headline of a card whose view passed `rate_view_error`.

    A key reported by period is read in its own whole periods. Any other key is
    read in whole hours over 24h and whole days over longer windows. The window
    is cut back to the last whole bucket, so the open one is never counted.
    """
    assert window.since is not None and view.per is not None
    assert not isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata)
    definition = OutcomeKeyDefinition.model_validate(
        factory.outcome_keys[card.query.key]
    )
    bucket: RateUnit
    if definition.reporting == "periods":
        # rate_view_error refused a month grain.
        bucket = cast(RateUnit, definition.grain)
    else:
        bucket = "hour" if window.until - window.since <= timedelta(hours=24) else "day"
    bucket_hours = _UNIT_HOURS[bucket]
    window_hours = int((window.until - window.since).total_seconds() // 3600)
    buckets = max(1, window_hours // bucket_hours)
    until = bucket_floor(window.until, bucket)
    since = until - timedelta(hours=buckets * bucket_hours)
    conditions = _fact_conditions(
        user, factory.id, key=card.query.key, since=since, until=until
    )
    total = await aggregate_total(
        session,
        conditions,
        view.rate_of or "sum",
        definition.reporting,
        card.query.stream_name,
    )
    reported = expected = None
    if definition.reporting == "periods":
        reported = sum(
            (
                await reported_periods(
                    session, conditions, bucket, card.query.stream_name
                )
            ).values()
        )
        expected = buckets
    counted_hours = buckets * bucket_hours
    return RateResult(
        value=None
        if total.count == 0
        else float(total.value or 0) * _UNIT_HOURS[view.per] / counted_hours,
        per=view.per,
        bucket=bucket,
        buckets=buckets,
        since=since,
        until=until,
        projected=_UNIT_HOURS[view.per] > counted_hours,
        reported=reported,
        expected=expected,
    )


def _declared_view(card: FactorySpecMetricCardMetadata) -> MetricCardDefaultView:
    if card.default_view is None:
        return MetricCardDefaultView()
    return MetricCardDefaultView.model_validate(card.default_view.model_dump())


def _whole_view_error(
    card: FactorySpecMetricCardMetadata,
    definitions: list[tuple[str, OutcomeKeyDefinition]],
    view: MetricCardDefaultView,
    page_window: str | None = None,
) -> str | None:
    if message := _view_error(card, definitions, view):
        return message
    # A table is one snapshot: it has no buckets, and its preflight already
    # refuses the settings that need them.
    if isinstance(card, FactorySpecTableMetricCardMetadata):
        return None
    if message := view.bucket_error():
        return message
    return rate_view_error(card, definitions, view, view.window or page_window)


def _effective_view(
    card: FactorySpecMetricCardMetadata,
    definitions: list[tuple[str, OutcomeKeyDefinition]],
    saved: MetricCardDefaultView | None,
    preview: MetricCardDefaultView | None,
    page_window: str | None = None,
) -> MetricCardDefaultView | CardReadError:
    """Declaration default, then the saved placement, then the preview.

    The merged view is what is checked, so a later layer can replace a field
    that no longer fits. If the merge does not fit, the saved placement is left
    out (the key changed since it was saved) and the card falls back to its
    declaration and the preview; if that does not fit either, it is an error
    for this card only.
    """
    declared = _declared_view(card)
    view = declared.with_layer(saved).with_layer(preview)
    if _whole_view_error(card, definitions, view, page_window) is None:
        return view
    view = declared.with_layer(preview)
    if message := _whole_view_error(card, definitions, view, page_window):
        return CardReadError(code="view_not_supported", message=message)
    return view


def saved_view_error(
    factory: FactoryRow, card_id: str, view: MetricCardDefaultView
) -> str | None:
    """Why a view saved on the page does not fit its card's keys, if it does not.

    Only the fields the view sets are checked: a card that is not declared, or
    whose keys are not readable, is left to the read, which reports it.
    """
    card = None
    with suppress(ValueError):
        card = _card_by_id(_stored_metrics(factory)).get(card_id)
    if card is None or any(
        unsupported_outcome_key_reason(factory, query.key)
        or query.key not in factory.outcome_key_types
        for query in metric_card_queries(card)
    ):
        return None
    if message := _view_error(card, _card_definitions(factory, card), view):
        return message
    if isinstance(card, FactorySpecTableMetricCardMetadata):
        return None
    if card.sizes is not None and view.size is not None and view.size not in card.sizes:
        return f"Card {card_id!r} takes only the sizes {', '.join(card.sizes)}"
    whole = _declared_view(card).with_layer(view)
    if view.model_fields_set & {"chart", "headline", "group_by"} and (
        message := whole.bucket_error()
    ):
        return message
    if view.model_fields_set & {"headline", "per", "rate_of", "window"}:
        return rate_view_error(
            card, _card_definitions(factory, card), whole, whole.window
        )
    return None


async def _saved_placement_views(
    session: AsyncSession, factory_id: uuid.UUID
) -> dict[str, MetricCardDefaultView]:
    """The saved view of each placement on the default page.

    The layout's `view` (written by 2.2.0, normally empty since migration 054),
    then the placement's saved options on top. A layer written by another
    release is left out: the card reads without it.
    """
    cards = await saved_layout(session, factory_id)
    options = await placed_options(session, factory_id, cards)
    layers: dict[str, list[dict[str, Any]]] = {}
    for placement in cards or []:
        with suppress(KeyError, TypeError):
            layers.setdefault(placement_key(placement), []).append(
                placement.get("view") or {}
            )
    for placement_id, row in options.items():
        layers.setdefault(placement_id, []).append(row.options)
    views: dict[str, MetricCardDefaultView] = {}
    for placement_id, placement_layers in layers.items():
        view = MetricCardDefaultView()
        for layer in placement_layers:
            with suppress(ValueError, AttributeError):
                view = view.with_layer(MetricCardDefaultView.from_placement_view(layer))
        views[placement_id] = view
    return views


def _stream_conditions(
    conditions: list[ColumnElement[bool]], stream_name: str | None
) -> list[ColumnElement[bool]]:
    if stream_name is None:
        return conditions
    return [*conditions, AutomationOutcomeValue.stream_name == stream_name]


async def _ratio_window_value(
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    query: FactorySpecRatioMetricCardQueryMetadata,
    window: MetricWindow,
) -> Aggregate:
    """The ratio of the two operands' totals over the whole window.

    A chart's per-bucket ratios cannot be summed or averaged back into this
    number, so a headline over a chart needs it from the service.
    """
    totals: list[Aggregate] = []
    for operand, conditions in zip(
        (query.numerator, query.denominator),
        _ratio_conditions(user, factory, query, since=window.since, until=window.until),
        strict=True,
    ):
        reporting = OutcomeKeyDefinition.model_validate(
            factory.outcome_keys[operand.key]
        ).reporting
        total = await aggregate_total(
            session,
            conditions,
            operand.operation,
            reporting,
            operand.stream_name,
        )
        totals.append(_operand_total(total, operand, reporting))
    numerator, denominator = totals
    return Aggregate(
        value=_ratio(numerator.value, denominator.value), count=denominator.count
    )


async def _latest_outcome_value(
    session: AsyncSession,
    conditions: list[ColumnElement[bool]],
) -> AutomationOutcomeValue | None:
    result = await session.execute(
        select(AutomationOutcomeValue)
        .where(*conditions)
        .order_by(
            AutomationOutcomeValue.effective_at.desc(),
            AutomationOutcomeValue.created_at.desc(),
            AutomationOutcomeValue.id.desc(),
        )
        .limit(1)
    )
    return result.scalars().first()


async def _read_scalar_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecScalarMetricCardMetadata,
    placement_id: str,
    window: MetricWindow,
    as_of: UtcDatetime,
    view: MetricCardDefaultView,
) -> FactoryPageCardRead:
    if isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        if message := ratio_alignment_error(*_card_definitions(factory, card)):
            return _card_read_error(
                placement_id=placement_id,
                card_id=card.id,
                as_of=as_of,
                code="operation_not_supported",
                message=message,
            )
        if view.group_by is None or view.group_by == "none":
            aggregate = await _ratio_window_value(
                session, user, factory, card.query, window
            )
            return FactoryPageCardRead(
                placement_id=placement_id,
                card_id=card.id,
                as_of=as_of,
                result=ScalarMetricResult(
                    value=aggregate.value, count=aggregate.count, window=window
                ),
            )
        return FactoryPageCardRead(
            placement_id=placement_id,
            card_id=card.id,
            as_of=as_of,
            result=await _read_time_series_card(
                session=session,
                user=user,
                factory=factory,
                card=card,
                window=window,
                group_by=view.group_by,
            ),
        )
    supported = OutcomeKeyDefinition.model_validate(
        factory.outcome_keys[card.query.key]
    )
    if message := _operation_error(card.query.key, supported, card.query.operation):
        return _card_read_error(
            placement_id=placement_id,
            card_id=card.id,
            as_of=as_of,
            code="operation_not_supported",
            message=message,
        )
    if view.group_by is None or view.group_by == "none":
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
            placement_id=placement_id,
            card_id=card.id,
            as_of=as_of,
            result=ScalarMetricResult(
                value=aggregate.value,
                count=aggregate.count,
                window=window,
            ),
        )
    # _effective_view already refused a group_by finer than the key's grain.
    group_by: TimeSeriesGroupBy = view.group_by
    return FactoryPageCardRead(
        placement_id=placement_id,
        card_id=card.id,
        as_of=as_of,
        result=await _read_time_series_card(
            session=session,
            user=user,
            factory=factory,
            card=card,
            window=window,
            group_by=group_by,
        ),
    )


async def _read_table_headline(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecTableMetricCardMetadata,
    snapshot: AutomationOutcomeValue | None,
) -> float | int | None:
    if card.query.headline_key is None or snapshot is None:
        return None
    # The headline is the number written with the snapshot, never the newest one
    # in the stream: another writer's number, or an earlier run's, would sit
    # next to rows it does not describe. No window either: a headline reported
    # by period counts at the start of its period, so it can lie outside the
    # window its snapshot is in.
    conditions = _stream_conditions(
        _fact_conditions(
            user,
            factory.id,
            key=card.query.headline_key,
            since=None,
            until=None,
        ),
        card.query.stream_name,
    )
    if snapshot.run_id is not None:
        conditions.append(AutomationOutcomeValue.run_id == snapshot.run_id)
    elif snapshot.automation_id is not None:
        conditions.extend(
            [
                AutomationOutcomeValue.run_id.is_(None),
                AutomationOutcomeValue.automation_id == snapshot.automation_id,
                AutomationOutcomeValue.effective_at == snapshot.effective_at,
            ]
        )
    else:
        return None
    row = await _latest_outcome_value(session, conditions)
    return None if row is None else row.numeric_value


async def _read_table_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecTableMetricCardMetadata,
    placement_id: str,
    window: MetricWindow,
    as_of: UtcDatetime,
    view: MetricCardDefaultView,
) -> FactoryPageCardRead:
    shape, columns = factory.outcome_shape(card.query.key)
    if factory.outcome_key_types.get(card.query.key) != "json" or shape != "table.v1":
        return _card_read_error(
            placement_id=placement_id,
            card_id=card.id,
            as_of=as_of,
            code="outcome_key_not_table",
            message=f"Outcome key {card.query.key!r} is not a json table.v1 key",
        )
    table_columns = [TableColumn.model_validate(column) for column in columns or []]
    row = await _latest_outcome_value(
        session,
        _stream_conditions(
            _fact_conditions(
                user,
                factory.id,
                key=card.query.key,
                since=None,
                until=window.until,
            ),
            card.query.stream_name,
        ),
    )
    max_rows = MAX_TABLE_ROWS if view.max_rows is None else view.max_rows
    table: dict[str, Any] = {"rows": []}
    if row is not None:
        try:
            # The key's columns may have changed since this snapshot was
            # written: rows that no longer fit would show under the wrong
            # headers, so report them instead of drawing them.
            table = validate_table_value(
                row.json_value, list(columns or []), card.query.key
            )
        except ValueError as exc:
            return _card_read_error(
                placement_id=placement_id,
                card_id=card.id,
                as_of=as_of,
                code="snapshot_invalid",
                message=(
                    f"The newest snapshot of {card.query.key!r} does not match "
                    f"the key's current columns: {exc}"
                ),
            )
    rows = list(table.get("rows", []))
    total_rows = table.get("total_rows")
    return FactoryPageCardRead(
        placement_id=placement_id,
        card_id=card.id,
        as_of=as_of,
        result=TableMetricResult(
            columns=table_columns,
            rows=rows[:max_rows],
            total_rows=total_rows if total_rows is not None else len(rows),
            snapshot_at=None if row is None else row.effective_at,
            headline=await _read_table_headline(
                session=session,
                user=user,
                factory=factory,
                card=card,
                snapshot=row,
            ),
            window=window,
        ),
    )


async def _read_metric_card(
    *,
    session: AsyncSession,
    user: AuthenticatedUser,
    factory: FactoryRow,
    card: FactorySpecMetricCardMetadata,
    placement_id: str,
    page_window: str,
    until: UtcDatetime,
    saved: MetricCardDefaultView | None,
    preview: MetricCardDefaultView | None,
) -> FactoryPageCardRead:
    as_of = utcnow()
    if error := _outcome_key_read_error(factory, card, placement_id, as_of):
        return error
    view = _effective_view(
        card, _card_definitions(factory, card), saved, preview, page_window
    )
    if isinstance(view, CardReadError):
        return FactoryPageCardRead(
            placement_id=placement_id, card_id=card.id, as_of=as_of, error=view
        )
    # A card with no window of its own follows the page.
    window = _resolve_window(view.window or page_window, until)
    if card.type == "table":
        return await _read_table_metric_card(
            session=session,
            user=user,
            factory=factory,
            card=card,
            placement_id=placement_id,
            window=window,
            as_of=as_of,
            view=view,
        )
    entry = await _read_scalar_metric_card(
        session=session,
        user=user,
        factory=factory,
        card=card,
        placement_id=placement_id,
        window=window,
        as_of=as_of,
        view=view,
    )
    if (
        view.headline == "rate"
        and entry.result is not None
        and not isinstance(entry.result, TableMetricResult)
    ):
        entry.result.rate = await _read_rate(
            session=session,
            user=user,
            factory=factory,
            card=card,
            view=view,
            window=window,
        )
    return entry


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
                    placement_id=item.key,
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
    saved = await _saved_placement_views(session, factory.id)
    entries: list[FactoryPageCardRead] = []
    for item in body.cards:
        card = cards.get(item.card_id)
        if card is None:
            entries.append(
                FactoryPageCardRead(
                    placement_id=item.key,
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
                placement_id=item.key,
                page_window=body.window,
                until=window.until,
                saved=saved.get(item.key),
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
        window = result.get("window")
        if isinstance(window, dict):
            result["window"] = {"label": window.get("label")}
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
            if previous.get(entry.placement_id) != fingerprint:
                previous[entry.placement_id] = fingerprint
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
