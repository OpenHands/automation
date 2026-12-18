"""Fill a card's time series: every bucket of the window, not just the ones
with a report.

:func:`~openhands.automation.outcome_aggregation.aggregate_points` already
buckets and aggregates facts correctly, including rolling a periods key's
grain up into a coarser ``group_by`` (its dedup keys on the period, not the
bucket, so summing, averaging and so on across a bucket's periods happens in
SQL exactly as it would across any other set of facts). What it leaves out
is the buckets with nothing to aggregate. A metric card needs every bucket,
so a chart does not read a quiet run as no run: a bucket an events key never
reported in is a real zero, and a bucket a periods key never reported in is
``missing``, a different thing. A bucket whose period has not ended yet is
``partial``, whether or not it already has a report, because more may still
arrive.

For a periods key, ``aggregate_points``'s per-bucket ``count`` is already the
number of distinct periods with a report in that bucket (its first-stage
dedup keeps one row per period), so it doubles as ``reported``. ``expected``
is how many whole ``grain`` periods the calendar puts in one ``group_by``
bucket.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from openhands.automation.outcome_aggregation import PointAggregate
from openhands.automation.outcome_values import OutcomeGrain


# A time-series card's bucket unit, the M1 subset of
# :data:`~openhands.automation.outcome_aggregation.OutcomeGroupBy`: a card
# needs every bucket filled, and a ``month`` bucket's day count varies, so
# `fill_periods_points`'s one ``periods_per_bucket`` number per ``group_by``
# does not hold for it. M1 has no monthly cards (M1 README section 5).
TimeSeriesGroupBy = Literal["hour", "day", "week"]

BucketState = Literal["complete", "partial", "missing"]

# The M1 README's basis for this cap: the next release ships before any
# factory has 60 days of data, so daily bars over `all` stay well under it.
# Applied to every bucket unit alike, for one simple rule a client can rely on.
MAX_TIME_SERIES_POINTS = 366

_GRAIN_RANK: dict[OutcomeGrain, int] = {"hour": 0, "day": 1, "week": 2, "month": 3}
_GROUP_BY_RANK: dict[TimeSeriesGroupBy, int] = {"hour": 0, "day": 1, "week": 2}


def group_by_finer_than_grain(group_by: TimeSeriesGroupBy, grain: OutcomeGrain) -> bool:
    """Whether reading in ``group_by`` buckets would split a ``grain`` period."""
    return _GROUP_BY_RANK[group_by] < _GRAIN_RANK[grain]


@dataclass(frozen=True)
class TimeSeriesPoint:
    time: datetime
    value: float | int | None
    count: int
    state: BucketState
    reported: int | None
    expected: int | None


def _bucket_floor(at: datetime, unit: TimeSeriesGroupBy) -> datetime:
    """The start of the ``unit`` bucket containing ``at``."""
    at = at.astimezone(UTC)
    if unit == "hour":
        return at.replace(minute=0, second=0, microsecond=0)
    day_start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "day":
        return day_start
    if unit == "week":
        return day_start - timedelta(days=day_start.weekday())
    return day_start.replace(day=1)


def _bucket_step(unit: TimeSeriesGroupBy) -> timedelta:
    return {
        "hour": timedelta(hours=1),
        "day": timedelta(days=1),
        "week": timedelta(weeks=1),
    }[unit]


def periods_per_bucket(group_by: TimeSeriesGroupBy, grain: OutcomeGrain) -> int:
    """How many whole ``grain`` periods the calendar puts in one ``group_by``
    bucket. Only defined when ``group_by`` is ``grain`` or coarser, and only
    exact for ``hour``/``day``: a ``week`` bucket holds exactly 7 ``day``
    periods, but a ``month`` bucket's day and week count varies, so callers
    must not ask for a ``month`` grain under a coarser bucket (M1 does not)."""
    hours = {"hour": 1, "day": 24, "week": 24 * 7}
    return hours[group_by] // hours[grain]


def generate_bucket_starts(
    since: datetime, until: datetime, group_by: TimeSeriesGroupBy
) -> list[datetime]:
    """Every calendar-aligned ``group_by`` bucket whose range meets
    ``[since, until)``, oldest first. ``until`` is exclusive, matching the
    aggregate route's own window."""
    if since >= until:
        return []
    step = _bucket_step(group_by)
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
) -> list[TimeSeriesPoint]:
    """Every bucket for a key reported for each event. A bucket with no fact
    is a real zero, never ``missing``: the key always reports, so silence
    means nothing happened."""
    by_time = {point.time: point for point in reported}
    step = _bucket_step(group_by)
    points = []
    for start in bucket_starts:
        ended = start + step <= now
        found = by_time.get(start)
        value = found.value if found is not None else 0
        count = found.count if found is not None else 0
        points.append(
            TimeSeriesPoint(
                time=start,
                value=value,
                count=count,
                state="complete" if ended else "partial",
                reported=None,
                expected=None,
            )
        )
    return points


def fill_periods_points(
    bucket_starts: list[datetime],
    bucket_reports: list[PointAggregate],
    *,
    now: datetime,
    group_by: TimeSeriesGroupBy,
    grain: OutcomeGrain,
) -> list[TimeSeriesPoint]:
    """Every bucket for a key reported by period.

    ``bucket_reports`` already comes from
    :func:`~openhands.automation.outcome_aggregation.aggregate_points` called
    with ``group_by``, so its ``value`` is ``operation`` already rolled up
    across whichever ``grain`` periods fall in that bucket, and its ``count``
    is how many of them have a report.

    A bucket with no report for any of its periods is ``missing`` once it has
    ended: that period went by with nothing recorded, a different thing from
    a reported zero. A bucket still running is ``partial`` regardless of how
    many of its periods have reported, because the rest may yet arrive.
    """
    by_time = {report.time: report for report in bucket_reports}
    outer_step = _bucket_step(group_by)
    expected = periods_per_bucket(group_by, grain)
    points = []
    for start in bucket_starts:
        ended = start + outer_step <= now
        found = by_time.get(start)
        reported_count = found.count if found is not None else 0
        value = found.value if found is not None else None
        if ended:
            state = "complete" if reported_count > 0 else "missing"
        else:
            state = "partial"
        points.append(
            TimeSeriesPoint(
                time=start,
                value=value,
                count=reported_count,
                state=state,
                reported=reported_count,
                expected=expected,
            )
        )
    return points
