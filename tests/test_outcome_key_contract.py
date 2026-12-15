"""The contract marker on outcome keys, and reading each stored key on its own."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import AutomationOutcomeValue, Factory
from openhands.automation.outcome_key_registry import read_outcome_keys
from openhands.automation.schemas import OutcomeKeyDefinition
from tests.test_outcome_api import make_automation, outcome_auth  # noqa: F401


SUBMIT = "/api/automation/v1/outcomes"
FACTORIES = "/api/automation/v1/factories"
SNAPSHOT = Path(__file__).parent / "fixtures" / "outcome_key_schema.json"

# One stored key for each shape written so far. Edit an entry only on purpose.
# A shape that stops reading must move to UNSUPPORTED, not disappear.
STORED_SHAPES = {
    "bare type (#807)": {"type": "number"},
    "semantics and grain (#818)": {
        "type": "number",
        "semantics": "total",
        "grain": "day",
    },
    "table shape (#834)": {
        "type": "json",
        "shape": "table.v1",
        "columns": [{"name": "pr", "type": "string"}],
    },
}
UNSUPPORTED = {
    "a field this release does not know": {"type": "number", "kind": "level"},
    "an explicit contract": {"type": "number", "contract": 1},
    "contract 0 spelled out": {"type": "number", "contract": 0},
    "a type this release does not know": {"type": "money"},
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
    supported, unsupported = read_outcome_keys({"k": shape})
    assert list(supported) == ["k"]
    assert unsupported == []
    assert supported["k"].contract is None
    assert "contract" not in supported["k"].model_dump(
        by_alias=True, exclude_defaults=True
    )


@pytest.mark.parametrize("stored", UNSUPPORTED.values(), ids=UNSUPPORTED.keys())
def test_a_key_this_release_cannot_read_is_reported_not_raised(stored):
    supported, unsupported = read_outcome_keys(
        {"good": {"type": "number"}, "bad": stored}
    )
    assert list(supported) == ["good"]
    assert [item.key for item in unsupported] == ["bad"]
    assert unsupported[0].reason


def test_the_marker_survives_a_stored_round_trip_only_when_it_is_set():
    plain = OutcomeKeyDefinition.model_validate({"type": "number"})
    assert plain.model_dump(by_alias=True, exclude_defaults=True) == {"type": "number"}
    assert OutcomeKeyDefinition.model_fields["contract"].default is None


@pytest.fixture
async def world(async_session, mock_authenticated_user, outcome_auth):  # noqa: F811
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Contract factory",
        outcome_keys={
            "lines": {"type": "number"},
            "future": {"type": "number", "contract": 1},
            "odd": {"type": "number", "kind": "level"},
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
        "future": 1,
        "odd": None,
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


async def test_a_request_may_not_set_the_contract(async_client, world):
    factory, _ = world
    for value in (0, 1, 2):
        response = await async_client.put(
            f"{FACTORIES}/{factory.id}/outcome-keys/new",
            json={"type": "number", "contract": value},
        )
        assert response.status_code == 422, (value, response.text)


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
    assert stored["future"] == {"type": "number", "contract": 1}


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
