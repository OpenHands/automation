"""Factory metric card JSON and SSE reads."""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openhands.automation.config import clear_config_cache
from openhands.automation.db import set_sqlite_mode, using_sqlite
from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.models import (
    AutomationRun,
    AutomationRunStatus,
    Base,
    Factory,
    FactoryPage,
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
    declare_default_view(factory, "merged-prs", rate_of="last")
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
