"""Factory pages: the saved layout, its versions, and who may change it."""

import uuid

import pytest
from sqlalchemy import func, select

from openhands.automation.models import Factory, FactoryPage


TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
OTHER_ORG_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
FACTORIES = "/api/automation/v1/factories"
LARGE = {"card_id": "merged-prs", "view": {"size": "large"}}
RUNS = {"card_id": "platform:runs", "view": {}}
DECLARES_MERGED_PRS = {
    "outcome_keys": {"merged_prs": {"type": "number"}},
    "spec_metadata": {
        "kind": "factory_spec",
        "identifier": "pages-factory",
        "factory_plugin": {"source": "github:OpenHands/extensions"},
        "inputs": {},
        "manifest": {"name": "Pages factory"},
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
                }
            ]
        },
    },
}
NEVER_SAVED = {"id": "default", "name": "Default", "cards": None, "version": 0}


@pytest.fixture
async def async_engine(dual_db_production_engine):
    # The production settings turn on foreign keys on SQLite, which the delete
    # test needs.
    return dual_db_production_engine


async def _factory(session, **extra) -> str:
    factory = Factory(**{"org_id": TEST_ORG_ID, "name": "F", **extra})
    session.add(factory)
    await session.commit()
    return f"{FACTORIES}/{factory.id}"


async def _saved_pages(session) -> int:
    return await session.scalar(select(func.count()).select_from(FactoryPage))


async def test_never_saved_emptied_and_reset_are_different(async_client, async_session):
    page = await _factory(async_session) + "/pages/default"
    assert (await async_client.get(page)).json() == NEVER_SAVED
    # Reading does not create a row.
    assert await _saved_pages(async_session) == 0

    emptied = await async_client.put(page, json={"cards": [], "version": 0})
    assert emptied.json()["cards"] == [], emptied.text
    assert (await async_client.get(page)).json()["cards"] == []

    reset = await async_client.put(page, json={"cards": None, "version": 1})
    assert reset.json() == {**NEVER_SAVED, "version": 2}
    assert (await async_client.get(page)).json()["cards"] is None


async def test_keeps_the_order_and_only_the_changed_settings(
    async_client, async_session
):
    page = await _factory(async_session, **DECLARES_MERGED_PRS) + "/pages/default"
    trend = {
        "card_id": "merged-prs",
        "view": {"size": "tall", "window": "30d", "group_by": "day"},
    }
    body = {"cards": [trend, {"card_id": "platform:runs"}], "version": 0}
    assert (await async_client.put(page, json=body)).status_code == 200
    assert (await async_client.get(page)).json()["cards"] == [trend, RUNS]


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        pytest.param({"title": "All runs"}, {"title": "All runs"}, id="title"),
        pytest.param({"title": "  All runs "}, {"title": "All runs"}, id="trimmed"),
        pytest.param({"title": "x" * 80}, {"title": "x" * 80}, id="longest"),
        pytest.param({"footer": "as_of"}, {"footer": "as_of"}, id="footer"),
        pytest.param(
            {"title": "All runs", "footer": "none"},
            {"title": "All runs", "footer": "none"},
            id="title-and-footer",
        ),
    ],
)
async def test_keeps_the_title_and_footer_chosen_for_a_card(
    async_client, async_session, sent, kept
):
    page = await _factory(async_session) + "/pages/default"
    body = {
        "cards": [{"card_id": "platform:runs", "view": {"size": "tall", **sent}}],
        "version": 0,
    }
    saved = {"card_id": "platform:runs", "view": {"size": "tall", **kept}}
    assert (await async_client.put(page, json=body)).json()["cards"] == [saved]
    assert (await async_client.get(page)).json()["cards"] == [saved]


async def test_the_second_of_two_editors_gets_409(async_client, async_session):
    page = await _factory(async_session) + "/pages/default"
    for version in (0, 1):
        ours = {"cards": [LARGE], "version": version}
        theirs = {"cards": [RUNS], "version": version}
        first = await async_client.put(page, json=ours)
        second = await async_client.put(page, json=theirs)
        assert (first.status_code, second.status_code) == (200, 409), second.text
    assert (await async_client.get(page)).json()["cards"] == [LARGE]


async def test_the_largest_version_is_a_conflict_like_any_other(
    async_client, async_session
):
    # A save stores the sent version plus one, so this is the largest number
    # that still fits the 32-bit column.
    page = await _factory(async_session) + "/pages/default"
    stale = await async_client.put(page, json={"cards": [], "version": 2**31 - 2})
    assert stale.status_code == 409, stale.text


async def test_a_spec_managed_factory_can_be_arranged(async_client, async_session):
    factory = await _factory(async_session, spec_identifier="s", spec_metadata={"a": 1})
    assert (await async_client.patch(factory, json={"name": "X"})).status_code == 409
    saved = await async_client.put(
        f"{factory}/pages/default", json={"cards": [LARGE], "version": 0}
    )
    assert saved.status_code == 200, saved.text


async def test_one_card_is_placed_twice_with_its_own_view_each(
    async_client, async_session
):
    page = await _factory(async_session, **DECLARES_MERGED_PRS) + "/pages/default"
    total = {"card_id": "merged-prs", "placement_id": "total", "view": {}}
    bars = {
        "card_id": "merged-prs",
        "placement_id": "bars",
        "view": {
            "size": "large",
            "window": "30d",
            "group_by": "day",
            "title": "Merged PRs by day",
            "footer": "count",
        },
    }
    saved = await async_client.put(page, json={"cards": [total, bars], "version": 0})
    assert saved.status_code == 200, saved.text
    assert saved.json()["cards"] == [total, bars]
    assert (await async_client.get(page)).json()["cards"] == [total, bars]


async def test_a_platform_card_is_placed_twice(async_client, async_session):
    page = await _factory(async_session) + "/pages/default"
    cards = [RUNS, {**RUNS, "placement_id": "platform:runs-2"}]
    saved = await async_client.put(page, json={"cards": cards, "version": 0})
    assert saved.status_code == 200, saved.text
    assert saved.json()["cards"] == cards


async def test_a_placement_without_an_id_is_known_by_its_card_id(
    async_client, async_session
):
    page = await _factory(async_session) + "/pages/default"
    legacy = {"card_id": "merged-prs", "view": {}}
    # The id a placement saved before placement ids falls back to is its card id,
    # so a new placement cannot take that id for the same card.
    clash = {"card_id": "merged-prs", "placement_id": "merged-prs", "view": {}}
    refused = await async_client.put(
        page, json={"cards": [legacy, clash], "version": 0}
    )
    assert refused.status_code == 422
    assert await _saved_pages(async_session) == 0

    other = {"card_id": "merged-prs", "placement_id": "again", "view": {}}
    saved = await async_client.put(page, json={"cards": [legacy, other], "version": 0})
    assert saved.status_code == 200, saved.text
    assert saved.json()["cards"] == [legacy, other]


async def test_a_card_the_factory_does_not_declare_is_saved(
    async_client, async_session
):
    # A spec update can remove a card that a saved page still lists. The next
    # save of that page must not fail on it.
    page = await _factory(async_session) + "/pages/default"
    gone = {"card_id": "removed-by-a-spec-update", "view": {}}
    saved = await async_client.put(page, json={"cards": [gone], "version": 0})
    assert saved.status_code == 200, saved.text
    assert saved.json()["cards"] == [gone]


async def test_deleting_the_factory_deletes_its_pages(async_client, async_session):
    factory = await _factory(async_session)
    await async_client.put(
        f"{factory}/pages/default", json={"cards": [LARGE], "version": 0}
    )
    assert await _saved_pages(async_session) == 1
    assert (await async_client.delete(factory)).status_code == 204
    assert await _saved_pages(async_session) == 0


async def test_who_may_read_and_write(readonly_client, async_session):
    page = await _factory(async_session) + "/pages/default"
    theirs = await _factory(async_session, org_id=OTHER_ORG_ID) + "/pages/default"
    emptied = {"cards": [], "version": 0}
    assert (await readonly_client.get(page)).status_code == 200
    assert (await readonly_client.put(page, json=emptied)).status_code == 403
    assert (await readonly_client.get(theirs)).status_code == 404
    assert await _saved_pages(async_session) == 0


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {"cards": [RUNS, RUNS], "version": 0},
            id="same card twice without placement ids",
        ),
        pytest.param(
            {
                "cards": [
                    {**LARGE, "placement_id": "a"},
                    {**RUNS, "placement_id": "a"},
                ],
                "version": 0,
            },
            id="same placement id twice",
        ),
        pytest.param(
            {"cards": [{**RUNS, "placement_id": "Not A Slug"}], "version": 0},
            id="malformed placement id",
        ),
        pytest.param(
            {"cards": [{**RUNS, "placement_id": "a:b"}], "version": 0},
            id="placement id with a colon that is not the platform prefix",
        ),
        pytest.param(
            {"cards": [{**RUNS, "placement_id": "x" * 74}], "version": 0},
            id="placement id too long",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "view": {"size": "huge"}}], "version": 0},
            id="unknown size",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "view": {"chrat": "none"}}], "version": 0},
            id="unknown setting",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "size": "small"}], "version": 0},
            id="setting outside view",
        ),
        pytest.param(
            {"cards": [{"card_id": str(i)} for i in range(101)], "version": 0},
            id="too many cards",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "view": {"title": "   "}}], "version": 0},
            id="blank title",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "view": {"title": "x" * 81}}], "version": 0},
            id="title too long",
        ),
        pytest.param(
            {"cards": [{"card_id": "a", "view": {"footer": "sum"}}], "version": 0},
            id="unknown footer",
        ),
        pytest.param({"version": 0}, id="no cards"),
        pytest.param({"cards": []}, id="no version"),
        pytest.param({"cards": [], "version": 2**31 - 1}, id="version past the column"),
    ],
)
async def test_invalid_layouts_are_422(async_client, async_session, body):
    page = await _factory(async_session) + "/pages/default"
    assert (await async_client.put(page, json=body)).status_code == 422
    assert await _saved_pages(async_session) == 0


@pytest.mark.parametrize(
    "card_id", ["", "Merged-PRs", "builtin:runs", "platform:", "a:b", "x" * 74]
)
async def test_a_card_id_is_a_declared_id_or_a_platform_id(
    async_client, async_session, card_id
):
    page = await _factory(async_session) + "/pages/default"
    body = {"cards": [{"card_id": card_id}], "version": 0}
    assert (await async_client.put(page, json=body)).status_code == 422
