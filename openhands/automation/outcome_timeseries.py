"""Fill a card's time series: every bucket of the window, not just the ones
with a report.

:func:`~openhands.automation.outcome_aggregation.aggregate_points` already
buckets and aggregates facts correctly, including rolling a periods key's
grain up into a coarser ``group_by`` (its dedup keys on the period, not the
bucket). What it leaves out is the buckets with nothing to aggregate. A metric
card needs every bucket, so a chart does not read a quiet run as no run: a
bucket an events key never reported in is a real zero for an additive
operation, and a bucket a periods key never reported in is ``missing``, a
different thing. A bucket that has not ended yet is ``partial``, whether or
not it already has a report, because more may still arrive.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from openhands.automation.outcome_aggregation import PointAggregate
from openhands.automation.outcome_values import OutcomeAggregation, OutcomeGrain


# The subset of OutcomeGroupBy a card can chart. A ``month`` bucket's day count
# varies, so fill_periods_points's one ``expected`` number per bucket does not
# hold for it.
TimeSeriesGroupBy = Literal["hour", "day", "week"]

BucketState = Literal["complete", "partial", "missing"]

# The newest buckets kept when a window holds more, for every bucket unit.
MAX_TIME_SERIES_POINTS = 366

# An empty bucket of these is 0. Any other operation has no value over no facts.
_ZERO_WHEN_EMPTY: frozenset[OutcomeAggregation] = frozenset(
    {"count", "count_true", "count_false", "sum"}
)


@dataclass(frozen=True)
class _BucketUnit:
    rank: int
    step: timedelta | None
    hours: int | None


_BUCKETS: dict[OutcomeGrain, _BucketUnit] = {
    "hour": _BucketUnit(rank=0, step=timedelta(hours=1), hours=1),
    "day": _BucketUnit(rank=1, step=timedelta(days=1), hours=24),
    "week": _BucketUnit(rank=2, step=timedelta(weeks=1), hours=24 * 7),
    "month": _BucketUnit(rank=3, step=None, hours=None),
}


def _fixed_bucket(unit: TimeSeriesGroupBy) -> _BucketUnit:
    return _BUCKETS[unit]


def bucket_step(group_by: TimeSeriesGroupBy) -> timedelta:
    """The length of one ``group_by`` bucket."""
    step = _fixed_bucket(group_by).step
    if step is None:
        raise ValueError(f"{group_by} buckets have no fixed length")
    return step


def floor_to_grain(at: datetime, grain: Literal["hour", "day", "week"]) -> datetime:
    """The start of the ``grain`` period containing ``at``, where a key reported
    by period counts its report."""
    return _bucket_floor(at, grain)


def group_by_finer_than_grain(group_by: TimeSeriesGroupBy, grain: OutcomeGrain) -> bool:
    """Whether reading in ``group_by`` buckets would split a ``grain`` period."""
    return _fixed_bucket(group_by).rank < _BUCKETS[grain].rank


@dataclass(frozen=True)
class TimeSeriesPoint:
    time: datetime
    value: float | int | None
    count: int
    state: BucketState
    reported: int | None
    expected: int | None


def _bucket_floor(at: datetime, unit: TimeSeriesGroupBy) -> datetime:
    """The start of the ``unit`` bucket containing ``at``; weeks start Monday,
    like the SQL buckets."""
    at = at.astimezone(UTC)
    if unit == "hour":
        return at.replace(minute=0, second=0, microsecond=0)
    day_start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "day":
        return day_start
    return day_start - timedelta(days=day_start.weekday())


def periods_per_bucket(group_by: TimeSeriesGroupBy, grain: OutcomeGrain) -> int:
    """How many whole ``grain`` periods one ``group_by`` bucket holds. Only
    defined when ``group_by`` is ``grain`` or coarser."""
    group_hours = _fixed_bucket(group_by).hours
    grain_hours = _BUCKETS[grain].hours
    if group_hours is None or grain_hours is None:
        raise ValueError(f"Cannot count fixed {grain} periods in a {group_by} bucket")
    return group_hours // grain_hours


def cap_bucket_since(
    since: datetime,
    until: datetime,
    group_by: TimeSeriesGroupBy,
    max_points: int = MAX_TIME_SERIES_POINTS,
) -> datetime:
    """Move ``since`` forward enough that bucket generation stays bounded.

    The caller may still slice the generated bucket starts. When ``until`` falls
    inside a bucket, the floored lower bound can include one extra bucket.
    """
    step = _fixed_bucket(group_by).step
    if step is None:
        raise ValueError(f"Cannot cap variable-width {group_by} buckets")
    return max(since, until - (step * max_points))


def generate_bucket_starts(
    since: datetime, until: datetime, group_by: TimeSeriesGroupBy
) -> list[datetime]:
    """Every calendar-aligned ``group_by`` bucket whose range meets
    ``[since, until)``, oldest first. The first starts at or before ``since``."""
    if since >= until:
        return []
    step = _fixed_bucket(group_by).step
    if step is None:
        raise ValueError(f"Cannot generate variable-width {group_by} buckets")
    starts = []
    cursor = _bucket_floor(since, group_by)
    while cursor < until:
        starts.append(cursor)
        cursor = cursor + step
    return starts


def fill_events_points(
    bucket_starts: list[datetime],
    reported: list[PointAggregate],
    *,
    now: datetime,
    group_by: TimeSeriesGroupBy,
    operation: OutcomeAggregation,
) -> list[TimeSeriesPoint]:
    """Every bucket for a key reported for each event. A bucket with no fact
    is never ``missing``: the key always reports, so silence means nothing
    happened. It reads 0 for a count or sum, and ``None`` for an operation
    such as ``avg`` or ``last`` that has no value over no facts."""
    by_time = {point.time: point for point in reported}
    step = _fixed_bucket(group_by).step
    if step is None:
        raise ValueError(f"Cannot fill variable-width {group_by} buckets")
    empty_value = 0 if operation in _ZERO_WHEN_EMPTY else None
    points = []
    for start in bucket_starts:
        found = by_time.get(start)
        points.append(
            TimeSeriesPoint(
                time=start,
                value=found.value if found is not None else empty_value,
                count=found.count if found is not None else 0,
                state="complete" if start + step <= now else "partial",
                reported=None,
                expected=None,
            )
        )
    return points


def fill_periods_points(
    bucket_starts: list[datetime],
    bucket_reports: list[PointAggregate],
    reported_periods: dict[datetime, int],
    *,
    now: datetime,
    group_by: TimeSeriesGroupBy,
    grain: OutcomeGrain,
) -> list[TimeSeriesPoint]:
    """Every bucket for a key reported by period.

    ``bucket_reports`` comes from ``aggregate_points`` with ``group_by``, so
    its ``value`` is already rolled up across the bucket's periods.
    ``reported_periods`` is how many distinct periods of each bucket have a
    report, out of ``expected``.

    A bucket with no report for any of its periods is ``missing`` once it has
    ended: that period went by with nothing recorded, a different thing from
    a reported zero. A bucket still running is ``partial`` regardless of how
    many of its periods have reported, because the rest may yet arrive.
    """
    by_time = {report.time: report for report in bucket_reports}
    step = _fixed_bucket(group_by).step
    if step is None:
        raise ValueError(f"Cannot fill variable-width {group_by} buckets")
    expected = periods_per_bucket(group_by, grain)
    points = []
    for start in bucket_starts:
        found = by_time.get(start)
        reported = reported_periods.get(start, 0)
        state: BucketState
        if start + step > now:
            state = "partial"
        else:
            state = "complete" if reported > 0 else "missing"
        points.append(
            TimeSeriesPoint(
                time=start,
                value=found.value if found is not None else None,
                count=found.count if found is not None else 0,
                state=state,
                reported=reported,
                expected=expected,
            )
        )
    return points
