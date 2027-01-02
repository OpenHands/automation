"""Totals, increments, periods and dedupe keys through the outcome API."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import AutomationRun, AutomationRunStatus, Factory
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
        name="Semantics factory",
        outcome_keys={
            "merged": {"type": "number", "reporting": "periods", "grain": "week"},
            "deploys": {"type": "number", "reporting": "periods", "grain": "day"},
            "lines": {"type": "number"},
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
    return await client.post(
        SUBMIT, params={"automation_id": str(automation.id)}, json=body
    )


async def aggregate(client, factory, key, operation="sum", **params):
    response = await client.get(
        f"{FACTORIES}/{factory.id}/outcomes/aggregate",
        params={"key": key, "operation": operation, **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_one_submission_reports_a_period_and_an_event(async_client, world):
    factory, automation, _ = world
    weekly = {
        "key": "merged",
        "type": "number",
        "value": 3,
        "period": "2025-W48",
        "dimensions": {"repo": "api"},
    }
    event = {
        "key": "lines",
        "type": "number",
        "value": 412,
        "effective_at": "2025-11-26T10:00:00+02:00",
        "dedupe_key": "pr-1",
        "dimensions": {"repo": "web"},
    }
    sent = await submit(async_client, automation, values=[weekly, event])
    assert sent.status_code == 201, sent.text
    assert sent.json() == {"stored": 2, "duplicates": 0}
    again = await submit(async_client, automation, values=[event])
    assert again.status_code == 201, again.text
    assert again.json() == {"stored": 0, "duplicates": 1}

    listed = await async_client.get(f"{FACTORIES}/{factory.id}/outcomes/values")
    assert listed.json()["total"] == 2
    facts = {v["key"]: v for v in listed.json()["values"]}
    assert facts["merged"]["effective_at"] == "2025-11-24T00:00:00Z"
    assert facts["merged"]["dedupe_key"] is None
    assert facts["merged"]["dimensions"] == {"repo": "api"}
    assert facts["lines"]["effective_at"] == "2025-11-26T08:00:00Z"
    assert facts["lines"]["dedupe_key"] == "pr-1"
    assert facts["lines"]["dimensions"] == {"repo": "web"}
    for key, value in [("merged", 3), ("lines", 412)]:
        result = await aggregate(async_client, factory, key)
        assert (result["value"], result["count"]) == (value, 1)

    # Repeating the event must not suppress a new report for the period.
    correction = await submit(
        async_client, automation, values=[event, {**weekly, "value": 7}]
    )
    assert correction.json() == {"stored": 1, "duplicates": 1}
    assert (await aggregate(async_client, factory, "merged"))["value"] == 7


async def test_each_field_is_supplied_at_only_one_level(async_client, world):
    factory, automation, _ = world
    for field, value in [
        ("period", "2025-W48"),
        ("effective_at", "2025-11-24T10:00:00Z"),
        ("dedupe_key", "pr-1"),
        ("dimensions", {"repo": "web"}),
    ]:
        key = "merged" if field == "period" else "lines"
        for item_value in (value, None):
            item = {"key": key, "type": "number", "value": 1, field: item_value}
            response = await submit(
                async_client, automation, values=[item], **{field: value}
            )
            assert response.status_code == 422, response.text
            assert "values[0]" in response.text and key in response.text
            assert field in response.text
    listed = await async_client.get(f"{FACTORIES}/{factory.id}/outcomes/values")
    assert listed.json()["total"] == 0


async def test_invalid_item_names_its_position_and_key_and_stores_nothing(
    async_client, world
):
    factory, automation, _ = world
    period = {"period": "2025-W48"}
    happened = "2025-11-24T00:00:00Z"
    for key, fields, shared, reason in [
        ("merged", {}, {}, "Send period"),
        ("merged", {"period": "2025-11-24"}, {}, "YYYY-Www"),
        ("merged", {"period": "2999-W01"}, {}, "future"),
        ("merged", {**period, "dedupe_key": "x"}, {}, "do not apply"),
        ("merged", {**period, "effective_at": happened}, {}, "do not apply"),
        ("lines", period, {}, "period applies only"),
        ("lines", {}, {"period": "2025-11-24"}, "period applies only"),
    ]:
        first = {"key": "deploys", "type": "number", "value": 1}
        if not shared:
            first["period"] = "2025-11-24"
        invalid = {"key": key, "type": "number", "value": 2, **fields}
        response = await submit(
            async_client, automation, values=[first, invalid], **shared
        )
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert "values[1]" in detail and key in detail and reason in detail, detail
    listed = await async_client.get(f"{FACTORIES}/{factory.id}/outcomes/values")
    assert listed.json()["total"] == 0


async def test_typed_items_keep_metadata_limits_and_unique_keys(async_client, world):
    factory, automation, _ = world
    event = {"key": "lines", "type": "number", "value": 1}
    for values in [
        [{**event, "dedupe_key": "x" * 201}],
        [{**event, "dimensions": {"repo": "x" * 65}}],
        [{**event, "dimensions": {"repo": name}} for name in ("api", "web")],
    ]:
        response = await submit(async_client, automation, values=values)
        assert response.status_code == 422, response.text
    assert (await aggregate(async_client, factory, "lines"))["count"] == 0


async def test_typed_items_share_only_the_fields_sent_at_the_top_level(
    async_client, world
):
    factory, automation, _ = world
    response = await submit(
        async_client,
        automation,
        dimensions={"repo": "api"},
        values=[
            {"key": "merged", "type": "number", "value": 3, "period": "2025-W48"},
            {"key": "lines", "type": "number", "value": 4},
        ],
    )
    assert response.status_code == 201, response.text
    listed = await async_client.get(f"{FACTORIES}/{factory.id}/outcomes/values")
    assert listed.json()["total"] == 2
    for fact in listed.json()["values"]:
        assert fact["dimensions"] == {"repo": "api"}


async def test_a_later_total_replaces_an_earlier_one_for_the_same_period(
    async_client, world
):
    factory, automation, _ = world
    for period, value in [
        ("2025-W47", 15),
        ("2025-W48", 3),
        ("2025-W48", 7),
        ("2025-W48", 12),
    ]:
        response = await submit(
            async_client, automation, payload={"merged": value}, period=period
        )
        assert response.status_code == 201, response.text

    total = await aggregate(async_client, factory, "merged")
    assert (total["value"], total["count"]) == (27, 2)
    weekly = await aggregate(async_client, factory, "merged", group_by="week")
    assert [(p["time"], p["value"]) for p in weekly["points"]] == [
        ("2025-11-17T00:00:00Z", 15),
        ("2025-11-24T00:00:00Z", 12),
    ]
    listed = await async_client.get(
        f"{FACTORIES}/{factory.id}/outcomes/values", params={"key": "merged"}
    )
    assert listed.json()["total"] == 4
    assert {v["effective_at"] for v in listed.json()["values"]} == {
        "2025-11-17T00:00:00Z",
        "2025-11-24T00:00:00Z",
    }


async def test_a_later_total_replaces_an_earlier_one_after_a_stream_rename(
    async_client, async_session, world
):
    factory, automation, _ = world
    for stream, value in [(None, 10), ("code-review", 11), ("security", 12)]:
        automation.outcome_stream_name = stream
        await async_session.commit()
        response = await submit(
            async_client, automation, payload={"merged": value}, period="2025-W48"
        )
        assert response.status_code == 201, response.text

    sums = {
        stream: await aggregate(async_client, factory, "merged", **filters)
        for stream, filters in [
            ("all", {}),
            ("code-review", {"stream_name": "code-review"}),
            ("security", {"stream_name": "security"}),
        ]
    }
    assert {s: (v["value"], v["count"]) for s, v in sums.items()} == {
        "all": (12, 1),
        "code-review": (None, 0),
        "security": (12, 1),
    }


async def test_a_period_counts_at_its_start_whatever_the_window_and_the_run_time(
    async_client, world
):
    factory, automation, _ = world
    await submit(async_client, automation, payload={"deploys": 4}, period="2025-11-23")
    await submit(async_client, automation, payload={"deploys": 6}, period="2025-11-24")

    window = {"since": "2025-11-24T00:00:00Z", "until": "2025-11-25T00:00:00Z"}
    assert (await aggregate(async_client, factory, "deploys", **window))["value"] == 6
    until_start = {"until": "2025-11-24T00:00:00Z"}
    assert (await aggregate(async_client, factory, "deploys", **until_start))[
        "value"
    ] == 4


async def test_totals_replace_only_within_the_same_automation_and_dimensions(
    async_client, world
):
    factory, first, second = world
    period = "2025-W48"
    for automation, dimensions, value in [
        (first, None, 5),
        (second, None, 7),
        (first, {"repo": "api"}, 3),
        (first, {"repo": "web"}, 4),
        (first, {"repo": "api"}, 6),
        (first, {"team": "x", "repo": "db"}, 1),
        (first, {"repo": "db", "team": "x"}, 2),
    ]:
        body = {"payload": {"merged": value}, "period": period}
        if dimensions:
            body["dimensions"] = dimensions
        response = await submit(async_client, automation, **body)
        assert response.status_code == 201, response.text

    # first: 5 + api 6 + web 4 + db 2; second: 7
    result = await aggregate(async_client, factory, "merged")
    assert (result["value"], result["count"]) == (24, 5)


async def test_the_run_filter_picks_the_latest_total_each_run_reported(
    async_client, async_session, world
):
    factory, automation, _ = world
    runs = [
        AutomationRun(automation_id=automation.id, status=AutomationRunStatus.RUNNING)
        for _ in range(2)
    ]
    async_session.add_all(runs)
    await async_session.commit()
    first_run, second_run = (str(run.id) for run in runs)

    for period, value, run_id in [
        ("2025-W48", 5, first_run),
        ("2025-W48", 9, first_run),
        ("2025-W47", 3, first_run),
        ("2025-W48", 8, second_run),
    ]:
        response = await submit(
            async_client,
            automation,
            payload={"merged": value},
            period=period,
            run_id=run_id,
        )
        assert response.status_code == 201, response.text

    async def counted(**params):
        result = await aggregate(async_client, factory, "merged", **params)
        return result["value"], result["count"]

    assert await counted(run_id=first_run) == (12, 2)
    assert await counted(run_id=second_run) == (8, 1)
    # Without the filter the runs compete: the report received last wins.
    assert await counted() == (11, 2)

    response = await submit(
        async_client, automation, payload={"merged": 4}, period="2025-W48"
    )
    assert response.status_code == 201, response.text
    assert await counted() == (7, 2)
    assert await counted(run_id=first_run) == (12, 2)
    assert await counted(run_id=second_run) == (8, 1)


async def test_a_total_must_carry_a_period_that_fits_its_grain(async_client, world):
    factory, automation, _ = world
    cases = [
        ({"payload": {"merged": 1}}, "Send period as YYYY-Www"),
        ({"payload": {"merged": 1}, "period": "2025-11-24"}, "Use YYYY-Www"),
        ({"payload": {"merged": 1}, "period": "2027-W53"}, "Use YYYY-Www"),
        ({"payload": {"merged": 1}, "period": "2999-W01"}, "future"),
        (
            {
                "payload": {"merged": 1},
                "period": "2025-W48",
                "effective_at": "2025-11-24T10:00:00Z",
            },
            "effective_at and dedupe_key",
        ),
        (
            {"payload": {"merged": 1}, "period": "2025-W48", "dedupe_key": "pr-1"},
            "effective_at and dedupe_key",
        ),
    ]
    for body, message in cases:
        response = await submit(async_client, automation, **body)
        assert response.status_code == 422, (body, response.text)
        assert message in response.text, (body, response.text)
    assert (await aggregate(async_client, factory, "merged"))["count"] == 0


async def test_an_increment_counts_when_it_happened_and_not_when_it_arrived(
    async_client, world
):
    factory, automation, _ = world
    for value, happened in [(2, "2025-11-23T23:30:00Z"), (3, "2025-11-24T00:30:00Z")]:
        response = await submit(
            async_client, automation, payload={"lines": value}, effective_at=happened
        )
        assert response.status_code == 201, response.text
    await submit(async_client, automation, payload={"lines": 10})

    daily = await aggregate(
        async_client,
        factory,
        "lines",
        group_by="day",
        until=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    )
    assert [(p["time"], p["value"]) for p in daily["points"]] == [
        ("2025-11-23T00:00:00Z", 2),
        ("2025-11-24T00:00:00Z", 3),
    ]
    recent = await aggregate(
        async_client,
        factory,
        "lines",
        since=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    )
    assert recent["value"] == 10


async def test_an_increment_refuses_a_period_and_a_future_time(async_client, world):
    _, automation, _ = world
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    for body, message in [
        ({"payload": {"lines": 1}, "period": "2025-W48"}, "period applies only"),
        ({"payload": {"lines": 1}, "effective_at": future}, "future"),
    ]:
        response = await submit(async_client, automation, **body)
        assert response.status_code == 422, (body, response.text)
        assert message in response.text


async def test_a_dedupe_key_makes_an_increment_count_once(async_client, world):
    factory, first, second = world
    sent = await submit(async_client, first, payload={"lines": 5}, dedupe_key="pr-1")
    assert sent.status_code == 201 and sent.json() == {"stored": 1, "duplicates": 0}
    again = await submit(async_client, second, payload={"lines": 5}, dedupe_key="pr-1")
    assert again.status_code == 201 and again.json() == {"stored": 0, "duplicates": 1}
    other = await submit(async_client, first, payload={"lines": 7}, dedupe_key="pr-2")
    assert other.json() == {"stored": 1, "duplicates": 0}
    assert (await aggregate(async_client, factory, "lines"))["value"] == 12


async def test_a_dedupe_key_is_scoped_to_each_key_of_the_submission(
    async_client, world
):
    factory, automation, _ = world
    both = {"payload": {"lines": 1, "other": 2}, "dedupe_key": "event-1"}
    await async_client.put(
        f"{FACTORIES}/{factory.id}/outcome-keys/other", json={"type": "number"}
    )
    first = await submit(async_client, automation, **both)
    assert first.json() == {"stored": 2, "duplicates": 0}
    second = await submit(async_client, automation, **both)
    assert second.json() == {"stored": 0, "duplicates": 2}


async def test_the_registry_checks_semantics_and_protects_keys_in_use(
    async_client, world
):
    factory, automation, _ = world
    url = f"{FACTORIES}/{factory.id}/outcome-keys"
    for definition in [
        {"type": "number", "reporting": "periods"},
        {"type": "string", "reporting": "periods", "grain": "day"},
        {"type": "number", "grain": "day"},
        {"type": "number", "reporting": "periods", "grain": "year"},
        {"type": "number", "semantics": "gauge"},
    ]:
        response = await async_client.put(f"{url}/fresh", json=definition)
        assert response.status_code == 422, (definition, response.text)

    created = await async_client.put(
        f"{url}/fresh",
        json={"type": "number", "reporting": "periods", "grain": "month"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["outcome_keys"]["fresh"] == {
        "type": "number",
        "contract": 1,
        "reporting": "periods",
        "kind": "flow",
        "grain": "month",
        "shape": None,
        "columns": None,
    }
    unused = await async_client.put(
        f"{url}/fresh", json={"type": "number", "reporting": "periods", "grain": "day"}
    )
    assert unused.status_code == 200, unused.text

    await submit(async_client, automation, payload={"merged": 1}, period="2025-W48")
    for definition in [
        {"type": "number", "reporting": "periods", "grain": "day"},
        {"type": "number"},
    ]:
        refused = await async_client.put(f"{url}/merged", json=definition)
        assert refused.status_code == 409, refused.text
    same = await async_client.put(
        f"{url}/merged",
        json={"type": "number", "reporting": "periods", "grain": "week"},
    )
    assert same.status_code == 200, same.text


async def test_a_window_with_an_offset_selects_the_same_facts_as_utc(
    async_client, world
):
    factory, automation, _ = world
    response = await submit(
        async_client,
        automation,
        payload={"lines": 5},
        effective_at="2025-11-20T10:00:00+02:00",
    )
    assert response.status_code == 201, response.text

    values_url = f"{FACTORIES}/{factory.id}/outcomes/values"
    listed = await async_client.get(values_url, params={"key": "lines"})
    assert listed.json()["values"][0]["effective_at"] == "2025-11-20T08:00:00Z"
    for window in [
        {"since": "2025-11-20T07:00:00Z", "until": "2025-11-20T09:00:00Z"},
        {"since": "2025-11-20T09:00:00+02:00", "until": "2025-11-20T11:00:00+02:00"},
        {"since": "2025-11-20T02:00:00-05:00", "until": "2025-11-20T04:00:00-05:00"},
        {"since": "2025-11-20T07:00:00", "until": "2025-11-20T09:00:00"},
    ]:
        total = await aggregate(async_client, factory, "lines", **window)
        assert total["count"] == 1, window
        listed = await async_client.get(values_url, params=window)
        assert listed.json()["total"] == 1, window
    outside = {
        "since": "2025-11-20T08:30:00+02:00",
        "until": "2025-11-20T10:00:00+02:00",
    }
    assert (await aggregate(async_client, factory, "lines", **outside))["count"] == 0


async def test_a_datetime_value_reads_back_as_the_same_instant_in_utc(
    async_client, world
):
    factory, automation, _ = world
    registered = await async_client.put(
        f"{FACTORIES}/{factory.id}/outcome-keys/when", json={"type": "datetime"}
    )
    assert registered.status_code == 200, registered.text
    sent = [
        "2025-11-20T10:00:00-05:00",
        "2025-11-20T11:00:00Z",
        "2025-11-20T12:00:00",
    ]
    for value in sent:
        response = await submit(
            async_client,
            automation,
            values=[{"key": "when", "type": "datetime", "value": value}],
        )
        assert response.status_code == 201, response.text

    listed = await async_client.get(
        f"{FACTORIES}/{factory.id}/outcomes/values", params={"key": "when"}
    )
    assert sorted(v["value"] for v in listed.json()["values"]) == [
        "2025-11-20T11:00:00Z",
        "2025-11-20T12:00:00Z",
        "2025-11-20T15:00:00Z",
    ]


async def test_a_time_outside_the_utc_range_is_refused(async_client, world):
    factory, automation, _ = world
    for effective_at in ["0001-01-01T00:00:00+05:00", "9999-12-31T23:00:00-05:00"]:
        response = await submit(
            async_client, automation, payload={"lines": 1}, effective_at=effective_at
        )
        assert response.status_code == 422, (effective_at, response.text)
        assert "range" in response.text
    response = await submit(
        async_client,
        automation,
        payload={"lines": 1},
        effective_at="0001-01-01T00:00:00Z",
    )
    assert response.status_code == 201, response.text

    response = await async_client.get(
        f"{FACTORIES}/{factory.id}/outcomes/values",
        params={"since": "0001-01-01T00:00:00+05:00"},
    )
    assert response.status_code == 422, response.text
