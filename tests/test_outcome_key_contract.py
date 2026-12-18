"""The contract marker on outcome keys, and reading each stored key on its own."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import AutomationOutcomeValue, Factory
from openhands.automation.outcome_key_registry import OutcomeKeys
from openhands.automation.schemas import OutcomeKeyDefinition
from tests.test_outcome_api import make_automation, outcome_auth  # noqa: F401


SUBMIT = "/api/automation/v1/outcomes"
FACTORIES = "/api/automation/v1/factories"
SNAPSHOT = Path(__file__).parent / "fixtures" / "outcome_key_schema.json"

# One stored key for each shape written so far. Edit an entry only on purpose.
# A shape that stops reading must move to UNSUPPORTED, not disappear.
STORED_SHAPES = {
    "bare type (#807)": {"type": "number"},
    "table shape (#834)": {
        "type": "json",
        "shape": "table.v1",
        "columns": [{"name": "pr", "type": "string"}],
    },
}
# Each entry: the stored key, and the contract it is reported with.
UNSUPPORTED = {
    "semantics and grain (#818), replaced in contract 1": (
        {"type": "number", "semantics": "total", "grain": "day"},
        0,
    ),
    "a field this release does not know": ({"type": "number", "unit": "prs"}, 0),
    "a later contract": ({"type": "number", "contract": 2}, 2),
    "a contract that is not an integer": ({"type": "number", "contract": "v2"}, None),
    "a contract that is a fraction": ({"type": "number", "contract": 1.5}, None),
    "a contract written as a string": ({"type": "number", "contract": "1"}, None),
    "a contract that is a boolean": ({"type": "number", "contract": True}, None),
    "a type this release does not know": ({"type": "money"}, 0),
}


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


def _schema_without_prose(node):
    """The schema minus titles and descriptions, so wording can change freely."""
    if isinstance(node, dict):
        return {
            key: _schema_without_prose(value)
            for key, value in node.items()
            if key not in {"title", "description"}
        }
    if isinstance(node, list):
        return [_schema_without_prose(item) for item in node]
    return node


def test_the_key_schema_matches_its_snapshot():
    current = _schema_without_prose(OutcomeKeyDefinition.model_json_schema())
    saved = json.loads(SNAPSHOT.read_text())
    assert current == saved, (
        "OutcomeKeyDefinition changed. Add an optional field with a default, or "
        "bump the contract. A reshape needs a new contract number, a fixture of "
        "the old shape in STORED_SHAPES, and a rule for keys of the old contract. "
        f"Then update {SNAPSHOT.name}."
    )


@pytest.mark.parametrize("shape", STORED_SHAPES.values(), ids=STORED_SHAPES.keys())
def test_every_stored_shape_is_still_read(shape):
    keys = OutcomeKeys.read({"k": shape})
    assert list(keys.supported) == ["k"]
    assert keys.unsupported == []
    assert keys.supported["k"].contract == 0
    assert "contract" not in keys.supported["k"].model_dump(
        by_alias=True, exclude_defaults=True
    )


@pytest.mark.parametrize(
    ("stored", "contract"), UNSUPPORTED.values(), ids=UNSUPPORTED.keys()
)
def test_a_key_this_release_cannot_read_is_reported_not_raised(stored, contract):
    keys = OutcomeKeys.read({"good": {"type": "number"}, "bad": stored})
    assert list(keys.supported) == ["good"]
    assert [item.key for item in keys.unsupported] == ["bad"]
    assert keys.unsupported[0].contract == contract
    assert keys.unsupported[0].reason


@pytest.mark.parametrize(
    "stored", [{"type": "number"}, {"type": "number", "contract": 0}]
)
def test_contract_0_is_stored_as_no_field(stored):
    key = OutcomeKeyDefinition.model_validate(stored)
    assert key.contract == 0
    assert key.model_dump(by_alias=True, exclude_defaults=True) == {"type": "number"}
    assert OutcomeKeyDefinition.model_fields["contract"].default == 0


@pytest.fixture
async def world(async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Contract factory",
        outcome_keys={
            "lines": {"type": "number"},
            "future": {"type": "number", "contract": 2},
            "odd": {"type": "number", "semantics": "total", "grain": "day"},
        },
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    return factory, automation


async def test_one_unreadable_key_does_not_break_factory_reads(async_client, world):
    factory, _ = world

    one = await async_client.get(f"{FACTORIES}/{factory.id}")
    assert one.status_code == 200, one.text
    body = one.json()
    assert list(body["outcome_keys"]) == ["lines"]
    assert {
        item["key"]: item["contract"] for item in body["unsupported_outcome_keys"]
    } == {
        "future": 2,
        "odd": 0,
    }
    assert all(item["reason"] for item in body["unsupported_outcome_keys"])

    listed = await async_client.get(FACTORIES)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1

    keys = await async_client.get(f"{FACTORIES}/{factory.id}/outcome-keys")
    assert keys.status_code == 200, keys.text
    assert list(keys.json()) == ["lines"]


async def test_a_supported_key_still_takes_facts_next_to_an_unsupported_one(
    async_client, world
):
    _, automation = world
    response = await async_client.post(
        SUBMIT,
        params={"automation_id": str(automation.id)},
        json={"payload": {"lines": 3}},
    )
    assert response.status_code == 201, response.text


async def test_submit_and_aggregate_refuse_an_unsupported_key_and_name_it(
    async_client, world
):
    factory, automation = world
    submitted = await async_client.post(
        SUBMIT,
        params={"automation_id": str(automation.id)},
        json={"payload": {"future": 3}},
    )
    assert submitted.status_code == 422
    assert "'future' is not supported" in submitted.json()["detail"]

    aggregated = await async_client.get(
        f"{FACTORIES}/{factory.id}/outcomes/aggregate",
        params={"key": "odd", "operation": "sum"},
    )
    assert aggregated.status_code == 422
    assert "'odd' is not supported" in aggregated.json()["detail"]


async def test_the_facts_of_an_unsupported_key_stay_listable(
    async_client, async_session, world
):
    factory, automation = world
    async_session.add(
        AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            key="future",
            value_type="number",
            numeric_value=7,
            source="user",
        )
    )
    await async_session.commit()

    listed = await async_client.get(
        f"{FACTORIES}/{factory.id}/outcomes/values", params={"key": "future"}
    )
    assert listed.status_code == 200, listed.text
    assert [row["value"] for row in listed.json()["values"]] == [7]


async def test_a_request_may_send_contract_0_or_1(async_client, async_session, world):
    factory, _ = world
    for value in (-1, 2, "1", 1.0, True):
        response = await async_client.put(
            f"{FACTORIES}/{factory.id}/outcome-keys/new",
            json={"type": "number", "contract": value},
        )
        assert response.status_code == 422, (value, response.text)
    for value in (0, 1):
        accepted = await async_client.put(
            f"{FACTORIES}/{factory.id}/outcome-keys/new-{value}",
            json={"type": "number", "contract": value},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["outcome_keys"][f"new-{value}"]["contract"] == 1
    stored = (
        await async_session.execute(
            select(Factory.outcome_keys).where(Factory.id == factory.id)
        )
    ).scalar_one()
    assert stored["new-0"] == stored["new-1"] == {"type": "number", "contract": 1}


async def test_a_contract_that_is_not_an_integer_does_not_break_factory_reads(
    async_client,
    async_session,
    mock_authenticated_user,
    outcome_auth,  # noqa: F811
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Hand-edited factory",
        outcome_keys={
            "lines": {"type": "number"},
            "edited": {"type": "number", "contract": "v2"},
        },
    )
    async_session.add(factory)
    await async_session.commit()

    one = await async_client.get(f"{FACTORIES}/{factory.id}")
    assert one.status_code == 200, one.text
    assert list(one.json()["outcome_keys"]) == ["lines"]
    [item] = one.json()["unsupported_outcome_keys"]
    assert (item["key"], item["contract"]) == ("edited", None)
    assert (await async_client.get(FACTORIES)).status_code == 200
    keys = await async_client.get(f"{FACTORIES}/{factory.id}/outcome-keys")
    assert keys.status_code == 200, keys.text


async def test_put_on_an_unsupported_key_is_a_conflict_only_when_it_is_in_use(
    async_client, async_session, world
):
    factory, automation = world
    free = await async_client.put(
        f"{FACTORIES}/{factory.id}/outcome-keys/odd", json={"type": "number"}
    )
    assert free.status_code == 200, free.text
    assert "odd" in free.json()["outcome_keys"]
    assert [item["key"] for item in free.json()["unsupported_outcome_keys"]] == [
        "future"
    ]

    async_session.add(
        AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            key="future",
            value_type="number",
            numeric_value=1,
            source="user",
        )
    )
    await async_session.commit()
    blocked = await async_client.put(
        f"{FACTORIES}/{factory.id}/outcome-keys/future", json={"type": "number"}
    )
    assert blocked.status_code == 409, blocked.text
    stored = (
        await async_session.execute(
            select(Factory.outcome_keys).where(Factory.id == factory.id)
        )
    ).scalar_one()
    assert stored["future"] == {"type": "number", "contract": 2}


@pytest.mark.usefixtures("local_file_store")
async def test_a_parser_cannot_name_an_unsupported_key(async_client, world):
    factory, _ = world
    parser = {"key": "future", "expression": "result.score", "value_type": "number"}
    body = {
        "name": "Parser",
        "entrypoint": "python main.py",
        "tarball_path": "https://example.com/automation.tar.gz",
        "trigger": {"type": "cron", "schedule": "0 9 * * 1", "timezone": "UTC"},
        "factory_id": str(factory.id),
        "outcome_parsers": [parser],
    }
    response = await async_client.post("/api/automation/v1", json=body)
    assert response.status_code == 422, response.text
    assert "'future' is not supported" in response.text
