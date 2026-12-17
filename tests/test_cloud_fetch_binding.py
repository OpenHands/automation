"""A Cloud plugin fetch stops when its sandbox recipient is unverifiable (OHE-4328).

Fake identifiers and keys only; no network: the app server is never reached.
"""

import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from openhands.automation.backends import cloud
from openhands.automation.backends.base import ExecutionContext
from openhands.automation.backends.cloud import CloudSandboxBackend
from openhands.automation.plugin_secrets import PluginSourceSecrets
from openhands.automation.plugin_specs import PluginSpecError


SESSION_KEY = "fake-session-key"
SANDBOX_ID = "sb-fake-direct"
NAMES = ["GITLAB_TOKEN"]


def _backend() -> CloudSandboxBackend:
    # Only ``_run`` is read on this path; skip the constructor's dependencies.
    backend = object.__new__(CloudSandboxBackend)
    backend._run = cast(
        Any,
        SimpleNamespace(
            automation=SimpleNamespace(
                user_id=uuid.UUID(int=1), org_id=uuid.UUID(int=2), id=uuid.UUID(int=3)
            )
        ),
    )
    return backend


def _ctx(**fields) -> ExecutionContext:
    values = {"session_key": SESSION_KEY, "sandbox_id": SANDBOX_ID, **fields}
    return ExecutionContext(agent_url="http://agent.example.test", **values)


def _client(requests: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def mint(monkeypatch):
    mock = AsyncMock(return_value=PluginSourceSecrets())
    monkeypatch.setattr(cloud, "cloud_plugin_source_secrets", mock)
    return mock


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"sandbox_id": None}, id="no_sandbox_id"),
        pytest.param({"session_key": ""}, id="no_session_key"),
        pytest.param({"sandbox_id": None, "session_key": ""}, id="neither"),
    ],
)
async def test_an_unverifiable_recipient_stops_the_fetch(fields, mint, monkeypatch):
    backend = _backend()
    legacy = AsyncMock(return_value=PluginSourceSecrets())
    monkeypatch.setattr(backend, "plugin_source_secrets", legacy)
    requests: list[httpx.Request] = []

    async with _client(requests) as client:
        with pytest.raises(PluginSpecError) as exc:
            await backend.plugin_fetch_secrets(client, NAMES, _ctx(**fields))

    assert exc.value.code == "secret_lookup_failed"
    assert exc.value.status_code == 422
    assert SESSION_KEY not in str(exc.value)
    assert SANDBOX_ID not in str(exc.value)
    legacy.assert_not_awaited()
    mint.assert_not_awaited()
    assert requests == []


async def test_a_verifiable_recipient_gets_sandbox_references(mint):
    async with _client([]) as client:
        await _backend().plugin_fetch_secrets(client, NAMES, _ctx())

    mint.assert_awaited_once()
    kwargs = mint.await_args.kwargs
    assert kwargs["consumer"] == "sandbox"
    assert kwargs["sandbox_id"] == SANDBOX_ID
    assert kwargs["session_key"] == SESSION_KEY


async def test_no_secret_names_need_no_recipient(mint):
    async with _client([]) as client:
        secrets = await _backend().plugin_fetch_secrets(
            client, [], _ctx(sandbox_id=None)
        )

    assert secrets == PluginSourceSecrets()
    mint.assert_not_awaited()
