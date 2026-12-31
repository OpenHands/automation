"""SQL aggregation for factory-scoped outcome reads."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import ColumnElement, Subquery, Text, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.models import AutomationOutcomeValue
from openhands.automation.outcome_values import OutcomeAggregation, OutcomeReporting
from openhands.automation.utils.time import UtcDatetime, ensure_utc


OutcomeGroupBy = Literal["hour", "day", "week", "month"]


@dataclass(frozen=True)
class Aggregate:
    value: float | int | None
    count: int


@dataclass(frozen=True)
class PointAggregate(Aggregate):
    time: UtcDatetime


def _bucket_start(label: str, group_by: OutcomeGroupBy) -> datetime:
    """The UTC instant a bucket label from :func:`_bucket` starts at."""
    if group_by == "hour":
        return datetime.strptime(label, "%Y-%m-%dT%H").replace(tzinfo=UTC)
    if group_by in ("day", "week"):
        return datetime.strptime(label, "%Y-%m-%d").replace(tzinfo=UTC)
    return datetime.strptime(label, "%Y-%m").replace(tzinfo=UTC)


def effective_facts(
    conditions: Sequence[ColumnElement[bool]],
    reporting: OutcomeReporting = "events",
    stream_name: str | None = None,
) -> Subquery:
    """The facts an aggregation reads, with ``at`` as the time they count at.

    Every fact counts for a key reported for each event. For a key reported by
    period, only the latest report counts for each automation, set of dimensions
    and period. The conditions choose which reports compete, so a filter on the
    run picks that run's latest report. Latest means received last, never the
    client's clock.
    ``stream_name`` is compared only after that choice, so a report under a
    renamed stream still replaces the earlier one.
    """
    columns = (
        AutomationOutcomeValue.effective_at.label("at"),
        AutomationOutcomeValue.value_type,
        AutomationOutcomeValue.numeric_value,
        AutomationOutcomeValue.boolean_value,
        AutomationOutcomeValue.automation_id,
        func.coalesce(cast(AutomationOutcomeValue.dimensions, Text), "").label(
            "series"
        ),
        AutomationOutcomeValue.created_at,
        AutomationOutcomeValue.id,
    )
    stream = AutomationOutcomeValue.stream_name
    if reporting == "events":
        if stream_name is not None:
            conditions = [*conditions, stream == stream_name]
        return select(*columns).where(*conditions).subquery("facts")
    ranked = (
        select(
            *columns,
            stream,
            func.row_number()
            .over(
                partition_by=(
                    AutomationOutcomeValue.automation_id,
                    func.coalesce(cast(AutomationOutcomeValue.dimensions, Text), ""),
                    AutomationOutcomeValue.effective_at,
                ),
                order_by=(
                    AutomationOutcomeValue.created_at.desc(),
                    AutomationOutcomeValue.id.desc(),
                ),
            )
            .label("report_rank"),
        )
        .where(*conditions)
        .subquery("ranked")
    )
    latest = [ranked.c.report_rank == 1]
    if stream_name is not None:
        latest.append(ranked.c.stream_name == stream_name)
    return (
        select(*(ranked.c[column.key] for column in columns))
        .where(*latest)
        .subquery("facts")
    )


def in_reported_periods(
    conditions: Sequence[ColumnElement[bool]], stream_name: str | None = None
) -> ColumnElement[bool]:
    """Keep only facts whose period a key reported by period has a report for.

    ``conditions`` and ``stream_name`` pick the reports of that other key, the
    way :func:`effective_facts` does.
    """
    reported = effective_facts(conditions, "periods", stream_name)
    return AutomationOutcomeValue.effective_at.in_(select(reported.c.at))


def _bucket(at: ColumnElement, group_by: str, dialect: str) -> ColumnElement:
    """The UTC hour, day, Monday-start week or month of ``at`` as an ISO label.

    :func:`_bucket_start` turns this label back into the instant callers want.
    """
    if dialect == "sqlite":
        # Older SQLite rounds fractions to the millisecond, so 23:59:59.9996
        # would land in the next day. Cut at whole seconds first.
        whole_seconds = func.substr(at, 1, 19)
        return {
            "hour": func.strftime("%Y-%m-%dT%H", whole_seconds),
            "day": func.strftime("%Y-%m-%d", whole_seconds),
            "week": func.date(whole_seconds, "+1 day", "weekday 1", "-7 days"),
            "month": func.strftime("%Y-%m", whole_seconds),
        }[group_by]
    if dialect == "postgresql":
        utc = func.timezone("UTC", at)
        return {
            "hour": func.to_char(utc, 'YYYY-MM-DD"T"HH24'),
            "day": func.to_char(utc, "YYYY-MM-DD"),
            "week": func.to_char(func.date_trunc("week", utc), "YYYY-MM-DD"),
            "month": func.to_char(utc, "YYYY-MM"),
        }[group_by]
    raise ValueError(f"Unsupported database dialect for outcome buckets: {dialect}")


def _latest_in_each_series(
    facts: Subquery, bucket: ColumnElement | None = None
) -> Subquery:
    """The latest numeric fact of each series, and of each bucket when given.

    A series is one automation and one set of dimensions. The latest fact has
    the highest time it counts at. Ties go to the fact received last, then to
    the higher id, the same order that picks the latest report of a period.
    """
    partition: list[ColumnElement] = [facts.c.automation_id, facts.c.series]
    if bucket is not None:
        partition.insert(0, bucket)
    ranked = (
        select(
            facts.c.numeric_value,
            *([bucket.label("bucket")] if bucket is not None else []),
            func.row_number()
            .over(
                partition_by=partition,
                order_by=(
                    facts.c.at.desc(),
                    facts.c.created_at.desc(),
                    facts.c.id.desc(),
                ),
            )
            .label("latest_rank"),
        )
        .where(facts.c.numeric_value.is_not(None))
        .subquery("ranked_latest")
    )
    kept = [ranked.c.numeric_value]
    if bucket is not None:
        kept.append(ranked.c.bucket)
    return select(*kept).where(ranked.c.latest_rank == 1).subquery("latest")


def _operation_filter(
    facts: Subquery, operation: OutcomeAggregation
) -> list[ColumnElement[bool]]:
    if operation in {"sum", "avg", "min", "max", "last"}:
        return [facts.c.numeric_value.is_not(None)]
    if operation in {"count_true", "count_false"}:
        return [facts.c.value_type == "boolean"]
    return []


def _operation_value(facts: Subquery, operation: OutcomeAggregation) -> ColumnElement:
    numeric, boolean = facts.c.numeric_value, facts.c.boolean_value
    if operation == "count":
        return func.count()
    if operation in {"count_true", "count_false"}:
        wanted = operation == "count_true"
        return func.coalesce(func.sum(case((boolean.is_(wanted), 1), else_=0)), 0)
    return {"sum": func.sum, "avg": func.avg, "min": func.min, "max": func.max}[
        operation
    ](numeric)


async def earliest_fact_time(
    session: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    reporting: OutcomeReporting = "events",
    stream_name: str | None = None,
) -> datetime | None:
    """When the first fact matching ``conditions`` counts at. ``None`` with no
    facts. For a window with no lower bound, a time series anchors its first
    bucket here instead of generating buckets back to year zero."""
    facts = effective_facts(conditions, reporting, stream_name)
    row = await session.execute(select(func.min(facts.c.at)).select_from(facts))
    earliest = row.scalar_one()
    return ensure_utc(earliest) if earliest is not None else None


async def aggregate_total(
    session: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    operation: OutcomeAggregation,
    reporting: OutcomeReporting = "events",
    stream_name: str | None = None,
) -> Aggregate:
    """Aggregate the facts matching ``conditions``. No facts gives a count of 0.

    For ``last``, the count is the number of series that have a fact.
    """
    facts = effective_facts(conditions, reporting, stream_name)
    if operation == "last":
        latest = _latest_in_each_series(facts)
        row = (
            await session.execute(
                select(func.sum(latest.c.numeric_value), func.count()).select_from(
                    latest
                )
            )
        ).one()
        return Aggregate(value=row[0], count=row[1])
    row = (
        await session.execute(
            select(_operation_value(facts, operation), func.count())
            .select_from(facts)
            .where(*_operation_filter(facts, operation))
        )
    ).one()
    return Aggregate(value=row[0], count=row[1])


async def aggregate_points(
    session: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    operation: OutcomeAggregation,
    group_by: OutcomeGroupBy,
    reporting: OutcomeReporting = "events",
    stream_name: str | None = None,
) -> list[PointAggregate]:
    """Aggregate by UTC bucket, oldest first. Buckets with no facts are left out."""
    facts = effective_facts(conditions, reporting, stream_name)
    bucket = _bucket(facts.c.at, group_by, session.get_bind().dialect.name)
    if operation == "last":
        latest = _latest_in_each_series(facts, bucket)
        rows = await session.execute(
            select(latest.c.bucket, func.sum(latest.c.numeric_value), func.count())
            .select_from(latest)
            .group_by(latest.c.bucket)
            .order_by(latest.c.bucket)
        )
    else:
        rows = await session.execute(
            select(
                bucket.label("bucket"), _operation_value(facts, operation), func.count()
            )
            .select_from(facts)
            .where(*_operation_filter(facts, operation))
            .group_by(bucket)
            .order_by(bucket)
        )
    return [
        PointAggregate(time=_bucket_start(label, group_by), value=value, count=count)
        for label, value, count in rows
    ]


async def reported_periods(
    session: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    group_by: OutcomeGroupBy,
    stream_name: str | None = None,
) -> dict[datetime, int]:
    """How many distinct periods of a key reported by period have a report in
    each bucket. Buckets with none are left out.

    Not the bucket's fact count: several automations or sets of dimensions
    reporting the same period still cover one period.
    """
    facts = effective_facts(conditions, "periods", stream_name)
    bucket = _bucket(facts.c.at, group_by, session.get_bind().dialect.name)
    rows = await session.execute(
        select(bucket.label("bucket"), func.count(func.distinct(facts.c.at)))
        .select_from(facts)
        .group_by(bucket)
    )
    return {_bucket_start(label, group_by): count for label, count in rows}
