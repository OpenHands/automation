"""Moving the facts of an unsupported key to a new key, as the release note says.

A key stored with ``semantics`` cannot be read under contract 1. Its facts are
replayed under a new key. For a key reported by period, only the latest report
of each period is sent, with ``period``. For a key reported for each event,
every fact is sent with its ``effective_at``, ``dimensions`` and ``dedupe_key``.
"""

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import AutomationOutcomeValue, Factory
from tests.test_outcome_api import make_automation, outcome_auth  # noqa: F401
from tests.test_outcome_kind import FACTORIES, SUBMIT, read


START = datetime.fromisoformat("2026-11-23T00:00:00+00:00")
# merged_daily is the shape #818 wrote. No release stored semantics: increment,
# because it was the default, but a hand-written key could carry it.
OLD_KEYS = {
    "merged_daily": {"type": "number", "semantics": "total", "grain": "day"},
    "lines": {"type": "number", "semantics": "increment"},
}
NEW_KEYS = {
    "merged_daily_v1": {"type": "number", "reporting": "periods", "grain": "day"},
    "lines_v1": {"type": "number"},
}


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


@pytest.fixture
async def world(async_client, async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Replay factory",
        outcome_keys=dict(OLD_KEYS),
    )
    async_session.add(factory)
    await async_session.commit()
    first = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    second = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )

    def fact(automation, key, value, counts_at, received, **columns):
        return AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            key=key,
            value_type="number",
            numeric_value=value,
            source="agent",
            effective_at=START + counts_at,
            created_at=START + timedelta(days=5, minutes=received),
            **columns,
        )

    day, hour = timedelta(days=1), timedelta(hours=1)
    async_session.add_all(
        [
            # Two reports for one period, received 3 then 7. The old key reads 7.
            fact(first, "merged_daily", 3, 0 * day, 0),
            fact(first, "merged_daily", 7, 0 * day, 1),
            fact(first, "merged_daily", 2, 1 * day, 2),
            fact(second, "merged_daily", 5, 0 * day, 3, dimensions={"repo": "a"}),
            fact(second, "merged_daily", 4, 0 * day, 4, dimensions={"repo": "b"}),
            fact(first, "lines", 10, 9 * hour, 5, dedupe_key="pr-1"),
            fact(first, "lines", 20, 15 * hour, 6, dedupe_key="pr-2"),
            fact(second, "lines", 5, day + 9 * hour, 7, dimensions={"repo": "a"}),
        ]
    )
    await async_session.commit()
    for key, definition in NEW_KEYS.items():
        response = await async_client.put(
            f"{FACTORIES}/{factory.id}/outcome-keys/{key}", json=definition
        )
        assert response.status_code == 200, response.text
    return factory


async def listed(client, factory, key):
    response = await client.get(
        f"{FACTORIES}/{factory.id}/outcomes/values",
        params={"key": key, "limit": 500},
    )
    assert response.status_code == 200, response.text
    return response.json()["values"]


async def resubmit(client, row, new_key, **when):
    if row["dimensions"] is not None:
        when["dimensions"] = row["dimensions"]
    response = await client.post(
        SUBMIT,
        params={"automation_id": row["automation_id"]},
        json={"payload": {new_key: row["value"]}, **when},
    )
    assert response.status_code == 201, response.text


async def replay_periods(client, factory, old_key, new_key):
    seen = set()
    # Newest first, so the first row of each series and period is its latest report.
    for row in await listed(client, factory, old_key):
        series = (row["automation_id"], str(row["dimensions"]), row["effective_at"])
        if series not in seen:
            seen.add(series)
            await resubmit(client, row, new_key, period=row["effective_at"][:10])


async def replay_events(client, factory, old_key, new_key):
    for row in await listed(client, factory, old_key):
        when = {"effective_at": row["effective_at"]}
        if row["dedupe_key"] is not None:
            when["dedupe_key"] = row["dedupe_key"]
        await resubmit(client, row, new_key, **when)


async def reads(client, factory, key):
    total = await read(client, factory, key, "sum")
    count = await read(client, factory, key, "count")
    daily = await read(client, factory, key, "sum", group_by="day")
    return (
        total["value"],
        count["value"],
        [(point["time"], point["value"]) for point in daily["points"]],
    )


async def facts_checksum(session, factory_id):
    rows = (
        await session.execute(
            select(AutomationOutcomeValue)
            .where(
                AutomationOutcomeValue.factory_id == factory_id,
                AutomationOutcomeValue.key.in_(list(OLD_KEYS)),
            )
            .order_by(AutomationOutcomeValue.id)
        )
    ).scalars()
    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            repr(
                (
                    row.id,
                    row.automation_id,
                    row.run_id,
                    row.source,
                    row.key,
                    row.stream_name,
                    row.value_type,
                    row.numeric_value,
                    row.effective_at.replace(tzinfo=None),
                    row.created_at.replace(tzinfo=None),
                    row.dedupe_key,
                    row.dimensions,
                )
            ).encode()
        )
    return digest.hexdigest()


async def test_a_replay_keeps_sum_count_and_daily_buckets(async_client, world):
    factory = world
    await replay_periods(async_client, factory, "merged_daily", "merged_daily_v1")
    await replay_events(async_client, factory, "lines", "lines_v1")

    # Hand-computed under the old rules: the latest report of each period for
    # the total (7 + 5 + 4 on the first day, 2 on the second), every fact for
    # the increment.
    assert await reads(async_client, factory, "merged_daily_v1") == (
        18,
        4,
        [("2026-11-23T00:00:00Z", 16), ("2026-11-24T00:00:00Z", 2)],
    )
    assert await reads(async_client, factory, "lines_v1") == (
        35,
        3,
        [("2026-11-23T00:00:00Z", 30), ("2026-11-24T00:00:00Z", 5)],
    )


async def test_every_report_replayed_newest_first_keeps_the_oldest(async_client, world):
    factory = world
    for row in await listed(async_client, factory, "merged_daily"):
        await resubmit(
            async_client, row, "merged_daily_v1", period=row["effective_at"][:10]
        )
    daily = await read(async_client, factory, "merged_daily_v1", "sum", group_by="day")
    assert daily["points"][0]["value"] == 3 + 5 + 4


async def test_a_key_reported_by_period_refuses_effective_at_on_replay(
    async_client, world
):
    factory = world
    row = (await listed(async_client, factory, "merged_daily"))[0]
    response = await async_client.post(
        SUBMIT,
        params={"automation_id": row["automation_id"]},
        json={
            "payload": {"merged_daily_v1": row["value"]},
            "effective_at": row["effective_at"],
        },
    )
    assert response.status_code == 422
    assert "Send period" in response.json()["detail"]


async def test_no_fact_of_an_unsupported_key_changes(
    async_client, async_session, world
):
    factory = world
    before = await facts_checksum(async_session, factory.id)

    one = await async_client.get(f"{FACTORIES}/{factory.id}")
    assert one.status_code == 200, one.text
    unsupported = {item["key"] for item in one.json()["unsupported_outcome_keys"]}
    assert unsupported == set(OLD_KEYS)
    for key in OLD_KEYS:
        aggregate = await async_client.get(
            f"{FACTORIES}/{factory.id}/outcomes/aggregate",
            params={"key": key, "operation": "sum"},
        )
        assert aggregate.status_code == 422
        put = await async_client.put(
            f"{FACTORIES}/{factory.id}/outcome-keys/{key}", json={"type": "number"}
        )
        assert put.status_code == 409
    await replay_periods(async_client, factory, "merged_daily", "merged_daily_v1")
    await replay_events(async_client, factory, "lines", "lines_v1")

    assert len(await listed(async_client, factory, "merged_daily")) == 5
    assert len(await listed(async_client, factory, "lines")) == 3
    factory_id = factory.id
    async_session.expire_all()
    assert await facts_checksum(async_session, factory_id) == before
