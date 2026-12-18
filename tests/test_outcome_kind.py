"""kind and reporting: a level reads as the latest value, a flow adds up."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import Factory
from openhands.automation.outcome_values import allowed_aggregations
from openhands.automation.schemas import OutcomeKeyDefinition
from tests.test_outcome_api import make_automation, outcome_auth  # noqa: F401


SUBMIT = "/api/automation/v1/outcomes"
FACTORIES = "/api/automation/v1/factories"


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


@pytest.fixture
async def world(async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Kind factory",
        outcome_keys={
            "merged": {"type": "number", "contract": 1},
            "open_prs": {
                "type": "number",
                "contract": 1,
                "kind": "level",
                "reporting": "periods",
                "grain": "hour",
            },
            "queue": {"type": "number", "contract": 1, "kind": "level"},
            "green": {"type": "boolean", "contract": 1},
        },
    )
    async_session.add(factory)
    await async_session.commit()
    first = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    second = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    return factory, first, second


async def submit(client, automation, **body):
    response = await client.post(
        SUBMIT, params={"automation_id": str(automation.id)}, json=body
    )
    assert response.status_code == 201, response.text


async def read(client, factory, key, operation, expect=200, **params):
    response = await client.get(
        f"{FACTORIES}/{factory.id}/outcomes/aggregate",
        params={"key": key, "operation": operation, **params},
    )
    assert response.status_code == expect, response.text
    return response.json()


def key(**fields):
    return OutcomeKeyDefinition.model_validate({"type": "number", **fields})


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"kind": "level", "type": "boolean"}, "A level must be a number"),
        ({"reporting": "periods"}, "needs a grain"),
        ({"grain": "day"}, "grain applies only"),
        (
            {"reporting": "periods", "grain": "day", "type": "string"},
            "must be a number",
        ),
        ({"semantics": "total", "grain": "day"}, "replaced by reporting and kind"),
        ({"contract": 2}, "does not support contract 2"),
        (
            {
                "type": "json",
                "shape": "table.v1",
                "kind": "level",
                "columns": [{"name": "a", "type": "string"}],
            },
            "must be a flow",
        ),
    ],
)
def test_a_key_that_means_nothing_is_refused(fields, message):
    with pytest.raises(ValueError, match=message):
        key(**fields)


def test_all_four_combinations_are_valid():
    for kind in ("flow", "level"):
        for reporting, grain in (("events", None), ("periods", "day")):
            parsed = key(kind=kind, reporting=reporting, grain=grain)
            assert (parsed.kind, parsed.reporting) == (kind, reporting)


@pytest.mark.parametrize(
    ("value_type", "kind", "reporting", "allowed"),
    [
        ("number", "flow", "events", ["sum", "count", "avg", "min", "max"]),
        ("number", "flow", "periods", ["sum", "count", "avg", "min", "max"]),
        ("number", "level", "periods", ["last", "avg", "min", "max", "count"]),
        ("number", "level", "events", ["last", "min", "max", "count"]),
        ("boolean", "flow", "events", ["count", "count_true", "count_false"]),
        ("string", "flow", "events", ["count"]),
    ],
)
def test_the_reads_that_fit_a_key_follow_its_kind(value_type, kind, reporting, allowed):
    assert allowed_aggregations(value_type, kind, reporting) == allowed


async def test_last_is_the_latest_report_of_a_level_not_a_sum(async_client, world):
    factory, automation, _ = world
    for period, value in [
        ("2026-11-24T09", 5),
        ("2026-11-24T10", 9),
        ("2026-11-24T10", 7),
        ("2026-11-24T11", 4),
    ]:
        await submit(
            async_client, automation, payload={"open_prs": value}, period=period
        )

    latest = await read(async_client, factory, "open_prs", "last")
    assert (latest["value"], latest["count"]) == (4, 1)
    daily = await read(async_client, factory, "open_prs", "last", group_by="day")
    assert [(p["time"], p["value"]) for p in daily["points"]] == [
        ("2026-11-24T00:00:00Z", 4)
    ]
    low = await read(async_client, factory, "open_prs", "min")
    assert low["value"] == 4


async def test_last_adds_the_latest_reading_of_each_automation(async_client, world):
    factory, first, second = world
    await submit(async_client, first, payload={"open_prs": 3}, period="2026-11-24T09")
    await submit(async_client, first, payload={"open_prs": 4}, period="2026-11-24T10")
    await submit(async_client, second, payload={"open_prs": 10}, period="2026-11-24T08")

    latest = await read(async_client, factory, "open_prs", "last")
    assert (latest["value"], latest["count"]) == (14, 2)
    one = await read(
        async_client, factory, "open_prs", "last", automation_id=str(first.id)
    )
    assert one["value"] == 4


async def test_last_is_the_latest_inside_each_bucket_and_each_window(
    async_client, world
):
    factory, automation, _ = world
    for period, value in [
        ("2026-11-23T20", 2),
        ("2026-11-23T22", 3),
        ("2026-11-24T01", 8),
        ("2026-11-24T05", 6),
    ]:
        await submit(
            async_client, automation, payload={"open_prs": value}, period=period
        )

    daily = await read(async_client, factory, "open_prs", "last", group_by="day")
    assert [(p["time"], p["value"]) for p in daily["points"]] == [
        ("2026-11-23T00:00:00Z", 3),
        ("2026-11-24T00:00:00Z", 6),
    ]
    early = await read(
        async_client, factory, "open_prs", "last", until="2026-11-24T00:00:00Z"
    )
    assert early["value"] == 3
    empty = await read(
        async_client, factory, "open_prs", "last", since="2027-01-01T00:00:00Z"
    )
    assert (empty["value"], empty["count"]) == (None, 0)


async def test_last_adds_the_latest_reading_of_each_automation_inside_each_hour(
    async_client, world
):
    factory, first, second = world
    await submit(async_client, first, payload={"open_prs": 3}, period="2026-11-24T09")
    await submit(async_client, first, payload={"open_prs": 4}, period="2026-11-24T10")
    await submit(async_client, second, payload={"open_prs": 10}, period="2026-11-24T10")
    await submit(async_client, second, payload={"open_prs": 1}, period="2026-11-24T11")

    hourly = await read(async_client, factory, "open_prs", "last", group_by="hour")
    assert [(p["time"], p["value"]) for p in hourly["points"]] == [
        ("2026-11-24T09:00:00Z", 3),
        ("2026-11-24T10:00:00Z", 14),
        ("2026-11-24T11:00:00Z", 1),
    ]


async def test_last_of_a_level_reported_for_each_event_takes_the_latest_time(
    async_client, world
):
    factory, automation, _ = world
    await submit(
        async_client,
        automation,
        payload={"queue": 5},
        effective_at="2026-11-24T10:00:00Z",
    )
    await submit(
        async_client,
        automation,
        payload={"queue": 2},
        effective_at="2026-11-24T12:00:00Z",
    )
    await submit(
        async_client,
        automation,
        payload={"queue": 9},
        effective_at="2026-11-24T11:00:00Z",
    )
    assert (await read(async_client, factory, "queue", "last"))["value"] == 2


async def test_a_tie_goes_to_the_fact_received_last(async_client, world):
    factory, automation, _ = world
    for value in (5, 8):
        await submit(
            async_client,
            automation,
            payload={"queue": value},
            effective_at="2026-11-24T10:00:00Z",
        )
    assert (await read(async_client, factory, "queue", "last"))["value"] == 8


@pytest.mark.parametrize(
    ("key_name", "operation", "named"),
    [
        ("open_prs", "sum", "a level"),
        ("queue", "avg", "a level"),
        ("merged", "last", "a flow"),
        ("green", "sum", "a flow"),
        ("merged", "count_true", "a flow"),
    ],
)
async def test_a_read_that_does_not_fit_the_key_is_refused_and_names_it(
    async_client, world, key_name, operation, named
):
    factory, _, _ = world
    body = await read(async_client, factory, key_name, operation, expect=422)
    assert f"outcome key '{key_name}'" in body["detail"]
    assert named.split()[1] in body["detail"]


async def test_a_flow_still_adds_up_and_a_level_may_use_min_and_count(
    async_client, world
):
    factory, automation, _ = world
    for value in (2, 3):
        await submit(async_client, automation, payload={"merged": value})
    assert (await read(async_client, factory, "merged", "sum"))["value"] == 5
    await submit(async_client, automation, payload={"queue": 4})
    assert (await read(async_client, factory, "queue", "count"))["count"] == 1


async def test_an_unregistered_key_still_reads_as_it_did(async_client, world):
    factory, _, _ = world
    assert (await read(async_client, factory, "nothing", "sum"))["count"] == 0


async def test_every_key_the_service_writes_is_stamped_contract_1(async_client, world):
    factory, _, _ = world
    url = f"{FACTORIES}/{factory.id}/outcome-keys"
    created = await async_client.put(f"{url}/fresh", json={"type": "number"})
    assert created.status_code == 200, created.text
    assert created.json()["outcome_keys"]["fresh"]["contract"] == 1
    made = await async_client.post(
        FACTORIES,
        json={
            "name": "Made",
            "outcome_keys": {"k": {"type": "number", "kind": "level"}},
        },
    )
    assert made.status_code == 201, made.text
    assert made.json()["outcome_keys"]["k"]["contract"] == 1


async def test_a_put_that_repeats_a_contract_0_key_with_facts_changes_nothing(
    async_client,
    async_session,
    mock_authenticated_user,
    outcome_auth,  # noqa: F811
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Alpha factory",
        outcome_keys={"lines": {"type": "number"}},
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    await submit(async_client, automation, payload={"lines": 3})

    url = f"{FACTORIES}/{factory.id}/outcome-keys/lines"
    repeated = await async_client.put(url, json={"type": "number"})
    assert repeated.status_code == 200, repeated.text
    await async_session.refresh(factory)
    assert factory.outcome_keys == {"lines": {"type": "number"}}

    changed = await async_client.put(url, json={"type": "number", "kind": "level"})
    assert changed.status_code == 409, changed.text
