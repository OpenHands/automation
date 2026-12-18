"""End-to-end factory outcome submission and read contracts."""

import uuid

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from openhands.automation.app import app
from openhands.automation.auth import authenticate_request, create_http_client
from openhands.automation.config import clear_config_cache
from openhands.automation.db import get_session
from openhands.automation.kv_router import _try_resolve_user
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    AutomationRun,
    AutomationRunStatus,
    Base,
    Factory,
)
from openhands.automation.outcome_router import MAX_OUTCOME_ROWS_PER_RUN
from openhands.automation.utils import utcnow
from openhands.automation.utils.change_events import bind_request
from openhands.automation.utils.kv import create_kv_token


@pytest.fixture
def outcome_auth(mock_authenticated_user, monkeypatch):
    monkeypatch.setenv("AUTOMATION_KV_SECRET", "outcome-test-secret-at-least-32-bytes")
    clear_config_cache()

    # External user authentication is not available in the test database.
    async def authenticated_user():
        return mock_authenticated_user

    app.dependency_overrides[_try_resolve_user] = authenticated_user
    yield
    app.dependency_overrides.pop(_try_resolve_user, None)
    clear_config_cache()


async def make_automation(session, user, *, factory=None, outcome_stream_name=None):
    automation = Automation(
        user_id=user.user_id,
        org_id=user.org_id,
        name="Outcomes",
        factory_id=factory.id if factory else None,
        outcome_stream_name=outcome_stream_name,
        trigger={"type": "cron", "schedule": "0 9 * * *"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="python3 main.py",
    )
    session.add(automation)
    await session.commit()
    return automation


async def test_factory_writes_validate_registry_and_keep_history(
    async_client, async_session, mock_authenticated_user, outcome_auth
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Review factory",
        outcome_keys={"score": {"type": "number"}, "approved": {"type": "boolean"}},
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    url = "/api/automation/v1/outcomes"
    submitted = await async_client.post(
        url,
        params={"automation_id": str(automation.id)},
        json={"values": [{"key": "score", "type": "number", "value": 42}]},
    )
    assert submitted.status_code == 201, submitted.text
    assert submitted.json() == {"stored": 1, "duplicates": 0}
    for body in (
        {"payload": {"unregistered": 1}},
        {"values": [{"key": "score", "type": "string", "value": "bad"}]},
        {
            "payload": {"approved": True},
            "values": [{"key": "score", "type": "number", "value": 1}],
        },
        {
            "values": [{"key": "score", "type": "number", "value": 1}],
            "source": "platform",
        },
    ):
        response = await async_client.post(
            url, params={"automation_id": str(automation.id)}, json=body
        )
        assert response.status_code == 422, response.text

    reads = f"/api/automation/v1/factories/{factory.id}/outcomes"
    response = await async_client.get(f"{reads}/values", params={"source": "user"})
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert response.json()["values"][0]["source"] == "user"
    response = await async_client.get(
        f"{reads}/aggregate",
        params={
            "key": "score",
            "operation": "sum",
            "automation_id": str(automation.id),
        },
    )
    assert response.json()["value"] == 42
    assert (
        await async_client.get(f"{reads}/values", params={"source": "agent"})
    ).json()["total"] == 0

    await async_session.delete(automation)
    await async_session.commit()
    persisted = await async_session.scalar(select(AutomationOutcomeValue))
    assert persisted is not None
    assert persisted.automation_id == automation.id
    assert persisted.factory_id == factory.id

    mock_authenticated_user.org_id = uuid.uuid4()
    assert (await async_client.get(f"{reads}/values")).status_code == 404


async def test_factory_outcome_reads_use_read_session(
    mock_authenticated_user, tmp_path
):
    primary_engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'primary.db'}"
    )
    read_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'read.db'}")
    missing = object()
    previous_overrides = app.dependency_overrides.copy()
    previous_http_client = getattr(app.state, "http_client", missing)
    previous_session_factory = getattr(app.state, "session_factory", missing)
    previous_read_session_factory = getattr(app.state, "read_session_factory", missing)
    http_client = create_http_client()
    app.state.http_client = http_client
    try:
        for engine in (primary_engine, read_engine):
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        primary_factory = async_sessionmaker(
            primary_engine, class_=AsyncSession, expire_on_commit=False
        )
        read_factory = async_sessionmaker(
            read_engine, class_=AsyncSession, expire_on_commit=False
        )
        app.state.session_factory = primary_factory
        app.state.read_session_factory = read_factory

        async def override_get_session(request: Request):
            async with primary_factory() as session:
                bind_request(session, request)
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        async def override_authenticate():
            return mock_authenticated_user

        app.dependency_overrides[get_session] = override_get_session
        app.dependency_overrides[authenticate_request] = override_authenticate

        factory = Factory(
            org_id=mock_authenticated_user.org_id,
            name="Read replica factory",
            outcome_keys={"score": {"type": "number"}},
        )
        async with primary_factory() as primary_session:
            primary_session.add(factory)
            await primary_session.commit()

        now = utcnow()
        async with read_factory() as read_session:
            read_session.add(
                AutomationOutcomeValue(
                    org_id=mock_authenticated_user.org_id,
                    factory_id=factory.id,
                    source="user",
                    key="score",
                    value_type="number",
                    numeric_value=7,
                    created_at=now,
                    effective_at=now,
                )
            )
            await read_session.commit()

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            reads = f"/api/automation/v1/factories/{factory.id}/outcomes"
            values = await client.get(f"{reads}/values", params={"key": "score"})
            assert values.status_code == 200, values.text
            assert values.json()["total"] == 1
            assert values.json()["values"][0]["numeric_value"] == 7

            aggregate = await client.get(
                f"{reads}/aggregate", params={"key": "score", "operation": "sum"}
            )
            assert aggregate.status_code == 200, aggregate.text
            assert aggregate.json()["value"] == 7
    finally:
        await http_client.aclose()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)
        for name, value in (
            ("http_client", previous_http_client),
            ("session_factory", previous_session_factory),
            ("read_session_factory", previous_read_session_factory),
        ):
            if value is missing:
                try:
                    delattr(app.state, name)
                except AttributeError:
                    pass
            else:
                setattr(app.state, name, value)
        for engine in (read_engine, primary_engine):
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.drop_all)
            await engine.dispose()


async def test_outcome_stream_names_are_attached_filtered_and_historical(
    async_client, async_session, mock_authenticated_user, outcome_auth
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Review factory",
        outcome_keys={"reviews_posted": {"type": "number"}},
    )
    async_session.add(factory)
    await async_session.commit()
    first = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="code-review",
    )
    second = await make_automation(
        async_session,
        mock_authenticated_user,
        factory=factory,
        outcome_stream_name="code-review",
    )
    unstreamed = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    url = "/api/automation/v1/outcomes"

    for automation, body in (
        (first, {"values": [{"key": "reviews_posted", "type": "number", "value": 1}]}),
        (second, {"payload": {"reviews_posted": 2}}),
        (unstreamed, {"payload": {"reviews_posted": 10}}),
    ):
        response = await async_client.post(
            url, params={"automation_id": str(automation.id)}, json=body
        )
        assert response.status_code == 201, response.text

    rejected = await async_client.post(
        url,
        params={"automation_id": str(first.id)},
        json={
            "values": [{"key": "reviews_posted", "type": "number", "value": 1}],
            "stream_name": "caller-injected",
        },
    )
    assert rejected.status_code == 422, rejected.text

    reads = f"/api/automation/v1/factories/{factory.id}/outcomes"
    filtered = await async_client.get(
        f"{reads}/values",
        params={"key": "reviews_posted", "stream_name": "code-review"},
    )
    assert filtered.status_code == 200, filtered.text
    filtered_body = filtered.json()
    assert filtered_body["total"] == 2
    assert {value["automation_id"] for value in filtered_body["values"]} == {
        str(first.id),
        str(second.id),
    }
    assert {value["stream_name"] for value in filtered_body["values"]} == {
        "code-review"
    }

    aggregate = await async_client.get(
        f"{reads}/aggregate",
        params={
            "key": "reviews_posted",
            "operation": "sum",
            "stream_name": "code-review",
        },
    )
    assert aggregate.status_code == 200, aggregate.text
    assert aggregate.json()["value"] == 3
    assert aggregate.json()["count"] == 2

    all_values = await async_client.get(
        f"{reads}/values", params={"key": "reviews_posted"}
    )
    assert all_values.status_code == 200, all_values.text
    assert all_values.json()["total"] == 3
    assert {value["stream_name"] for value in all_values.json()["values"]} == {
        "code-review",
        None,
    }
    all_aggregate = await async_client.get(
        f"{reads}/aggregate",
        params={"key": "reviews_posted", "operation": "sum"},
    )
    assert all_aggregate.json()["value"] == 13

    no_match = await async_client.get(
        f"{reads}/values",
        params={"key": "reviews_posted", "stream_name": "security-review"},
    )
    assert no_match.status_code == 200, no_match.text
    assert no_match.json() == {"values": [], "total": 0}
    for route, extra in (
        ("values", {}),
        ("aggregate", {"key": "reviews_posted", "operation": "sum"}),
    ):
        invalid = await async_client.get(
            f"{reads}/{route}", params={**extra, "stream_name": "Bad Stream"}
        )
        assert invalid.status_code == 422, invalid.text

    first.outcome_stream_name = "security-review"
    await async_session.commit()
    response = await async_client.post(
        url,
        params={"automation_id": str(first.id)},
        json={"payload": {"reviews_posted": 4}},
    )
    assert response.status_code == 201, response.text
    first.outcome_stream_name = None
    await async_session.commit()
    response = await async_client.post(
        url,
        params={"automation_id": str(first.id)},
        json={"payload": {"reviews_posted": 5}},
    )
    assert response.status_code == 201, response.text

    history = await async_client.get(
        f"{reads}/values",
        params={"key": "reviews_posted", "automation_id": str(first.id)},
    )
    assert history.status_code == 200, history.text
    assert [value["stream_name"] for value in reversed(history.json()["values"])] == [
        "code-review",
        "security-review",
        None,
    ]


async def test_run_token_cannot_impersonate_or_submit_without_factory(
    async_client, async_session, mock_authenticated_user, monkeypatch
):
    monkeypatch.setenv("AUTOMATION_KV_SECRET", "outcome-test-secret-at-least-32-bytes")
    clear_config_cache()

    async def no_user():
        return None

    app.dependency_overrides[_try_resolve_user] = no_user
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Factory",
        outcome_keys={"score": {"type": "number"}},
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
    url = "/api/automation/v1/outcomes"
    body = {"payload": {"score": 5}}
    try:
        response = await async_client.post(
            url, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 201, response.text
        stored = await async_session.scalar(select(AutomationOutcomeValue))
        assert stored.source == "agent" and stored.run_id == run.id
        assert stored.stream_name == "code-review"
        response = await async_client.post(
            url,
            json={**body, "run_id": str(uuid.uuid4())},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403
        unscoped = create_kv_token(
            "outcome-test-secret-at-least-32-bytes", automation.id
        )
        response = await async_client.post(
            url, json=body, headers={"Authorization": f"Bearer {unscoped}"}
        )
        assert response.status_code == 401
        factoryless = await make_automation(async_session, mock_authenticated_user)
        token = create_kv_token(
            "outcome-test-secret-at-least-32-bytes", factoryless.id, run.id
        )
        response = await async_client.post(
            url, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 409
    finally:
        clear_config_cache()
        app.dependency_overrides.pop(_try_resolve_user, None)


async def test_run_row_limit_rejects_additional_submissions(
    async_client, async_session, mock_authenticated_user, outcome_auth
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Limited factory",
        outcome_keys={"score": {"type": "number"}},
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    run = AutomationRun(automation_id=automation.id, status=AutomationRunStatus.RUNNING)
    async_session.add(run)
    await async_session.flush()
    async_session.add_all(
        AutomationOutcomeValue(
            org_id=factory.org_id,
            factory_id=factory.id,
            automation_id=automation.id,
            run_id=run.id,
            source="agent",
            key="score",
            value_type="number",
            numeric_value=1.0,
        )
        for _ in range(MAX_OUTCOME_ROWS_PER_RUN)
    )
    await async_session.commit()

    token = create_kv_token(
        "outcome-test-secret-at-least-32-bytes", automation.id, run.id
    )
    response = await async_client.post(
        "/api/automation/v1/outcomes",
        json={"payload": {"score": 2}},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422
    assert "limit" in response.json()["detail"]


async def test_nested_parser_payload_and_typed_values_share_factory_writer(
    async_client, async_session, mock_authenticated_user, outcome_auth
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Parser factory",
        outcome_keys={"score": {"type": "number"}},
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    automation.outcome_parsers = [
        {"key": "score", "expression": "result.score", "value_type": "number"}
    ]
    await async_session.commit()
    url = "/api/automation/v1/outcomes"
    params = {"automation_id": str(automation.id)}
    response = await async_client.post(
        url, params=params, json={"payload": {"result": {"score": 3}}}
    )
    assert response.status_code == 201, response.text
    response = await async_client.post(
        url,
        params=params,
        json={"values": [{"key": "score", "type": "number", "value": 4}]},
    )
    assert response.status_code == 201, response.text
    response = await async_client.post(
        url, params=params, json={"payload": {"result": {}}}
    )
    assert response.status_code == 422
    response = await async_client.get(
        f"/api/automation/v1/factories/{factory.id}/outcomes/aggregate",
        params={"key": "score", "operation": "sum"},
    )
    assert response.json()["value"] == 7


async def test_optional_parser_allows_partial_payload_without_storing_missing_fact(
    async_client, async_session, mock_authenticated_user, outcome_auth
):
    factory = Factory(
        org_id=mock_authenticated_user.org_id,
        name="Partial parser factory",
        outcome_keys={"score": {"type": "number"}, "passed": {"type": "boolean"}},
    )
    async_session.add(factory)
    await async_session.commit()
    automation = await make_automation(
        async_session, mock_authenticated_user, factory=factory
    )
    automation.outcome_parsers = [
        {"key": "score", "expression": "result.score", "value_type": "number"},
        {
            "key": "passed",
            "expression": "result.passed",
            "value_type": "boolean",
            "required": False,
        },
    ]
    await async_session.commit()
    url = "/api/automation/v1/outcomes"
    params = {"automation_id": str(automation.id)}
    response = await async_client.post(
        url, params=params, json={"payload": {"result": {"score": 3}}}
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"stored": 1, "duplicates": 0}
    response = await async_client.post(
        url,
        params=params,
        json={"payload": {"result": {"score": 4, "passed": True}}},
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"stored": 2, "duplicates": 0}
    response = await async_client.get(
        f"/api/automation/v1/factories/{factory.id}/outcomes/values"
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 3
    assert [value["key"] for value in response.json()["values"]].count("passed") == 1
