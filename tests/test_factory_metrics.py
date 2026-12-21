"""Factory metric card JSON and SSE reads."""

import asyncio
import copy
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from openhands.automation.app import app
from openhands.automation.auth import authenticate_request
from openhands.automation.config import clear_config_cache
from openhands.automation.db import _create_sqlite_engine, set_sqlite_mode, using_sqlite
from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.factory.router import get_org_factory
from openhands.automation.models import (
    AutomationRun,
    AutomationRunStatus,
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
                        "default_view": {"headline": "window_total", "window": "7d"},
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
    effective_at: str | None = None,
):
    body = {"payload": {key: value}, "dedupe_key": dedupe_key}
    if period is not None:
        body["period"] = period
    if effective_at is not None:
        body["effective_at"] = effective_at
    response = await client.post(
        SUBMIT,
        json=body,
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
            "default_view": {"headline": "window_total", "window": "7d"},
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


async def test_factory_metric_view_overrides_are_stored_and_applied(
    async_client, async_session, metric_world
):
    factory, _automation, _run, token = metric_world
    now = factory_metrics.utcnow()
    await submit(
        async_client,
        async_session,
        token,
        "old-pr",
        value=10,
        effective_at=(now - timedelta(days=2)).isoformat(),
    )
    await submit(
        async_client,
        async_session,
        token,
        "recent-pr",
        value=1,
        effective_at=(now - timedelta(hours=1)).isoformat(),
    )

    default = await read_card(async_client, factory, window="30d")
    assert default["result"]["value"] == 11
    assert default["result"]["window"]["label"] == "7d"

    response = await async_client.put(
        f"/api/automation/v1/factories/{factory.id}/metrics/merged-prs/view-overrides",
        json={"window": "24h"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"window": "24h"}
    await async_session.commit()
    await async_session.refresh(factory)
    assert factory.spec_metadata["metric_view_overrides"] == {
        "cards": {"merged-prs": {"window": "24h"}}
    }

    overridden = await read_card(async_client, factory)
    assert overridden["result"]["value"] == 1
    assert overridden["result"]["window"]["label"] == "24h"

    response = await async_client.put(
        f"/api/automation/v1/factories/{factory.id}/metrics/merged-prs/view-overrides",
        json={},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {}
    await async_session.commit()
    cleared = await read_card(async_client, factory, window="30d")
    assert cleared["result"]["value"] == 11
    assert cleared["result"]["window"]["label"] == "7d"


async def test_factory_metric_view_overrides_clear_leaves_other_cards(
    async_client, async_session, metric_world
):
    factory, *_ = metric_world
    url = "/api/automation/v1/factories/{}/metrics/{}/view-overrides"
    for card, window in (("merged-prs", "24h"), ("reviewed-prs", "30d")):
        response = await async_client.put(
            url.format(factory.id, card), json={"window": window}
        )
        assert response.status_code == 200, response.text
    response = await async_client.put(url.format(factory.id, "merged-prs"), json={})
    assert response.status_code == 200, response.text
    await async_session.commit()
    await async_session.refresh(factory)

    assert factory.spec_metadata["metric_view_overrides"] == {
        "cards": {"reviewed-prs": {"window": "30d"}}
    }


async def test_factory_metric_view_overrides_reject_unknown_window(
    async_client, metric_world
):
    factory, *_ = metric_world

    response = await async_client.put(
        f"/api/automation/v1/factories/{factory.id}/metrics/merged-prs/view-overrides",
        json={"window": "1y"},
    )

    assert response.status_code == 422


async def test_locked_factory_read_sees_override_saved_after_first_read(
    async_session_factory, async_session, metric_world
):
    factory, *_ = metric_world
    await async_session.refresh(factory)
    stale = await get_org_factory(async_session, factory.org_id, factory.id)
    assert stale.spec_metadata is not None
    assert "metric_view_overrides" not in stale.spec_metadata

    async with async_session_factory() as other:
        row = await get_org_factory(other, factory.org_id, factory.id)
        assert row.spec_metadata is not None
        row.spec_metadata = {
            **row.spec_metadata,
            "metric_view_overrides": {"cards": {"merged-prs": {"window": "24h"}}},
        }
        await other.commit()

    locked = await get_org_factory(
        async_session, factory.org_id, factory.id, lock="update"
    )

    assert locked is stale
    assert locked.spec_metadata is not None
    assert locked.spec_metadata["metric_view_overrides"] == {
        "cards": {"merged-prs": {"window": "24h"}}
    }


async def test_parallel_view_override_saves_on_sqlite_keep_every_card(
    mock_authenticated_user, tmp_path
):
    previous_sqlite_mode = using_sqlite()
    set_sqlite_mode(True)
    engine = _create_sqlite_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db").engine
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.dependency_overrides[authenticate_request] = lambda: mock_authenticated_user
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            factory = Factory(
                org_id=mock_authenticated_user.org_id,
                name="Race factory",
                spec_metadata={
                    "kind": "factory_spec",
                    "identifier": "race-factory",
                    "factory_plugin": {"source": "github:OpenHands/extensions"},
                    "inputs": {},
                    "manifest": {"name": "Race factory"},
                    "automations": [],
                    "metrics": {
                        "cards": [
                            {
                                "id": f"card-{index}",
                                "type": "metric",
                                "title": f"Card {index}",
                                "query": {
                                    "key": "merged_prs",
                                    "stream_name": "code-review",
                                    "operation": "sum",
                                },
                            }
                            for index in range(5)
                        ]
                    },
                },
                outcome_keys={"merged_prs": {"type": "number"}},
            )
            session.add(factory)
            await session.commit()
            factory_id = factory.id

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            responses = await asyncio.gather(
                *(
                    client.put(
                        f"/api/automation/v1/factories/{factory_id}"
                        f"/metrics/card-{index}/view-overrides",
                        json={"window": "24h"},
                    )
                    for index in range(5)
                )
            )

        assert [response.status_code for response in responses] == [200] * 5
        async with session_factory() as session:
            stored = await session.get(Factory, factory_id)
            assert stored is not None
            assert stored.spec_metadata is not None
            assert set(stored.spec_metadata["metric_view_overrides"]["cards"]) == {
                f"card-{index}" for index in range(5)
            }
    finally:
        app.dependency_overrides.pop(authenticate_request, None)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        set_sqlite_mode(previous_sqlite_mode)


def test_card_change_fingerprint_changes_with_window_label():
    until = factory_metrics.utcnow()

    def entry(label: str) -> factory_metrics.FactoryPageCardRead:
        return factory_metrics.FactoryPageCardRead(
            card_id="merged-prs",
            as_of=until,
            result=factory_metrics.ScalarMetricResult(
                value=3,
                count=3,
                window=factory_metrics.MetricWindow(
                    label=label, since=None, until=until
                ),
            ),
        )

    same = factory_metrics._card_change_fingerprint(entry("7d"))
    assert same == factory_metrics._card_change_fingerprint(
        entry("7d").model_copy(update={"as_of": until + timedelta(seconds=5)})
    )
    assert same != factory_metrics._card_change_fingerprint(entry("24h"))


@pytest.mark.parametrize("stored_in", ["default_view", "view_overrides"])
async def test_stored_unknown_window_label_is_a_card_error_not_a_500(
    async_client, async_session, metric_world, stored_in
):
    factory, *_ = metric_world
    metadata = copy.deepcopy(factory.spec_metadata)
    if stored_in == "default_view":
        metadata["metrics"]["cards"][0]["default_view"]["window"] = "1y"
    else:
        metadata["metric_view_overrides"] = {"cards": {"merged-prs": {"window": "1y"}}}
    factory.spec_metadata = metadata
    await async_session.commit()

    entry = await read_card(async_client, factory)

    assert entry["result"] is None
    assert entry["error"]["code"] == "metrics_declaration_invalid"
    assert "1y" in entry["error"]["message"]


async def test_factory_metric_view_overrides_reject_unknown_metric(
    async_client, metric_world
):
    factory, *_ = metric_world

    response = await async_client.put(
        f"/api/automation/v1/factories/{factory.id}"
        "/metrics/missing-card/view-overrides",
        json={"window": "24h"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Metric card 'missing-card' is not declared"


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
