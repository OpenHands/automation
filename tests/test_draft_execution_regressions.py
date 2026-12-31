"""Draft execution regressions that use SQLite instead of Docker."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openhands.automation import draft_router
from openhands.automation.app import app
from openhands.automation.auth import authenticate_request, create_http_client
from openhands.automation.db import (
    get_read_session,
    get_session,
    set_sqlite_mode,
    using_sqlite,
)
from openhands.automation.models import (
    Automation,
    AutomationDraft,
    AutomationRun,
    AutomationState,
    Base,
    ConcurrencyPool,
)
from openhands.automation.storage import get_file_store
from openhands.automation.storage.local import LocalFileStore
from openhands.automation.utils.change_events import bind_request


OTHER_USER_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


@pytest.fixture
async def async_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """Reuse the shared API fixtures with a self-contained SQLite database."""
    previous_sqlite_mode = using_sqlite()
    set_sqlite_mode(True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/drafts.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()
        set_sqlite_mode(previous_sqlite_mode)


@pytest.fixture(autouse=True)
def draft_storage(tmp_path: Path):
    store = LocalFileStore(str(tmp_path / "storage"))
    app.dependency_overrides[get_file_store] = lambda: store
    yield store
    app.dependency_overrides.pop(get_file_store, None)


@pytest.fixture
async def independent_client(
    async_engine, async_session_factory, mock_authenticated_user
) -> AsyncIterator[httpx.AsyncClient]:
    """API client whose requests each use their own committing DB session."""

    async def override_get_session(request: Request):
        async with async_session_factory() as session:
            bind_request(session, request)
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def override_authenticate():
        return mock_authenticated_user

    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_read_session] = override_get_session
    app.dependency_overrides[authenticate_request] = override_authenticate
    app.state.engine = async_engine
    app.state.session_factory = async_session_factory
    previous_http_client = getattr(app.state, "http_client", None)
    app.state.http_client = create_http_client()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.http_client.aclose()
        app.state.http_client = previous_http_client
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def _raw_body(version: str = "first") -> dict:
    return {
        "name": "Draft execution regression",
        "entrypoint": "python main.py",
        "tarball_path": f"https://example.com/{version}.tar.gz",
        "trigger": {"type": "cron", "schedule": "* * * * *", "timezone": "UTC"},
    }


async def _create_draft(client: httpx.AsyncClient) -> str:
    response = await client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1", "draft": _raw_body()},
    )
    assert response.status_code == 201, response.text
    assert response.json()["dispatchable"] is True, response.text
    return response.json()["id"]


async def _dispatch(client: httpx.AsyncClient, draft_id: str) -> dict:
    response = await client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")
    assert response.status_code == 201, response.text
    return response.json()


async def test_cron_draft_rejects_synthetic_event_payload(async_client, async_session):
    draft_id = await _create_draft(async_client)

    response = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch",
        json={"event_payload": {"type": "synthetic"}},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "event_payload can only be used with event-triggered drafts"
    )

    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert runs == []


@pytest.mark.parametrize("operation", ["dispatch", "activate"])
async def test_normal_api_cannot_bypass_current_draft_validation(
    async_client, operation
):
    draft_id = await _create_draft(async_client)
    first_run = await _dispatch(async_client, draft_id)
    changed = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}",
        json={"draft": {"name": "Now incomplete"}},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["dispatchable"] is False
    rejected = await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")
    assert rejected.status_code == 422, rejected.text

    automation_id = first_run["automation_id"]
    if operation == "dispatch":
        response = await async_client.post(
            f"/api/automation/v1/{automation_id}/dispatch"
        )
    else:
        response = await async_client.patch(
            f"/api/automation/v1/{automation_id}", json={"state": "ACTIVE"}
        )
    assert response.status_code == 422, (
        f"The ordinary {operation} API accepted stale executable configuration "
        f"although the current draft is incomplete: {response.status_code}"
    )
    assert response.json()["detail"] == rejected.json()["detail"]


async def test_normal_api_cannot_make_draft_artifact_inactive_then_active(
    async_client, async_session
):
    draft_id = await _create_draft(async_client)
    first_run = await _dispatch(async_client, draft_id)
    automation_id = first_run["automation_id"]

    direct_activation = await async_client.patch(
        f"/api/automation/v1/{automation_id}", json={"state": "ACTIVE"}
    )
    assert direct_activation.status_code == 409, direct_activation.text

    changed = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}", json={"draft": {"name": "Incomplete"}}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["dispatchable"] is False

    inactive = await async_client.patch(
        f"/api/automation/v1/{automation_id}", json={"state": "INACTIVE"}
    )
    assert inactive.status_code == 422, inactive.text

    active = await async_client.patch(
        f"/api/automation/v1/{automation_id}", json={"state": "ACTIVE"}
    )
    assert active.status_code == 422, active.text

    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert draft is not None
    assert automation is not None
    assert draft.materialized_automation_id == automation.id
    assert automation.state == AutomationState.DRAFT

    deleted = await async_client.delete(f"/api/automation/v1/drafts/{draft_id}")
    assert deleted.status_code == 204, deleted.text

    await async_session.refresh(draft)
    await async_session.refresh(automation)
    assert draft.deleted_at is not None
    assert automation.deleted_at == draft.deleted_at
    assert automation.state == AutomationState.DRAFT


async def test_only_draft_creator_can_mutate_or_dispatch_materialized_draft(
    async_client, async_session, mock_authenticated_user
):
    draft_id = await _create_draft(async_client)
    first_run = await _dispatch(async_client, draft_id)
    automation_id = first_run["automation_id"]

    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert draft is not None
    assert automation is not None
    assert draft.user_id == mock_authenticated_user.user_id
    assert automation.user_id == mock_authenticated_user.user_id

    mock_authenticated_user.user_id = OTHER_USER_ID

    edited = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}",
        json={"draft": _raw_body("second")},
    )
    assert edited.status_code == 404, edited.text

    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert dispatched.status_code == 404, dispatched.text

    deleted = await async_client.delete(f"/api/automation/v1/drafts/{draft_id}")
    assert deleted.status_code == 404, deleted.text

    await async_session.refresh(draft)
    await async_session.refresh(automation)
    assert draft.deleted_at is None
    assert draft.draft_body == {**_raw_body(), "tags": []}
    assert automation.tarball_path == _raw_body()["tarball_path"]
    assert automation.user_id != mock_authenticated_user.user_id

    runs = (
        (
            await async_session.execute(
                select(AutomationRun).where(
                    AutomationRun.automation_id == automation.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert [run.id for run in runs] == [uuid.UUID(first_run["id"])]


async def test_raw_draft_tags_survive_dispatch_and_updates(async_client):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1",
            "draft": {**_raw_body(), "tags": [" TEAM ", "team", "qa"]},
        },
    )
    assert response.status_code == 201, response.text
    draft_id = response.json()["id"]
    automation_id = None
    for tags, expected in [
        (None, ["team", "qa"]),
        (["Updated"], ["updated"]),
        ([], []),
    ]:
        if tags is not None:
            response = await async_client.patch(
                f"/api/automation/v1/drafts/{draft_id}",
                json={"draft": {**_raw_body(), "tags": tags}},
            )
            assert response.status_code == 200, response.text
        run = await _dispatch(async_client, draft_id)
        if automation_id is not None:
            assert run["automation_id"] == automation_id
        automation_id = run["automation_id"]
        response = await async_client.get(f"/api/automation/v1/{automation_id}")
        assert response.status_code == 200, response.text
        assert response.json()["tags"] == expected


async def test_materialized_draft_pool_blocks_deletion_until_draft_deleted(
    async_client, async_session, mock_authenticated_user
):
    pool = ConcurrencyPool(
        org_id=mock_authenticated_user.org_id,
        name="draft-pool",
        max_concurrent_runs=1,
    )
    async_session.add(pool)
    await async_session.commit()
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1",
            "draft": {**_raw_body(), "concurrency_pool_id": str(pool.id)},
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["dispatchable"] is True
    draft_id = created.json()["id"]
    run = await _dispatch(async_client, draft_id)
    automation_id = run["automation_id"]
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert automation is not None
    assert automation.concurrency_pool_id == pool.id

    blocked = await async_client.delete(
        f"/api/automation/v1/concurrency-pools/{pool.id}"
    )

    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == "Concurrency pool is in use"

    deleted = await async_client.delete(f"/api/automation/v1/drafts/{draft_id}")
    assert deleted.status_code == 204, deleted.text
    await async_session.refresh(automation)
    assert automation.deleted_at is not None

    freed = await async_client.delete(f"/api/automation/v1/concurrency-pools/{pool.id}")
    assert freed.status_code == 204, freed.text


async def test_concurrent_first_dispatches_reuse_one_materialized_pool_draft(
    independent_client,
    async_session_factory,
    mock_authenticated_user,
    monkeypatch,
):
    async with async_session_factory() as setup:
        pool = ConcurrencyPool(
            org_id=mock_authenticated_user.org_id,
            name="draft-race-pool",
            max_concurrent_runs=2,
        )
        setup.add(pool)
        await setup.commit()
        pool_id = pool.id

    created = await independent_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1",
            "draft": {**_raw_body(), "concurrency_pool_id": str(pool_id)},
        },
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]

    # Hold both first dispatches after their remote/artifact staging, before
    # admission, so the old unconditional "no materialized automation" check
    # would race and create two automations.
    barrier = asyncio.Barrier(2)
    stage_raw_draft = draft_router._materialize_raw_draft

    async def staged_raw_draft(*args, **kwargs):
        values = await stage_raw_draft(*args, **kwargs)
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return values

    monkeypatch.setattr(draft_router, "_materialize_raw_draft", staged_raw_draft)

    responses = await asyncio.gather(
        independent_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch"),
        independent_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch"),
    )
    for response in responses:
        assert response.status_code == 201, response.text

    automation_ids = {response.json()["automation_id"] for response in responses}
    assert len(automation_ids) == 1
    automation_id = uuid.UUID(automation_ids.pop())

    async with async_session_factory() as check:
        automations = (
            (
                await check.execute(
                    select(Automation).where(
                        Automation.org_id == mock_authenticated_user.org_id,
                        Automation.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [automation.id for automation in automations] == [automation_id]
        draft = await check.get(AutomationDraft, uuid.UUID(draft_id))
        assert draft is not None
        assert draft.materialized_automation_id == automation_id
        runs = (
            (
                await check.execute(
                    select(AutomationRun).where(
                        AutomationRun.automation_id == automation_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(runs) == 2

    deleted = await independent_client.delete(f"/api/automation/v1/drafts/{draft_id}")
    assert deleted.status_code == 204, deleted.text
    freed = await independent_client.delete(
        f"/api/automation/v1/concurrency-pools/{pool_id}"
    )
    assert freed.status_code == 204, freed.text
