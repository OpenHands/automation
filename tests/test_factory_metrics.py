"""Factory metric card JSON and SSE reads."""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openhands.automation.config import clear_config_cache
from openhands.automation.db import set_sqlite_mode, using_sqlite
from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    AutomationRun,
    AutomationRunStatus,
    AutomationVisibility,
    Base,
    Factory,
)
from openhands.automation.schemas import FactoryMetricCardDefaultView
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
    async_client, async_session, metric_world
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

    await submit(
        async_client,
        async_session,
        token,
        None,
        value=1,
        key="daily_prs",
        period="2026-12-17",
    )
    await submit(
        async_client,
        async_session,
        token,
        None,
        value=2,
        key="daily_prs",
        period="2026-12-17",
    )

    entry = await read_card(async_client, factory, "daily-prs")

    assert entry["result"]["value"] == 2
    assert entry["result"]["count"] == 1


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


@pytest.mark.parametrize(
    "view", [factory_metrics.MetricCardDefaultView, FactoryMetricCardDefaultView]
)
def test_a_declared_and_an_installed_view_use_the_same_size_names(view):
    for size in ("small", "tall", "large", "full"):
        assert view(size=size).size == size
    with pytest.raises(ValidationError):
        view(size="medium")
