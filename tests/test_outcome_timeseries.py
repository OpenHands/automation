"""Bucket generation and fill rules for factory metric time series."""

from datetime import UTC, datetime

import pytest

from openhands.automation.outcome_aggregation import PointAggregate
from openhands.automation.outcome_timeseries import (
    cap_bucket_since,
    fill_events_points,
    fill_periods_points,
    generate_bucket_starts,
    group_by_finer_than_grain,
    periods_per_bucket,
)


def at(day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def test_generate_bucket_starts_floors_since_and_excludes_until():
    assert generate_bucket_starts(at(16, 13, 30), at(16, 15), "hour") == [
        at(16, 13),
        at(16, 14),
    ]
    assert generate_bucket_starts(at(9, 15, 30), at(11, 0), "day") == [at(9), at(10)]


def test_generate_bucket_starts_weeks_start_monday():
    # 2026-12-16 is a Wednesday; its week starts Monday 2026-12-14.
    assert generate_bucket_starts(at(3, 8), at(16, 15), "week") == [
        datetime(2026, 11, 30, tzinfo=UTC),
        at(7),
        at(14),
    ]


def test_generate_bucket_starts_empty_window():
    assert generate_bucket_starts(at(16), at(16), "day") == []


def test_cap_bucket_since_bounds_generated_points():
    since = at(1)
    until = at(16, 15, 30)

    capped = cap_bucket_since(since, until, "hour", max_points=3)

    assert capped == datetime(2026, 12, 16, 12, 30, tzinfo=UTC)
    assert generate_bucket_starts(capped, until, "hour") == [
        at(16, 12),
        at(16, 13),
        at(16, 14),
        at(16, 15),
    ]


@pytest.mark.parametrize(
    ("group_by", "grain", "finer", "expected"),
    [
        ("hour", "hour", False, 1),
        ("day", "hour", False, 24),
        ("week", "day", False, 7),
        ("week", "week", False, 1),
        ("day", "week", True, None),
        ("week", "month", True, None),
    ],
)
def test_group_by_against_grain(group_by, grain, finer, expected):
    assert group_by_finer_than_grain(group_by, grain) is finer
    if expected is not None:
        assert periods_per_bucket(group_by, grain) == expected


@pytest.mark.parametrize(
    ("operation", "empty"),
    [
        ("count", 0),
        ("count_true", 0),
        ("count_false", 0),
        ("sum", 0),
        ("avg", None),
        ("min", None),
        ("max", None),
        ("last", None),
    ],
)
def test_fill_events_points_empty_value_depends_on_operation(operation, empty):
    [quiet, busy] = fill_events_points(
        [at(14), at(15)],
        [PointAggregate(time=at(15), value=4, count=2)],
        now=at(16, 9),
        group_by="day",
        operation=operation,
    )
    assert (quiet.value, quiet.count, quiet.state) == (empty, 0, "complete")
    assert (busy.value, busy.count) == (4, 2)


def test_fill_periods_points_states():
    points = fill_periods_points(
        [at(7), at(14)],
        [PointAggregate(time=at(14), value=3, count=4)],
        {at(14): 2},
        now=at(16, 9),
        group_by="week",
        grain="day",
    )
    [ended_quiet, running] = points
    assert (ended_quiet.state, ended_quiet.value, ended_quiet.reported) == (
        "missing",
        None,
        0,
    )
    assert ended_quiet.expected == 7
    assert (running.state, running.value, running.count, running.reported) == (
        "partial",
        3,
        4,
        2,
    )
