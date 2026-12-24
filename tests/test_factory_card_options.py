"""Per-placement card options: sparse, and kept in step with the layout."""

import asyncio
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.app import app
from openhands.automation.auth import authenticate_request, create_http_client
from openhands.automation.factory.card_options import (
    lock_page_writes,
    sweep_removed_cards,
)
from openhands.automation.models import Factory, FactoryPageCardOptions


TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
FACTORIES = "/api/automation/v1/factories"


def _card(card_id: str, key: str, **extra) -> dict:
    return {
        "id": card_id,
        "type": "metric",
        "title": card_id,
        "query": {"key": key, "stream_name": "code-review", "operation": "sum"},
        **extra,
    }


SPEC_METADATA = {
    "kind": "factory_spec",
    "identifier": "options-factory",
    "factory_plugin": {"source": "github:OpenHands/extensions"},
    "inputs": {},
    "manifest": {"name": "Options factory"},
    "automations": [],
    "metrics": {
        "cards": [
            _card("merged-prs", "merged_prs"),
            _card("reviewed-prs", "reviewed_prs"),
            _card("queue-depth", "queue_depth"),
        ]
    },
}
OUTCOME_KEYS = {
    "merged_prs": {"type": "number"},
    "reviewed_prs": {"type": "number"},
    "queue_depth": {"type": "number", "kind": "level"},
}


@pytest.fixture
async def async_engine(dual_db_production_engine):
    return dual_db_production_engine


async def _factory(session, **extra) -> Factory:
    factory = Factory(
        org_id=TEST_ORG_ID,
        name="F",
        outcome_keys=OUTCOME_KEYS,
        spec_metadata=SPEC_METADATA,
        **extra,
    )
    session.add(factory)
    await session.commit()
    return factory


def _urls(factory: Factory) -> tuple[str, str]:
    base = f"{FACTORIES}/{factory.id}/pages/default"
    return base, f"{base}/card-options"


async def _put_layout(client, page: str, cards: list[dict], version: int) -> None:
    saved = await client.put(page, json={"cards": cards, "version": version})
    assert saved.status_code == 200, saved.text


async def _rows(session) -> dict[str, dict]:
    session.expire_all()
    rows = await session.scalars(select(FactoryPageCardOptions))
    return {row.placement_id: row.options for row in rows}


async def _listed(client, options: str) -> dict[str, dict]:
    listed = await client.get(options)
    assert listed.status_code == 200, listed.text
    return {item["placement_id"]: item["options"] for item in listed.json()["options"]}


TWO_PLACEMENTS = [
    {"card_id": "merged-prs", "placement_id": "total", "view": {}},
    {"card_id": "merged-prs", "placement_id": "bars", "view": {}},
]


async def test_two_placements_of_one_card_keep_their_own_options(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    total = await async_client.patch(
        f"{options}/total", json={"options": {"window": "7d", "headline": "last"}}
    )
    bars = await async_client.patch(
        f"{options}/bars", json={"options": {"window": "30d", "group_by": "day"}}
    )

    assert total.status_code == bars.status_code == 200, (total.text, bars.text)
    assert total.json() == {
        "placement_id": "total",
        "card_id": "merged-prs",
        "options": {"window": "7d", "headline": "last"},
    }
    assert await _listed(async_client, options) == {
        "total": {"window": "7d", "headline": "last"},
        "bars": {"window": "30d", "group_by": "day"},
    }


async def test_nothing_is_stored_until_someone_changes_something(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    assert await _listed(async_client, options) == {}
    assert await _rows(async_session) == {}

    noop = await async_client.patch(f"{options}/total", json={"options": {}})
    assert noop.status_code == 200 and noop.json()["options"] == {}
    assert await _rows(async_session) == {}


async def test_a_patch_changes_only_the_fields_it_names(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(
        f"{options}/total", json={"options": {"window": "7d", "headline": "last"}}
    )

    patched = await async_client.patch(
        f"{options}/total", json={"options": {"window": "30d"}}
    )

    assert patched.json()["options"] == {"window": "30d", "headline": "last"}


async def test_a_null_field_goes_back_to_the_declaration_and_the_last_one_drops_the_row(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(
        f"{options}/total", json={"options": {"window": "7d", "headline": "last"}}
    )

    cleared = await async_client.patch(
        f"{options}/total", json={"options": {"window": None}}
    )
    assert cleared.json()["options"] == {"headline": "last"}
    assert await _rows(async_session) == {"total": {"headline": "last"}}

    emptied = await async_client.patch(
        f"{options}/total", json={"options": {"headline": None}}
    )
    assert emptied.json()["options"] == {}
    assert await _rows(async_session) == {}


async def test_title_and_footer_are_options(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    total = await async_client.patch(
        f"{options}/total",
        json={"options": {"title": "  Merged this week  ", "footer": "as_of"}},
    )
    bars = await async_client.patch(
        f"{options}/bars", json={"options": {"title": "x" * 80, "window": "7d"}}
    )

    assert total.status_code == bars.status_code == 200, (total.text, bars.text)
    assert total.json()["options"] == {"title": "Merged this week", "footer": "as_of"}
    assert await _rows(async_session) == {
        "total": {"title": "Merged this week", "footer": "as_of"},
        "bars": {"title": "x" * 80, "window": "7d"},
    }
    assert await _listed(async_client, options) == await _rows(async_session)


@pytest.mark.parametrize("footer", ["count", "total", "as_of", "none"])
async def test_each_footer_value_is_accepted(async_client, async_session, footer):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    saved = await async_client.patch(
        f"{options}/total", json={"options": {"footer": footer}}
    )

    assert saved.status_code == 200, saved.text
    assert await _rows(async_session) == {"total": {"footer": footer}}


async def test_a_null_title_or_footer_is_cleared_and_leaves_the_rest(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(
        f"{options}/total",
        json={"options": {"title": "Merged", "footer": "count", "window": "7d"}},
    )

    no_title = await async_client.patch(
        f"{options}/total", json={"options": {"title": None}}
    )
    assert no_title.json()["options"] == {"footer": "count", "window": "7d"}

    no_footer = await async_client.patch(
        f"{options}/total", json={"options": {"footer": None, "window": None}}
    )
    assert no_footer.status_code == 200, no_footer.text
    assert no_footer.json()["options"] == {}
    assert await _rows(async_session) == {}


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"title": ""}, id="empty title"),
        pytest.param({"title": "   "}, id="blank title"),
        pytest.param({"title": "x" * 81}, id="title over 80 characters"),
        pytest.param({"title": 7}, id="title not a string"),
        pytest.param({"footer": "sum"}, id="unknown footer"),
        pytest.param({"title": "Merged", "size": "large"}, id="title with a size"),
    ],
)
async def test_invalid_title_or_footer_is_422_and_keeps_what_was_saved(
    async_client, async_session, value
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(
        f"{options}/total", json={"options": {"title": "Merged", "footer": "count"}}
    )

    refused = await async_client.patch(f"{options}/total", json={"options": value})

    assert refused.status_code == 422, refused.text
    assert await _rows(async_session) == {
        "total": {"title": "Merged", "footer": "count"}
    }


async def test_a_title_does_not_let_an_option_the_key_cannot_take_through(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "queue-depth"}], 0)

    refused = await async_client.patch(
        f"{options}/queue-depth",
        json={"options": {"title": "Queue", "headline": "rate"}},
    )
    titled = await async_client.patch(
        f"{options}/queue-depth", json={"options": {"title": "Queue"}}
    )

    assert refused.status_code == 422
    assert refused.json()["detail"][0]["type"] == "view_not_supported"
    assert titled.status_code == 200, titled.text
    assert await _rows(async_session) == {"queue-depth": {"title": "Queue"}}


@pytest.mark.parametrize(
    ("options", "refused"),
    [
        pytest.param({"chart": "bars"}, True, id="bars-without-group-by"),
        pytest.param({"headline": "last_full_bucket"}, True, id="headline-no-group-by"),
        pytest.param(
            {"chart": "bars", "headline": "last_full_bucket", "group_by": "day"},
            False,
            id="with-group-by",
        ),
    ],
)
async def test_an_option_that_needs_buckets_needs_a_group_by(
    async_client, async_session, options, refused
):
    page, url = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "merged-prs"}], 0)

    response = await async_client.patch(f"{url}/merged-prs", json={"options": options})

    assert response.status_code == (422 if refused else 200), response.text
    if refused:
        assert response.json()["detail"][0]["type"] == "view_not_supported"


async def test_a_platform_card_can_have_a_title_and_footer(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "platform:runs"}], 0)

    saved = await async_client.patch(
        f"{options}/platform:runs",
        json={"options": {"title": "Runs", "footer": "none"}},
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["options"] == {"title": "Runs", "footer": "none"}


async def test_reset_removes_one_placement_and_leaves_the_other(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    for placement, window in (("total", "7d"), ("bars", "30d")):
        await async_client.patch(
            f"{options}/{placement}", json={"options": {"window": window}}
        )

    assert (await async_client.delete(f"{options}/total")).status_code == 204
    assert (await async_client.delete(f"{options}/total")).status_code == 204

    assert await _listed(async_client, options) == {"bars": {"window": "30d"}}


async def test_a_placement_saved_without_an_id_is_known_by_its_card_id(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(
        async_client, page, [{"card_id": "merged-prs", "view": {"size": "large"}}], 0
    )

    saved = await async_client.patch(
        f"{options}/merged-prs", json={"options": {"window": "24h"}}
    )

    assert saved.status_code == 200, saved.text
    assert await _listed(async_client, options) == {"merged-prs": {"window": "24h"}}


async def test_a_page_nobody_arranged_takes_options_by_card_id(
    async_client, async_session
):
    _page, options = _urls(await _factory(async_session))

    saved = await async_client.patch(
        f"{options}/reviewed-prs", json={"options": {"chart": "none"}}
    )

    assert saved.status_code == 200, saved.text


MADE_UP_PLACEMENTS = ["platform:runs-2", "platform:nope"]


async def _unarranged(client, session, how: str) -> tuple[str, str, Factory]:
    factory = await _factory(session)
    page, options = _urls(factory)
    if how == "reset":
        await _put_layout(client, page, [], 0)
        await _put_layout_null(client, page, 1)
    return page, options, factory


@pytest.mark.parametrize("how", ["no_row", "reset"])
@pytest.mark.parametrize("placement", MADE_UP_PLACEMENTS)
async def test_a_page_nobody_arranged_refuses_an_id_that_is_not_a_card(
    async_client, async_session, how, placement
):
    _page, options, _factory_row = await _unarranged(async_client, async_session, how)

    refused = await async_client.patch(
        f"{options}/{placement}", json={"options": {"window": "7d"}}
    )

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == "That placement is not on the page"
    assert await _rows(async_session) == {}


@pytest.mark.parametrize("how", ["no_row", "reset"])
@pytest.mark.parametrize(
    "placement", ["platform:runs", "platform:runs-per-day", "merged-prs"]
)
async def test_a_page_nobody_arranged_takes_a_platform_or_declared_card(
    async_client, async_session, how, placement
):
    _page, options, _factory_row = await _unarranged(async_client, async_session, how)

    saved = await async_client.patch(
        f"{options}/{placement}", json={"options": {"title": "T"}}
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["card_id"] == placement
    assert await _rows(async_session) == {placement: {"title": "T"}}


async def test_an_arranged_page_still_takes_any_placement_id_it_names(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(
        async_client,
        page,
        [{"card_id": "platform:runs", "placement_id": "platform:runs-2"}],
        0,
    )

    saved = await async_client.patch(
        f"{options}/platform:runs-2", json={"options": {"window": "7d"}}
    )
    refused = await async_client.patch(
        f"{options}/platform:nope", json={"options": {"window": "7d"}}
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["card_id"] == "platform:runs"
    assert refused.status_code == 404, refused.text
    assert await _rows(async_session) == {"platform:runs-2": {"window": "7d"}}


async def _store_made_up_rows(session, factory: Factory) -> None:
    for placement in MADE_UP_PLACEMENTS:
        session.add(
            FactoryPageCardOptions(
                factory_id=factory.id,
                page_id="default",
                placement_id=placement,
                card_id=placement,
                options={"window": "7d"},
            )
        )
    await session.commit()


async def test_a_made_up_row_already_stored_is_not_on_the_page(
    async_client, async_session
):
    factory = await _factory(async_session)
    page, options = _urls(factory)
    await _store_made_up_rows(async_session, factory)

    assert (await async_client.get(page)).json()["cards"] is None
    assert await _listed(async_client, options) == {}

    await async_client.patch(
        f"{options}/platform:runs", json={"options": {"window": "30d"}}
    )

    cards = (await async_client.get(page)).json()["cards"]
    assert [card["card_id"] for card in cards] == [
        "merged-prs",
        "reviewed-prs",
        "queue-depth",
        "platform:runs",
    ]
    assert await _listed(async_client, options) == {"platform:runs": {"window": "30d"}}


async def test_a_made_up_row_can_be_reset_and_goes_when_the_page_is_reset(
    async_client, async_session
):
    factory = await _factory(async_session)
    page, options = _urls(factory)
    await _store_made_up_rows(async_session, factory)

    reset = await async_client.delete(f"{options}/platform:runs-2")
    assert reset.status_code == 204
    assert set(await _rows(async_session)) == {"platform:nope"}

    await _put_layout_null(async_client, page, 0)
    assert await _rows(async_session) == {}


async def test_a_platform_card_can_have_options(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "platform:runs"}], 0)

    saved = await async_client.patch(
        f"{options}/platform:runs", json={"options": {"window": "7d"}}
    )

    assert saved.status_code == 200, saved.text


async def test_a_placement_not_on_the_page_is_404(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    for placement in ("missing", "merged-prs"):
        refused = await async_client.patch(
            f"{options}/{placement}", json={"options": {"window": "7d"}}
        )
        assert refused.status_code == 404, refused.text
    assert await _rows(async_session) == {}


async def test_a_card_the_factory_does_not_declare_is_404(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "gone-card"}], 0)

    refused = await async_client.patch(
        f"{options}/gone-card", json={"options": {"window": "7d"}}
    )

    assert refused.status_code == 404, refused.text


async def test_a_layout_save_stores_no_options_for_a_card_the_factory_does_not_declare(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    cards = [
        {"card_id": "gone-card", "placement_id": "g", "view": {"title": "Gone"}},
        {"card_id": "merged-prs", "placement_id": "m", "view": {"title": "Merged"}},
        {"card_id": "platform:runs", "placement_id": "r", "view": {"title": "Runs"}},
    ]

    await _put_layout(async_client, page, cards, 0)

    assert await _rows(async_session) == {
        "m": {"title": "Merged"},
        "r": {"title": "Runs"},
    }
    assert [
        c["placement_id"] for c in (await async_client.get(page)).json()["cards"]
    ] == [
        "g",
        "m",
        "r",
    ]
    assert await _listed(async_client, options) == {
        "m": {"title": "Merged"},
        "r": {"title": "Runs"},
    }


async def test_unknown_factory_is_404(async_client):
    options = f"{FACTORIES}/{uuid.uuid4()}/pages/default/card-options"
    assert (await async_client.get(options)).status_code == 404
    assert (
        await async_client.patch(f"{options}/a", json={"options": {}})
    ).status_code == 404
    assert (await async_client.delete(f"{options}/a")).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"options": {"size": "large"}}, id="size belongs to the layout"),
        pytest.param({"options": {"window": "1y"}}, id="unknown window"),
        pytest.param({"options": {"colour": "red"}}, id="unknown field"),
        pytest.param({"options": {}, "version": 1}, id="unknown top-level field"),
        pytest.param({}, id="no options"),
    ],
)
async def test_invalid_options_are_422(async_client, async_session, body):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)

    refused = await async_client.patch(f"{options}/total", json=body)

    assert refused.status_code == 422, refused.text
    assert await _rows(async_session) == {}


async def test_options_its_outcome_key_cannot_take_are_422(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(
        async_client,
        page,
        [
            {"card_id": "merged-prs"},
            {"card_id": "queue-depth"},
        ],
        0,
    )

    level_rate = await async_client.patch(
        f"{options}/queue-depth", json={"options": {"headline": "rate"}}
    )
    flow_last = await async_client.patch(
        f"{options}/merged-prs", json={"options": {"rate_of": "last"}}
    )

    assert level_rate.status_code == flow_last.status_code == 422
    assert level_rate.json()["detail"][0]["type"] == "view_not_supported"
    assert "does not apply" in flow_last.json()["detail"][0]["msg"]
    assert await _rows(async_session) == {}


async def test_the_merged_options_are_what_is_checked(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, [{"card_id": "queue-depth"}], 0)
    await async_client.patch(
        f"{options}/queue-depth", json={"options": {"headline": "last"}}
    )

    # Setting `rate` is refused, and clearing it in the same call changes nothing.
    refused = await async_client.patch(
        f"{options}/queue-depth", json={"options": {"headline": "rate"}}
    )
    assert refused.status_code == 422
    assert await _rows(async_session) == {"queue-depth": {"headline": "last"}}


async def test_who_may_read_and_write(readonly_client, async_session):
    page, options = _urls(await _factory(async_session))
    for placement in ("total", "bars"):
        async_session.add(
            FactoryPageCardOptions(
                factory_id=uuid.UUID(page.split("/")[-3]),
                page_id="default",
                placement_id=placement,
                card_id="merged-prs",
                options={"window": "7d"},
            )
        )
    await async_session.commit()

    assert (await readonly_client.get(options)).status_code == 200
    assert (
        await readonly_client.patch(f"{options}/total", json={"options": {}})
    ).status_code == 403
    assert (await readonly_client.delete(f"{options}/total")).status_code == 403


async def test_another_orgs_factory_is_404(async_client, async_session):
    other = Factory(org_id=uuid.uuid4(), name="Other")
    async_session.add(other)
    await async_session.commit()
    options = f"{FACTORIES}/{other.id}/pages/default/card-options"

    assert (await async_client.get(options)).status_code == 404
    assert (
        await async_client.patch(f"{options}/a", json={"options": {}})
    ).status_code == 404


# --- A layout save and a spec update keep the options in step ---


async def test_removing_a_placement_from_the_layout_deletes_its_options(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    for placement, window in (("total", "7d"), ("bars", "30d")):
        await async_client.patch(
            f"{options}/{placement}", json={"options": {"window": window}}
        )

    await _put_layout(async_client, page, TWO_PLACEMENTS[:1], 1)

    assert await _rows(async_session) == {"total": {"window": "7d"}}
    # Placing it again starts from the declaration, not from the old options.
    await _put_layout(async_client, page, TWO_PLACEMENTS, 2)
    assert await _listed(async_client, options) == {"total": {"window": "7d"}}


async def test_reordering_or_resizing_keeps_the_options(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(f"{options}/bars", json={"options": {"window": "30d"}})

    resized = [
        {**TWO_PLACEMENTS[1], "view": {"size": "large"}},
        TWO_PLACEMENTS[0],
    ]
    await _put_layout(async_client, page, resized, 1)

    assert await _rows(async_session) == {"bars": {"window": "30d"}}


async def test_a_placement_id_reused_for_another_card_loses_its_options(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(f"{options}/bars", json={"options": {"window": "30d"}})

    await _put_layout(
        async_client, page, [{"card_id": "reviewed-prs", "placement_id": "bars"}], 1
    )

    assert await _rows(async_session) == {}


async def test_resetting_the_layout_to_the_default_deletes_options_of_named_placements(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    await _put_layout(
        async_client,
        page,
        [*TWO_PLACEMENTS, {"card_id": "reviewed-prs"}],
        0,
    )
    for placement in ("total", "reviewed-prs"):
        await async_client.patch(
            f"{options}/{placement}", json={"options": {"window": "7d"}}
        )

    await _put_layout_null(async_client, page, 1)

    # The default layout knows placements by card id: "total" is gone,
    # "reviewed-prs" is the same placement as before.
    assert await _rows(async_session) == {"reviewed-prs": {"window": "7d"}}


async def _put_layout_null(client, page: str, version: int) -> None:
    saved = await client.put(page, json={"cards": None, "version": version})
    assert saved.status_code == 200, saved.text


async def test_a_refused_layout_save_leaves_the_options(async_client, async_session):
    page, options = _urls(await _factory(async_session))
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    await async_client.patch(f"{options}/bars", json={"options": {"window": "30d"}})

    stale = await async_client.put(page, json={"cards": [], "version": 0})

    assert stale.status_code == 409
    assert await _rows(async_session) == {"bars": {"window": "30d"}}


async def test_options_of_a_placement_no_longer_on_the_layout_are_not_listed(
    async_client, async_session
):
    factory = await _factory(async_session)
    page, options = _urls(factory)
    await _put_layout(async_client, page, TWO_PLACEMENTS, 0)
    async_session.add(
        FactoryPageCardOptions(
            factory_id=factory.id,
            page_id="default",
            placement_id="orphan",
            card_id="merged-prs",
            options={"window": "7d"},
        )
    )
    await async_session.commit()

    assert await _listed(async_client, options) == {}


async def test_deleting_the_factory_deletes_its_options(async_client, async_session):
    factory = Factory(org_id=TEST_ORG_ID, name="Plain")
    async_session.add(factory)
    await async_session.commit()
    async_session.add(
        FactoryPageCardOptions(
            factory_id=factory.id,
            page_id="default",
            placement_id="merged-prs",
            card_id="merged-prs",
            options={"window": "7d"},
        )
    )
    await async_session.commit()

    assert (await async_client.delete(f"{FACTORIES}/{factory.id}")).status_code == 204

    count = await async_session.scalar(
        select(func.count()).select_from(FactoryPageCardOptions)
    )
    assert count == 0


# --- Concurrency: one request, one session, as in production ---


@pytest.fixture
async def race_client(dual_db_production_engine, mock_authenticated_user):
    """A client whose requests each get their own session. The shared
    ``async_client`` session serializes requests, so it cannot show a race."""
    app.state.engine = dual_db_production_engine
    app.state.session_factory = async_sessionmaker(
        dual_db_production_engine, class_=AsyncSession, expire_on_commit=False
    )
    app.state.http_client = create_http_client()
    app.dependency_overrides[authenticate_request] = lambda: mock_authenticated_user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.http_client.aclose()
        app.dependency_overrides.pop(authenticate_request, None)


async def _seed_factory(race_client_session_factory) -> Factory:
    async with race_client_session_factory() as session:
        return await _factory(session)


async def test_two_editors_changing_different_placements_never_conflict(race_client):
    factory = await _seed_factory(app.state.session_factory)
    page, options = _urls(factory)
    placements = [
        {"card_id": "merged-prs", "placement_id": f"p{n}", "view": {}} for n in range(8)
    ]
    await _put_layout(race_client, page, placements, 0)

    answers = await asyncio.gather(
        *(
            race_client.patch(
                f"{options}/p{n}", json={"options": {"window": ("7d", "30d")[n % 2]}}
            )
            for n in range(8)
        )
    )

    assert [a.status_code for a in answers] == [200] * 8, [a.text for a in answers]
    saved = await _listed(race_client, options)
    assert saved == {f"p{n}": {"window": ("7d", "30d")[n % 2]} for n in range(8)}


async def test_two_editors_changing_different_fields_of_one_placement_keep_both(
    race_client,
):
    factory = await _seed_factory(app.state.session_factory)
    page, options = _urls(factory)
    await _put_layout(race_client, page, TWO_PLACEMENTS, 0)

    answers = await asyncio.gather(
        race_client.patch(f"{options}/total", json={"options": {"window": "7d"}}),
        race_client.patch(f"{options}/total", json={"options": {"chart": "none"}}),
        race_client.patch(f"{options}/total", json={"options": {"headline": "last"}}),
    )

    assert [a.status_code for a in answers] == [200] * 3, [a.text for a in answers]
    assert await _listed(race_client, options) == {
        "total": {"window": "7d", "chart": "none", "headline": "last"}
    }


async def test_an_options_write_racing_a_layout_save_never_leaves_a_stale_row(
    race_client,
):
    for round_number in range(10):
        factory = await _seed_factory(app.state.session_factory)
        page, options = _urls(factory)
        await _put_layout(race_client, page, TWO_PLACEMENTS, 0)

        saved, layout = await asyncio.gather(
            race_client.patch(f"{options}/bars", json={"options": {"window": "30d"}}),
            race_client.put(page, json={"cards": TWO_PLACEMENTS[:1], "version": 1}),
        )

        # The options write ran before the layout (200, then swept) or after it (404).
        assert layout.status_code == 200, layout.text
        assert saved.status_code in {200, 404}, saved.text
        async with app.state.session_factory() as session:
            rows = await _rows(session)
        assert rows == {}, (round_number, saved.status_code, rows)


async def test_an_options_write_waiting_on_the_lock_sees_a_card_removed_meanwhile(
    race_client,
):
    """The write loads the factory, then waits for the lock a spec update holds.
    When it gets the lock the card is gone, so it is a 404, as without the wait."""
    factory = await _seed_factory(app.state.session_factory)
    page, options = _urls(factory)
    await _put_layout(race_client, page, TWO_PLACEMENTS, 0)

    async with app.state.session_factory() as updater:
        await lock_page_writes(updater, factory.id)
        waiting = asyncio.create_task(
            race_client.patch(f"{options}/total", json={"options": {"window": "7d"}})
        )
        await asyncio.sleep(0.5)
        assert not waiting.done()
        row = await updater.get(Factory, factory.id)
        row.spec_metadata = {
            **SPEC_METADATA,
            "metrics": {"cards": [_card("reviewed-prs", "reviewed_prs")]},
        }
        await updater.commit()
    refused = await waiting

    assert refused.status_code == 404, refused.text
    async with app.state.session_factory() as session:
        assert await _rows(session) == {}


async def test_a_layout_save_waiting_on_the_lock_sees_a_card_removed_meanwhile(
    race_client,
):
    factory = await _seed_factory(app.state.session_factory)
    page, options = _urls(factory)
    await _put_layout(race_client, page, TWO_PLACEMENTS, 0)

    async with app.state.session_factory() as updater:
        await lock_page_writes(updater, factory.id)
        cards = [
            {**TWO_PLACEMENTS[0], "view": {"title": "T"}},
            {"card_id": "reviewed-prs", "placement_id": "r", "view": {"window": "7d"}},
        ]
        waiting = asyncio.create_task(
            race_client.put(page, json={"cards": cards, "version": 1})
        )
        await asyncio.sleep(0.5)
        assert not waiting.done()
        row = await updater.get(Factory, factory.id)
        row.spec_metadata = {
            **SPEC_METADATA,
            "metrics": {"cards": [_card("reviewed-prs", "reviewed_prs")]},
        }
        await updater.commit()
    saved = await waiting

    assert saved.status_code == 200, saved.text
    assert await _listed(race_client, options) == {"r": {"window": "7d"}}


SAMPLE_PLACEMENTS = [
    {"card_id": "sample:merged-prs-per-day", "placement_id": "s", "view": {}},
    {"card_id": "merged-prs", "placement_id": "m", "view": {}},
]


async def test_a_layout_with_sample_cards_saves_and_reads_back(
    async_client, async_session
):
    page, _options = _urls(await _factory(async_session))

    await _put_layout(async_client, page, SAMPLE_PLACEMENTS, 0)

    cards = (await async_client.get(page)).json()["cards"]
    assert [(c["card_id"], c["placement_id"]) for c in cards] == [
        ("sample:merged-prs-per-day", "s"),
        ("merged-prs", "m"),
    ]


async def test_a_sample_card_keeps_the_options_it_is_saved_with(
    async_client, async_session
):
    page, options = _urls(await _factory(async_session))
    cards = [
        {
            "card_id": "sample:tokens-per-day",
            "placement_id": "s",
            "view": {"title": "Tokens"},
        }
    ]

    await _put_layout(async_client, page, cards, 0)
    patched = await async_client.patch(
        f"{options}/s", json={"options": {"window": "7d"}}
    )

    assert patched.status_code == 200, patched.text
    assert patched.json()["card_id"] == "sample:tokens-per-day"
    assert await _listed(async_client, options) == {
        "s": {"title": "Tokens", "window": "7d"}
    }


@pytest.mark.parametrize(
    "card_id", ["sample:", "sample:Bad", "sample:a:b", "samples:a", "other:a"]
)
async def test_a_sample_id_must_have_the_shape_of_a_card_id(
    async_client, async_session, card_id
):
    page, _options = _urls(await _factory(async_session))

    refused = await async_client.put(
        page, json={"cards": [{"card_id": card_id}], "version": 0}
    )

    assert refused.status_code == 422, refused.text


async def test_a_spec_update_keeps_sample_card_options(async_client, async_session):
    factory = await _factory(async_session)
    page, options = _urls(factory)
    cards = [{"card_id": "sample:tokens-per-day", "placement_id": "s", "view": {}}]
    await _put_layout(async_client, page, cards, 0)
    await async_client.patch(f"{options}/s", json={"options": {"title": "Tokens"}})

    await sweep_removed_cards(async_session, factory)
    await async_session.commit()

    assert await _rows(async_session) == {"s": {"title": "Tokens"}}
