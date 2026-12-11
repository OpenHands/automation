"""Factory outcome reads show only the facts of automations the caller may see."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    AutomationVisibility,
    Factory,
)


MANAGER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
CREATOR_ID = uuid.uuid4()
MEMBER_ID = uuid.uuid4()
MEMBER_PERMISSIONS = ["view_org_settings", "view_automations"]
MANAGER_PERMISSIONS = [*MEMBER_PERMISSIONS, "manage_automations"]


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


@pytest.fixture
async def seeded(async_session, mock_authenticated_user):
    """A factory with one fact from a private and one from an org automation."""
    org_id = mock_authenticated_user.org_id
    factory = Factory(
        org_id=org_id, name="Revenue", outcome_keys={"revenue": {"type": "number"}}
    )
    async_session.add(factory)
    await async_session.flush()
    automations = {}
    for name, user_id, visibility in (
        ("private", CREATOR_ID, AutomationVisibility.PRIVATE),
        ("shared", MEMBER_ID, AutomationVisibility.ORGANIZATION),
    ):
        automation = Automation(
            user_id=user_id,
            created_by_user_id=user_id,
            org_id=org_id,
            name=name,
            visibility=visibility,
            factory_id=factory.id,
            trigger={"type": "cron", "schedule": "0 9 * * *"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="python3 main.py",
        )
        async_session.add(automation)
        automations[name] = automation
    await async_session.flush()
    at = datetime(2026, 1, 5, 12, tzinfo=UTC)
    for name, value in (("private", 4242), ("shared", 7)):
        async_session.add(
            AutomationOutcomeValue(
                org_id=org_id,
                factory_id=factory.id,
                automation_id=automations[name].id,
                source="agent",
                key="revenue",
                value_type="number",
                numeric_value=value,
                created_at=at,
                effective_at=at,
            )
        )
    await async_session.commit()
    return factory.id, automations["private"].id, automations["shared"].id


def act_as(user, user_id, permissions):
    user.user_id = user_id
    user.permissions = list(permissions)


async def read(client, factory_id, **params):
    base = f"/api/automation/v1/factories/{factory_id}/outcomes"
    values = await client.get(f"{base}/values", params=params)
    assert values.status_code == 200, values.text
    aggregate = await client.get(
        f"{base}/aggregate", params={"key": "revenue", "operation": "sum", **params}
    )
    assert aggregate.status_code == 200, aggregate.text
    by_day = await client.get(
        f"{base}/aggregate",
        params={"key": "revenue", "operation": "sum", "group_by": "day", **params},
    )
    assert by_day.status_code == 200, by_day.text
    return values.json(), aggregate.json(), by_day.json()["buckets"]


async def test_member_does_not_read_a_private_automations_facts(
    async_client, mock_authenticated_user, seeded
):
    factory_id, private_id, shared_id = seeded
    act_as(mock_authenticated_user, MEMBER_ID, MEMBER_PERMISSIONS)

    values, aggregate, buckets = await read(async_client, factory_id)
    assert values["total"] == 1
    assert [v["automation_id"] for v in values["values"]] == [str(shared_id)]
    assert (aggregate["value"], aggregate["count"]) == (7, 1)
    assert [(b["value"], b["count"]) for b in buckets] == [(7, 1)]

    # A hidden id reads like an unknown one: no rows, not an error.
    for automation_id in (private_id, uuid.uuid4()):
        values, aggregate, buckets = await read(
            async_client, factory_id, automation_id=str(automation_id)
        )
        assert (values["total"], values["values"]) == (0, [])
        assert (aggregate["value"], aggregate["count"]) == (None, 0)
        assert buckets == []

    values, aggregate, _ = await read(
        async_client, factory_id, automation_id=str(shared_id)
    )
    assert values["total"] == 1
    assert aggregate["count"] == 1


@pytest.mark.parametrize(
    ("user_id", "permissions"),
    [(CREATOR_ID, MEMBER_PERMISSIONS), (MANAGER_ID, MANAGER_PERMISSIONS)],
    ids=["run-as-user", "manager"],
)
async def test_creator_and_managers_read_a_private_automations_facts(
    async_client, mock_authenticated_user, seeded, user_id, permissions
):
    factory_id, private_id, _ = seeded
    act_as(mock_authenticated_user, user_id, permissions)

    values, aggregate, buckets = await read(async_client, factory_id)
    assert values["total"] == 2
    assert (aggregate["value"], aggregate["count"]) == (4249, 2)
    assert [(b["value"], b["count"]) for b in buckets] == [(4249, 2)]

    values, aggregate, _ = await read(
        async_client, factory_id, automation_id=str(private_id)
    )
    assert [v["value"] for v in values["values"]] == [4242]
    assert aggregate["value"] == 4242
