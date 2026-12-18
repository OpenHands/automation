"""A template re-enable only returns an install the caller can see and that
still runs for them, and refuses requested fields it would ignore (#842)."""

import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.app import app
from openhands.automation.auth import (
    AuthenticatedUser,
    AuthMethod,
    authenticate_request,
)
from tests.test_template_dedupe_per_member import (  # noqa: F401
    BASE,
    ENDPOINTS,
    FIRST,
    ORG,
    Builder,
    allow_local_plugin_sources,
    write_plugin,
)


MEMBER = uuid.UUID("cccccccc-0000-4000-8000-000000000003")
ADMIN = uuid.UUID("dddddddd-0000-4000-8000-000000000004")
SERVICE_ACCOUNT = uuid.UUID("eeeeeeee-0000-4000-8000-000000000005")


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    """Run every test here on PostgreSQL and SQLite."""
    return dual_db_engine


def sign_in(user_id: uuid.UUID, *, manager: bool) -> None:
    permissions = ["view_org_settings", "view_automations"]
    if manager:
        permissions.append("manage_automations")
    user = AuthenticatedUser(
        user_id=user_id,
        org_id=ORG,
        email=f"{user_id}@example.com",
        role="admin" if manager else "member",
        permissions=permissions,
        auth_method=AuthMethod.API_KEY,
        api_key="test-api-key",
    )

    async def authenticate() -> AuthenticatedUser:
        return user

    app.dependency_overrides[authenticate_request] = authenticate


@ENDPOINTS
async def test_reenable_after_takeover_creates_a_new_install(
    async_client: httpx.AsyncClient, agent_profiles_api, tmp_path, build: Builder
) -> None:
    plugin = write_plugin(tmp_path)
    headers = agent_profiles_api.caller_auth
    path, body = build(FIRST, plugin)
    body = {**body, "visibility": "private"}

    sign_in(MEMBER, manager=False)
    first = await async_client.post(path, json=body, headers=headers)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]

    sign_in(ADMIN, manager=True)
    taken = await async_client.post(f"{BASE}/{first_id}/run-as", json={"to": "self"})
    assert taken.status_code == 200, taken.text

    sign_in(MEMBER, manager=False)
    assert (await async_client.get(f"{BASE}/{first_id}")).status_code == 404

    again = await async_client.post(path, json=body, headers=headers)

    assert again.status_code == 201, again.text
    fresh = again.json()
    assert fresh["id"] != first_id
    assert fresh["user_id"] == str(MEMBER)
    assert fresh["visibility"] == "private"
    assert (await async_client.get(f"{BASE}/{fresh['id']}")).status_code == 200

    # The new install is now the one a further re-enable returns.
    replay = await async_client.post(path, json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == fresh["id"]


async def test_manager_takeover_of_a_managers_install_is_skipped(
    async_client: httpx.AsyncClient,
) -> None:
    """A manager sees every automation, so visibility alone does not skip it."""
    path, body = (
        f"{BASE}/preset/prompt",
        {
            "name": "Daily news digest",
            "prompt": "Write a digest.",
            "trigger": {"type": "cron", "schedule": "0 8 * * *", "timezone": "UTC"},
            "template": {"id": "news-digest", "version": "1.1.0"},
        },
    )
    sign_in(MEMBER, manager=True)
    first = await async_client.post(path, json=body)
    assert first.status_code == 201, first.text

    sign_in(ADMIN, manager=True)
    taken = await async_client.post(
        f"{BASE}/{first.json()['id']}/run-as", json={"to": "self"}
    )
    assert taken.status_code == 200, taken.text

    sign_in(MEMBER, manager=True)
    again = await async_client.post(path, json=body)

    assert again.status_code == 201, again.text
    assert again.json()["user_id"] == str(MEMBER)


@ENDPOINTS
async def test_reenable_with_other_visibility_is_refused(
    async_client: httpx.AsyncClient, agent_profiles_api, tmp_path, build: Builder
) -> None:
    plugin = write_plugin(tmp_path)
    headers = agent_profiles_api.caller_auth
    path, body = build(FIRST, plugin)
    sign_in(MEMBER, manager=False)
    first = await async_client.post(
        path, json={**body, "visibility": "private"}, headers=headers
    )
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]

    conflict = await async_client.post(
        path, json={**body, "visibility": "organization"}, headers=headers
    )

    assert conflict.status_code == 409, conflict.text
    assert first_id in conflict.json()["detail"]
    unchanged = await async_client.get(f"{BASE}/{first_id}")
    assert unchanged.json()["visibility"] == "private"

    # Omitting visibility still replays the install, as before.
    replay = await async_client.post(path, json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first_id


@ENDPOINTS
async def test_reenable_with_other_run_as_is_refused(
    async_client: httpx.AsyncClient, agent_profiles_api, tmp_path, build: Builder
) -> None:
    plugin = write_plugin(tmp_path)
    headers = agent_profiles_api.caller_auth
    path, body = build(FIRST, plugin)
    sign_in(ADMIN, manager=True)
    first = await async_client.post(path, json=body, headers=headers)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]

    conflict = await async_client.post(
        path, json={**body, "run_as_user_id": str(SERVICE_ACCOUNT)}, headers=headers
    )

    assert conflict.status_code == 409, conflict.text
    assert first_id in conflict.json()["detail"]
    unchanged = await async_client.get(f"{BASE}/{first_id}")
    assert unchanged.json()["user_id"] == str(ADMIN)

    # An explicit null asks for the caller, which matches.
    replay = await async_client.post(
        path, json={**body, "run_as_user_id": None}, headers=headers
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first_id
