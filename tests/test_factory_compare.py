"""`compare: previous_window` on a factory metric card read."""

# Fixtures imported from test_factory_metrics are redefined as test arguments.
# ruff: noqa: F811

from datetime import UTC, datetime, timedelta

import pytest

from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.factory.specs import preflight_factory_spec
from tests.test_factory_metrics import (  # noqa: F401
    FROZEN_NOW,
    LEVEL,
    _boolean_fact,
    _fact,
    _register_daily_key,
    async_engine,
    declare_default_view,
    frozen_now,
    metric_world,
    read_card_with_window,
    read_cards,
    redefine_merged_prs,
    table_metric_world,
)
from tests.test_factory_specs import (
    TABLE_COLUMNS,
    _install_runtime,
    _preflight_request,
    _write_automation_plugin,
    _write_factory_plugin,
)
from tests.test_outcome_api import outcome_auth  # noqa: F401


COMPARE = {"compare": "previous_window"}


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_card(factory, card: dict) -> None:
    metadata = dict(factory.spec_metadata)
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [*metrics["cards"], card]
    factory.spec_metadata = {**metadata, "metrics": metrics}


def add_sum_card(factory, card_id: str, key: str, **view) -> None:
    add_card(
        factory,
        {
            "id": card_id,
            "type": "metric",
            "title": card_id,
            "query": {"key": key, "stream_name": "code-review", "operation": "sum"},
            "default_view": view,
        },
    )


@pytest.mark.parametrize(
    ("label", "length"),
    [
        ("24h", timedelta(hours=24)),
        ("7d", timedelta(days=7)),
        ("30d", timedelta(days=30)),
    ],
)
async def test_the_previous_window_is_the_same_length_just_before(
    async_client, async_session, metric_world, frozen_now, label, length
):
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", **COMPARE)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", frozen_now - length / 2, 3),
            _fact(factory, automation, "merged_prs", frozen_now - length * 1.5, 5),
            _fact(factory, automation, "merged_prs", frozen_now - length * 1.5, 1),
            _fact(factory, automation, "merged_prs", frozen_now - length * 2.5, 100),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs", label))[
        "result"
    ]

    assert result["value"] == 3
    assert result["previous"] == {
        "value": 6,
        "count": 2,
        "window": {
            "since": iso(frozen_now - length * 2),
            "until": iso(frozen_now - length),
        },
    }


async def test_a_read_without_compare_has_no_previous(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    add_sum_card(factory, "series", "merged_prs", group_by="day")
    async_session.add(_fact(factory, automation, "merged_prs", frozen_now, 1))
    await async_session.commit()

    for card_id in ("merged-prs", "series"):
        entry = await read_card_with_window(async_client, factory, card_id)
        assert "previous" not in entry["result"]


async def test_a_previous_window_with_no_facts_is_null_not_zero(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", **COMPARE)
    async_session.add(
        _fact(factory, automation, "merged_prs", frozen_now - timedelta(days=1), 4)
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]

    assert result["value"] == 4
    assert result["previous"]["value"] is None
    assert result["previous"]["count"] == 0
    assert result["previous"]["window"]["until"] == iso(frozen_now - timedelta(days=7))


async def test_the_all_window_has_no_previous_window(
    async_client, async_session, metric_world, frozen_now
):
    """A card that follows the page cannot know the page will choose `all`."""
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", **COMPARE)
    async_session.add(
        _fact(factory, automation, "merged_prs", frozen_now - timedelta(days=30), 4)
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs", "all"))[
        "result"
    ]

    assert result["value"] == 4
    assert result["previous"] == {"value": None, "count": 0}


async def test_a_boolean_count_compares_like_any_other_count(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {**factory.outcome_keys, "ci_green": {"type": "boolean"}}
    add_card(
        factory,
        {
            "id": "green",
            "type": "metric",
            "title": "green",
            "query": {
                "key": "ci_green",
                "stream_name": "code-review",
                "operation": "count_true",
            },
            "default_view": COMPARE,
        },
    )
    day = timedelta(days=1)
    async_session.add_all(
        [
            _boolean_fact(
                factory, automation, key="ci_green", at=frozen_now - day, value=True
            ),
            _boolean_fact(
                factory, automation, key="ci_green", at=frozen_now - day, value=False
            ),
            *[
                _boolean_fact(
                    factory,
                    automation,
                    key="ci_green",
                    at=frozen_now - 8 * day,
                    value=value,
                )
                for value in (True, True, False)
            ],
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "green"))["result"]

    assert result["value"] == 1
    assert (result["previous"]["value"], result["previous"]["count"]) == (2, 3)


async def test_a_level_compares_its_latest_value_in_each_window(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    redefine_merged_prs(factory, LEVEL, "last")
    declare_default_view(factory, "merged-prs", **COMPARE)
    day = timedelta(days=1)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", frozen_now - 12 * day, 99),
            _fact(factory, automation, "merged_prs", frozen_now - 10 * day, 4),
            _fact(factory, automation, "merged_prs", frozen_now - 8 * day, 6),
            _fact(factory, automation, "merged_prs", frozen_now - 2 * day, 7),
            _fact(factory, automation, "merged_prs", frozen_now - 1 * day, 9),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]

    assert result["value"] == 9
    assert result["previous"]["value"] == 6


async def test_a_series_compares_with_a_window_as_long_as_the_whole_buckets_it_read(
    async_client, async_session, metric_world, frozen_now
):
    """The 7d window starts mid-day; the series reads from the start of that
    day, and so does the length of time before it."""
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", group_by="day", **COMPARE)
    day = timedelta(days=1)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", frozen_now - 1 * day, 2),
            _fact(factory, automation, "merged_prs", frozen_now - 8 * day, 5),
            _fact(factory, automation, "merged_prs", frozen_now - 14 * day, 7),
            _fact(factory, automation, "merged_prs", frozen_now - 30 * day, 100),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]

    first = datetime(2026, 12, 9, tzinfo=UTC)
    assert result["window"]["since"] == iso(first)
    assert result["previous"]["window"] == {
        "since": iso(first - (frozen_now - first)),
        "until": iso(first),
    }
    assert (result["previous"]["value"], result["previous"]["count"]) == (12, 2)


async def test_the_open_bucket_counts_in_the_window_total_headline(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", group_by="day", **COMPARE)
    async_session.add_all(
        [
            _fact(
                factory, automation, "merged_prs", frozen_now - timedelta(hours=1), 8
            ),
            _fact(factory, automation, "merged_prs", frozen_now - timedelta(days=8), 3),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]

    assert result["points"][-1]["state"] == "partial"
    assert result["points"][-1]["value"] == 8
    assert result["previous"]["value"] == 3


async def test_the_open_bucket_is_left_out_of_both_sides_of_last_full_bucket(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    declare_default_view(
        factory, "merged-prs", group_by="day", headline="last_full_bucket", **COMPARE
    )
    today = datetime(2026, 12, 16, tzinfo=UTC)
    day = timedelta(days=1)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", today + timedelta(hours=1), 100),
            _fact(
                factory, automation, "merged_prs", today - day + timedelta(hours=1), 3
            ),
            _fact(
                factory,
                automation,
                "merged_prs",
                today - 2 * day + timedelta(hours=1),
                5,
            ),
            _fact(
                factory,
                automation,
                "merged_prs",
                today - 3 * day + timedelta(hours=1),
                100,
            ),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]

    complete = [point for point in result["points"] if point["state"] == "complete"]
    assert complete[-1]["value"] == 3
    assert result["previous"]["value"] == 5
    assert result["previous"]["window"] == {
        "since": iso(today - 2 * day),
        "until": iso(today - day),
    }


async def test_last_full_bucket_compares_over_the_all_window(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    declare_default_view(
        factory, "merged-prs", group_by="day", headline="last_full_bucket", **COMPARE
    )
    today = datetime(2026, 12, 16, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", today - timedelta(hours=23), 3),
            _fact(factory, automation, "merged_prs", today - timedelta(hours=47), 5),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "merged-prs", "all"))[
        "result"
    ]

    assert result["previous"]["value"] == 5


async def test_a_series_with_nothing_before_it_has_no_previous_value(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", group_by="day", **COMPARE)
    async_session.add(
        _fact(factory, automation, "merged_prs", frozen_now - timedelta(days=1), 2)
    )
    await async_session.commit()

    previous = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]["previous"]

    assert (previous["value"], previous["count"]) == (None, 0)


async def test_a_key_reported_by_period_keeps_the_periods_before_the_series(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    add_sum_card(factory, "daily", "daily_prs", group_by="day", **COMPARE)
    add_sum_card(factory, "daily-gap", "daily_prs", group_by="day", **COMPARE)
    midnight = datetime(2026, 12, 9, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(factory, automation, "daily_prs", midnight - timedelta(days=1), 4),
            _fact(factory, automation, "daily_prs", midnight - timedelta(days=3), 6),
            _fact(factory, automation, "daily_prs", midnight + timedelta(days=1), 9),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "daily"))["result"]

    # The report of 12-01 counts at the start of its period, before the
    # 08:30 the length of time alone would start at.
    assert result["previous"]["window"]["since"] == iso(
        datetime(2026, 12, 1, tzinfo=UTC)
    )
    assert (result["previous"]["value"], result["previous"]["count"]) == (10, 2)


async def test_a_key_reported_by_period_with_no_previous_period_is_null(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    add_sum_card(factory, "daily-series", "daily_prs", group_by="day", **COMPARE)
    add_sum_card(factory, "daily-scalar", "daily_prs", **COMPARE)
    async_session.add(
        _fact(
            factory,
            automation,
            "daily_prs",
            datetime(2026, 12, 12, tzinfo=UTC),
            9,
        )
    )
    await async_session.commit()

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "daily-series"}, {"card_id": "daily-scalar"}],
    )

    assert read["daily-series"]["result"]["previous"]["value"] is None
    assert read["daily-scalar"]["result"]["value"] == 9
    assert read["daily-scalar"]["result"]["previous"]["value"] is None


async def test_a_level_series_compares_the_newest_reported_bucket_before_it(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    redefine_merged_prs(factory, LEVEL, "last")
    declare_default_view(
        factory, "merged-prs", group_by="day", headline="last", **COMPARE
    )
    day = timedelta(days=1)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", frozen_now - 12 * day, 99),
            _fact(factory, automation, "merged_prs", frozen_now - 10 * day, 4),
            _fact(factory, automation, "merged_prs", frozen_now - 9 * day, 6),
            _fact(factory, automation, "merged_prs", frozen_now - 1 * day, 9),
        ]
    )
    await async_session.commit()

    previous = (await read_card_with_window(async_client, factory, "merged-prs"))[
        "result"
    ]["previous"]

    assert previous["value"] == 6


def add_fix_ratio(factory, **view) -> None:
    factory.outcome_keys = {**factory.outcome_keys, "needed_fix": {"type": "boolean"}}
    add_card(
        factory,
        {
            "id": "fix-ratio",
            "type": "metric",
            "title": "fix-ratio",
            "query": {
                "operation": "ratio",
                "numerator": {
                    "key": "needed_fix",
                    "stream_name": "code-review",
                    "operation": "count_true",
                },
                "denominator": {
                    "key": "needed_fix",
                    "stream_name": "code-review",
                    "operation": "count",
                },
            },
            "display": {"format": "percent"},
            "default_view": view,
        },
    )


def fix_facts(factory, automation, at: datetime, *values: bool):
    return [
        _boolean_fact(factory, automation, key="needed_fix", at=at, value=value)
        for value in values
    ]


@pytest.mark.parametrize("group_by", [None, "day"], ids=["scalar", "series"])
async def test_a_ratio_compares_the_ratio_of_the_totals_not_the_buckets(
    async_client, async_session, metric_world, frozen_now, group_by
):
    factory, automation, _run, _token = metric_world
    add_fix_ratio(factory, **COMPARE, **({"group_by": group_by} if group_by else {}))
    day = timedelta(days=1)
    async_session.add_all(
        [
            *fix_facts(factory, automation, frozen_now - day, True, False),
            # 1 of 1, then 2 of 3: the ratio of the totals is 3 of 4, and the
            # mean of the two daily ratios would be 5 of 6.
            *fix_facts(factory, automation, frozen_now - 10 * day, True),
            *fix_facts(factory, automation, frozen_now - 9 * day, True, True, False),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "fix-ratio"))["result"]

    assert result["previous"]["value"] == 0.75
    assert result["previous"]["count"] == 4


async def test_a_ratio_with_nothing_before_it_has_no_previous_value(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    add_fix_ratio(factory, **COMPARE)
    async_session.add_all(
        fix_facts(factory, automation, frozen_now - timedelta(days=1), True)
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "fix-ratio"))["result"]

    assert result["value"] == 1
    assert result["previous"]["value"] is None


def test_the_stream_ignores_the_previous_window_that_moves_with_the_clock():
    def entry(until: datetime, since: datetime):
        return factory_metrics.FactoryPageCardRead(
            placement_id="c",
            card_id="c",
            as_of=until,
            result=factory_metrics.ScalarMetricResult(
                value=1,
                count=1,
                window=factory_metrics.MetricWindow(
                    label="7d", since=until - timedelta(days=7), until=until
                ),
                previous=factory_metrics.PreviousMetric(
                    value=2,
                    count=1,
                    window=factory_metrics.PreviousWindow(since=since, until=until),
                ),
            ),
        )

    first = entry(FROZEN_NOW, FROZEN_NOW - timedelta(days=14))
    later = entry(FROZEN_NOW + timedelta(seconds=5), FROZEN_NOW)

    assert factory_metrics._card_change_fingerprint(
        first
    ) == factory_metrics._card_change_fingerprint(later)


@pytest.mark.parametrize(
    "view",
    [
        pytest.param({"window": "all", **COMPARE}, id="all-window"),
        pytest.param({"headline": "rate", **COMPARE}, id="rate-headline"),
    ],
)
async def test_a_preview_that_cannot_compare_is_an_error_for_that_card_only(
    async_client, metric_world, view
):
    factory, _automation, _run, _token = metric_world

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "merged-prs", "view": view}, {"card_id": "reviewed-prs"}],
    )

    assert read["merged-prs"]["error"]["code"] == "view_not_supported"
    assert "compare" in read["merged-prs"]["error"]["message"]
    assert read["reviewed-prs"].get("error") is None


async def test_a_preview_can_ask_for_compare(async_client, metric_world, frozen_now):
    factory, _automation, _run, _token = metric_world

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "merged-prs", "view": COMPARE}],
    )

    assert read["merged-prs"]["result"]["previous"]["value"] is None


async def test_a_table_card_preview_with_compare_is_an_error(
    async_client, table_metric_world
):
    factory, _automation, _run, _token = table_metric_world

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "active-conversations", "view": COMPARE}],
    )

    assert read["active-conversations"]["error"]["code"] == "view_not_supported"
    assert "table" in read["active-conversations"]["error"]["message"]


@pytest.mark.parametrize(
    ("card_id", "view"),
    [
        pytest.param("merged-prs", {"window": "all", **COMPARE}, id="all-window"),
        pytest.param("merged-prs", {"headline": "rate", **COMPARE}, id="rate"),
        pytest.param("active-conversations", COMPARE, id="table"),
    ],
)
async def test_saving_a_compare_that_cannot_be_read_is_refused(
    async_client, async_session, metric_world, card_id, view
):
    factory, _automation, _run, _token = metric_world
    factory.spec_metadata = {
        **factory.spec_metadata,
        "metrics": {
            "cards": [
                *factory.spec_metadata["metrics"]["cards"],
                {
                    "id": "active-conversations",
                    "type": "table",
                    "title": "Active",
                    "query": {"key": "table_key", "stream_name": "code-review"},
                },
            ]
        },
    }
    factory.outcome_keys = {
        **factory.outcome_keys,
        "table_key": {"type": "json", "shape": "table.v1", "columns": TABLE_COLUMNS},
    }
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    refused = await async_client.put(
        page,
        json={"cards": [{"card_id": card_id, "view": view}], "version": 0},
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"
    assert "compare" in refused.json()["detail"][0]["msg"]


async def test_saving_the_all_window_over_a_declared_compare_is_refused(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    declare_default_view(factory, "merged-prs", **COMPARE)
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    refused = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "merged-prs", "view": {"window": "all"}}],
            "version": 0,
        },
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"


async def test_a_saved_compare_that_fits_is_accepted(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    saved = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "merged-prs", "view": {"window": "30d", **COMPARE}}],
            "version": 0,
        },
    )

    assert saved.status_code == 200, saved.text


async def test_the_card_options_route_refuses_compare_over_the_all_window(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    await async_session.commit()
    options = f"/api/automation/v1/factories/{factory.id}/pages/default/card-options"

    refused = await async_client.patch(
        f"{options}/merged-prs",
        json={"options": {"window": "all", **COMPARE}},
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"


def _compare_card(card_id: str, card_type: str, view: dict) -> dict:
    query = (
        {"key": "active_conversations", "stream_name": "telemetry"}
        if card_type == "table"
        else {
            "key": "conversation_count",
            "stream_name": "telemetry",
            "operation": "sum",
        }
    )
    return {
        "id": card_id,
        "type": card_type,
        "title": card_id,
        "query": query,
        "default_view": view,
    }


@pytest.mark.parametrize(
    ("card_type", "view", "valid"),
    [
        pytest.param("metric", COMPARE, True, id="metric"),
        pytest.param("metric", {"window": "7d", **COMPARE}, True, id="window"),
        pytest.param(
            "metric",
            {
                "window": "all",
                "group_by": "day",
                "headline": "last_full_bucket",
                **COMPARE,
            },
            True,
            id="all-with-last-full-bucket",
        ),
        pytest.param("metric", {"window": "all", **COMPARE}, False, id="all-window"),
        pytest.param("metric", {"headline": "rate", **COMPARE}, False, id="rate"),
        pytest.param("table", COMPARE, False, id="table"),
    ],
)
async def test_preflight_refuses_a_compare_that_cannot_be_read(
    tmp_path, card_type, view, valid
):
    repo = tmp_path / "compare-preflight"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "telemetry",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "telemetry",
            "keys": {
                "active_conversations": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                },
                "conversation_count": {"type": "number"},
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "telemetry",
                    "plugin": {"repo_path": "telemetry"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {"cards": [_compare_card("card", card_type, view)]},
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is valid, response.errors
    if not valid:
        [error] = response.errors
        assert error.code == "metric_card_view_unsupported"
        assert error.location.endswith("default_view.compare")
