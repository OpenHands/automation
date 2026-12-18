"""Factory metric card JSON and SSE reads."""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openhands.automation.config import clear_config_cache
from openhands.automation.db import set_sqlite_mode, using_sqlite
from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.models import (
    AutomationRun,
    AutomationRunStatus,
    Base,
    Factory,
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


async def read_card(client, factory, card_id: str = "merged-prs"):
    response = await client.post(
        reads_url(factory),
        json={"window": "7d", "cards": [{"card_id": card_id}]},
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
            "query": {
                "key": key,
                "stream_name": "code-review",
                "operation": operation,
            },
            "default_view": {"group_by": group_by},
        },
    ]
    metadata["metrics"] = metrics
    factory.spec_metadata = metadata


async def read_card_with_window(client, factory, card_id: str, window: str = "7d"):
    response = await client.post(
        reads_url(factory),
        json={"window": window, "cards": [{"card_id": card_id}]},
    )
    assert response.status_code == 200, response.text
    [entry] = response.json()["cards"]
    return entry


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
    assert entry["error"]["code"] == "group_by_not_supported"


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


async def test_factory_page_read_returns_card_scoped_error(async_client, metric_world):
    factory, _automation, _run, _token = metric_world
    response = await async_client.post(
        reads_url(factory),
        json={"window": "7d", "cards": [{"card_id": "missing-card"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["cards"][0]["error"]["code"] == "card_not_found"
