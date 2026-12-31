"""Card options next to the layout API older clients use, and in metric reads."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from openhands.automation.config import clear_config_cache
from openhands.automation.factory import metrics as factory_metrics
from openhands.automation.models import (
    AutomationOutcomeValue,
    Factory,
    FactoryPage,
    FactoryPageCardOptions,
)
from openhands.automation.utils import utcnow


FACTORIES = "/api/automation/v1/factories"
TABLE_COLUMNS = [
    {"name": "worker", "title": "Worker", "type": "string"},
    {"name": "count", "title": "Count", "type": "integer"},
]
SPEC_METADATA = {
    "kind": "factory_spec",
    "identifier": "compat-factory",
    "factory_plugin": {"source": "github:OpenHands/extensions"},
    "inputs": {},
    "manifest": {"name": "Compat factory"},
    "automations": [],
    "metrics": {
        "cards": [
            {
                "id": "merged-prs",
                "type": "metric",
                "title": "Merged PRs",
                "query": {"key": "merged_prs", "operation": "sum"},
            },
            {
                "id": "queue-depth",
                "type": "metric",
                "title": "Queue",
                "query": {"key": "queue_depth", "operation": "last"},
            },
            {
                "id": "workers",
                "type": "table",
                "title": "Workers",
                "query": {"key": "workers"},
            },
        ]
    },
}
OUTCOME_KEYS = {
    "merged_prs": {"type": "number"},
    "queue_depth": {"type": "number", "kind": "level"},
    "workers": {"type": "json", "shape": "table.v1", "columns": TABLE_COLUMNS},
}
TWO_PLACEMENTS = [
    {"card_id": "merged-prs", "placement_id": "today", "view": {"size": "small"}},
    {"card_id": "merged-prs", "placement_id": "week", "view": {"size": "large"}},
]


@pytest.fixture
async def async_engine(dual_db_production_engine):
    return dual_db_production_engine


@pytest.fixture
async def factory(async_session, mock_authenticated_user) -> Factory:
    row = Factory(
        org_id=mock_authenticated_user.org_id,
        name="F",
        outcome_keys=OUTCOME_KEYS,
        spec_metadata=SPEC_METADATA,
    )
    async_session.add(row)
    await async_session.commit()
    return row


def _page(factory: Factory) -> str:
    return f"{FACTORIES}/{factory.id}/pages/default"


async def _put(client, session, factory, cards, version):
    saved = await client.put(_page(factory), json={"cards": cards, "version": version})
    assert saved.status_code == 200, saved.text
    await session.commit()
    return saved.json()


async def _patch(client, session, factory, placement, options):
    saved = await client.patch(
        f"{_page(factory)}/card-options/{placement}", json={"options": options}
    )
    assert saved.status_code == 200, saved.text
    await session.commit()
    return saved.json()


async def _stored(session, factory) -> tuple[list | None, dict[str, dict]]:
    factory_id = factory.id
    session.expire_all()
    # Expiring would make the next `factory.id` a lazy load outside the loop.
    await session.refresh(factory)
    page = await session.get(
        FactoryPage, (factory_id, "default"), populate_existing=True
    )
    rows = await session.scalars(
        select(FactoryPageCardOptions).where(
            FactoryPageCardOptions.factory_id == factory_id
        )
    )
    return (
        None if page is None else page.cards,
        {row.placement_id: row.options for row in rows},
    )


# --- PUT pages/default still takes options, from older clients ---


async def test_options_sent_in_the_layout_are_saved_as_options(
    async_client, async_session, factory
):
    saved = await _put(
        async_client,
        async_session,
        factory,
        [
            {
                "card_id": "merged-prs",
                "view": {"size": "large", "title": "  Merged ", "window": "7d"},
            },
            {"card_id": "platform:runs", "view": {"footer": "as_of"}},
        ],
        0,
    )

    assert await _stored(async_session, factory) == (
        [
            {"card_id": "merged-prs", "view": {"size": "large"}},
            {"card_id": "platform:runs", "view": {}},
        ],
        {
            "merged-prs": {"title": "Merged", "window": "7d"},
            "platform:runs": {"footer": "as_of"},
        },
    )
    # What the client sent is what it reads back.
    assert saved["cards"] == [
        {
            "card_id": "merged-prs",
            "view": {"size": "large", "title": "Merged", "window": "7d"},
        },
        {"card_id": "platform:runs", "view": {"footer": "as_of"}},
    ]


async def test_a_layout_save_that_leaves_an_option_out_keeps_it(
    async_client, async_session, factory
):
    # Canvas before factoryPageCardDisplay sends only the size.
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client, async_session, factory, "week", {"title": "Week", "window": "7d"}
    )

    reordered = [TWO_PLACEMENTS[1], TWO_PLACEMENTS[0]]
    saved = await _put(async_client, async_session, factory, reordered, 1)

    assert (await _stored(async_session, factory))[1] == {
        "week": {"title": "Week", "window": "7d"}
    }
    assert saved["cards"][0] == {
        "card_id": "merged-prs",
        "placement_id": "week",
        "view": {"size": "large", "title": "Week", "window": "7d"},
    }


async def test_a_layout_save_changes_only_the_options_it_sends(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client, async_session, factory, "week", {"title": "Week", "window": "7d"}
    )

    renamed = {**TWO_PLACEMENTS[1], "view": {"size": "large", "title": "Last week"}}
    await _put(async_client, async_session, factory, [TWO_PLACEMENTS[0], renamed], 1)

    assert (await _stored(async_session, factory))[1] == {
        "week": {"title": "Last week", "window": "7d"}
    }


async def test_a_layout_save_clears_an_option_it_sends_as_null(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client, async_session, factory, "week", {"title": "Week", "window": "7d"}
    )

    cleared = {**TWO_PLACEMENTS[1], "view": {"size": "large", "title": None}}
    await _put(async_client, async_session, factory, [TWO_PLACEMENTS[0], cleared], 1)
    assert (await _stored(async_session, factory))[1] == {"week": {"window": "7d"}}

    cleared = {**TWO_PLACEMENTS[1], "view": {"window": None}}
    await _put(async_client, async_session, factory, [TWO_PLACEMENTS[0], cleared], 2)
    assert (await _stored(async_session, factory))[1] == {}


async def test_what_a_1_58_client_reads_and_saves_back_keeps_the_options(
    async_client, async_session, factory
):
    # Canvas 1.58.0 reads the page, changes the order and saves `size`, `title`
    # and `footer` of each placement as it read them.
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client,
        async_session,
        factory,
        "today",
        {"title": "Today", "footer": "count", "window": "24h"},
    )

    page = (await async_client.get(_page(factory))).json()
    back = [
        {
            "card_id": placement["card_id"],
            "placement_id": placement["placement_id"],
            "view": {
                name: placement["view"][name]
                for name in ("size", "title", "footer")
                if name in placement["view"]
            },
        }
        for placement in reversed(page["cards"])
    ]
    await _put(async_client, async_session, factory, back, page["version"])

    assert (await _stored(async_session, factory))[1] == {
        "today": {"title": "Today", "footer": "count", "window": "24h"}
    }


async def test_options_in_a_layout_save_are_checked_against_the_key(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    refused = await async_client.put(
        _page(factory),
        json={
            "cards": [{"card_id": "queue-depth", "view": {"headline": "rate"}}],
            "version": 1,
        },
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["type"] == "view_not_supported"
    await async_session.commit()
    assert await _stored(async_session, factory) == (
        [
            {
                "card_id": "merged-prs",
                "placement_id": "today",
                "view": {"size": "small"},
            },
            {
                "card_id": "merged-prs",
                "placement_id": "week",
                "view": {"size": "large"},
            },
        ],
        {},
    )


async def test_a_stale_layout_save_writes_no_option(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    stale = await async_client.put(
        _page(factory),
        json={
            "cards": [{**TWO_PLACEMENTS[0], "view": {"title": "Stale"}}],
            "version": 0,
        },
    )

    assert stale.status_code == 409
    await async_session.commit()
    assert (await _stored(async_session, factory))[1] == {}


async def test_a_layout_save_that_moves_a_placement_id_to_another_card_starts_fresh(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client, async_session, factory, "week", {"title": "Week", "window": "7d"}
    )

    moved = {
        "card_id": "queue-depth",
        "placement_id": "week",
        "view": {"chart": "none"},
    }
    await _put(async_client, async_session, factory, [moved], 1)

    stored = await async_session.scalar(
        select(FactoryPageCardOptions).where(
            FactoryPageCardOptions.placement_id == "week"
        )
    )
    assert stored is not None
    assert (stored.card_id, stored.options) == ("queue-depth", {"chart": "none"})


# --- GET pages/default shows the options, for older clients ---


async def test_reading_the_layout_shows_each_placements_options(
    async_client, async_session, factory
):
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client,
        async_session,
        factory,
        "today",
        {"title": "Today", "window": "24h"},
    )
    await _patch(async_client, async_session, factory, "week", {"footer": "total"})

    page = (await async_client.get(_page(factory))).json()

    assert page["version"] == 1
    assert page["cards"] == [
        {
            "card_id": "merged-prs",
            "placement_id": "today",
            "view": {"size": "small", "title": "Today", "window": "24h"},
        },
        {
            "card_id": "merged-prs",
            "placement_id": "week",
            "view": {"size": "large", "footer": "total"},
        },
    ]


async def test_a_page_nobody_arranged_shows_the_default_layout_once_it_has_options(
    async_client, async_session, factory
):
    page = (await async_client.get(_page(factory))).json()
    assert page == {"id": "default", "name": "Default", "cards": None, "version": 0}

    await _patch(async_client, async_session, factory, "queue-depth", {"title": "Q"})

    # Older clients read options only from saved placements: the page lists the
    # default layout Canvas draws, without storing it.
    page = (await async_client.get(_page(factory))).json()
    assert page == {
        "id": "default",
        "name": "Default",
        "cards": [
            {"card_id": "merged-prs", "view": {}},
            {"card_id": "queue-depth", "view": {"title": "Q"}},
            {"card_id": "workers", "view": {}},
        ],
        "version": 0,
    }
    assert (await _stored(async_session, factory))[0] is None

    # A 1.58.0 save of that page, from version 0, keeps the option.
    await _put(async_client, async_session, factory, page["cards"], 0)
    assert (await _stored(async_session, factory))[1] == {"queue-depth": {"title": "Q"}}


async def test_a_platform_card_on_a_page_with_no_declared_cards(
    async_client, async_session, mock_authenticated_user
):
    bare = Factory(org_id=mock_authenticated_user.org_id, name="Bare", outcome_keys={})
    async_session.add(bare)
    await async_session.commit()

    await _patch(async_client, async_session, bare, "platform:failed", {"title": "F"})

    page = (await async_client.get(_page(bare))).json()
    assert [p["card_id"] for p in page["cards"]] == [
        "platform:runs",
        "platform:completed",
        "platform:failed",
        "platform:success-rate",
        "platform:runs-per-day",
    ]
    assert page["cards"][2]["view"] == {"title": "F"}


# --- Reads use the saved options ---


async def _fact(session, factory, user, value: int, ago: timedelta) -> None:
    session.add(
        AutomationOutcomeValue(
            org_id=user.org_id,
            factory_id=factory.id,
            key="merged_prs",
            value_type="number",
            numeric_value=value,
            effective_at=utcnow() - ago,
        )
    )
    await session.commit()


async def test_two_placements_of_one_card_read_their_own_saved_windows(
    async_client, async_session, factory, mock_authenticated_user
):
    await _fact(async_session, factory, mock_authenticated_user, 5, timedelta(days=3))
    await _fact(async_session, factory, mock_authenticated_user, 2, timedelta(hours=1))
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(async_client, async_session, factory, "today", {"window": "24h"})
    await _patch(async_client, async_session, factory, "week", {"window": "7d"})

    read = await async_client.post(
        f"{_page(factory)}/reads",
        json={
            "window": "30d",
            "cards": [
                {"card_id": "merged-prs", "placement_id": "today"},
                {"card_id": "merged-prs", "placement_id": "week"},
            ],
        },
    )

    assert read.status_code == 200, read.text
    entries = read.json()["cards"]
    assert [
        (e["placement_id"], e["result"]["window"]["label"], e["result"]["value"])
        for e in entries
    ] == [("today", "24h", 2), ("week", "7d", 7)]

    # An unsaved preview still wins over the saved option.
    preview = await async_client.post(
        f"{_page(factory)}/reads",
        json={
            "window": "30d",
            "cards": [
                {
                    "card_id": "merged-prs",
                    "placement_id": "week",
                    "view": {"window": "24h"},
                }
            ],
        },
    )
    [entry] = preview.json()["cards"]
    assert (entry["result"]["window"]["label"], entry["result"]["value"]) == ("24h", 2)


async def test_saved_options_are_layered_over_a_legacy_layout_view(
    async_client, async_session, factory, mock_authenticated_user
):
    # A layout still carrying a 2.2.0 view (written around this release).
    await _fact(async_session, factory, mock_authenticated_user, 5, timedelta(days=3))
    async_session.add(
        FactoryPage(
            factory_id=factory.id,
            page_id="default",
            version=1,
            cards=[
                {
                    "card_id": "merged-prs",
                    "view": {"window": "24h", "group_by": "day"},
                }
            ],
        )
    )
    await async_session.commit()
    await _patch(async_client, async_session, factory, "merged-prs", {"window": "7d"})

    read = await async_client.post(
        f"{_page(factory)}/reads",
        json={"window": "30d", "cards": [{"card_id": "merged-prs"}]},
    )

    [entry] = read.json()["cards"]
    assert entry["result"]["window"]["label"] == "7d"
    # The layout's group_by is kept under the option's window.
    assert entry["result"]["type"] == "time_series"
    assert entry["result"]["group_by"] == "day"


async def test_saved_options_the_key_no_longer_takes_are_skipped(
    async_client, async_session, factory, mock_authenticated_user
):
    await _fact(async_session, factory, mock_authenticated_user, 5, timedelta(days=3))
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(
        async_client,
        async_session,
        factory,
        "week",
        {"window": "7d", "group_by": "hour"},
    )
    factory.outcome_keys = {
        **OUTCOME_KEYS,
        "merged_prs": {"type": "number", "reporting": "periods", "grain": "day"},
    }
    await async_session.commit()

    read = await async_client.post(
        f"{_page(factory)}/reads",
        json={
            "window": "30d",
            "cards": [{"card_id": "merged-prs", "placement_id": "week"}],
        },
    )

    [entry] = read.json()["cards"]
    assert entry.get("error") is None
    assert entry["result"]["window"]["label"] == "30d"


async def test_a_table_placement_takes_its_saved_max_rows(
    async_client, async_session, factory, mock_authenticated_user
):
    async_session.add(
        AutomationOutcomeValue(
            org_id=mock_authenticated_user.org_id,
            factory_id=factory.id,
            key="workers",
            value_type="json",
            json_value={"rows": [["a", 1], ["b", 2], ["c", 3]]},
            effective_at=utcnow() - timedelta(minutes=1),
        )
    )
    await async_session.commit()
    cards = [
        {"card_id": "workers", "placement_id": "top", "view": {}},
        {"card_id": "workers", "placement_id": "all", "view": {}},
    ]
    await _put(async_client, async_session, factory, cards, 0)
    await _patch(async_client, async_session, factory, "top", {"max_rows": 1})

    read = await async_client.post(
        f"{_page(factory)}/reads",
        json={
            "window": "7d",
            "cards": [
                {"card_id": "workers", "placement_id": p} for p in ("top", "all")
            ],
        },
    )

    assert [len(e["result"]["rows"]) for e in read.json()["cards"]] == [1, 3]


async def test_the_stream_picks_up_a_changed_option_on_its_next_pass(
    async_client,
    async_session,
    async_session_factory,
    factory,
    mock_authenticated_user,
    monkeypatch,
):
    await _fact(async_session, factory, mock_authenticated_user, 5, timedelta(days=3))
    await _fact(async_session, factory, mock_authenticated_user, 2, timedelta(hours=1))
    await _put(async_client, async_session, factory, TWO_PLACEMENTS, 0)
    await _patch(async_client, async_session, factory, "today", {"window": "24h"})
    await _patch(async_client, async_session, factory, "week", {"window": "7d"})
    monkeypatch.setenv("AUTOMATION_METRIC_CARD_STREAM_POLL_SECONDS", "0.05")
    clear_config_cache()
    body = factory_metrics.FactoryPageReadsRequest.model_validate(
        {
            "window": "30d",
            "cards": [
                {"card_id": "merged-prs", "placement_id": "today"},
                {"card_id": "merged-prs", "placement_id": "week"},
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

    def read(event: str) -> tuple[str, str, float | int | None]:
        entry = json.loads(event.split("data: ", 1)[1])
        result = entry["result"]
        return entry["placement_id"], result["window"]["label"], result["value"]

    try:
        initial = [
            read(await asyncio.wait_for(stream.__anext__(), timeout=5))
            for _ in range(2)
        ]
        assert initial == [("today", "24h", 2), ("week", "7d", 7)]

        await _patch(async_client, async_session, factory, "today", {"window": "all"})

        changed = read(await asyncio.wait_for(stream.__anext__(), timeout=5))
        assert changed == ("today", "all", 7)
    finally:
        await stream.aclose()
        clear_config_cache()


async def test_options_of_another_factory_are_not_read(
    async_client, async_session, factory, mock_authenticated_user
):
    other = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Other",
        outcome_keys=OUTCOME_KEYS,
        spec_metadata=SPEC_METADATA,
    )
    async_session.add(other)
    await async_session.commit()
    await _patch(async_client, async_session, other, "merged-prs", {"window": "24h"})
    await _fact(async_session, factory, mock_authenticated_user, 5, timedelta(days=3))

    read = await async_client.post(
        f"{_page(factory)}/reads",
        json={"window": "7d", "cards": [{"card_id": "merged-prs"}]},
    )

    [entry] = read.json()["cards"]
    assert entry["result"]["window"]["label"] == "7d"
