"""Factory metric card JSON and SSE reads."""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openhands.automation import schemas
from openhands.automation.config import clear_config_cache
from openhands.automation.db import set_sqlite_mode, using_sqlite
from openhands.automation.factory import card_options, metrics as factory_metrics
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    AutomationRun,
    AutomationRunStatus,
    AutomationVisibility,
    Base,
    Factory,
    FactoryPage,
)
from openhands.automation.schemas import (
    FactoryMetricCardDefaultView,
    FactoryMetricCardDisplay,
    FactoryMetrics,
)
from openhands.automation.utils.kv import create_kv_token
from tests.test_outcome_api import make_automation, outcome_auth  # noqa: F401


SUBMIT = "/api/automation/v1/outcomes"


@pytest.fixture
async def async_engine(tmp_path) -> AsyncGenerator[AsyncEngine, None]:
    previous_sqlite_mode = using_sqlite()
    set_sqlite_mode(True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
    finally:
        await engine.dispose()
        set_sqlite_mode(previous_sqlite_mode)


@pytest.fixture
async def metric_world(async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Metrics factory",
        outcome_keys={
            "merged_prs": {"type": "number"},
            "reviewed_prs": {"type": "number"},
        },
        spec_metadata={
            "kind": "factory_spec",
            "identifier": "metrics-factory",
            "factory_plugin": {"source": "github:OpenHands/extensions"},
            "inputs": {},
            "manifest": {"name": "Metrics factory"},
            "automations": [],
            "metrics": {
                "cards": [
                    {
                        "id": "merged-prs",
                        "type": "metric",
                        "title": "Merged PRs",
                        "query": {
                            "key": "merged_prs",
                            "stream_name": "code-review",
                            "operation": "sum",
                        },
                        "display": {"format": "number", "unit": "PRs"},
                        "default_view": {"headline": "window_total"},
                    },
                    {
                        "id": "reviewed-prs",
                        "type": "metric",
                        "title": "Reviewed PRs",
                        "query": {
                            "key": "reviewed_prs",
                            "stream_name": "code-review",
                            "operation": "sum",
                        },
                        "display": {"format": "number", "unit": "reviews"},
                        "default_view": {"headline": "window_total"},
                    },
                ]
            },
        },
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="code-review",
    )
    run = AutomationRun(automation_id=automation.id, status=AutomationRunStatus.RUNNING)
    async_session.add(run)
    await async_session.commit()
    token = create_kv_token(
        "outcome-test-secret-at-least-32-bytes", automation.id, run.id
    )
    return factory, automation, run, token


TABLE_COLUMNS = [
    {"name": "worker_type", "title": "Worker type", "type": "string"},
    {"name": "conversations", "title": "Conversations", "type": "integer"},
]


@pytest.fixture
async def table_metric_world(async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Table metrics factory",
        outcome_keys={
            "active_conversations": {
                "type": "json",
                "shape": "table.v1",
                "columns": TABLE_COLUMNS,
            },
            "conversations_by_worker": {
                "type": "json",
                "shape": "table.v1",
                "columns": TABLE_COLUMNS,
            },
            "conversation_count": {"type": "number"},
        },
        spec_metadata={
            "kind": "factory_spec",
            "identifier": "table-metrics-factory",
            "factory_plugin": {"source": "github:OpenHands/extensions"},
            "inputs": {},
            "manifest": {"name": "Table metrics factory"},
            "automations": [],
            "metrics": {
                "cards": [
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": {
                            "key": "active_conversations",
                            "stream_name": "telemetry",
                        },
                        "default_view": {"size": "tall", "max_rows": 1},
                    },
                    {
                        "id": "conversations-by-worker",
                        "type": "table",
                        "title": "Conversations by worker type",
                        "query": {
                            "key": "conversations_by_worker",
                            "stream_name": "telemetry",
                            "headline_key": "conversation_count",
                        },
                        "default_view": {"size": "tall", "max_rows": 10},
                    },
                ]
            },
        },
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="telemetry",
    )
    run = AutomationRun(automation_id=automation.id, status=AutomationRunStatus.RUNNING)
    async_session.add(run)
    await async_session.commit()
    token = create_kv_token(
        "outcome-test-secret-at-least-32-bytes", automation.id, run.id
    )
    return factory, automation, run, token


def reads_url(factory) -> str:
    return f"/api/automation/v1/factories/{factory.id}/pages/default/reads"


async def submit(
    client,
    session,
    token: str,
    dedupe_key: str | None,
    value: int = 1,
    key: str = "merged_prs",
    period: str | None = None,
):
    body = {"payload": {key: value}, "dedupe_key": dedupe_key}
    if period is not None:
        body["period"] = period
    response = await client.post(
        SUBMIT,
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    await session.commit()
    return response.json()


async def submit_table(
    client,
    session,
    token: str,
    dedupe_key: str,
    rows: list[list],
    *,
    key: str = "active_conversations",
    total_rows: int | None = None,
):
    value: dict[str, object] = {"rows": rows}
    if total_rows is not None:
        value["total_rows"] = total_rows
    response = await client.post(
        SUBMIT,
        json={
            "values": [{"key": key, "type": "json", "value": value}],
            "dedupe_key": dedupe_key,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    await session.commit()
    return response.json()


async def read_card(client, factory, card_id: str = "merged-prs", window: str = "7d"):
    response = await client.post(
        reads_url(factory),
        json={"window": window, "cards": [{"card_id": card_id}]},
    )
    assert response.status_code == 200, response.text
    [entry] = response.json()["cards"]
    return entry


async def test_factory_detail_exposes_ordered_metric_card_descriptors(
    async_client, metric_world
):
    factory, _automation, _run, _token = metric_world

    response = await async_client.get(f"/api/automation/v1/factories/{factory.id}")

    assert response.status_code == 200, response.text
    assert response.json()["metric_cards"] == [
        {
            "id": "merged-prs",
            "type": "metric",
            "title": "Merged PRs",
            "query": {
                "key": "merged_prs",
                "stream_name": "code-review",
                "operation": "sum",
            },
            "display": {"format": "number", "unit": "PRs"},
            "default_view": {"headline": "window_total"},
        },
        {
            "id": "reviewed-prs",
            "type": "metric",
            "title": "Reviewed PRs",
            "query": {
                "key": "reviewed_prs",
                "stream_name": "code-review",
                "operation": "sum",
            },
            "display": {"format": "number", "unit": "reviews"},
            "default_view": {"headline": "window_total"},
        },
    ]


async def test_a_stored_card_that_does_not_load_keeps_its_place(
    async_client, async_session, metric_world
):
    """A stored card that breaks a model limit fails alone, in its place.

    Rows come from validated manifests, so this is a hand-edited row or a limit
    tightened after the row was written. The factory still loads and lists,
    the other cards still read, and the bad card stays in `metric_cards` so a
    client keeps its placement and shows its error.
    """
    factory, _automation, _run, _token = metric_world
    metadata = dict(factory.spec_metadata)
    cards = [dict(card) for card in metadata["metrics"]["cards"]]
    cards[0]["display"] = {**cards[0]["display"], "unit": "u" * 41}
    metadata["metrics"] = {"cards": cards}
    factory.spec_metadata = metadata
    await async_session.commit()

    detail = await async_client.get(f"/api/automation/v1/factories/{factory.id}")
    listed = await async_client.get("/api/automation/v1/factories")
    reads = await async_client.post(
        reads_url(factory),
        json={
            "window": "7d",
            "cards": [{"card_id": "merged-prs"}, {"card_id": "reviewed-prs"}],
        },
    )

    assert detail.status_code == 200, detail.text
    broken, readable = detail.json()["metric_cards"]
    assert broken == {
        "id": "merged-prs",
        "type": "metric",
        "title": "Merged PRs",
        "error": "display.unit: String should have at most 40 characters",
    }
    assert readable["id"] == "reviewed-prs"
    assert readable["query"]["key"] == "reviewed_prs"
    assert detail.json()["spec_managed"] is True
    assert listed.status_code == 200, listed.text
    [listed_factory] = listed.json()["factories"]
    assert [card["id"] for card in listed_factory["metric_cards"]] == [
        "merged-prs",
        "reviewed-prs",
    ]
    assert reads.status_code == 200, reads.text
    merged, reviewed = reads.json()["cards"]
    assert merged["error"]["code"] == "metrics_declaration_invalid"
    assert "display.unit" in merged["error"]["message"]
    assert reviewed["error"] is None
    assert card_options.default_layout(factory, {}) == [
        {"card_id": "merged-prs", "view": {}},
        {"card_id": "reviewed-prs", "view": {}},
    ]
    assert card_options._declared(factory) == {"merged-prs", "reviewed-prs"}


def test_stored_metric_cards_describe_a_card_that_does_not_load():
    table = {
        "id": "by-repo",
        "type": "table",
        "title": "By repo",
        "query": {"key": "Bad Key"},
    }
    blank_title = {
        "id": "merged-prs",
        "type": "metric",
        "title": "   ",
        "query": {"key": "merged_prs", "operation": "sum"},
    }
    repeated = {**blank_title, "title": "Merged again"}
    no_id = {"type": "metric", "title": "No id"}

    cards = schemas.stored_metric_cards(
        {"metrics": {"cards": [table, blank_title, repeated, no_id]}}
    )

    assert [card.model_dump() for card in cards] == [
        {
            "id": "by-repo",
            "type": "table",
            "title": "By repo",
            "error": "query.key: Value error, Invalid outcome key: 'Bad Key'",
        },
        {
            "id": "merged-prs",
            "type": "metric",
            "title": "merged-prs",
            "error": "title: Value error, title must not be blank",
        },
    ]


async def test_factory_page_reads_respects_expensive_reads_flag(
    async_client, metric_world, monkeypatch
):
    factory, *_ = metric_world
    monkeypatch.setattr(
        factory_metrics.get_config().service, "expensive_reads_enabled", False
    )

    response = await async_client.post(
        f"/api/automation/v1/factories/{factory.id}/pages/default/reads",
        json={"window": "7d", "cards": [{"card_id": "merged-prs"}]},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Factory page reads are disabled"


async def test_factory_page_reads_second_arbitrary_scalar_card(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world

    await submit(
        async_client, async_session, token, "review-1", value=3, key="reviewed_prs"
    )
    entry = await read_card(async_client, factory, "reviewed-prs")

    assert entry["card_id"] == "reviewed-prs"
    assert entry["result"]["type"] == "scalar"
    assert entry["result"]["value"] == 3
    assert entry["result"]["count"] == 1


async def test_factory_page_reads_scalar_card_and_deduped_replay(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world

    await submit(async_client, async_session, token, "pr-1")
    first = await read_card(async_client, factory)
    assert first["card_id"] == "merged-prs"
    assert first["result"]["type"] == "scalar"
    assert first["result"]["value"] == 1
    assert first["result"]["count"] == 1
    assert first["result"]["window"]["label"] == "7d"

    await submit(async_client, async_session, token, "pr-2")
    second = await read_card(async_client, factory)
    assert second["result"]["value"] == 2
    assert second["result"]["count"] == 2

    duplicate = await submit(async_client, async_session, token, "pr-2")
    assert duplicate == {"stored": 0, "duplicates": 1}
    replay = await read_card(async_client, factory)
    assert replay["result"]["value"] == 2
    assert replay["result"]["count"] == 2


async def test_factory_page_reads_period_key_uses_latest_period_report(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation, _run, token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "daily_prs": {"type": "number", "reporting": "periods", "grain": "day"},
    }
    metadata = dict(factory.spec_metadata or {})
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [
        *metrics["cards"],
        {
            "id": "daily-prs",
            "type": "metric",
            "title": "Daily PRs",
            "query": {
                "key": "daily_prs",
                "stream_name": "code-review",
                "operation": "sum",
            },
        },
    ]
    metadata["metrics"] = metrics
    factory.spec_metadata = metadata
    await async_session.commit()

    period = (frozen_now - timedelta(days=1)).date().isoformat()
    await submit(
        async_client,
        async_session,
        token,
        None,
        value=1,
        key="daily_prs",
        period=period,
    )
    await submit(
        async_client,
        async_session,
        token,
        None,
        value=2,
        key="daily_prs",
        period=period,
    )

    entry = await read_card(async_client, factory, "daily-prs")

    assert entry["result"]["value"] == 2
    assert entry["result"]["count"] == 1


def _add_time_series_card(
    factory,
    *,
    card_id: str,
    key: str,
    operation: str = "sum",
    group_by: str = "day",
) -> None:
    metadata = dict(factory.spec_metadata or {})
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [
        *metrics["cards"],
        {
            "id": card_id,
            "type": "metric",
            "title": card_id,
            "query": {"key": key, "stream_name": "code-review", "operation": operation},
            "default_view": {"group_by": group_by},
        },
    ]
    metadata["metrics"] = metrics
    factory.spec_metadata = metadata


def _add_ratio_card(
    factory,
    *,
    card_id: str = "fix-ratio",
    key: str = "pr_needed_fix_round",
    numerator: str = "count_true",
    group_by: str | None = None,
    stream_name: str = "code-review",
) -> None:
    factory.outcome_keys = {**factory.outcome_keys, key: {"type": "boolean"}}
    _add_ratio_card_with_query(
        factory,
        card_id=card_id,
        query={
            "operation": "ratio",
            "numerator": {
                "key": key,
                "stream_name": stream_name,
                "operation": numerator,
            },
            "denominator": {
                "key": key,
                "stream_name": stream_name,
                "operation": "count",
            },
        },
        group_by=group_by,
    )


def _add_ratio_card_with_query(
    factory, *, card_id: str, query: dict, group_by: str | None = None
) -> None:
    metadata = dict(factory.spec_metadata or {})
    metrics = dict(metadata["metrics"])
    card = {
        "id": card_id,
        "type": "metric",
        "title": card_id,
        "query": query,
        "display": {"format": "percent"},
    }
    if group_by is not None:
        card["default_view"] = {"group_by": group_by}
    metrics["cards"] = [*metrics["cards"], card]
    metadata["metrics"] = metrics
    factory.spec_metadata = metadata


def _boolean_fact(
    factory,
    automation,
    *,
    key: str,
    at: datetime,
    value: bool,
    stream_name: str = "code-review",
):
    return AutomationOutcomeValue(
        org_id=factory.org_id,
        factory_id=factory.id,
        automation_id=automation.id,
        source="agent",
        key=key,
        stream_name=stream_name,
        value_type="boolean",
        boolean_value=value,
        created_at=at,
        effective_at=at,
    )


def _numeric_fact(
    factory,
    automation,
    *,
    key: str,
    at: datetime,
    value: float,
    stream_name: str = "code-review",
):
    return AutomationOutcomeValue(
        org_id=factory.org_id,
        factory_id=factory.id,
        automation_id=automation.id,
        source="agent",
        key=key,
        stream_name=stream_name,
        value_type="number",
        numeric_value=value,
        created_at=at,
        effective_at=at,
    )


async def read_card_with_window(client, factory, card_id: str, window: str = "7d"):
    response = await client.post(
        reads_url(factory),
        json={"window": window, "cards": [{"card_id": card_id}]},
    )
    assert response.status_code == 200, response.text
    [entry] = response.json()["cards"]
    return entry


async def test_factory_page_reads_ratio_scalar_card(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world
    _add_ratio_card(factory)
    await async_session.commit()

    for index, value in enumerate([True, False, True], start=1):
        await submit(
            async_client,
            async_session,
            token,
            f"fix-{index}",
            value=value,
            key="pr_needed_fix_round",
        )

    entry = await read_card(async_client, factory, "fix-ratio")

    assert entry["result"]["type"] == "scalar"
    assert entry["result"]["value"] == pytest.approx(2 / 3)
    assert entry["result"]["count"] == 3


async def test_factory_page_reads_ratio_zero_denominator_as_null(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    _add_ratio_card(factory)
    await async_session.commit()

    entry = await read_card(async_client, factory, "fix-ratio")

    assert entry["result"]["value"] is None
    assert entry["result"]["count"] == 0


async def test_factory_page_reads_count_false_ratio_scalar_card(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world
    _add_ratio_card(factory, card_id="no-fix-ratio", numerator="count_false")
    await async_session.commit()

    for index, value in enumerate([True, False, True], start=1):
        await submit(
            async_client,
            async_session,
            token,
            f"fix-{index}",
            value=value,
            key="pr_needed_fix_round",
        )

    entry = await read_card(async_client, factory, "no-fix-ratio")

    assert entry["result"]["value"] == pytest.approx(1 / 3)
    assert entry["result"]["count"] == 3


async def test_factory_page_reads_numeric_cross_key_ratio_scalar_card(
    async_client, async_session, metric_world
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "llm_cache_hits": {"type": "number", "kind": "flow"},
        "llm_cache_lookups": {"type": "number", "kind": "flow"},
    }
    _add_ratio_card_with_query(
        factory,
        card_id="llm-cache-hit-rate",
        query={
            "operation": "ratio",
            "numerator": {
                "key": "llm_cache_hits",
                "stream_name": "code-review",
                "operation": "sum",
            },
            "denominator": {
                "key": "llm_cache_lookups",
                "stream_name": "code-review",
                "operation": "sum",
            },
        },
    )
    now = factory_metrics.utcnow()
    async_session.add_all(
        [
            _numeric_fact(factory, automation, key="llm_cache_hits", at=now, value=5),
            _numeric_fact(
                factory, automation, key="llm_cache_lookups", at=now, value=20
            ),
        ]
    )
    await async_session.commit()

    entry = await read_card(async_client, factory, "llm-cache-hit-rate")

    assert entry["result"]["type"] == "scalar"
    assert entry["result"]["value"] == pytest.approx(0.25)
    assert entry["result"]["count"] == 1


async def test_factory_page_reads_numeric_cross_key_ratio_time_series_card(
    async_client, async_session, metric_world
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "llm_cache_hits": {"type": "number", "kind": "flow"},
        "llm_cache_lookups": {"type": "number", "kind": "flow"},
    }
    _add_ratio_card_with_query(
        factory,
        card_id="llm-cache-hit-rate",
        query={
            "operation": "ratio",
            "numerator": {
                "key": "llm_cache_hits",
                "stream_name": "code-review",
                "operation": "sum",
            },
            "denominator": {
                "key": "llm_cache_lookups",
                "stream_name": "code-review",
                "operation": "sum",
            },
        },
        group_by="day",
    )
    now = factory_metrics.utcnow()
    two_days_ago = (now - timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    yesterday = (now - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    async_session.add_all(
        [
            _numeric_fact(
                factory,
                automation,
                key="llm_cache_hits",
                at=two_days_ago,
                value=4,
            ),
            _numeric_fact(
                factory,
                automation,
                key="llm_cache_lookups",
                at=two_days_ago,
                value=16,
            ),
            _numeric_fact(
                factory, automation, key="llm_cache_hits", at=yesterday, value=2
            ),
        ]
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "llm-cache-hit-rate")

    result = entry["result"]
    assert result["type"] == "time_series"
    by_date = {point["time"][:10]: point for point in result["points"]}
    assert by_date[two_days_ago.date().isoformat()]["value"] == pytest.approx(0.25)
    assert by_date[two_days_ago.date().isoformat()]["count"] == 1
    assert by_date[yesterday.date().isoformat()]["value"] is None
    assert by_date[yesterday.date().isoformat()]["count"] == 0


async def test_factory_page_reads_ratio_respects_stream_filter(
    async_client, async_session, mock_authenticated_user, metric_world
):
    factory, _automation, _run, token = metric_world
    _add_ratio_card(factory)
    other_automation = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="security-review",
    )
    other_run = AutomationRun(
        automation_id=other_automation.id, status=AutomationRunStatus.RUNNING
    )
    async_session.add(other_run)
    await async_session.commit()
    other_token = create_kv_token(
        "outcome-test-secret-at-least-32-bytes",
        other_automation.id,
        other_run.id,
    )

    await submit(
        async_client,
        async_session,
        token,
        "code-review",
        value=True,
        key="pr_needed_fix_round",
    )
    for index, value in enumerate([False, False], start=1):
        await submit(
            async_client,
            async_session,
            other_token,
            f"security-{index}",
            value=value,
            key="pr_needed_fix_round",
        )

    entry = await read_card(async_client, factory, "fix-ratio")

    assert entry["result"]["value"] == 1
    assert entry["result"]["count"] == 1


async def test_factory_page_reads_ratio_time_series_card(
    async_client, async_session, metric_world
):
    factory, automation, _run, _token = metric_world
    _add_ratio_card(factory, group_by="day")
    now = factory_metrics.utcnow()
    two_days_ago = (now - timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    yesterday = (now - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    async_session.add_all(
        [
            _boolean_fact(
                factory,
                automation,
                key="pr_needed_fix_round",
                at=two_days_ago,
                value=True,
            ),
            _boolean_fact(
                factory,
                automation,
                key="pr_needed_fix_round",
                at=two_days_ago + timedelta(minutes=1),
                value=False,
            ),
            _boolean_fact(
                factory,
                automation,
                key="pr_needed_fix_round",
                at=two_days_ago + timedelta(minutes=2),
                value=True,
            ),
            _boolean_fact(
                factory,
                automation,
                key="pr_needed_fix_round",
                at=yesterday,
                value=False,
            ),
            _boolean_fact(
                factory,
                automation,
                key="pr_needed_fix_round",
                at=yesterday + timedelta(minutes=1),
                value=False,
            ),
        ]
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "fix-ratio")

    result = entry["result"]
    assert result["type"] == "time_series"
    assert result["group_by"] == "day"
    by_date = {point["time"][:10]: point for point in result["points"]}
    assert by_date[two_days_ago.date().isoformat()]["value"] == pytest.approx(2 / 3)
    assert by_date[two_days_ago.date().isoformat()]["count"] == 3
    assert by_date[yesterday.date().isoformat()]["value"] == 0
    assert by_date[yesterday.date().isoformat()]["count"] == 2
    today = now.date().isoformat()
    assert by_date[today]["value"] is None
    assert by_date[today]["count"] == 0
    assert by_date[today]["state"] == "partial"


async def test_time_series_card_zero_fills_events_key_buckets(
    async_client, async_session, metric_world
):
    """A quiet day for an events key is a reported zero, not a missing bucket."""
    from openhands.automation.models import AutomationOutcomeValue

    factory, automation, _run, token = metric_world
    _add_time_series_card(
        factory, card_id="merged-over-time", key="merged_prs", group_by="day"
    )
    await async_session.commit()

    now = factory_metrics.utcnow()
    two_days_ago = (now - timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    await submit(async_client, async_session, token, "pr-1", value=1, key="merged_prs")
    async_session.add(
        AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            source="agent",
            key="merged_prs",
            stream_name="code-review",
            value_type="number",
            numeric_value=5,
            created_at=two_days_ago,
            effective_at=two_days_ago,
        )
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "merged-over-time")
    result = entry["result"]
    assert result["type"] == "time_series"
    assert result["group_by"] == "day"

    by_date = {point["time"][:10]: point for point in result["points"]}
    older_day = two_days_ago.date().isoformat()
    today = now.date().isoformat()
    assert by_date[older_day]["value"] == 5
    assert by_date[older_day]["state"] == "complete"
    assert by_date[today]["state"] == "partial"

    # Every other day in the window is a real, reported zero, not missing.
    for day, point in by_date.items():
        if day not in (older_day, today):
            assert point["value"] == 0
            assert point["state"] == "complete"
            assert point["reported"] is None
            assert point["expected"] is None


async def test_time_series_card_distinguishes_missing_from_zero_for_periods_key(
    async_client, async_session, metric_world
):
    """A periods key's unreported day is `missing`; a reported zero is `complete`."""
    factory, _automation, _run, token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "daily_prs": {"type": "number", "reporting": "periods", "grain": "day"},
    }
    _add_time_series_card(
        factory, card_id="daily-over-time", key="daily_prs", group_by="day"
    )
    await async_session.commit()

    now = factory_metrics.utcnow()
    yesterday = (now - timedelta(days=1)).date().isoformat()
    await submit(
        async_client,
        async_session,
        token,
        None,
        value=0,
        key="daily_prs",
        period=yesterday,
    )

    entry = await read_card_with_window(async_client, factory, "daily-over-time")
    result = entry["result"]
    assert result["type"] == "time_series"

    by_date = {point["time"][:10]: point for point in result["points"]}
    assert by_date[yesterday]["state"] == "complete"
    assert by_date[yesterday]["value"] == 0
    assert by_date[yesterday]["reported"] == 1
    assert by_date[yesterday]["expected"] == 1

    two_days_ago = (now - timedelta(days=2)).date().isoformat()
    assert by_date[two_days_ago]["state"] == "missing"
    assert by_date[two_days_ago]["value"] is None
    assert by_date[two_days_ago]["reported"] == 0
    assert by_date[two_days_ago]["expected"] == 1

    today = now.date().isoformat()
    assert by_date[today]["state"] == "partial"


async def test_time_series_card_rejects_group_by_finer_than_grain(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "weekly_prs": {"type": "number", "reporting": "periods", "grain": "week"},
    }
    _add_time_series_card(
        factory, card_id="weekly-over-time", key="weekly_prs", group_by="day"
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "weekly-over-time")

    assert entry["result"] is None
    assert entry["error"]["code"] == "view_not_supported"


async def test_time_series_card_without_stream_name_filter_aggregates_all_streams(
    async_client, async_session, metric_world
):
    factory, automation, _run, token = metric_world
    metadata = dict(factory.spec_metadata or {})
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [
        *metrics["cards"],
        {
            "id": "merged-any-stream",
            "type": "metric",
            "title": "Merged any stream",
            "query": {"key": "merged_prs", "operation": "sum"},
            "default_view": {"group_by": "day"},
        },
    ]
    metadata["metrics"] = metrics
    factory.spec_metadata = metadata
    await async_session.commit()

    await submit(async_client, async_session, token, "pr-1", value=4, key="merged_prs")

    entry = await read_card_with_window(async_client, factory, "merged-any-stream")
    today = factory_metrics.utcnow().date().isoformat()
    by_date = {point["time"][:10]: point for point in entry["result"]["points"]}
    assert by_date[today]["value"] == 4


# A Wednesday afternoon, so a rolling window starts mid-day and mid-week.
FROZEN_NOW = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)


# The window's end is exclusive, so a fact at FROZEN_NOW is not in it yet.
JUST_NOW = FROZEN_NOW - timedelta(minutes=1)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(factory_metrics, "utcnow", lambda: FROZEN_NOW)
    return FROZEN_NOW


def _fact(
    factory,
    automation,
    key: str,
    at: datetime,
    value: float,
    *,
    dimensions: dict | None = None,
    stream_name: str = "code-review",
):
    from openhands.automation.models import AutomationOutcomeValue

    return AutomationOutcomeValue(
        org_id=factory.org_id,
        factory_id=factory.id,
        automation_id=automation.id,
        source="agent",
        key=key,
        stream_name=stream_name,
        value_type="number",
        numeric_value=value,
        dimensions=dimensions,
        created_at=at,
        effective_at=at,
    )


def _register_daily_key(factory) -> None:
    factory.outcome_keys = {
        **factory.outcome_keys,
        "daily_prs": {"type": "number", "reporting": "periods", "grain": "day"},
    }


async def test_time_series_card_reads_whole_first_bucket_of_rolling_window(
    async_client, async_session, metric_world, frozen_now
):
    """A 7d window starts mid-day; its first day still counts every fact."""
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    _add_time_series_card(factory, card_id="events", key="merged_prs")
    _add_time_series_card(factory, card_id="periods", key="daily_prs")
    first_day = datetime(2026, 12, 9, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", first_day + timedelta(hours=1), 3),
            _fact(factory, automation, "daily_prs", first_day, 9),
        ]
    )
    await async_session.commit()

    for card_id, value in (("events", 3), ("periods", 9)):
        result = (await read_card_with_window(async_client, factory, card_id))["result"]
        assert len(result["points"]) == 8
        assert result["window"]["since"] == "2026-12-09T00:00:00Z"
        first = result["points"][0]
        assert first["time"] == "2026-12-09T00:00:00Z"
        assert (first["value"], first["state"]) == (value, "complete")
        assert result["points"][-1]["state"] == "partial"


async def test_time_series_card_counts_distinct_reported_periods(
    async_client, async_session, metric_world, frozen_now
):
    """Two dimension sets reporting one day cover one period, not two."""
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    _add_time_series_card(factory, card_id="daily", key="daily_prs")
    _add_time_series_card(factory, card_id="weekly", key="daily_prs", group_by="week")
    monday = datetime(2026, 12, 7, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(
                factory, automation, "daily_prs", monday, 1, dimensions={"repo": "a"}
            ),
            _fact(
                factory, automation, "daily_prs", monday, 2, dimensions={"repo": "b"}
            ),
            _fact(factory, automation, "daily_prs", monday + timedelta(days=2), 4),
        ]
    )
    await async_session.commit()

    daily = await read_card_with_window(async_client, factory, "daily", window="30d")
    by_time = {point["time"]: point for point in daily["result"]["points"]}
    point = by_time["2026-12-07T00:00:00Z"]
    assert (point["value"], point["count"]) == (3, 2)
    assert (point["reported"], point["expected"]) == (1, 1)

    weekly = await read_card_with_window(async_client, factory, "weekly", window="30d")
    by_time = {point["time"]: point for point in weekly["result"]["points"]}
    week = by_time["2026-12-07T00:00:00Z"]
    assert week["value"] == 7
    assert (week["reported"], week["expected"], week["state"]) == (2, 7, "complete")
    assert by_time["2026-11-30T00:00:00Z"]["state"] == "missing"
    assert by_time["2026-12-14T00:00:00Z"]["state"] == "partial"


async def test_time_series_card_zero_fills_only_additive_operations(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="avg", key="merged_prs", operation="avg")
    _add_time_series_card(factory, card_id="count", key="merged_prs", operation="count")
    async_session.add(_fact(factory, automation, "merged_prs", JUST_NOW, 10))
    await async_session.commit()

    for card_id, empty, today in (("avg", None, 10), ("count", 0, 1)):
        points = (await read_card_with_window(async_client, factory, card_id))[
            "result"
        ]["points"]
        assert [point["value"] for point in points] == [empty] * 7 + [today]
        assert all(point["count"] == 0 for point in points[:-1])


async def test_time_series_card_hourly_24h_window(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="hourly", key="merged_prs", group_by="hour")
    async_session.add(
        _fact(factory, automation, "merged_prs", frozen_now - timedelta(hours=2), 5)
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "hourly", "24h"))[
        "result"
    ]
    points = result["points"]
    assert result["group_by"] == "hour"
    assert len(points) == 25
    assert points[0]["time"] == "2026-12-15T15:00:00Z"
    assert [point["time"] for point in points] == sorted(
        point["time"] for point in points
    )
    by_time = {point["time"]: point for point in points}
    assert by_time["2026-12-16T13:00:00Z"]["value"] == 5
    assert points[-1]["time"] == "2026-12-16T15:00:00Z"
    assert points[-1]["state"] == "partial"


async def test_time_series_card_all_window_caps_points_and_reports_covered_since(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="hourly", key="merged_prs", group_by="hour")
    await async_session.commit()

    empty = (await read_card_with_window(async_client, factory, "hourly", "all"))[
        "result"
    ]
    assert empty["points"] == []
    assert empty["window"]["since"] is None

    async_session.add_all(
        [
            _fact(
                factory, automation, "merged_prs", frozen_now - timedelta(days=20), 7
            ),
            _fact(factory, automation, "merged_prs", JUST_NOW, 1),
        ]
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "hourly", "all"))[
        "result"
    ]
    points = result["points"]
    assert len(points) == factory_metrics.MAX_TIME_SERIES_POINTS
    assert result["window"]["since"] == points[0]["time"]
    assert sum(point["value"] for point in points) == 1


async def test_time_series_card_stream_name_excludes_other_streams(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="series", key="merged_prs")
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", JUST_NOW, 2),
            _fact(
                factory, automation, "merged_prs", JUST_NOW, 50, stream_name="triage"
            ),
        ]
    )
    await async_session.commit()

    points = (await read_card_with_window(async_client, factory, "series"))["result"][
        "points"
    ]
    assert (points[-1]["value"], points[-1]["count"]) == (2, 1)


async def test_time_series_card_preserves_private_automation_visibility(
    async_client, async_session, mock_authenticated_user, metric_world, frozen_now
):
    from openhands.automation.models import AutomationVisibility

    factory, automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="series", key="merged_prs")
    hidden = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="code-review",
    )
    hidden.user_id = uuid.uuid4()
    hidden.created_by_user_id = hidden.user_id
    hidden.visibility = AutomationVisibility.PRIVATE
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", JUST_NOW, 1),
            _fact(factory, hidden, "merged_prs", JUST_NOW, 100),
        ]
    )
    mock_authenticated_user.permissions = ["view_org_settings", "view_automations"]
    await async_session.commit()

    points = (await read_card_with_window(async_client, factory, "series"))["result"][
        "points"
    ]
    assert (points[-1]["value"], points[-1]["count"]) == (1, 1)


async def test_factory_page_read_preserves_private_automation_visibility(
    async_client, async_session, mock_authenticated_user, metric_world
):
    from openhands.automation.models import AutomationOutcomeValue, AutomationVisibility
    from openhands.automation.utils import utcnow

    factory, _automation, _run, token = metric_world
    await submit(async_client, async_session, token, "visible-pr")
    hidden = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="code-review",
    )
    hidden.user_id = uuid.uuid4()
    hidden.created_by_user_id = hidden.user_id
    hidden.visibility = AutomationVisibility.PRIVATE
    now = utcnow()
    async_session.add(
        AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=hidden.id,
            source="agent",
            key="merged_prs",
            stream_name="code-review",
            value_type="number",
            numeric_value=100,
            created_at=now,
            effective_at=now,
        )
    )
    mock_authenticated_user.permissions = ["view_org_settings", "view_automations"]
    await async_session.commit()

    entry = await read_card(async_client, factory)
    assert entry["result"]["value"] == 1
    assert entry["result"]["count"] == 1


async def test_factory_page_reads_table_card_with_bounded_rows(
    async_client, async_session, table_metric_world
):
    factory, _automation, _run, token = table_metric_world
    rows = [[{"v": "agent", "href": "/workers/agent"}, 4], ["runtime", 2]]

    await submit_table(
        async_client, async_session, token, "table-1", rows, total_rows=5
    )
    entry = await read_card(async_client, factory, "active-conversations")

    assert entry["card_id"] == "active-conversations"
    assert entry["result"]["type"] == "table"
    assert [column["name"] for column in entry["result"]["columns"]] == [
        "worker_type",
        "conversations",
    ]
    assert entry["result"]["rows"] == [[{"v": "agent", "href": "/workers/agent"}, 4]]
    assert entry["result"]["total_rows"] == 5
    assert entry["result"]["snapshot_at"] is not None

    stored = await async_session.scalar(
        select(AutomationOutcomeValue).where(
            AutomationOutcomeValue.key == "active_conversations"
        )
    )
    assert stored is not None
    assert stored.json_value["rows"] == rows


async def test_factory_page_reads_table_card_with_headline(
    async_client, async_session, table_metric_world
):
    factory, _automation, _run, token = table_metric_world

    await submit_table(
        async_client,
        async_session,
        token,
        "worker-table-1",
        [["agent", 4], ["runtime", 2]],
        key="conversations_by_worker",
    )
    await submit(
        async_client,
        async_session,
        token,
        "conversation-count-1",
        value=6,
        key="conversation_count",
    )
    entry = await read_card(async_client, factory, "conversations-by-worker")

    assert entry["result"]["type"] == "table"
    assert entry["result"]["headline"] == 6
    assert entry["result"]["rows"] == [["agent", 4], ["runtime", 2]]


async def test_factory_page_reads_table_card_without_data(
    async_client, table_metric_world
):
    factory, *_ = table_metric_world

    entry = await read_card(async_client, factory, "active-conversations")

    assert entry["result"]["type"] == "table"
    assert entry["result"]["rows"] == []
    assert entry["result"]["total_rows"] == 0
    assert entry["result"].get("snapshot_at") is None


def _stored_value(factory, automation, key, effective_at, **value):
    from openhands.automation.models import AutomationOutcomeValue

    return AutomationOutcomeValue(
        org_id=factory.org_id,
        factory_id=factory.id,
        automation_id=automation.id,
        source="agent",
        key=key,
        stream_name="telemetry",
        created_at=effective_at,
        effective_at=effective_at,
        **value,
    )


async def test_factory_page_read_reports_snapshot_that_no_longer_fits_columns(
    async_client, async_session, table_metric_world
):
    factory, *_rest, token = table_metric_world
    await submit_table(
        async_client, async_session, token, "before-drift", [["agent", 4]]
    )
    factory.outcome_keys = {
        **factory.outcome_keys,
        "active_conversations": {
            **factory.outcome_keys["active_conversations"],
            "columns": [
                *TABLE_COLUMNS,
                {"name": "region", "title": "Region", "type": "string"},
            ],
        },
    }
    await async_session.commit()

    entry = await read_card(async_client, factory, "active-conversations")

    assert entry["error"]["code"] == "snapshot_invalid"
    assert "result" not in entry or entry["result"] is None


async def test_factory_page_read_reports_malformed_stored_snapshot(
    async_client, async_session, table_metric_world
):
    from openhands.automation.utils import utcnow

    factory, automation, _run, _token = table_metric_world
    async_session.add(
        _stored_value(
            factory,
            automation,
            "active_conversations",
            utcnow() - timedelta(minutes=1),
            value_type="json",
            json_value="not a table",
        )
    )
    await async_session.commit()

    entry = await read_card(async_client, factory, "active-conversations")

    assert entry["error"]["code"] == "snapshot_invalid"


async def test_factory_page_read_takes_headline_written_with_snapshot(
    async_client, async_session, table_metric_world
):
    from openhands.automation.utils import utcnow

    factory, automation, _run, _token = table_metric_world
    snapshot_at = utcnow() - timedelta(hours=2)
    async_session.add_all(
        [
            _stored_value(
                factory,
                automation,
                "conversations_by_worker",
                snapshot_at,
                value_type="json",
                json_value={"rows": [["agent", 4], ["runtime", 2]]},
            ),
            _stored_value(
                factory,
                automation,
                "conversation_count",
                snapshot_at,
                value_type="number",
                numeric_value=6,
            ),
            _stored_value(
                factory,
                automation,
                "conversation_count",
                snapshot_at + timedelta(hours=1),
                value_type="number",
                numeric_value=9,
            ),
        ]
    )
    await async_session.commit()

    entry = await read_card(async_client, factory, "conversations-by-worker")

    assert entry["result"]["rows"] == [["agent", 4], ["runtime", 2]]
    assert entry["result"]["headline"] == 6


async def _another_run_token(async_session, automation) -> str:
    run = AutomationRun(automation_id=automation.id, status=AutomationRunStatus.RUNNING)
    async_session.add(run)
    await async_session.commit()
    return create_kv_token(
        "outcome-test-secret-at-least-32-bytes", automation.id, run.id
    )


@pytest.mark.parametrize(
    ("window", "age"),
    [
        ("24h", timedelta(hours=30)),
        ("7d", timedelta(days=10)),
        ("all", timedelta(days=90)),
    ],
)
async def test_factory_page_read_shows_a_snapshot_older_than_the_window(
    async_client, async_session, table_metric_world, window, age
):
    from openhands.automation.utils import utcnow

    factory, automation, _run, _token = table_metric_world
    async_session.add(
        _stored_value(
            factory,
            automation,
            "active_conversations",
            utcnow() - age,
            value_type="json",
            json_value={"rows": [["agent", 4]]},
        )
    )
    await async_session.commit()

    entry = await read_card(async_client, factory, "active-conversations", window)

    assert entry["result"]["rows"] == [["agent", 4]]
    assert entry["result"]["total_rows"] == 1
    assert entry["result"]["snapshot_at"] is not None


async def test_factory_page_read_headline_ignores_another_writers_number(
    async_client, async_session, mock_authenticated_user, table_metric_world
):
    factory, _automation, _run, token = table_metric_world
    other = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="telemetry",
    )
    other_token = await _another_run_token(async_session, other)

    await submit(
        async_client,
        async_session,
        other_token,
        "other-count",
        value=99,
        key="conversation_count",
    )
    await submit_table(
        async_client,
        async_session,
        token,
        "own-table",
        [["agent", 4]],
        key="conversations_by_worker",
    )

    entry = await read_card(async_client, factory, "conversations-by-worker")

    assert entry["result"]["rows"] == [["agent", 4]]
    assert entry["result"].get("headline") is None


async def test_factory_page_read_headline_ignores_an_earlier_runs_number(
    async_client, async_session, table_metric_world
):
    factory, automation, _run, first_token = table_metric_world
    second_token = await _another_run_token(async_session, automation)

    await submit_table(
        async_client,
        async_session,
        first_token,
        "first-table",
        [["agent", 4]],
        key="conversations_by_worker",
    )
    await submit(
        async_client,
        async_session,
        first_token,
        "first-count",
        value=4,
        key="conversation_count",
    )
    await submit_table(
        async_client,
        async_session,
        second_token,
        "second-table",
        [["agent", 7]],
        key="conversations_by_worker",
    )

    entry = await read_card(async_client, factory, "conversations-by-worker")

    assert entry["result"]["rows"] == [["agent", 7]]
    assert entry["result"].get("headline") is None

    await submit(
        async_client,
        async_session,
        second_token,
        "second-count",
        value=7,
        key="conversation_count",
    )

    entry = await read_card(async_client, factory, "conversations-by-worker")

    assert entry["result"]["headline"] == 7


async def test_factory_page_read_headline_reported_by_period_pairs_with_the_run(
    async_client, async_session, table_metric_world
):
    from openhands.automation.utils import utcnow

    factory, _automation, _run, token = table_metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "conversation_count": {
            "type": "number",
            "reporting": "periods",
            "grain": "week",
        },
    }
    await async_session.commit()
    year, week, _ = (utcnow() - timedelta(days=10)).isocalendar()

    await submit_table(
        async_client,
        async_session,
        token,
        "weekly-table",
        [["agent", 4]],
        key="conversations_by_worker",
    )
    await submit(
        async_client,
        async_session,
        token,
        None,
        value=6,
        key="conversation_count",
        period=f"{year}-W{week:02d}",
    )

    entry = await read_card(
        async_client, factory, "conversations-by-worker", window="24h"
    )

    assert entry["result"]["rows"] == [["agent", 4]]
    assert entry["result"]["headline"] == 6


async def test_factory_page_read_returns_table_key_error(
    async_client, async_session, table_metric_world
):
    factory, *_ = table_metric_world
    factory.spec_metadata = {
        **factory.spec_metadata,
        "metrics": {
            "cards": [
                {
                    "id": "bad-table",
                    "type": "table",
                    "title": "Bad table",
                    "query": {"key": "conversation_count", "stream_name": "telemetry"},
                }
            ]
        },
    }

    await async_session.commit()

    entry = await read_card(async_client, factory, "bad-table")

    assert entry["error"]["code"] == "outcome_key_not_table"


async def test_factory_page_read_table_sse_sends_changed_rows(
    async_client,
    async_session,
    async_session_factory,
    mock_authenticated_user,
    table_metric_world,
    monkeypatch,
):
    factory, _automation, _run, token = table_metric_world
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", "0.05")
    clear_config_cache()
    await submit_table(async_client, async_session, token, "table-1", [["agent", 1]])
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {"window": "7d", "cards": [{"card_id": "active-conversations"}]}
    )

    async def connected():
        return False

    stream = factory_metrics.stream_factory_page_card_reads(
        session_factory=async_session_factory,
        read_session_factory=async_session_factory,
        user=mock_authenticated_user,
        factory_id=factory.id,
        body=body,
        is_disconnected=connected,
    )
    try:
        initial = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert initial.startswith("event: card\n")
        assert "agent" in initial

        await submit_table(
            async_client, async_session, token, "table-2", [["runtime", 3]]
        )
        changed = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert changed.startswith("event: card\n")
        assert "runtime" in changed
    finally:
        await stream.aclose()
        monkeypatch.delenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", raising=False)
        clear_config_cache()


async def test_factory_page_table_reads_hide_private_automation_rows(
    async_client, async_session, mock_authenticated_user
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Visibility",
        outcome_keys={
            "active_conversations": {
                "type": "json",
                "shape": "table.v1",
                "columns": TABLE_COLUMNS,
            }
        },
        spec_metadata={
            "kind": "factory_spec",
            "identifier": "visibility",
            "factory_plugin": {"source": "github:OpenHands/extensions"},
            "inputs": {},
            "manifest": {"name": "Visibility"},
            "automations": [],
            "metrics": {
                "cards": [
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": {"key": "active_conversations"},
                    }
                ]
            },
        },
    )
    async_session.add(factory)
    await async_session.flush()
    visible = Automation(
        user_id=uuid.uuid4(),
        created_by_user_id=uuid.uuid4(),
        org_id=mock_authenticated_user.org_id,
        name="visible",
        visibility=AutomationVisibility.ORGANIZATION,
        factory_id=factory.id,
        trigger={"type": "cron", "schedule": "0 9 * * *"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="python3 main.py",
    )
    hidden_user_id = uuid.uuid4()
    hidden = Automation(
        user_id=hidden_user_id,
        created_by_user_id=hidden_user_id,
        org_id=mock_authenticated_user.org_id,
        name="hidden",
        visibility=AutomationVisibility.PRIVATE,
        factory_id=factory.id,
        trigger={"type": "cron", "schedule": "0 9 * * *"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="python3 main.py",
    )
    async_session.add_all([visible, hidden])
    await async_session.flush()
    at = factory_metrics.utcnow()
    for automation, row in ((hidden, "hidden"), (visible, "visible")):
        async_session.add(
            AutomationOutcomeValue(
                org_id=mock_authenticated_user.org_id,
                factory_id=factory.id,
                automation_id=automation.id,
                source="agent",
                key="active_conversations",
                value_type="json",
                json_value={"rows": [[row, 1]]},
                created_at=at,
                effective_at=at,
            )
        )
    await async_session.commit()
    mock_authenticated_user.user_id = uuid.uuid4()
    mock_authenticated_user.permissions = ["view_org_settings", "view_automations"]

    entry = await read_card(async_client, factory, "active-conversations")

    assert entry["result"]["rows"] == [["visible", 1]]


async def test_factory_page_read_sse_sends_initial_and_changed_card(
    async_client,
    async_session,
    async_session_factory,
    mock_authenticated_user,
    metric_world,
    monkeypatch,
):
    factory, _automation, _run, token = metric_world
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", "0.05")
    clear_config_cache()
    await submit(async_client, async_session, token, "pr-1")
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {"window": "7d", "cards": [{"card_id": "merged-prs"}]}
    )

    async def connected():
        return False

    stream = factory_metrics.stream_factory_page_card_reads(
        session_factory=async_session_factory,
        read_session_factory=async_session_factory,
        user=mock_authenticated_user,
        factory_id=factory.id,
        body=body,
        is_disconnected=connected,
    )
    try:
        initial = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert initial.startswith("event: card\n")
        assert '"value":1' in initial

        await submit(async_client, async_session, token, "pr-2")
        changed = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert changed.startswith("event: card\n")
        assert '"value":2' in changed
    finally:
        await stream.aclose()
        monkeypatch.delenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", raising=False)
        clear_config_cache()


async def test_two_placements_of_one_card_are_read_independently(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world
    await submit(async_client, async_session, token, "pr-1")

    response = await async_client.post(
        reads_url(factory),
        json={
            "window": "7d",
            "cards": [
                {"card_id": "merged-prs", "placement_id": "total"},
                {"card_id": "merged-prs", "placement_id": "again"},
                {"card_id": "reviewed-prs"},
            ],
        },
    )

    assert response.status_code == 200, response.text
    entries = response.json()["cards"]
    assert [(e["placement_id"], e["card_id"]) for e in entries] == [
        ("total", "merged-prs"),
        ("again", "merged-prs"),
        ("reviewed-prs", "reviewed-prs"),
    ]
    assert [e["result"]["value"] for e in entries] == [1, 1, None]


async def test_a_card_repeated_without_placement_ids_is_still_answered(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world
    await submit(async_client, async_session, token, "pr-1")
    response = await async_client.post(
        reads_url(factory),
        json={"window": "7d", "cards": [{"card_id": "merged-prs"}] * 2},
    )
    assert response.status_code == 200, response.text
    entries = response.json()["cards"]
    assert [(e["placement_id"], e["card_id"]) for e in entries] == [
        ("merged-prs", "merged-prs")
    ] * 2
    assert [e["result"]["value"] for e in entries] == [1, 1]


async def test_a_placement_id_the_layout_accepts_can_be_read(
    async_client, metric_world
):
    factory, _automation, _run, _token = metric_world
    response = await async_client.post(
        reads_url(factory),
        json={
            "window": "7d",
            "cards": [{"card_id": "merged-prs", "placement_id": "platform:second"}],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["cards"][0]["placement_id"] == "platform:second"


async def test_a_read_without_a_placement_id_answers_with_the_card_id(
    async_client, metric_world
):
    factory, _automation, _run, _token = metric_world
    entry = await read_card(async_client, factory)
    assert entry["placement_id"] == entry["card_id"] == "merged-prs"


@pytest.mark.parametrize(
    "cards",
    [
        pytest.param(
            [
                {"card_id": "merged-prs", "placement_id": "a"},
                {"card_id": "reviewed-prs", "placement_id": "a"},
            ],
            id="same placement id twice",
        ),
        pytest.param(
            [
                {"card_id": "merged-prs"},
                {"card_id": "merged-prs", "placement_id": "merged-prs"},
            ],
            id="explicit placement id equal to a placement's card id",
        ),
        pytest.param(
            [{"card_id": "merged-prs", "placement_id": "Bad Id"}],
            id="malformed placement id",
        ),
    ],
)
async def test_invalid_placement_reads_are_422(async_client, metric_world, cards):
    factory, _automation, _run, _token = metric_world
    response = await async_client.post(
        reads_url(factory), json={"window": "7d", "cards": cards}
    )
    assert response.status_code == 422


async def test_factory_page_read_sse_streams_each_placement_of_a_card(
    async_client,
    async_session,
    async_session_factory,
    mock_authenticated_user,
    metric_world,
    monkeypatch,
):
    factory, _automation, _run, token = metric_world
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", "0.05")
    clear_config_cache()
    await submit(async_client, async_session, token, "pr-1")
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {
            "window": "7d",
            "cards": [
                {"card_id": "merged-prs", "placement_id": "first"},
                {"card_id": "merged-prs", "placement_id": "second"},
            ],
        }
    )

    async def connected():
        return False

    stream = factory_metrics.stream_factory_page_card_reads(
        session_factory=async_session_factory,
        read_session_factory=async_session_factory,
        user=mock_authenticated_user,
        factory_id=factory.id,
        body=body,
        is_disconnected=connected,
    )
    try:
        initial = [
            await asyncio.wait_for(stream.__anext__(), timeout=2) for _ in range(2)
        ]
        assert ['"placement_id":"first"' in e for e in initial] == [True, False]
        assert ['"placement_id":"second"' in e for e in initial] == [False, True]

        await submit(async_client, async_session, token, "pr-2")
        changed = [
            await asyncio.wait_for(stream.__anext__(), timeout=2) for _ in range(2)
        ]
        assert all('"value":2' in e for e in changed)
        assert sorted(e.count('"placement_id":"first"') for e in changed) == [0, 1]
    finally:
        await stream.aclose()
        monkeypatch.delenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", raising=False)
        clear_config_cache()


async def test_factory_page_read_sse_skips_unchanged_window_ticks(
    async_session_factory,
    mock_authenticated_user,
    metric_world,
    monkeypatch,
):
    factory, _automation, _run, _token = metric_world
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", "0")
    clear_config_cache()
    now = factory_metrics.utcnow()

    def response(value: int, offset: int) -> factory_metrics.FactoryPageReadsResponse:
        until = now + timedelta(seconds=offset)
        return factory_metrics.FactoryPageReadsResponse(
            cards=[
                factory_metrics.FactoryPageCardRead(
                    placement_id="merged-prs",
                    card_id="merged-prs",
                    as_of=until,
                    result=factory_metrics.ScalarMetricResult(
                        value=value,
                        count=value,
                        window=factory_metrics.MetricWindow(
                            label="7d",
                            since=until - timedelta(days=7),
                            until=until,
                        ),
                    ),
                )
            ]
        )

    responses = [response(1, 0), response(1, 1), response(2, 2)]
    calls = 0

    async def fake_read_once_with_factories(**_kwargs):
        nonlocal calls
        item = responses[calls]
        calls += 1
        return item

    async def connected():
        return calls >= len(responses)

    monkeypatch.setattr(
        factory_metrics, "_read_once_with_factories", fake_read_once_with_factories
    )
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {"window": "7d", "cards": [{"card_id": "merged-prs"}]}
    )
    stream = factory_metrics.stream_factory_page_card_reads(
        session_factory=async_session_factory,
        read_session_factory=async_session_factory,
        user=mock_authenticated_user,
        factory_id=factory.id,
        body=body,
        is_disconnected=connected,
    )
    try:
        initial = await asyncio.wait_for(stream.__anext__(), timeout=2)
        changed = await asyncio.wait_for(stream.__anext__(), timeout=2)
    finally:
        await stream.aclose()
        monkeypatch.delenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", raising=False)
        clear_config_cache()

    assert calls == 3
    assert '"value":1' in initial
    assert '"value":2' in changed


async def test_factory_page_read_sse_sends_idle_heartbeats(
    async_session_factory,
    mock_authenticated_user,
    metric_world,
    monkeypatch,
):
    class FakeClock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

    class FakeAsyncio:
        def __init__(self, clock: FakeClock):
            self.clock = clock

        async def sleep(self, delay: float) -> None:
            self.clock.now += delay

    factory, _automation, _run, _token = metric_world
    poll_seconds = 1
    heartbeat_seconds = 10
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", str(poll_seconds))
    monkeypatch.setenv(
        "AUTOMATION_METRIC_CARD_STREAM_HEARTBEAT_SECONDS", str(heartbeat_seconds)
    )
    clear_config_cache()
    clock = FakeClock()
    now = factory_metrics.utcnow()
    calls = 0

    async def fake_read_once_with_factories(**_kwargs):
        nonlocal calls
        if calls == 0:
            clock.now += 1.0
        calls += 1
        return factory_metrics.FactoryPageReadsResponse(
            cards=[
                factory_metrics.FactoryPageCardRead(
                    placement_id="merged-prs",
                    card_id="merged-prs",
                    as_of=now,
                    result=factory_metrics.ScalarMetricResult(
                        value=1,
                        count=1,
                        window=factory_metrics.MetricWindow(
                            label="7d",
                            since=now - timedelta(days=7),
                            until=now,
                        ),
                    ),
                )
            ]
        )

    async def connected():
        return False

    monkeypatch.setattr(factory_metrics, "time", clock)
    monkeypatch.setattr(factory_metrics, "asyncio", FakeAsyncio(clock))
    monkeypatch.setattr(
        factory_metrics, "_read_once_with_factories", fake_read_once_with_factories
    )
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {"window": "7d", "cards": [{"card_id": "merged-prs"}]}
    )
    stream = factory_metrics.stream_factory_page_card_reads(
        session_factory=async_session_factory,
        read_session_factory=async_session_factory,
        user=mock_authenticated_user,
        factory_id=factory.id,
        body=body,
        is_disconnected=connected,
    )
    try:
        initial = await asyncio.wait_for(stream.__anext__(), timeout=2)
        first_heartbeat = await asyncio.wait_for(stream.__anext__(), timeout=2)
        first_heartbeat_at = clock.now
        second_heartbeat = await asyncio.wait_for(stream.__anext__(), timeout=2)
        second_heartbeat_at = clock.now
    finally:
        await stream.aclose()
        monkeypatch.delenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", raising=False)
        monkeypatch.delenv(
            "AUTOMATION_METRIC_CARD_STREAM_HEARTBEAT_SECONDS", raising=False
        )
        clear_config_cache()

    assert initial.startswith("event: card\n")
    assert first_heartbeat == ": ping\n\n"
    assert first_heartbeat_at == 1 + heartbeat_seconds
    assert second_heartbeat == ": ping\n\n"
    assert second_heartbeat_at == first_heartbeat_at + heartbeat_seconds


async def test_factory_page_read_returns_card_scoped_error(async_client, metric_world):
    factory, _automation, _run, _token = metric_world
    response = await async_client.post(
        reads_url(factory),
        json={"window": "7d", "cards": [{"card_id": "missing-card"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["cards"][0]["error"]["code"] == "card_not_found"


def test_a_card_view_uses_the_same_size_names_everywhere():
    for size in ("small", "tall", "large", "full"):
        assert FactoryMetricCardDefaultView(size=size).size == size
    with pytest.raises(ValidationError):
        FactoryMetricCardDefaultView.model_validate({"size": "medium"})


async def submit_at(client, session, token: str, value: int, ago: timedelta):
    response = await client.post(
        SUBMIT,
        json={
            "values": [{"key": "merged_prs", "type": "number", "value": value}],
            "effective_at": (factory_metrics.utcnow() - ago).isoformat(),
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    await session.commit()


@pytest.fixture
async def windowed_world(async_client, async_session, metric_world):
    """5 merged PRs two days ago and 2 now: 2 in the last 24h, 7 in 7d."""
    factory, _automation, _run, token = metric_world
    await submit_at(async_client, async_session, token, 5, timedelta(days=2))
    await submit_at(async_client, async_session, token, 2, timedelta(minutes=1))
    return factory


async def read_cards(client, factory, window: str, cards: list[dict]):
    response = await client.post(
        reads_url(factory), json={"window": window, "cards": cards}
    )
    assert response.status_code == 200, response.text
    return {entry["card_id"]: entry for entry in response.json()["cards"]}


async def save_placements(client, session, factory, cards: list[dict]):
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    version = (await client.get(page)).json()["version"]
    response = await client.put(page, json={"cards": cards, "version": version})
    assert response.status_code == 200, response.text
    # The test client shares one session and does not commit for the route.
    await session.commit()


def declare_default_view(factory, card_id: str, **view):
    metadata = dict(factory.spec_metadata)
    cards = [
        {**card, "default_view": {**card.get("default_view", {}), **view}}
        if card["id"] == card_id
        else card
        for card in metadata["metrics"]["cards"]
    ]
    factory.spec_metadata = {**metadata, "metrics": {"cards": cards}}


FLOW = {"type": "number"}
LEVEL = {"type": "number", "kind": "level"}
DAILY = {"type": "number", "reporting": "periods", "grain": "day"}


def redefine_merged_prs(factory, definition: dict, operation: str = "sum"):
    """Give `merged_prs` another definition, and its card an operation it allows."""
    factory.outcome_keys = {**factory.outcome_keys, "merged_prs": definition}
    metadata = dict(factory.spec_metadata)
    cards = [
        {**card, "query": {**card["query"], "operation": operation}}
        if card["id"] == "merged-prs"
        else card
        for card in metadata["metrics"]["cards"]
    ]
    factory.spec_metadata = {**metadata, "metrics": {"cards": cards}}


def window_view(window: str | None) -> dict:
    return {} if window is None else {"window": window}


@pytest.mark.parametrize(
    ("page", "declared", "saved", "preview", "label", "value"),
    [
        pytest.param("24h", None, None, None, "24h", 2, id="follows-page-24h"),
        pytest.param("7d", None, None, None, "7d", 7, id="follows-page-7d"),
        pytest.param("7d", "24h", None, None, "24h", 2, id="declared-over-page"),
        pytest.param("24h", "24h", "all", None, "all", 7, id="saved-over-declared"),
        pytest.param("24h", None, "24h", "7d", "7d", 7, id="preview-over-saved"),
        pytest.param("24h", "7d", "all", "24h", "24h", 2, id="preview-over-all"),
    ],
)
async def test_each_layer_of_the_view_wins_over_the_ones_before_it(
    async_client,
    async_session,
    windowed_world,
    page,
    declared,
    saved,
    preview,
    label,
    value,
):
    factory = windowed_world
    if declared is not None:
        declare_default_view(factory, "merged-prs", window=declared)
        await async_session.commit()
    if saved is not None:
        await save_placements(
            async_client,
            async_session,
            factory,
            [{"card_id": "merged-prs", "view": window_view(saved)}],
        )

    read = await read_cards(
        async_client,
        factory,
        page,
        [
            {"card_id": "merged-prs", "view": window_view(preview)},
            {"card_id": "reviewed-prs"},
        ],
    )

    assert read["merged-prs"]["result"]["window"]["label"] == label
    assert read["merged-prs"]["result"]["value"] == value
    # A card with no window of its own still follows the page.
    assert read["reviewed-prs"]["result"]["window"]["label"] == page


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"title": "All merged"}, id="title"),
        pytest.param({"title": "All merged", "pinned": True}, id="unknown-field"),
    ],
)
async def test_a_saved_view_keeps_its_window_next_to_placement_only_fields(
    async_client, async_session, windowed_world, extra
):
    # A newer service saves fields such as a card's title with the placement.
    factory = windowed_world
    async_session.add(
        FactoryPage(
            factory_id=factory.id,
            page_id="default",
            version=1,
            cards=[{"card_id": "merged-prs", "view": {"window": "all", **extra}}],
        )
    )
    await async_session.commit()

    read = await read_cards(async_client, factory, "24h", [{"card_id": "merged-prs"}])

    assert read["merged-prs"]["result"]["window"]["label"] == "all"
    assert read["merged-prs"]["result"]["value"] == 7


async def test_a_preview_is_not_saved(async_client, async_session, windowed_world):
    factory = windowed_world
    await save_placements(
        async_client,
        async_session,
        factory,
        [{"card_id": "merged-prs", "view": {"window": "24h"}}],
    )

    await read_cards(
        async_client,
        factory,
        "24h",
        [{"card_id": "merged-prs", "view": {"window": "7d"}}],
    )
    after = await read_cards(async_client, factory, "7d", [{"card_id": "merged-prs"}])
    page = await async_client.get(
        f"/api/automation/v1/factories/{factory.id}/pages/default"
    )

    assert after["merged-prs"]["result"]["window"]["label"] == "24h"
    assert page.json()["cards"] == [
        {"card_id": "merged-prs", "view": {"window": "24h"}}
    ]


@pytest.mark.parametrize(
    ("preview", "label"),
    [
        # Hourly buckets no longer fit a daily key: the whole saved view goes.
        pytest.param(None, "24h", id="falls-back-to-declaration"),
        # The preview replaces the stale field, so the saved window stays.
        pytest.param({"group_by": "day"}, "all", id="preview-replaces-stale-field"),
        pytest.param({"group_by": "week"}, "all", id="preview-coarser-than-key"),
    ],
)
async def test_a_saved_view_that_no_longer_fits_its_key(
    async_client, async_session, windowed_world, preview, label
):
    factory = windowed_world
    await save_placements(
        async_client,
        async_session,
        factory,
        [{"card_id": "merged-prs", "view": {"window": "all", "group_by": "hour"}}],
    )
    redefine_merged_prs(factory, DAILY)
    await async_session.commit()

    read = await read_cards(
        async_client, factory, "24h", [{"card_id": "merged-prs", "view": preview}]
    )

    assert read["merged-prs"].get("error") is None
    assert read["merged-prs"]["result"]["window"]["label"] == label


@pytest.mark.parametrize(
    ("definition", "operation", "view"),
    [
        pytest.param(FLOW, "sum", {"rate_of": "last"}, id="rate-of-the-key-refuses"),
        pytest.param(
            LEVEL, "last", {"headline": "rate"}, id="rate-headline-on-a-level"
        ),
        pytest.param(
            DAILY, "sum", {"group_by": "hour"}, id="group-by-finer-than-grain"
        ),
    ],
)
async def test_a_preview_that_does_not_fit_is_an_error_for_that_card_only(
    async_client, async_session, windowed_world, definition, operation, view
):
    factory = windowed_world
    redefine_merged_prs(factory, definition, operation)
    await async_session.commit()

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "merged-prs", "view": view}, {"card_id": "reviewed-prs"}],
    )

    assert read["merged-prs"]["error"]["code"] == "view_not_supported"
    assert read["reviewed-prs"].get("error") is None


@pytest.mark.parametrize(
    ("saved", "preview", "error"),
    [
        pytest.param(None, None, "view_not_supported", id="declared-alone"),
        pytest.param({"rate_of": "sum"}, None, None, id="saved-replaces-it"),
        pytest.param(None, {"rate_of": "sum"}, None, id="preview-replaces-it"),
    ],
)
async def test_a_later_layer_can_replace_a_declared_field_that_does_not_fit(
    async_client, async_session, windowed_world, saved, preview, error
):
    factory = windowed_world
    # `last` does not apply to a flow, so the declared view alone does not fit.
    declare_default_view(
        factory, "merged-prs", headline="rate", per="day", rate_of="last"
    )
    await async_session.commit()
    if saved is not None:
        await save_placements(
            async_client,
            async_session,
            factory,
            [{"card_id": "merged-prs", "view": saved}],
        )

    read = await read_cards(
        async_client, factory, "7d", [{"card_id": "merged-prs", "view": preview}]
    )

    assert (read["merged-prs"].get("error") or {}).get("code") == error
    if error is None:
        assert read["merged-prs"]["result"]["value"] == 7


@pytest.mark.parametrize(
    ("label", "later", "changed"),
    [
        pytest.param("7d", "7d", False, id="same-window-later-tick"),
        pytest.param("7d", "24h", True, id="window-changed"),
    ],
)
def test_stream_notices_a_window_change_with_the_same_number(label, later, changed):
    now = factory_metrics.utcnow()

    def entry(label: str, until):
        return factory_metrics.FactoryPageCardRead(
            placement_id="merged-prs",
            card_id="merged-prs",
            as_of=until,
            result=factory_metrics.ScalarMetricResult(
                value=2,
                count=2,
                window=factory_metrics.MetricWindow(
                    label=label, since=None, until=until
                ),
            ),
        )

    fingerprint = factory_metrics._card_change_fingerprint
    first = fingerprint(entry(label, now))
    second = fingerprint(entry(later, now + timedelta(seconds=5)))
    assert (first != second) is changed


@pytest.mark.parametrize(
    ("definition", "operation", "view"),
    [
        pytest.param(FLOW, "sum", {"rate_of": "last"}, id="rate-of-the-key-refuses"),
        pytest.param(
            LEVEL, "last", {"headline": "rate"}, id="rate-headline-on-a-level"
        ),
        pytest.param(
            DAILY, "sum", {"group_by": "hour"}, id="group-by-finer-than-grain"
        ),
    ],
)
async def test_saving_a_view_its_key_cannot_take_is_refused(
    async_client, async_session, windowed_world, definition, operation, view
):
    factory = windowed_world
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    redefine_merged_prs(factory, definition, operation)
    await async_session.commit()

    refused = await async_client.put(
        page,
        json={
            "cards": [
                {"card_id": "reviewed-prs"},
                {"card_id": "merged-prs", "view": view},
            ],
            "version": 0,
        },
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"
    assert refused.json()["detail"][0]["loc"] == ["body", "cards", 1, "view"]
    assert (await async_client.get(page)).json()["cards"] is None


@pytest.mark.parametrize(
    ("card_id", "view"),
    [
        # A spec update may remove a card: the page must still save.
        pytest.param("removed-card", {"group_by": "hour"}, id="undeclared-card"),
        pytest.param("platform:runs", {"group_by": "hour"}, id="platform-card"),
        pytest.param("merged-prs", {"group_by": "week"}, id="coarser-than-grain"),
        pytest.param("merged-prs", {"group_by": "day"}, id="same-as-grain"),
    ],
)
async def test_saving_a_view_that_is_not_checked_or_fits_is_accepted(
    async_client, async_session, windowed_world, card_id, view
):
    factory = windowed_world
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    redefine_merged_prs(factory, DAILY)
    await async_session.commit()

    saved = await async_client.put(
        page, json={"cards": [{"card_id": card_id, "view": view}], "version": 0}
    )

    assert saved.status_code == 200, saved.text


def add_ratio_card(
    factory, *, numerator: str, denominator: str, card_id: str = "ratio", **view
) -> None:
    metadata = dict(factory.spec_metadata)
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [
        *metrics["cards"],
        {
            "id": card_id,
            "type": "metric",
            "title": card_id,
            "query": {
                "operation": "ratio",
                "numerator": {"key": numerator, "operation": "sum"},
                "denominator": {"key": denominator, "operation": "sum"},
            },
            "display": {"format": "percent"},
            "default_view": view,
        },
    ]
    factory.spec_metadata = {**metadata, "metrics": metrics}


WEEKLY = {"type": "number", "reporting": "periods", "grain": "week"}


@pytest.mark.parametrize(
    ("numerator", "denominator"),
    [
        pytest.param("weekly_prs", "daily_prs", id="weekly-numerator"),
        pytest.param("daily_prs", "weekly_prs", id="weekly-denominator"),
    ],
)
async def test_ratio_view_must_fit_both_operands(
    async_client, async_session, metric_world, numerator, denominator
):
    factory, _automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "weekly_prs": WEEKLY,
        "daily_prs": DAILY,
    }
    add_ratio_card(factory, numerator=numerator, denominator=denominator)
    await async_session.commit()

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "ratio", "view": {"group_by": "day"}}],
    )
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    refused = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "ratio", "view": {"group_by": "day"}}],
            "version": 0,
        },
    )

    assert read["ratio"]["error"]["code"] == "view_not_supported"
    assert "weekly_prs" in read["ratio"]["error"]["message"]
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"


async def test_ratio_card_reports_an_unregistered_denominator(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    add_ratio_card(factory, numerator="merged_prs", denominator="missing_key")
    await async_session.commit()

    read = await read_cards(async_client, factory, "7d", [{"card_id": "ratio"}])

    assert read["ratio"]["error"]["code"] == "outcome_key_not_found"
    assert "missing_key" in read["ratio"]["error"]["message"]


def _add_numeric_ratio(
    factory, *, numerator: dict, denominator: dict, group_by: str | None = None
) -> None:
    _add_ratio_card_with_query(
        factory,
        card_id="ratio",
        query={
            "operation": "ratio",
            "numerator": {**numerator, "stream_name": "code-review"},
            "denominator": {**denominator, "stream_name": "code-review"},
        },
        group_by=group_by,
    )


LEVEL_KEYS = {
    "open_conflicts": {"type": "number", "kind": "level"},
    "open_prs": {"type": "number", "kind": "level"},
}


@pytest.mark.parametrize("group_by", [None, "day"], ids=["scalar", "chart"])
async def test_ratio_with_no_numerator_report_is_unknown_not_zero(
    async_client, async_session, metric_world, group_by
):
    """`last / last` with nothing reported for the numerator has no value."""
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {**factory.outcome_keys, **LEVEL_KEYS}
    _add_numeric_ratio(
        factory,
        numerator={"key": "open_conflicts", "operation": "last"},
        denominator={"key": "open_prs", "operation": "last"},
        group_by=group_by,
    )
    now = factory_metrics.utcnow()
    async_session.add(
        _numeric_fact(
            factory,
            automation,
            key="open_prs",
            at=now - timedelta(minutes=5),
            value=10,
        )
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio", window="24h")

    result = entry["result"]
    if group_by is None:
        assert result["value"] is None
    else:
        assert result["points"]
        assert all(point["value"] is None for point in result["points"])
        assert result["window_value"] is None


async def test_ratio_with_a_reported_zero_numerator_is_zero(
    async_client, async_session, metric_world
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {**factory.outcome_keys, **LEVEL_KEYS}
    _add_numeric_ratio(
        factory,
        numerator={"key": "open_conflicts", "operation": "last"},
        denominator={"key": "open_prs", "operation": "last"},
    )
    at = factory_metrics.utcnow() - timedelta(minutes=5)
    async_session.add_all(
        [
            _numeric_fact(factory, automation, key="open_conflicts", at=at, value=0),
            _numeric_fact(factory, automation, key="open_prs", at=at, value=10),
        ]
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio", window="24h")

    assert entry["result"]["value"] == 0


async def test_ratio_of_an_events_sum_with_no_numerator_events_is_zero(
    async_client, async_session, metric_world
):
    """A sum over an events key that never fired is a real 0, not unknown."""
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "llm_cache_hits": {"type": "number", "kind": "flow"},
        "llm_cache_lookups": {"type": "number", "kind": "flow"},
    }
    _add_numeric_ratio(
        factory,
        numerator={"key": "llm_cache_hits", "operation": "sum"},
        denominator={"key": "llm_cache_lookups", "operation": "sum"},
    )
    async_session.add(
        _numeric_fact(
            factory,
            automation,
            key="llm_cache_lookups",
            at=factory_metrics.utcnow() - timedelta(minutes=5),
            value=4,
        )
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio", window="24h")

    assert entry["result"]["value"] == 0


async def test_ratio_time_series_returns_the_ratio_of_the_window_totals(
    async_client, async_session, metric_world
):
    """Daily 60%, 40% and 50% are 50% over the window, not 150% or the mean."""
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "llm_cache_hits": {"type": "number", "kind": "flow"},
        "llm_cache_lookups": {"type": "number", "kind": "flow"},
    }
    _add_numeric_ratio(
        factory,
        numerator={"key": "llm_cache_hits", "operation": "sum"},
        denominator={"key": "llm_cache_lookups", "operation": "sum"},
        group_by="day",
    )
    now = factory_metrics.utcnow()
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    days = [(3, 6, 10), (2, 4, 10), (1, 50, 100)]
    for days_ago, hits, lookups in days:
        at = noon - timedelta(days=days_ago)
        async_session.add_all(
            [
                _numeric_fact(
                    factory, automation, key="llm_cache_hits", at=at, value=hits
                ),
                _numeric_fact(
                    factory, automation, key="llm_cache_lookups", at=at, value=lookups
                ),
            ]
        )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio", window="7d")

    result = entry["result"]
    by_date = {point["time"][:10]: point["value"] for point in result["points"]}
    assert by_date[(noon - timedelta(days=3)).date().isoformat()] == pytest.approx(0.6)
    assert by_date[(noon - timedelta(days=2)).date().isoformat()] == pytest.approx(0.4)
    assert by_date[(noon - timedelta(days=1)).date().isoformat()] == pytest.approx(0.5)
    assert result["window_value"] == pytest.approx(60 / 120)


async def test_plain_time_series_card_has_no_window_value(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    _add_time_series_card(factory, card_id="over-time", key="merged_prs")
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "over-time")

    assert entry["result"].get("window_value") is None


async def test_ratio_read_refuses_operands_reported_differently(
    async_client, async_session, metric_world
):
    """A stored declaration that skipped preflight is refused by the read."""
    factory, _automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "daily_prs": DAILY,
        "events_prs": {"type": "number", "kind": "flow"},
    }
    _add_numeric_ratio(
        factory,
        numerator={"key": "daily_prs", "operation": "sum"},
        denominator={"key": "events_prs", "operation": "sum"},
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio", window="24h")

    assert entry["result"] is None
    assert entry["error"]["code"] == "operation_not_supported"
    assert "different time" in entry["error"]["message"]


@pytest.mark.parametrize("group_by", [None, "day"], ids=["scalar", "chart"])
async def test_ratio_of_periods_counts_only_periods_both_operands_reported(
    async_client, async_session, metric_world, group_by
):
    """A day with only the denominator reported must not pull the ratio down."""
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "daily_hits": DAILY,
        "daily_lookups": DAILY,
    }
    _add_numeric_ratio(
        factory,
        numerator={"key": "daily_hits", "operation": "sum"},
        denominator={"key": "daily_lookups", "operation": "sum"},
        group_by=group_by,
    )
    midnight = factory_metrics.utcnow().replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    for days_ago, hits, lookups in [(3, 3, 10), (2, 5, 10), (1, None, 10)]:
        at = midnight - timedelta(days=days_ago)
        for key, value in (("daily_hits", hits), ("daily_lookups", lookups)):
            if value is not None:
                async_session.add(
                    _numeric_fact(factory, automation, key=key, at=at, value=value)
                )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "ratio")

    result = entry["result"]
    if group_by is None:
        assert result["value"] == pytest.approx(8 / 20)
    else:
        assert result["window_value"] == pytest.approx(8 / 20)
        by_day = {point["time"][:10]: point for point in result["points"]}
        unreported = (midnight - timedelta(days=1)).date().isoformat()
        assert by_day[unreported]["value"] is None
        assert by_day[unreported]["state"] == "missing"


def _field_definitions(model: type[BaseModel]) -> dict[str, tuple[str, ...]]:
    return {
        name: (repr(field.annotation), repr(field.metadata), repr(field.default))
        for name, field in model.model_fields.items()
    }


def _card_models(module) -> list[type[BaseModel]]:
    return [
        value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, BaseModel)
        and value.__module__ == module.__name__
        and "MetricCard" in value.__name__
    ]


def test_a_card_model_is_declared_once():
    # A second copy of a model's fields lets the two drift: a setting added to one
    # is accepted in a manifest and refused when the card is read, or the reverse.
    models = _card_models(factory_metrics) + _card_models(schemas)
    copies = [
        (first.__name__, second.__name__)
        for index, first in enumerate(models)
        for second in models[index + 1 :]
        if not issubclass(first, second)
        and not issubclass(second, first)
        and _field_definitions(first) == _field_definitions(second)
    ]
    assert copies == []
    for model in _card_models(factory_metrics):
        inherited = set().union(*(base.model_fields for base in model.__bases__))
        assert set(model.model_fields) == inherited, model.__name__


def test_a_manifest_card_is_stored_as_declared():
    cards = [
        {
            "id": "prs",
            "type": "metric",
            "title": "PRs",
            "query": {"key": "prs", "operation": "sum"},
            "display": {"format": "currency", "unit": "usd"},
            "default_view": {"size": "full", "chart": "sparkline"},
        },
        {
            "id": "queue",
            "type": "table",
            "title": "Queue",
            "query": {"key": "queue", "stream_name": "main", "headline_key": "n"},
            "default_view": {"max_rows": 5},
        },
    ]
    metrics = FactoryMetrics.model_validate({"cards": cards})
    assert metrics.model_dump(mode="json") == {"cards": cards}


@pytest.mark.parametrize(
    "card",
    [
        {"query": {"key": "k" * 101, "operation": "sum"}},
        {"query": {"key": "prs", "operation": "sum"}, "display": {"precision": 9}},
        {"query": {"key": "prs", "operation": "sum"}, "description": "d" * 501},
    ],
)
def test_a_card_over_a_limit_is_refused(card):
    with pytest.raises(ValidationError):
        FactoryMetrics.model_validate(
            {"cards": [{"id": "a", "type": "metric", "title": "A", **card}]}
        )


def test_duplicate_card_ids_are_refused():
    card = {"type": "metric", "title": "A", "query": {"key": "k", "operation": "sum"}}
    with pytest.raises(ValidationError, match="Duplicate metric card id"):
        FactoryMetrics.model_validate(
            {"cards": [{"id": "a", **card}, {"id": "a", **card}]}
        )


async def _merged_prs_on_three_days(session, factory, automation):
    """5 merged PRs two days ago, 3 yesterday, 2 so far today."""
    now = factory_metrics.utcnow()
    for days_ago, value in ((2, 5), (1, 3), (0, 2)):
        at = (now - timedelta(days=days_ago)).replace(
            hour=0, minute=1, second=0, microsecond=0
        )
        session.add(
            AutomationOutcomeValue(
                org_id=factory.org_id,
                factory_id=factory.id,
                automation_id=automation.id,
                source="agent",
                key="merged_prs",
                stream_name="code-review",
                value_type="number",
                numeric_value=value,
                created_at=at,
                effective_at=at,
            )
        )
    await session.commit()
    return now


def _newest_complete(points: list[dict]) -> dict:
    """What a `last_full_bucket` headline is: the canvas takes it from `points`."""
    return [point for point in points if point["state"] == "complete"][-1]


@pytest.mark.parametrize("chart", ["sparkline", "bars"])
async def test_last_full_bucket_headline_reads_the_newest_complete_bucket(
    async_client, async_session, metric_world, chart
):
    factory, automation, _run, _token = metric_world
    declare_default_view(
        factory,
        "merged-prs",
        headline="last_full_bucket",
        group_by="day",
        chart=chart,
    )
    now = await _merged_prs_on_three_days(async_session, factory, automation)

    entry = await read_card_with_window(async_client, factory, "merged-prs")

    result = entry["result"]
    assert result["type"] == "time_series"
    points = result["points"]
    assert points[-1]["time"][:10] == now.date().isoformat()
    assert points[-1]["state"] == "partial"
    assert points[-1]["value"] == 2
    headline = _newest_complete(points)
    assert headline["time"][:10] == (now - timedelta(days=1)).date().isoformat()
    assert headline["value"] == 3


async def test_last_full_bucket_headline_of_a_ratio_is_that_buckets_ratio(
    async_client, async_session, metric_world
):
    factory, automation, _run, _token = metric_world
    _add_ratio_card(factory, group_by="day")
    declare_default_view(factory, "fix-ratio", headline="last_full_bucket")
    now = factory_metrics.utcnow()
    yesterday = (now - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    two_days_ago = yesterday - timedelta(days=1)
    async_session.add_all(
        _boolean_fact(factory, automation, key="pr_needed_fix_round", at=at, value=v)
        for at, v in (
            (two_days_ago, True),
            (two_days_ago + timedelta(minutes=1), True),
            (yesterday, True),
            (yesterday + timedelta(minutes=1), False),
            (now, False),
        )
    )
    await async_session.commit()

    entry = await read_card_with_window(async_client, factory, "fix-ratio")

    points = entry["result"]["points"]
    assert points[-1]["state"] == "partial"
    headline = _newest_complete(points)
    assert headline["time"][:10] == yesterday.date().isoformat()
    # 1 of 2 yesterday, not the 3 of 5 over the window.
    assert headline["value"] == pytest.approx(0.5)
    assert entry["result"]["window_value"] == pytest.approx(3 / 5)


@pytest.mark.parametrize(
    "view",
    [
        pytest.param({"headline": "last_full_bucket"}, id="headline"),
        pytest.param({"headline": "last_full_bucket", "group_by": "none"}, id="none"),
        pytest.param({"chart": "bars"}, id="bars"),
        pytest.param({"chart": "sparkline", "group_by": "none"}, id="sparkline"),
    ],
)
async def test_a_preview_that_needs_buckets_without_group_by_is_an_error(
    async_client, windowed_world, view
):
    read = await read_cards(
        async_client,
        windowed_world,
        "7d",
        [{"card_id": "merged-prs", "view": view}, {"card_id": "reviewed-prs"}],
    )

    assert read["merged-prs"]["error"]["code"] == "view_not_supported"
    assert "group_by" in read["merged-prs"]["error"]["message"]
    assert read["reviewed-prs"].get("error") is None


@pytest.mark.parametrize(
    ("declared", "view", "refused"),
    [
        pytest.param({}, {"headline": "last_full_bucket"}, True, id="headline"),
        pytest.param({}, {"chart": "bars"}, True, id="bars"),
        pytest.param(
            {"group_by": "day"},
            {"headline": "last_full_bucket", "chart": "bars"},
            False,
            id="the-declared-group-by-gives-buckets",
        ),
        pytest.param(
            {"group_by": "day"},
            {"group_by": "none", "chart": "bars"},
            True,
            id="saved-group-by-none-takes-them-away",
        ),
        pytest.param({}, {"chart": "none", "group_by": "week"}, False, id="none"),
    ],
)
async def test_saving_a_chart_or_headline_that_needs_buckets_is_refused(
    async_client, async_session, windowed_world, declared, view, refused
):
    factory = windowed_world
    declare_default_view(factory, "merged-prs", **declared)
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    response = await async_client.put(
        page,
        json={"cards": [{"card_id": "merged-prs", "view": view}], "version": 0},
    )

    assert response.status_code == (422 if refused else 200), response.text
    if refused:
        assert response.json()["detail"][0]["type"] == "view_not_supported"


async def test_a_page_stores_and_returns_the_new_chart_and_headline_values(
    async_client, async_session, windowed_world
):
    factory = windowed_world
    declare_default_view(factory, "merged-prs", group_by="day")
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    view = {"size": "tall", "chart": "bars", "headline": "last_full_bucket"}

    saved = await async_client.put(
        page, json={"cards": [{"card_id": "merged-prs", "view": view}], "version": 0}
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["cards"][0]["view"] == view
    assert (await async_client.get(page)).json()["cards"][0]["view"] == view


@pytest.mark.parametrize(
    "view", [{"chart": "area"}, {"headline": "latest"}, {"size": "medium"}]
)
async def test_a_page_refuses_a_chart_headline_or_size_it_does_not_know(
    async_client, windowed_world, view
):
    page = f"/api/automation/v1/factories/{windowed_world.id}/pages/default"

    response = await async_client.put(
        page,
        json={"cards": [{"card_id": "merged-prs", "view": view}], "version": 0},
    )

    assert response.status_code == 422, response.text


async def test_a_page_refuses_a_size_the_card_does_not_declare(
    async_client, async_session, windowed_world
):
    factory = windowed_world
    metadata = dict(factory.spec_metadata)
    metadata["metrics"] = {
        "cards": [
            {**card, "sizes": ["small", "tall"]} if card["id"] == "merged-prs" else card
            for card in metadata["metrics"]["cards"]
        ]
    }
    factory.spec_metadata = metadata
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    refused = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "merged-prs", "view": {"size": "large"}}],
            "version": 0,
        },
    )
    allowed = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "merged-prs", "view": {"size": "tall"}}],
            "version": 0,
        },
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"
    assert allowed.status_code == 200, allowed.text


CARD = {
    "id": "merged-prs",
    "type": "metric",
    "title": "Merged PRs",
    "query": {"key": "merged_prs", "operation": "sum"},
}


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"sizes": ["small", "tall", "large", "full"]}, id="sizes"),
        pytest.param({"link": {"url": "/factories/x"}}, id="link-path"),
        pytest.param({"link": {"url": "https://example.com/x"}}, id="link-https"),
        pytest.param(
            {"display": {"footnote": "median", "count_unit": "ticks"}}, id="display"
        ),
        pytest.param(
            {
                "default_view": {
                    "chart": "bars",
                    "headline": "last_full_bucket",
                    "group_by": "day",
                }
            },
            id="bars-and-last-full-bucket",
        ),
    ],
)
def test_a_declaration_keeps_the_card_fields_it_accepts(extra):
    declared = FactoryMetrics.model_validate({"cards": [{**CARD, **extra}]})

    assert declared.model_dump(mode="json")["cards"][0] == {**CARD, **extra}


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"sizes": []}, id="no-sizes"),
        pytest.param({"sizes": ["small", "small"]}, id="repeated-size"),
        pytest.param({"sizes": ["medium"]}, id="unknown-size"),
        pytest.param(
            {"sizes": ["small"], "default_view": {"size": "large"}},
            id="default-size-outside-sizes",
        ),
        pytest.param({"link": {"url": "javascript:alert(1)"}}, id="unsafe-link"),
        pytest.param({"link": {"url": "//evil.example"}}, id="protocol-relative-link"),
        pytest.param({"link": {"url": "/x", "target": "_blank"}}, id="link-extra"),
        pytest.param({"link": "/x"}, id="link-string"),
        pytest.param({"display": {"footnote": ""}}, id="empty-footnote"),
        pytest.param({"display": {"count_units": "ticks"}}, id="unknown-display"),
        pytest.param({"default_view": {"chart": "area"}}, id="unknown-chart"),
        pytest.param({"default_view": {"headline": "latest"}}, id="unknown-headline"),
    ],
)
def test_a_declaration_refuses_a_card_field_it_does_not_take(extra):
    with pytest.raises(ValidationError):
        FactoryMetrics.model_validate({"cards": [{**CARD, **extra}]})


def test_a_card_display_takes_a_footnote_and_a_count_unit():
    display = FactoryMetricCardDisplay(footnote="median", count_unit="ticks")

    assert display.model_dump() == {"footnote": "median", "count_unit": "ticks"}
    with pytest.raises(ValidationError):
        FactoryMetricCardDisplay(count_unit="")


def test_a_card_view_takes_every_chart_and_headline_the_canvas_draws():
    for chart in ("none", "sparkline", "bars"):
        assert FactoryMetricCardDefaultView(chart=chart).chart == chart
    for headline in ("window_total", "rate", "last", "last_full_bucket"):
        assert FactoryMetricCardDefaultView(headline=headline).headline == headline
    for field, value in (("chart", "area"), ("headline", "latest")):
        with pytest.raises(ValidationError):
            FactoryMetricCardDefaultView.model_validate({field: value})


def _add_rate_card(factory, *, card_id: str, key: str, operation="sum", **view):
    metadata = dict(factory.spec_metadata)
    metrics = dict(metadata["metrics"])
    metrics["cards"] = [
        *metrics["cards"],
        {
            "id": card_id,
            "type": "metric",
            "title": card_id,
            "query": {"key": key, "stream_name": "code-review", "operation": operation},
            "default_view": view,
        },
    ]
    factory.spec_metadata = {**metadata, "metrics": metrics}


async def _rate_world(async_session, metric_world):
    """7 full days (Dec 9 to 15) with 183 merged PRs, an open day, and a day before."""
    factory, automation, _run, _token = metric_world
    day = datetime(2026, 12, 9, 12, tzinfo=UTC)
    amounts = [26, 26, 26, 26, 26, 26, 27]
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", day + timedelta(days=n), amount)
            for n, amount in enumerate(amounts)
        ]
        + [
            _fact(
                factory, automation, "merged_prs", FROZEN_NOW - timedelta(hours=5), 50
            ),
            _fact(
                factory,
                automation,
                "merged_prs",
                datetime(2026, 12, 8, 12, tzinfo=UTC),
                99,
            ),
        ]
    )
    return factory, automation


@pytest.mark.parametrize(
    ("per", "value"),
    [
        pytest.param("hour", 183 / 168, id="per-hour"),
        pytest.param("day", 183 / 7, id="per-day"),
        pytest.param("week", 183.0, id="per-week"),
    ],
)
async def test_a_rate_headline_is_the_total_of_the_last_full_days_over_their_length(
    async_client, async_session, metric_world, frozen_now, per, value
):
    factory, _automation = await _rate_world(async_session, metric_world)
    _add_rate_card(factory, card_id="rate", key="merged_prs", headline="rate", per=per)
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "rate"))["result"]

    assert result["rate"]["value"] == pytest.approx(value)
    assert result["rate"] | {"value": None} == {
        "value": None,
        "per": per,
        "bucket": "day",
        "buckets": 7,
        "since": "2026-12-09T00:00:00Z",
        "until": "2026-12-16T00:00:00Z",
        "projected": False,
        "reported": None,
        "expected": None,
    }
    assert round(183 / 7, 1) == 26.1


async def test_a_rate_leaves_the_headline_total_and_the_open_day_apart(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation = await _rate_world(async_session, metric_world)
    _add_rate_card(
        factory, card_id="rate", key="merged_prs", headline="rate", per="day"
    )
    _add_rate_card(factory, card_id="total", key="merged_prs")
    await async_session.commit()

    read = await read_cards(
        async_client, factory, "7d", [{"card_id": "rate"}, {"card_id": "total"}]
    )

    assert read["total"]["result"].get("rate") is None
    # The window total starts mid-day and counts the open day so far.
    assert read["total"]["result"]["value"] == 207
    assert read["rate"]["result"]["value"] == 207
    assert read["rate"]["result"]["rate"]["value"] == pytest.approx(183 / 7)


async def test_a_rate_with_a_series_keeps_the_chart_and_adds_the_rate(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation = await _rate_world(async_session, metric_world)
    _add_rate_card(
        factory,
        card_id="rate",
        key="merged_prs",
        headline="rate",
        per="day",
        chart="bars",
        group_by="day",
    )
    await async_session.commit()

    result = (await read_card_with_window(async_client, factory, "rate"))["result"]

    assert result["type"] == "time_series"
    assert len(result["points"]) == 8
    assert result["points"][-1]["state"] == "partial"
    assert result["rate"]["value"] == pytest.approx(183 / 7)


async def test_an_hourly_rate_counts_the_last_24_whole_hours(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    hour = FROZEN_NOW.replace(minute=0)
    async_session.add_all(
        [
            _fact(factory, automation, "merged_prs", hour - timedelta(hours=3), 24),
            _fact(factory, automation, "merged_prs", hour - timedelta(hours=1), 24),
            _fact(factory, automation, "merged_prs", hour + timedelta(minutes=5), 90),
            _fact(factory, automation, "merged_prs", hour - timedelta(hours=25), 90),
        ]
    )
    _add_rate_card(
        factory,
        card_id="rate",
        key="merged_prs",
        headline="rate",
        per="hour",
        group_by="hour",
    )
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate", "24h"))[
        "result"
    ]["rate"]

    assert rate["value"] == 2
    assert (rate["bucket"], rate["buckets"]) == ("hour", 24)
    assert rate["until"] == "2026-12-16T15:00:00Z"
    assert rate["since"] == "2026-12-15T15:00:00Z"


async def test_a_rate_unit_longer_than_the_window_projects_the_rate(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    hour = FROZEN_NOW.replace(minute=0)
    async_session.add(
        _fact(factory, automation, "merged_prs", hour - timedelta(hours=2), 24)
    )
    _add_rate_card(
        factory, card_id="rate", key="merged_prs", headline="rate", per="week"
    )
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate", "24h"))[
        "result"
    ]["rate"]

    assert rate["value"] == 24 * 7
    assert rate["projected"] is True


async def test_a_rate_over_a_daily_key_counts_a_missing_day_as_zero(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    first = datetime(2026, 12, 9, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(factory, automation, "daily_prs", first + timedelta(days=n), 14)
            for n in (0, 1, 3, 4, 6)
        ]
        # the open day and a day before the window do not count
        + [
            _fact(factory, automation, "daily_prs", first + timedelta(days=7), 100),
            _fact(factory, automation, "daily_prs", first - timedelta(days=1), 100),
        ]
    )
    _add_rate_card(factory, card_id="rate", key="daily_prs", headline="rate", per="day")
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate"))["result"][
        "rate"
    ]

    assert rate["value"] == pytest.approx(70 / 7)
    assert (rate["bucket"], rate["buckets"]) == ("day", 7)
    assert (rate["reported"], rate["expected"]) == (5, 7)


async def test_a_rate_over_a_daily_key_in_a_24h_window_is_the_last_full_day(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    _register_daily_key(factory)
    yesterday = datetime(2026, 12, 15, tzinfo=UTC)
    async_session.add_all(
        [
            _fact(factory, automation, "daily_prs", yesterday, 48),
            _fact(factory, automation, "daily_prs", yesterday + timedelta(days=1), 9),
        ]
    )
    _add_rate_card(
        factory, card_id="rate", key="daily_prs", headline="rate", per="hour"
    )
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate", "24h"))[
        "result"
    ]["rate"]

    assert rate["value"] == 2
    assert (rate["since"], rate["until"]) == (
        "2026-12-15T00:00:00Z",
        "2026-12-16T00:00:00Z",
    )
    assert (rate["reported"], rate["expected"]) == (1, 1)


async def test_a_rate_per_day_of_an_hourly_key_is_allowed(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {
        **factory.outcome_keys,
        "hourly_prs": {"type": "number", "reporting": "periods", "grain": "hour"},
    }
    hour = FROZEN_NOW.replace(minute=0)
    async_session.add(
        _fact(factory, automation, "hourly_prs", hour - timedelta(hours=1), 5)
    )
    _add_rate_card(
        factory, card_id="rate", key="hourly_prs", headline="rate", per="day"
    )
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate", "24h"))[
        "result"
    ]["rate"]

    assert rate["value"] == 5
    assert (rate["bucket"], rate["buckets"], rate["reported"], rate["expected"]) == (
        "hour",
        24,
        1,
        24,
    )


async def test_a_rate_of_a_window_with_no_fact_is_unknown_not_zero(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation, _run, _token = metric_world
    _add_rate_card(
        factory, card_id="rate", key="merged_prs", headline="rate", per="day"
    )
    await async_session.commit()

    rate = (await read_card_with_window(async_client, factory, "rate"))["result"][
        "rate"
    ]

    assert rate["value"] is None
    assert rate["buckets"] == 7


async def test_a_rate_of_the_count_of_a_boolean_key(
    async_client, async_session, metric_world, frozen_now
):
    factory, automation, _run, _token = metric_world
    factory.outcome_keys = {**factory.outcome_keys, "fixed": {"type": "boolean"}}
    day = datetime(2026, 12, 14, 12, tzinfo=UTC)
    async_session.add_all(
        [
            _boolean_fact(
                factory,
                automation,
                key="fixed",
                at=day + timedelta(minutes=n),
                value=n % 2 == 0,
            )
            for n in range(14)
        ]
    )
    _add_rate_card(
        factory,
        card_id="rate",
        key="fixed",
        operation="count",
        headline="rate",
        per="day",
        rate_of="count",
    )
    _add_rate_card(
        factory,
        card_id="sum-rate",
        key="fixed",
        operation="count",
        headline="rate",
        per="day",
    )
    await async_session.commit()

    read = await read_cards(
        async_client, factory, "7d", [{"card_id": "rate"}, {"card_id": "sum-rate"}]
    )

    assert read["rate"]["result"]["rate"]["value"] == pytest.approx(14 / 7)
    assert read["sum-rate"]["error"]["code"] == "view_not_supported"
    assert "sum does not apply" in read["sum-rate"]["error"]["message"]


async def test_a_rate_follows_the_page_window_and_refuses_all(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation = await _rate_world(async_session, metric_world)
    _add_rate_card(
        factory, card_id="rate", key="merged_prs", headline="rate", per="day"
    )
    await async_session.commit()

    page_all = await read_card_with_window(async_client, factory, "rate", "all")
    page_30d = await read_card_with_window(async_client, factory, "rate", "30d")

    assert page_all["error"]["code"] == "view_not_supported"
    assert "all" in page_all["error"]["message"]
    assert page_30d["result"]["rate"]["buckets"] == 30


@pytest.mark.parametrize(
    ("definition", "operation", "view", "text"),
    [
        pytest.param(FLOW, "sum", {"headline": "rate"}, "needs per", id="no-per"),
        pytest.param(
            FLOW,
            "sum",
            {"headline": "rate", "per": "day", "window": "all"},
            "window",
            id="over-all",
        ),
        pytest.param(
            LEVEL, "last", {"headline": "rate", "per": "day"}, "level", id="level"
        ),
        pytest.param(FLOW, "sum", {"per": "day"}, "only to a rate", id="per-alone"),
        pytest.param(
            FLOW, "sum", {"rate_of": "sum"}, "only to a rate", id="rate-of-alone"
        ),
        pytest.param(
            FLOW,
            "sum",
            {"headline": "rate", "per": "day", "rate_of": "avg"},
            "rate_of must be",
            id="rate-of-avg",
        ),
    ],
)
async def test_a_rate_view_the_read_cannot_honour_is_refused_everywhere(
    async_client, async_session, windowed_world, definition, operation, view, text
):
    factory = windowed_world
    redefine_merged_prs(factory, definition, operation)
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    read = await read_cards(
        async_client, factory, "7d", [{"card_id": "merged-prs", "view": view}]
    )
    saved = await async_client.put(
        page,
        json={"cards": [{"card_id": "merged-prs", "view": view}], "version": 0},
    )

    assert read["merged-prs"]["error"]["code"] == "view_not_supported"
    assert text in read["merged-prs"]["error"]["message"]
    assert saved.status_code == 422, saved.text
    assert saved.json()["detail"][0]["type"] == "view_not_supported"
    assert text in saved.json()["detail"][0]["msg"]


async def test_a_rate_headline_on_a_ratio_card_is_refused(
    async_client, async_session, metric_world
):
    factory, _automation, _run, _token = metric_world
    add_ratio_card(
        factory,
        numerator="merged_prs",
        denominator="reviewed_prs",
        headline="rate",
        per="day",
    )
    add_ratio_card(
        factory, numerator="merged_prs", denominator="reviewed_prs", card_id="other"
    )
    await async_session.commit()
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [
            {"card_id": "ratio"},
            {"card_id": "other", "view": {"headline": "rate", "per": "day"}},
        ],
    )
    saved = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "other", "view": {"headline": "rate", "per": "day"}}],
            "version": 0,
        },
    )

    for card_id in ("ratio", "other"):
        assert read[card_id]["error"]["code"] == "view_not_supported"
        assert "ratio" in read[card_id]["error"]["message"]
    assert saved.status_code == 422, saved.text


async def test_a_layer_that_leaves_the_rate_headline_drops_its_per(
    async_client, async_session, metric_world, frozen_now
):
    factory, _automation = await _rate_world(async_session, metric_world)
    _add_rate_card(
        factory, card_id="rate", key="merged_prs", headline="rate", per="day"
    )
    await async_session.commit()

    read = await read_cards(
        async_client,
        factory,
        "7d",
        [{"card_id": "rate", "view": {"headline": "window_total"}}],
    )

    assert read["rate"].get("error") is None
    assert read["rate"]["result"].get("rate") is None
    page = f"/api/automation/v1/factories/{factory.id}/pages/default"
    saved = await async_client.put(
        page,
        json={
            "cards": [{"card_id": "rate", "view": {"headline": "last"}}],
            "version": 0,
        },
    )
    assert saved.status_code == 200, saved.text
