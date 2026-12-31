"""Migration 055: concurrency pools, on SQLite and PostgreSQL."""

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openhands.automation.app import app
from openhands.automation.auth import (
    AuthenticatedUser,
    AuthMethod,
    authenticate_request,
    create_http_client,
)
from openhands.automation.config import clear_config_cache
from openhands.automation.git_sync.loop import (
    _create_automation_from_git,
    _Owner,
    _update_automation_from_git,
)
from openhands.automation.git_sync.serializer import (
    deserialize_automation,
    serialize_automation,
)
from openhands.automation.models import (
    Automation,
    AutomationGitSyncState,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
    ConcurrencyPool,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.preset_router import _build_storage_path, _generate_tarball
from openhands.automation.utils import utcnow
from openhands.automation.utils.tarball_validation import build_internal_url


# --- API integration tests (PostgreSQL and SQLite) ---

BASE = "/api/automation/v1"
POOLS = f"{BASE}/concurrency-pools"
FACTORIES = f"{BASE}/factories"
CRON = {"type": "cron", "schedule": "0 9 * * 1", "timezone": "UTC"}
POOL_FIELDS = {"id", "name", "max_concurrent_runs", "running_count", "pending_count"}

TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
MEMBER_USER_ID = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
OTHER_USER_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
OTHER_ORG_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


def _user(
    user_id: uuid.UUID, org_id: uuid.UUID, permissions: list[str]
) -> AuthenticatedUser:
    return AuthenticatedUser(
        user_id=user_id,
        org_id=org_id,
        email=f"{user_id.hex[:8]}@example.com",
        role="owner" if "manage_automations" in permissions else "member",
        permissions=permissions,
        auth_method=AuthMethod.API_KEY,
        api_key="test-api-key",
    )


MANAGER = _user(
    TEST_USER_ID,
    TEST_ORG_ID,
    ["view_org_settings", "view_automations", "manage_automations"],
)
MEMBER = _user(MEMBER_USER_ID, TEST_ORG_ID, ["view_org_settings", "view_automations"])
OTHER_MANAGER = _user(
    OTHER_USER_ID,
    OTHER_ORG_ID,
    ["view_org_settings", "view_automations", "manage_automations"],
)


@asynccontextmanager
async def _client_for(user: AuthenticatedUser) -> AsyncIterator[AsyncClient]:
    previous = app.dependency_overrides.get(authenticate_request)
    app.dependency_overrides[authenticate_request] = lambda: user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        if previous is None:
            app.dependency_overrides.pop(authenticate_request, None)
        else:
            app.dependency_overrides[authenticate_request] = previous


@pytest.fixture
async def pool_db(dual_db_production_engine: AsyncEngine, local_file_store):
    """Real per-request sessions on the production-configured engine."""
    app.state.engine = dual_db_production_engine
    app.state.session_factory = async_sessionmaker(
        dual_db_production_engine, class_=AsyncSession, expire_on_commit=False
    )
    app.state.http_client = create_http_client()
    try:
        yield app.state.session_factory
    finally:
        await app.state.http_client.aclose()


@pytest.fixture
async def pool_client(pool_db):
    async with _client_for(MANAGER) as client:
        yield client


def _api_raw_body(name: str, **extra) -> dict:
    return {
        "name": name,
        "entrypoint": "python main.py",
        "tarball_path": "https://example.com/automation.tar.gz",
        "trigger": CRON,
        **extra,
    }


async def _api_create_pool(
    client: AsyncClient, name: str, max_concurrent_runs: int = 1
) -> dict:
    response = await client.post(
        POOLS, json={"name": name, "max_concurrent_runs": max_concurrent_runs}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _api_create_raw(client: AsyncClient, name: str, **extra) -> dict:
    response = await client.post(BASE, json=_api_raw_body(name, **extra))
    assert response.status_code == 201, response.text
    return response.json()


async def _insert_run(
    session_factory,
    automation_id: uuid.UUID,
    *,
    status: AutomationRunStatus,
    deferred_until=None,
    current_phase: str | None = None,
    deferral_count: int = 0,
    created_at=None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            AutomationRun(
                id=run_id,
                automation_id=automation_id,
                status=status,
                deferred_until=deferred_until,
                current_phase=current_phase,
                deferral_count=deferral_count,
                created_at=created_at or utcnow(),
            )
        )
        await session.commit()
    return run_id


async def _update_run(session_factory, run_id: uuid.UUID, **values) -> None:
    async with session_factory() as session:
        run = await session.get(AutomationRun, run_id)
        assert run is not None
        for key, value in values.items():
            setattr(run, key, value)
        await session.commit()


async def _runs_by_id(client: AsyncClient, automation_id: uuid.UUID) -> dict:
    response = await client.get(f"{BASE}/{automation_id}/runs", params={"limit": 100})
    assert response.status_code == 200, response.text
    return {uuid.UUID(run["id"]): run for run in response.json()["runs"]}


async def test_pool_crud_and_sorted_list(pool_client):
    assert (await pool_client.get(POOLS)).json() == {"items": []}

    beta = await _api_create_pool(pool_client, "beta", 3)
    assert set(beta) == POOL_FIELDS
    assert (beta["running_count"], beta["pending_count"]) == (0, 0)
    alpha = await _api_create_pool(pool_client, "alpha", 1)
    gamma = await _api_create_pool(pool_client, "gamma", 5)

    listing = await pool_client.get(POOLS)
    assert listing.status_code == 200
    assert [item["name"] for item in listing.json()["items"]] == [
        "alpha",
        "beta",
        "gamma",
    ]
    assert [item["id"] for item in listing.json()["items"]] == [
        alpha["id"],
        beta["id"],
        gamma["id"],
    ]

    url = f"{POOLS}/{beta['id']}"
    patched = await pool_client.patch(
        url, json={"name": "  renamed  ", "max_concurrent_runs": 7}
    )
    assert patched.status_code == 200, patched.text
    data = patched.json()
    assert set(data) == POOL_FIELDS
    assert data == {
        "id": beta["id"],
        "name": "renamed",
        "max_concurrent_runs": 7,
        "running_count": 0,
        "pending_count": 0,
    }

    assert (await pool_client.patch(url, json={"name": "renamed"})).status_code == 200
    max_only = await pool_client.patch(url, json={"max_concurrent_runs": 2})
    assert max_only.status_code == 200
    assert (max_only.json()["name"], max_only.json()["max_concurrent_runs"]) == (
        "renamed",
        2,
    )

    deleted = await pool_client.delete(url)
    assert deleted.status_code == 204
    assert deleted.content == b""
    remaining = [
        item["name"] for item in (await pool_client.get(POOLS)).json()["items"]
    ]
    assert remaining == ["alpha", "gamma"]


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "ok"},
        {"max_concurrent_runs": 1},
        {"name": "ok", "max_concurrent_runs": 0},
        {"name": "ok", "max_concurrent_runs": -1},
        {"name": "ok", "max_concurrent_runs": 1.5},
        {"name": "ok", "max_concurrent_runs": True},
        {"name": "ok", "max_concurrent_runs": "2"},
        {"name": "ok", "max_concurrent_runs": None},
        {"name": "ok", "max_concurrent_runs": 2147483648},
        {"name": "", "max_concurrent_runs": 1},
        {"name": "   ", "max_concurrent_runs": 1},
        {"name": "bad\nname", "max_concurrent_runs": 1},
        {"name": "bad\x07name", "max_concurrent_runs": 1},
        {"name": "x" * 81, "max_concurrent_runs": 1},
        {"name": "ok", "max_concurrent_runs": 1, "id": str(uuid.uuid4())},
        {"name": "ok", "max_concurrent_runs": 1, "running_count": 0},
        {"name": "ok", "max_concurrent_runs": 1, "pending_count": 0},
        {"name": "ok", "max_concurrent_runs": 1, "org_id": str(TEST_ORG_ID)},
        {"name": "ok", "max_concurrent_runs": 1, "extra": True},
    ],
)
async def test_create_pool_rejects_non_strict_input(pool_client, payload):
    response = await pool_client.post(POOLS, json=payload)
    assert response.status_code == 422, response.text
    assert (await pool_client.get(POOLS)).json() == {"items": []}


async def test_pool_field_boundaries_and_patch_validation(pool_client):
    longest = "x" * 80
    created = await pool_client.post(
        POOLS, json={"name": longest, "max_concurrent_runs": 2147483647}
    )
    assert created.status_code == 201, created.text
    assert created.json()["name"] == longest
    assert created.json()["max_concurrent_runs"] == 2147483647
    assert (
        await pool_client.delete(f"{POOLS}/{created.json()['id']}")
    ).status_code == 204

    stable = await _api_create_pool(pool_client, "stable", 2)
    url = f"{POOLS}/{stable['id']}"
    for payload in (
        {},
        {"name": None},
        {"max_concurrent_runs": None},
        {"name": "   "},
        {"name": "bad\nname"},
        {"max_concurrent_runs": 0},
        {"max_concurrent_runs": 1.5},
        {"max_concurrent_runs": True},
        {"name": "x", "max_concurrent_runs": 1, "extra": 1},
        {"name": "x", "running_count": 0},
    ):
        response = await pool_client.patch(url, json=payload)
        assert response.status_code == 422, (payload, response.text)

    unchanged = (await pool_client.get(POOLS)).json()["items"]
    assert unchanged == [
        {
            "id": stable["id"],
            "name": "stable",
            "max_concurrent_runs": 2,
            "running_count": 0,
            "pending_count": 0,
        }
    ]

    assert (
        await pool_client.patch(f"{POOLS}/not-a-uuid", json={"name": "x"})
    ).status_code == 422
    assert (await pool_client.delete(f"{POOLS}/not-a-uuid")).status_code == 422

    unknown = str(uuid.uuid4())
    missing_patch = await pool_client.patch(f"{POOLS}/{unknown}", json={"name": "x"})
    missing_delete = await pool_client.delete(f"{POOLS}/{unknown}")
    assert missing_patch.status_code == 404
    assert missing_patch.json()["detail"] == "Concurrency pool not found"
    assert missing_delete.status_code == 404
    assert missing_delete.json()["detail"] == "Concurrency pool not found"


async def test_pools_are_org_scoped_and_names_are_case_sensitive(pool_db):
    async with _client_for(MANAGER) as manager:
        first = await _api_create_pool(manager, "shared", 1)
        second = await _api_create_pool(manager, "Shared", 2)

        duplicate = await manager.post(
            POOLS, json={"name": "shared", "max_concurrent_runs": 1}
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"] == "Concurrency pool name already exists"

        rename_conflict = await manager.patch(
            f"{POOLS}/{second['id']}", json={"name": "shared"}
        )
        assert rename_conflict.status_code == 409
        assert (
            rename_conflict.json()["detail"] == "Concurrency pool name already exists"
        )

    async with _client_for(OTHER_MANAGER) as other:
        assert (await other.get(POOLS)).json() == {"items": []}
        foreign = await _api_create_pool(other, "shared", 5)
        assert foreign["id"] != first["id"]
        assert [item["id"] for item in (await other.get(POOLS)).json()["items"]] == [
            foreign["id"]
        ]

        foreign_patch = await other.patch(
            f"{POOLS}/{first['id']}", json={"name": "stolen"}
        )
        foreign_delete = await other.delete(f"{POOLS}/{first['id']}")
        assert foreign_patch.status_code == 404
        assert foreign_patch.json()["detail"] == "Concurrency pool not found"
        assert foreign_delete.status_code == 404
        assert foreign_delete.json()["detail"] == "Concurrency pool not found"

        foreign_create = await other.post(
            BASE, json=_api_raw_body("Foreign pool", concurrency_pool_id=first["id"])
        )
        assert foreign_create.status_code == 404
        assert foreign_create.json()["detail"] == "Concurrency pool not found"

        automation = await _api_create_raw(other, "Other org automation")
        foreign_assign = await other.patch(
            f"{BASE}/{automation['id']}",
            json={"concurrency_pool_id": first["id"]},
        )
        assert foreign_assign.status_code == 404
        assert foreign_assign.json()["detail"] == "Concurrency pool not found"

    async with _client_for(MANAGER) as manager:
        # Case ordering is collation-dependent; both spellings must survive.
        items = (await manager.get(POOLS)).json()["items"]
        assert {item["name"]: item["id"] for item in items} == {
            "shared": first["id"],
            "Shared": second["id"],
        }
        own_automation = await _api_create_raw(manager, "Own org automation")
        foreign_pool = await manager.patch(
            f"{BASE}/{own_automation['id']}",
            json={"concurrency_pool_id": foreign["id"]},
        )
        assert foreign_pool.status_code == 404


async def test_pool_administration_requires_manage_automations(pool_db):
    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "shared", 2)
        extra_pool = await _api_create_pool(manager, "extra", 1)

    async with _client_for(MEMBER) as member:
        assert (await member.get(POOLS)).status_code == 403
        assert (
            await member.post(
                POOLS, json={"name": "member-pool", "max_concurrent_runs": 1}
            )
        ).status_code == 403
        assert (
            await member.patch(f"{POOLS}/{pool['id']}", json={"max_concurrent_runs": 9})
        ).status_code == 403
        assert (await member.delete(f"{POOLS}/{extra_pool['id']}")).status_code == 403

        assert (
            await member.post(
                BASE, json=_api_raw_body("With pool", concurrency_pool_id=pool["id"])
            )
        ).status_code == 403

        created = await _api_create_raw(member, "Member automation")
        assert created["concurrency_pool_id"] is None
        denied = await member.patch(
            f"{BASE}/{created['id']}", json={"concurrency_pool_id": pool["id"]}
        )
        assert denied.status_code == 403

    async with _client_for(MANAGER) as manager:
        assigned = await manager.patch(
            f"{BASE}/{created['id']}", json={"concurrency_pool_id": pool["id"]}
        )
        assert assigned.status_code == 200, assigned.text
        assert assigned.json()["concurrency_pool_id"] == pool["id"]
        assert [item["id"] for item in (await manager.get(POOLS)).json()["items"]] == [
            extra_pool["id"],
            pool["id"],
        ]

    async with _client_for(MEMBER) as member:
        renamed = await member.patch(
            f"{BASE}/{created['id']}", json={"name": "Renamed"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["concurrency_pool_id"] == pool["id"]

        resent = await member.patch(
            f"{BASE}/{created['id']}",
            json={"name": "Renamed twice", "concurrency_pool_id": pool["id"]},
        )
        assert resent.status_code == 200, resent.text
        assert resent.json()["concurrency_pool_id"] == pool["id"]

        for value in (None, extra_pool["id"]):
            denied = await member.patch(
                f"{BASE}/{created['id']}", json={"concurrency_pool_id": value}
            )
            assert denied.status_code == 403, denied.text

        current = await member.get(f"{BASE}/{created['id']}")
        assert current.json()["concurrency_pool_id"] == pool["id"]


async def test_duplicate_name_and_pool_in_use_conflicts(pool_client):
    pool = await _api_create_pool(pool_client, "shared", 2)
    duplicate = await pool_client.post(
        POOLS, json={"name": "shared", "max_concurrent_runs": 2}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "Concurrency pool name already exists"

    automation = await _api_create_raw(
        pool_client, "Assigned", concurrency_pool_id=pool["id"]
    )
    assert automation["concurrency_pool_id"] == pool["id"]
    fetched = await pool_client.get(f"{BASE}/{automation['id']}")
    assert fetched.json()["concurrency_pool_id"] == pool["id"]

    in_use = await pool_client.delete(f"{POOLS}/{pool['id']}")
    assert in_use.status_code == 409
    assert in_use.json()["detail"] == "Concurrency pool is in use"
    assert [item["id"] for item in (await pool_client.get(POOLS)).json()["items"]] == [
        pool["id"]
    ]

    detached = await pool_client.patch(
        f"{BASE}/{automation['id']}", json={"concurrency_pool_id": None}
    )
    assert detached.status_code == 200, detached.text
    assert detached.json()["concurrency_pool_id"] is None
    assert (await pool_client.delete(f"{POOLS}/{pool['id']}")).status_code == 204


async def test_template_reenable_does_not_repin_the_pool(pool_client):
    first = await _api_create_pool(pool_client, "first", 2)
    second = await _api_create_pool(pool_client, "second", 2)
    template = {"id": "pool-template", "version": "1"}

    existing = await _api_create_raw(
        pool_client,
        "Installed",
        template=template,
        concurrency_pool_id=first["id"],
    )

    conflict = await pool_client.post(
        BASE,
        json=_api_raw_body(
            "Installed", template=template, concurrency_pool_id=second["id"]
        ),
    )
    assert conflict.status_code == 409, conflict.text
    unchanged = await pool_client.get(f"{BASE}/{existing['id']}")
    assert unchanged.json()["concurrency_pool_id"] == first["id"]

    for extra in ({"concurrency_pool_id": first["id"]}, {}):
        replay = await pool_client.post(
            BASE, json=_api_raw_body("Installed", template=template, **extra)
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == existing["id"]
        assert replay.json()["concurrency_pool_id"] == first["id"]


async def test_pool_assignment_is_frozen_while_runs_are_running(pool_db):
    async with _client_for(MANAGER) as manager:
        pool_a = await _api_create_pool(manager, "pool-a", 3)
        pool_b = await _api_create_pool(manager, "pool-b", 3)
        in_a = await _api_create_raw(manager, "In A", concurrency_pool_id=pool_a["id"])
        unpooled = await _api_create_raw(manager, "Unpooled")

    in_a_id = uuid.UUID(in_a["id"])
    unpooled_id = uuid.UUID(unpooled["id"])
    await _insert_run(pool_db, in_a_id, status=AutomationRunStatus.RUNNING)
    await _insert_run(pool_db, unpooled_id, status=AutomationRunStatus.RUNNING)

    async with _client_for(MANAGER) as manager:
        for target in (pool_b["id"], None):
            response = await manager.patch(
                f"{BASE}/{in_a['id']}",
                json={"name": "Should not save", "concurrency_pool_id": target},
            )
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == (
                "Cannot change concurrency pool while runs are running"
            )
            current = await manager.get(f"{BASE}/{in_a['id']}")
            assert current.json()["name"] == "In A"
            assert current.json()["concurrency_pool_id"] == pool_a["id"]

        from_none = await manager.patch(
            f"{BASE}/{unpooled['id']}", json={"concurrency_pool_id": pool_a["id"]}
        )
        assert from_none.status_code == 409
        assert (await manager.get(f"{BASE}/{unpooled['id']}")).json()[
            "concurrency_pool_id"
        ] is None

        edited = await manager.patch(
            f"{BASE}/{in_a['id']}",
            json={"name": "Still A", "concurrency_pool_id": pool_a["id"]},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["name"] == "Still A"
        assert edited.json()["concurrency_pool_id"] == pool_a["id"]


async def test_full_pool_accepts_new_members_and_limit_changes(pool_db):
    async with _client_for(MANAGER) as manager:
        full = await _api_create_pool(manager, "full", 1)
        holder = await _api_create_raw(
            manager, "Holder", concurrency_pool_id=full["id"]
        )
        await _insert_run(
            pool_db, uuid.UUID(holder["id"]), status=AutomationRunStatus.RUNNING
        )

        joining = await manager.post(
            BASE,
            json=_api_raw_body("Joining", concurrency_pool_id=full["id"]),
        )
        assert joining.status_code == 201, joining.text
        assert joining.json()["concurrency_pool_id"] == full["id"]

        existing = await _api_create_raw(manager, "Existing")
        joined = await manager.patch(
            f"{BASE}/{existing['id']}", json={"concurrency_pool_id": full["id"]}
        )
        assert joined.status_code == 200, joined.text

        lowered = await manager.patch(
            f"{POOLS}/{full['id']}", json={"max_concurrent_runs": 1}
        )
        assert lowered.status_code == 200

        tight = await _api_create_pool(manager, "tight", 4)
        crowded = await _api_create_raw(
            manager, "Crowded", concurrency_pool_id=tight["id"]
        )
        for _ in range(2):
            await _insert_run(
                pool_db, uuid.UUID(crowded["id"]), status=AutomationRunStatus.RUNNING
            )

        below = await manager.patch(
            f"{POOLS}/{tight['id']}", json={"max_concurrent_runs": 1}
        )
        assert below.status_code == 200, below.text
        assert below.json()["max_concurrent_runs"] == 1
        assert below.json()["running_count"] == 2

        raised = await manager.patch(
            f"{POOLS}/{tight['id']}", json={"max_concurrent_runs": 5}
        )
        assert raised.status_code == 200
        assert raised.json()["max_concurrent_runs"] == 5


async def test_pool_counts_include_deferred_and_archived_runs(pool_db):
    async with _client_for(MANAGER) as manager:
        busy = await _api_create_pool(manager, "busy", 3)
        await _api_create_pool(manager, "idle", 2)
        active = await _api_create_raw(
            manager, "Active", concurrency_pool_id=busy["id"]
        )
        archived = await _api_create_raw(
            manager, "Archived", concurrency_pool_id=busy["id"]
        )
        archived_delete = await manager.delete(f"{BASE}/{archived['id']}")
        assert archived_delete.status_code == 204, archived_delete.text

    active_id = uuid.UUID(active["id"])
    archived_id = uuid.UUID(archived["id"])
    now = utcnow()
    for _ in range(2):
        await _insert_run(pool_db, active_id, status=AutomationRunStatus.RUNNING)
    await _insert_run(
        pool_db,
        active_id,
        status=AutomationRunStatus.PENDING,
        deferred_until=now + timedelta(minutes=5),
        deferral_count=1,
    )
    await _insert_run(pool_db, active_id, status=AutomationRunStatus.PENDING)
    await _insert_run(pool_db, active_id, status=AutomationRunStatus.COMPLETED)
    await _insert_run(pool_db, archived_id, status=AutomationRunStatus.RUNNING)
    await _insert_run(pool_db, archived_id, status=AutomationRunStatus.PENDING)

    async with _client_for(MANAGER) as manager:
        items = {
            item["name"]: item for item in (await manager.get(POOLS)).json()["items"]
        }
        assert (items["busy"]["running_count"], items["busy"]["pending_count"]) == (
            3,
            3,
        )
        assert items["busy"]["max_concurrent_runs"] == 3
        assert (items["idle"]["running_count"], items["idle"]["pending_count"]) == (
            0,
            0,
        )
        assert (items["idle"]["max_concurrent_runs"],) == (2,)


async def test_delete_pool_waits_for_archived_automations_running_runs(pool_db):
    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "archived-pool", 2)
        automation = await _api_create_raw(
            manager, "Archived member", concurrency_pool_id=pool["id"]
        )
    automation_id = uuid.UUID(automation["id"])
    running_id = await _insert_run(
        pool_db, automation_id, status=AutomationRunStatus.RUNNING
    )

    async with _client_for(MANAGER) as manager:
        assert (await manager.delete(f"{BASE}/{automation['id']}")).status_code == 204
        blocked = await manager.delete(f"{POOLS}/{pool['id']}")
        assert blocked.status_code == 409
        assert blocked.json()["detail"] == "Concurrency pool is in use"

    await _update_run(pool_db, running_id, status=AutomationRunStatus.COMPLETED)
    pending_id = await _insert_run(
        pool_db, automation_id, status=AutomationRunStatus.PENDING
    )

    async with _client_for(MANAGER) as manager:
        deleted = await manager.delete(f"{POOLS}/{pool['id']}")
        assert deleted.status_code == 204, deleted.text

    async with pool_db() as session:
        archived = await session.get(Automation, automation_id)
        assert archived is not None
        assert archived.deleted_at is not None
        assert archived.concurrency_pool_id is None
        run_ids = {
            row.id
            for row in (
                await session.scalars(
                    select(AutomationRun).where(
                        AutomationRun.automation_id == automation_id
                    )
                )
            ).all()
        }
        assert run_ids == {running_id, pending_id}


async def test_api_race_duplicate_pool_name_has_one_winner(pool_client):
    for round_number in range(5):
        name = f"race-{round_number}"
        body = {"name": name, "max_concurrent_runs": 2}
        first, second = await asyncio.gather(
            pool_client.post(POOLS, json=body),
            pool_client.post(POOLS, json=body),
        )
        assert sorted([first.status_code, second.status_code]) == [201, 409], (
            first.text,
            second.text,
        )
        conflict = first if first.status_code == 409 else second
        assert conflict.json()["detail"] == "Concurrency pool name already exists"
        matches = [
            item
            for item in (await pool_client.get(POOLS)).json()["items"]
            if item["name"] == name
        ]
        assert len(matches) == 1


async def test_api_race_pool_assignment_against_delete(pool_client):
    for round_number in range(10):
        pool = await _api_create_pool(pool_client, f"race-pool-{round_number}", 1)
        automation = await _api_create_raw(pool_client, f"Race member {round_number}")

        deleted, assigned = await asyncio.gather(
            pool_client.delete(f"{POOLS}/{pool['id']}"),
            pool_client.patch(
                f"{BASE}/{automation['id']}",
                json={"concurrency_pool_id": pool["id"]},
            ),
        )
        outcome = (deleted.status_code, assigned.status_code)
        assert outcome in {(204, 404), (409, 200)}, (deleted.text, assigned.text)

        current = (await pool_client.get(f"{BASE}/{automation['id']}")).json()
        listed_ids = {
            item["id"] for item in (await pool_client.get(POOLS)).json()["items"]
        }
        if outcome == (204, 404):
            assert assigned.json()["detail"] == "Concurrency pool not found"
            assert current["concurrency_pool_id"] is None
            assert pool["id"] not in listed_ids
        else:
            assert deleted.json()["detail"] == "Concurrency pool is in use"
            assert current["concurrency_pool_id"] == pool["id"]
            detached = await pool_client.patch(
                f"{BASE}/{automation['id']}", json={"concurrency_pool_id": None}
            )
            assert detached.status_code == 200
            assert (
                await pool_client.delete(f"{POOLS}/{pool['id']}")
            ).status_code == 204


@pytest.fixture
def pool_preset_store(monkeypatch):
    from openhands.automation import preset_router

    store = MagicMock()
    store._storage = {}

    async def _write_stream(
        path: str,
        stream: AsyncIterator[bytes],
        max_size: int | None = None,
        content_type: str = "application/octet-stream",
    ) -> int:
        content = b""
        async for chunk in stream:
            content += chunk
        store._storage[path] = content
        return len(content)

    store.write_stream = AsyncMock(side_effect=_write_stream)
    store.read = MagicMock(side_effect=lambda path: store._storage[path])
    store.delete = MagicMock(side_effect=lambda path: store._storage.pop(path, None))
    monkeypatch.setattr(preset_router, "get_file_store", lambda: store)
    return store


async def _seed_prompt_automation(session_factory, store, prompt: str):
    upload_id = uuid.uuid4()
    storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, upload_id)
    store._storage[storage_path] = _generate_tarball(prompt)
    tarball_path = build_internal_url(upload_id)
    automation_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            TarballUpload(
                id=upload_id,
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="seed-upload",
                status=UploadStatus.COMPLETED,
                storage_path=storage_path,
            )
        )
        session.add(
            Automation(
                id=automation_id,
                user_id=TEST_USER_ID,
                created_by_user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="Preset Automation",
                prompt=prompt,
                trigger=CRON,
                tarball_path=tarball_path,
                setup_script_path="setup.sh",
                entrypoint=".venv/bin/python main.py",
                preset_metadata={"preset_type": "prompt", "prompt": prompt},
                state=AutomationState.ACTIVE,
                enabled=True,
            )
        )
        await session.commit()
    return automation_id, tarball_path, storage_path


async def test_combination_prompt_and_pool_update_is_atomic(pool_db, pool_preset_store):
    async with _client_for(MANAGER) as manager:
        pool_a = await _api_create_pool(manager, "pool-a", 2)
        pool_b = await _api_create_pool(manager, "pool-b", 2)

    automation_id, original_tarball, old_storage = await _seed_prompt_automation(
        pool_db, pool_preset_store, "Original prompt"
    )
    async with _client_for(MANAGER) as manager:
        assigned = await manager.patch(
            f"{BASE}/{automation_id}", json={"concurrency_pool_id": pool_a["id"]}
        )
        assert assigned.status_code == 200, assigned.text

    running_id = await _insert_run(
        pool_db, automation_id, status=AutomationRunStatus.RUNNING
    )

    async with _client_for(MANAGER) as manager:
        conflict = await manager.patch(
            f"{BASE}/{automation_id}",
            json={"prompt": "Changed prompt", "concurrency_pool_id": pool_b["id"]},
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"] == (
            "Cannot change concurrency pool while runs are running"
        )
        fetched = (await manager.get(f"{BASE}/{automation_id}")).json()
        assert fetched["prompt"] == "Original prompt"
        assert fetched["tarball_path"] == original_tarball
        assert fetched["concurrency_pool_id"] == pool_a["id"]

        writes_before = pool_preset_store.write_stream.call_count
        unknown = await manager.patch(
            f"{BASE}/{automation_id}",
            json={"prompt": "Changed prompt", "concurrency_pool_id": str(uuid.uuid4())},
        )
        assert unknown.status_code == 404, unknown.text
        assert unknown.json()["detail"] == "Concurrency pool not found"
        assert pool_preset_store.write_stream.call_count == writes_before
        fetched = (await manager.get(f"{BASE}/{automation_id}")).json()
        assert fetched["prompt"] == "Original prompt"
        assert fetched["tarball_path"] == original_tarball
        assert fetched["concurrency_pool_id"] == pool_a["id"]

    async with pool_db() as session:
        uploads = (await session.scalars(select(TarballUpload))).all()
        assert len(uploads) == 1
        assert uploads[0].deleted_at is None
    assert set(pool_preset_store._storage) == {old_storage}

    await _update_run(pool_db, running_id, status=AutomationRunStatus.COMPLETED)

    async with _client_for(MANAGER) as manager:
        updated = await manager.patch(
            f"{BASE}/{automation_id}",
            json={"prompt": "Changed prompt", "concurrency_pool_id": pool_b["id"]},
        )
        assert updated.status_code == 200, updated.text
        data = updated.json()
        assert data["prompt"] == "Changed prompt"
        assert data["concurrency_pool_id"] == pool_b["id"]
        assert data["tarball_path"] != original_tarball

    async with pool_db() as session:
        uploads = (await session.scalars(select(TarballUpload))).all()
        assert len(uploads) == 2
        assert sum(upload.deleted_at is not None for upload in uploads) == 1
    assert old_storage not in pool_preset_store._storage


async def test_normal_create_update_with_factory_keeps_pool(pool_client):
    factory = await pool_client.post(FACTORIES, json={"name": "Software Factory"})
    assert factory.status_code == 201, factory.text
    factory_id = factory.json()["id"]
    pool_a = await _api_create_pool(pool_client, "pool-a", 2)
    pool_b = await _api_create_pool(pool_client, "pool-b", 2)

    created = await _api_create_raw(
        pool_client,
        "Factory member",
        factory_id=factory_id,
        concurrency_pool_id=pool_a["id"],
    )
    assert created["factory_id"] == factory_id
    assert created["concurrency_pool_id"] == pool_a["id"]

    factories = (await pool_client.get(FACTORIES)).json()["factories"]
    assert (
        next(item for item in factories if item["id"] == factory_id)["automation_count"]
        == 1
    )

    renamed = await pool_client.patch(
        f"{BASE}/{created['id']}", json={"name": "Renamed member"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["factory_id"] == factory_id
    assert renamed.json()["concurrency_pool_id"] == pool_a["id"]

    moved_pool = await pool_client.patch(
        f"{BASE}/{created['id']}", json={"concurrency_pool_id": pool_b["id"]}
    )
    assert moved_pool.status_code == 200, moved_pool.text
    assert moved_pool.json()["factory_id"] == factory_id
    assert moved_pool.json()["concurrency_pool_id"] == pool_b["id"]

    left_factory = await pool_client.patch(
        f"{BASE}/{created['id']}", json={"factory_id": None}
    )
    assert left_factory.status_code == 200
    assert left_factory.json()["factory_id"] is None
    assert left_factory.json()["concurrency_pool_id"] == pool_b["id"]

    unpooled = await _api_create_raw(pool_client, "Plain", factory_id=factory_id)
    assert unpooled["factory_id"] == factory_id
    assert unpooled["concurrency_pool_id"] is None


async def test_automation_pool_field_rejects_non_uuid(pool_client):
    automation = await _api_create_raw(pool_client, "Strict pool")
    for value in ("not-a-uuid", 12):
        create = await pool_client.post(
            BASE, json=_api_raw_body("Invalid", concurrency_pool_id=value)
        )
        assert create.status_code == 422, create.text
        patch = await pool_client.patch(
            f"{BASE}/{automation['id']}", json={"concurrency_pool_id": value}
        )
        assert patch.status_code == 422, patch.text
    current = await pool_client.get(f"{BASE}/{automation['id']}")
    assert current.json()["concurrency_pool_id"] is None


async def test_git_sync_does_not_export_or_overwrite_the_pool(pool_db):
    async with pool_db() as session:
        pool = ConcurrencyPool(
            org_id=TEST_ORG_ID, name="local-pool", max_concurrent_runs=2
        )
        session.add(pool)
        await session.flush()
        pool_id = pool.id
        automation = Automation(
            id=uuid.uuid4(),
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Synced",
            trigger=CRON,
            tarball_path="https://example.com/automation.tar.gz",
            entrypoint="python main.py",
            concurrency_pool_id=pool_id,
        )
        files = serialize_automation(automation, None)
        assert "concurrency_pool_id" not in yaml.safe_load(
            files["automation.yaml"].decode()
        )
        deserialized = deserialize_automation(files)
        assert deserialized is not None

        await _create_automation_from_git(
            session,
            _Owner(TEST_USER_ID, TEST_ORG_ID),
            "synced",
            deserialized,
            files,
            "head-1",
            [],
        )
        await session.flush()
        created = await session.scalar(
            select(Automation).where(
                Automation.org_id == TEST_ORG_ID, Automation.name == "Synced"
            )
        )
        state = await session.scalar(select(AutomationGitSyncState))
        assert created is not None and state is not None
        created_id = created.id
        await session.commit()

    async with _client_for(MANAGER) as client:
        changed_pool = await client.patch(
            f"{BASE}/{created_id}", json={"concurrency_pool_id": str(pool_id)}
        )
        assert changed_pool.status_code == 200, changed_pool.text

    async with pool_db() as session:
        state = await session.get(AutomationGitSyncState, created_id)
        assert state is not None and not state.dirty

        changed = yaml.safe_load(files["automation.yaml"].decode())
        changed["name"] = "Renamed in git"
        changed_files = {**files, "automation.yaml": yaml.safe_dump(changed).encode()}
        changed_deserialized = deserialize_automation(changed_files)
        assert changed_deserialized is not None
        await _update_automation_from_git(
            session, state, changed_deserialized, changed_files, "head-2", []
        )
        await session.commit()

    async with pool_db() as session:
        updated = await session.get(Automation, created_id)
        assert updated is not None
        assert updated.name == "Renamed in git"
        assert updated.concurrency_pool_id == pool_id
        exported = yaml.safe_load(
            serialize_automation(updated, None)["automation.yaml"].decode()
        )
        assert "concurrency_pool_id" not in exported


async def test_pool_wait_details_redaction_and_manual_dispatch(pool_db):
    details = {"name": "workers", "running_count": 1, "max_concurrent_runs": 1}
    redacted = {"name": None, "running_count": None, "max_concurrent_runs": None}

    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "workers", 1)
        automation = await _api_create_raw(
            manager, "Pooled", concurrency_pool_id=pool["id"]
        )

    automation_id = uuid.UUID(automation["id"])
    await _insert_run(pool_db, automation_id, status=AutomationRunStatus.RUNNING)

    async with _client_for(MANAGER) as manager:
        dispatched = await manager.post(f"{BASE}/{automation['id']}/dispatch")
        assert dispatched.status_code == 201, dispatched.text
        run = dispatched.json()
        run_id = uuid.UUID(run["id"])
        assert run["status"] == "PENDING"
        assert run["pool_wait"] == details
        assert run["current_phase"] is None
        assert run["deferred_until"] is None
        assert run["started_at"] is None
        assert run["timeout_at"] is None

        listed = await _runs_by_id(manager, automation_id)
        assert listed[run_id]["pool_wait"] == details
        assert listed[run_id]["status"] == "PENDING"
        assert len(listed) >= 1

    async with pool_db() as session:
        stored = await session.get(AutomationRun, run_id)
        assert stored is not None
        assert stored.status == AutomationRunStatus.PENDING
        assert stored.deferral_count == 0
        assert stored.deferred_until is None
        assert stored.started_at is None
        assert stored.timeout_at is None
        assert stored.current_phase is None

    async with _client_for(MEMBER) as member:
        member_view = await _runs_by_id(member, automation_id)
        assert member_view[run_id]["pool_wait"] == redacted

    async with _client_for(MANAGER) as manager:
        member_pool = await _api_create_pool(manager, "members-pool", 1)
    async with _client_for(MEMBER) as member:
        owned = await _api_create_raw(member, "Member owned")
        assert owned["concurrency_pool_id"] is None
    owned_id = uuid.UUID(owned["id"])
    async with _client_for(MANAGER) as manager:
        assigned = await manager.patch(
            f"{BASE}/{owned['id']}",
            json={"concurrency_pool_id": member_pool["id"]},
        )
        assert assigned.status_code == 200
    await _insert_run(pool_db, owned_id, status=AutomationRunStatus.RUNNING)

    async with _client_for(MEMBER) as member:
        member_dispatch = await member.post(f"{BASE}/{owned['id']}/dispatch")
        assert member_dispatch.status_code == 201, member_dispatch.text
        member_run_id = uuid.UUID(member_dispatch.json()["id"])
        assert member_dispatch.json()["pool_wait"] == redacted
        member_runs = await _runs_by_id(member, owned_id)
        assert member_runs[member_run_id]["pool_wait"] == redacted

    async with _client_for(MANAGER) as manager:
        manager_runs = await _runs_by_id(manager, owned_id)
        assert manager_runs[member_run_id]["pool_wait"] == {
            "name": "members-pool",
            "running_count": 1,
            "max_concurrent_runs": 1,
        }


async def test_pool_wait_null_for_unpooled_and_free_pools(pool_db):
    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "free", 2)
        pooled = await _api_create_raw(
            manager, "Pooled", concurrency_pool_id=pool["id"]
        )
        unpooled = await _api_create_raw(manager, "Unpooled")

    pooled_id = uuid.UUID(pooled["id"])
    unpooled_id = uuid.UUID(unpooled["id"])
    await _insert_run(pool_db, pooled_id, status=AutomationRunStatus.RUNNING)
    grouped_pending = await _insert_run(
        pool_db, pooled_id, status=AutomationRunStatus.PENDING
    )
    unpooled_pending = await _insert_run(
        pool_db, unpooled_id, status=AutomationRunStatus.PENDING
    )

    async with _client_for(MANAGER) as manager:
        pooled_runs = await _runs_by_id(manager, pooled_id)
        assert pooled_runs[grouped_pending]["pool_wait"] is None
        unpooled_runs = await _runs_by_id(manager, unpooled_id)
        assert unpooled_runs[unpooled_pending]["pool_wait"] is None


async def test_pool_wait_conditions_status_deferral_and_lifecycle(pool_db):
    details = {"name": "gate", "running_count": 1, "max_concurrent_runs": 1}
    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "gate", 1)
        automation = await _api_create_raw(
            manager, "Gated", concurrency_pool_id=pool["id"]
        )
    automation_id = uuid.UUID(automation["id"])

    running_id = await _insert_run(
        pool_db, automation_id, status=AutomationRunStatus.RUNNING
    )
    normal_id = await _insert_run(
        pool_db,
        automation_id,
        status=AutomationRunStatus.PENDING,
        current_phase="Preparing",
    )
    future_id = await _insert_run(
        pool_db,
        automation_id,
        status=AutomationRunStatus.PENDING,
        deferred_until=utcnow() + timedelta(minutes=5),
        deferral_count=2,
    )
    past_id = await _insert_run(
        pool_db,
        automation_id,
        status=AutomationRunStatus.PENDING,
        deferred_until=utcnow() - timedelta(minutes=5),
    )
    terminal_ids = {}
    for status in (
        AutomationRunStatus.COMPLETED,
        AutomationRunStatus.FAILED,
        AutomationRunStatus.CANCELLED,
        AutomationRunStatus.SKIPPED,
    ):
        terminal_ids[status] = await _insert_run(pool_db, automation_id, status=status)

    async with _client_for(MANAGER) as manager:
        runs = await _runs_by_id(manager, automation_id)
        assert runs[normal_id]["pool_wait"] == details
        assert runs[normal_id]["current_phase"] == "Preparing"
        assert runs[past_id]["pool_wait"] == details
        assert runs[future_id]["pool_wait"] is None
        assert runs[future_id]["deferred_until"] is not None
        assert runs[running_id]["pool_wait"] is None
        for terminal_id in terminal_ids.values():
            assert runs[terminal_id]["pool_wait"] is None

    async with pool_db() as session:
        normal = await session.get(AutomationRun, normal_id)
        future = await session.get(AutomationRun, future_id)
        assert normal is not None and future is not None
        assert normal.status == AutomationRunStatus.PENDING
        assert normal.current_phase == "Preparing"
        assert normal.deferred_until is None
        assert normal.deferral_count == 0
        assert future.status == AutomationRunStatus.PENDING
        assert future.deferral_count == 2
        assert future.deferred_until is not None

    await _update_run(
        pool_db, future_id, deferred_until=utcnow() - timedelta(seconds=1)
    )
    async with _client_for(MANAGER) as manager:
        runs = await _runs_by_id(manager, automation_id)
        assert runs[future_id]["status"] == "PENDING"
        assert runs[future_id]["pool_wait"] == details

    await _update_run(pool_db, normal_id, status=AutomationRunStatus.RUNNING)
    async with _client_for(MANAGER) as manager:
        runs = await _runs_by_id(manager, automation_id)
        assert runs[normal_id]["status"] == "RUNNING"
        assert runs[normal_id]["pool_wait"] is None
        assert runs[past_id]["pool_wait"] == {
            "name": "gate",
            "running_count": 2,
            "max_concurrent_runs": 1,
        }

    await _update_run(pool_db, running_id, status=AutomationRunStatus.COMPLETED)
    await _update_run(pool_db, normal_id, status=AutomationRunStatus.COMPLETED)
    async with _client_for(MANAGER) as manager:
        runs = await _runs_by_id(manager, automation_id)
        assert runs[normal_id]["status"] == "COMPLETED"
        assert runs[normal_id]["pool_wait"] is None
        assert runs[past_id]["pool_wait"] is None
        assert runs[future_id]["pool_wait"] is None


async def test_pool_wait_ignores_a_global_limit_when_the_pool_has_room(
    pool_db, monkeypatch
):
    async with _client_for(MANAGER) as manager:
        pool = await _api_create_pool(manager, "room", 2)
        automation = await _api_create_raw(
            manager, "Room", concurrency_pool_id=pool["id"]
        )
    automation_id = uuid.UUID(automation["id"])
    await _insert_run(pool_db, automation_id, status=AutomationRunStatus.RUNNING)
    pending_id = await _insert_run(
        pool_db, automation_id, status=AutomationRunStatus.PENDING
    )

    monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "1")
    clear_config_cache()
    try:
        async with _client_for(MANAGER) as manager:
            runs = await _runs_by_id(manager, automation_id)
            assert runs[pending_id]["pool_wait"] is None

        await _insert_run(pool_db, automation_id, status=AutomationRunStatus.RUNNING)
        async with _client_for(MANAGER) as manager:
            runs = await _runs_by_id(manager, automation_id)
            assert runs[pending_id]["pool_wait"] == {
                "name": "room",
                "running_count": 2,
                "max_concurrent_runs": 2,
            }
    finally:
        clear_config_cache()


ROOT = Path(__file__).resolve().parents[1]


def _migrate(url: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "AUTOMATION_DB_URL": url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"alembic {args} failed: {result.stderr}"
    return result.stdout + result.stderr


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def _engine(url: str):
    engine = create_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def _uuid_value(engine, value: uuid.UUID):
    # SQLite stores a Uuid as 32 hex digits; PostgreSQL has a native type.
    return value.hex if engine.dialect.name == "sqlite" else value


def _revision(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()


def _insert_history(engine) -> uuid.UUID:
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()
    runs = (
        (uuid.uuid4(), first_id, "RUNNING", "manual"),
        (uuid.uuid4(), first_id, "COMPLETED", "cron"),
        (uuid.uuid4(), second_id, "PENDING", "event"),
    )
    with engine.begin() as conn:
        for automation_id, name in ((first_id, "legacy-a"), (second_id, "legacy-b")):
            conn.execute(
                text(
                    "INSERT INTO automations "
                    "(id, user_id, created_by_user_id, org_id, name, trigger, "
                    "tarball_path, entrypoint, enabled) "
                    "VALUES (:id, :user_id, :created_by_user_id, :org_id, :name, "
                    "'{}', :tarball_path, :entrypoint, :enabled)"
                ),
                {
                    "id": _uuid_value(engine, automation_id),
                    "user_id": _uuid_value(engine, uuid.uuid4()),
                    "created_by_user_id": _uuid_value(engine, uuid.uuid4()),
                    "org_id": _uuid_value(engine, uuid.uuid4()),
                    "name": name,
                    "tarball_path": "s3://bucket/code.tar.gz",
                    "entrypoint": "run",
                    "enabled": True,
                },
            )
        for run_id, automation_id, status, trigger_source in runs:
            conn.execute(
                text(
                    "INSERT INTO automation_runs "
                    "(id, automation_id, status, trigger_source) "
                    "VALUES (:id, :automation_id, :status, :trigger_source)"
                ),
                {
                    "id": _uuid_value(engine, run_id),
                    "automation_id": _uuid_value(engine, automation_id),
                    "status": status,
                    "trigger_source": trigger_source,
                },
            )
    return first_id


def _history(engine) -> tuple[list[dict], list[dict]]:
    with engine.connect() as conn:
        automations = [
            dict(row._mapping)
            for row in conn.execute(text("SELECT * FROM automations ORDER BY id"))
        ]
        runs = [
            dict(row._mapping)
            for row in conn.execute(text("SELECT * FROM automation_runs ORDER BY id"))
        ]
    return automations, runs


def _without_pool_column(rows: list[dict]) -> list[dict]:
    return [
        {key: value for key, value in row.items() if key != "concurrency_pool_id"}
        for row in rows
    ]


def _add_pool(engine, pool_id, org_id, name: str, max_concurrent_runs: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO concurrency_pools "
                "(id, org_id, name, max_concurrent_runs) "
                "VALUES (:id, :org_id, :name, :max_concurrent_runs)"
            ),
            {
                "id": _uuid_value(engine, pool_id),
                "org_id": _uuid_value(engine, org_id),
                "name": name,
                "max_concurrent_runs": max_concurrent_runs,
            },
        )


def _assign_pool(engine, automation_id, pool_id) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE automations SET concurrency_pool_id = :pool_id "
                "WHERE id = :automation_id"
            ),
            {
                "pool_id": _uuid_value(engine, pool_id),
                "automation_id": _uuid_value(engine, automation_id),
            },
        )


def _assert_concurrency_pool_schema(engine) -> None:
    inspector = inspect(engine)
    assert "concurrency_pools" in inspector.get_table_names()

    pool_columns = {
        column["name"]: column for column in inspector.get_columns("concurrency_pools")
    }
    required_pool_columns = {"id", "org_id", "name", "max_concurrent_runs"}
    assert required_pool_columns <= pool_columns.keys()
    for column_name in required_pool_columns:
        assert pool_columns[column_name]["nullable"] is False
    assert pool_columns["name"]["type"].length == 80
    assert inspector.get_pk_constraint("concurrency_pools")["constrained_columns"] == [
        "id"
    ]

    automation_columns = {
        column["name"]: column for column in inspector.get_columns("automations")
    }
    assert "concurrency_pool_id" in automation_columns
    assert automation_columns["concurrency_pool_id"]["nullable"] is True
    assert any(
        index["column_names"] == ["concurrency_pool_id"]
        for index in inspector.get_indexes("automations")
    )
    pool_foreign_keys = [
        foreign_key
        for foreign_key in inspector.get_foreign_keys("automations")
        if foreign_key["constrained_columns"] == ["concurrency_pool_id"]
    ]
    assert len(pool_foreign_keys) == 1
    pool_foreign_key = pool_foreign_keys[0]
    assert pool_foreign_key["referred_table"] == "concurrency_pools"
    assert pool_foreign_key["referred_columns"] == ["id"]
    if engine.dialect.name == "sqlite":
        # Inspector does not recover ON DELETE for inline SQLite references.
        with engine.connect() as conn:
            action = conn.scalar(
                text(
                    "SELECT on_delete FROM pragma_foreign_key_list('automations') "
                    "WHERE \"from\" = 'concurrency_pool_id'"
                )
            )
    else:
        action = pool_foreign_key["options"]["ondelete"]
    assert action == "SET NULL"


@pytest.fixture(params=["sqlite", "postgresql"])
def concurrency_pool_db_url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'concurrency-pools-055.db'}"
        return
    server = (
        request.getfixturevalue("postgres_container")
        .get_connection_url()
        .replace("postgresql+psycopg2://", "postgresql+pg8000://")
    )
    name = f"concurrency_pools_055_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield f"{server.rsplit('/', 1)[0]}/{name}"
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


def test_upgrade_from_054_keeps_existing_history(concurrency_pool_db_url):
    _migrate(concurrency_pool_db_url, "upgrade", "054")
    engine = _engine(concurrency_pool_db_url)
    try:
        _insert_history(engine)
        baseline_automations, baseline_runs = _history(engine)

        _migrate(concurrency_pool_db_url, "upgrade", "055")

        assert _revision(engine) == "055"
        _assert_concurrency_pool_schema(engine)
        automations, runs = _history(engine)
        assert [row["concurrency_pool_id"] for row in automations] == [None, None]
        assert _without_pool_column(automations) == baseline_automations
        assert runs == baseline_runs
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM concurrency_pools")
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_pool_constraints_and_deleting_a_pool_unassigns_its_automation(
    concurrency_pool_db_url,
):
    _migrate(concurrency_pool_db_url, "upgrade", "055")
    engine = _engine(concurrency_pool_db_url)
    try:
        automation_id = _insert_history(engine)
        shared_org = uuid.uuid4()
        other_org = uuid.uuid4()
        pool_id = uuid.uuid4()
        _add_pool(engine, pool_id, shared_org, "shared", 2)
        _add_pool(engine, uuid.uuid4(), other_org, "shared", 2)

        with pytest.raises(IntegrityError):
            _add_pool(engine, uuid.uuid4(), shared_org, "shared", 2)
        for invalid_limit in (0, -1):
            # pg8000 maps CHECK violations (23514) to ProgrammingError.
            with pytest.raises(
                (IntegrityError, ProgrammingError),
                match="ck_concurrency_pools_max_concurrent_runs_positive",
            ):
                _add_pool(
                    engine,
                    uuid.uuid4(),
                    shared_org,
                    f"invalid-{invalid_limit}",
                    invalid_limit,
                )

        with pytest.raises(
            (IntegrityError, ProgrammingError), match="23503|FOREIGN KEY constraint"
        ):
            _assign_pool(engine, automation_id, uuid.uuid4())

        _assign_pool(engine, automation_id, pool_id)
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM concurrency_pools WHERE id = :pool_id"),
                {"pool_id": _uuid_value(engine, pool_id)},
            )
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT concurrency_pool_id FROM automations "
                        "WHERE id = :automation_id"
                    ),
                    {"automation_id": _uuid_value(engine, automation_id)},
                ).scalar_one()
                is None
            )
            assert (
                conn.execute(text("SELECT count(*) FROM automations")).scalar_one() == 2
            )
            assert (
                conn.execute(text("SELECT count(*) FROM automation_runs")).scalar_one()
                == 3
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM concurrency_pools")
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


def test_downgrade_and_reupgrade_preserve_history_and_reset_assignments(
    concurrency_pool_db_url,
):
    _migrate(concurrency_pool_db_url, "upgrade", "054")
    engine = _engine(concurrency_pool_db_url)
    try:
        automation_id = _insert_history(engine)
        baseline_automations, baseline_runs = _history(engine)

        _migrate(concurrency_pool_db_url, "upgrade", "055")
        pool_id = uuid.uuid4()
        _add_pool(engine, pool_id, uuid.uuid4(), "pool", 1)
        _assign_pool(engine, automation_id, pool_id)

        _migrate(concurrency_pool_db_url, "downgrade", "054")

        assert _revision(engine) == "054"
        inspector = inspect(engine)
        assert "concurrency_pools" not in inspector.get_table_names()
        assert "concurrency_pool_id" not in {
            column["name"] for column in inspector.get_columns("automations")
        }
        automations, runs = _history(engine)
        assert automations == baseline_automations
        assert runs == baseline_runs

        _migrate(concurrency_pool_db_url, "upgrade", "055")

        assert _revision(engine) == "055"
        _assert_concurrency_pool_schema(engine)
        automations, runs = _history(engine)
        assert all(row["concurrency_pool_id"] is None for row in automations)
        assert _without_pool_column(automations) == baseline_automations
        assert runs == baseline_runs
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM concurrency_pools")
                ).scalar_one()
                == 0
            )

        new_pool_id = uuid.uuid4()
        _add_pool(engine, new_pool_id, uuid.uuid4(), "after-reupgrade", 3)
        _assign_pool(engine, automation_id, new_pool_id)
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM automations "
                        "WHERE concurrency_pool_id IS NOT NULL"
                    )
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()
