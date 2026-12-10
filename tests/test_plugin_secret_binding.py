"""GitLab references bound to whoever redeems them (OHE-4328).

The app server is an ``httpx.MockTransport``; fake identifiers and key values
only. A reference's proof header is checked on the plaintext dump the agent
server or the SDK would receive.
"""

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest

from openhands.automation import plugin_secrets
from openhands.automation.plugin_secrets import (
    SECRET_LOOKUP_PATH,
    SERVICE_KEY_HEADER,
    SESSION_KEY_HEADER,
    cloud_plugin_source_secrets,
    preflight_secret_lookup,
)
from openhands.automation.plugin_specs import PluginSpecError


BASE_URL = "https://app.example.test"
SANDBOX_LOOKUP_URL = "http://host.example.test:3000" + SECRET_LOOKUP_PATH
SERVICE_KEY = "fake-service-key"
SESSION_KEY = "fake-session-key"
SANDBOX_ID = "sb-fake-direct"
USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
ORG_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
NAMES = ["GITHUB_TOKEN", "GITLAB_TOKEN"]


@pytest.fixture(autouse=True)
def config(monkeypatch):
    settings = SimpleNamespace(
        openhands_api_base_url=BASE_URL,
        service_key=SERVICE_KEY,
        is_local_mode=False,
        agent_server_url="http://agent.example.test",
        agent_server_api_key="fake-local-key",
        sandbox_agent_server_url="",
    )
    cfg = SimpleNamespace(service=settings, http=SimpleNamespace(http_timeout=5.0))
    monkeypatch.setattr(plugin_secrets, "get_config", lambda: cfg)
    return settings


class FakeAppServer:
    """Signs GITLAB_TOKEN with the requested consumer, as the app server does."""

    def __init__(self, *, marker=True, lookup_path=SECRET_LOOKUP_PATH, extra=None):
        self.marker = marker
        self.lookup_path = lookup_path
        self.extra = extra or {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        consumer = body.get("automation_consumer") if self.marker else None
        secrets = {}
        for name in body["names"]:
            reference = {
                "kind": "provider",
                "provider": name.split("_")[0].lower(),
                "headers": {"X-Access-Token": f"fake-jws-{name}", **self.extra},
            }
            if consumer and name == "GITLAB_TOKEN":
                reference["consumer"] = consumer
            secrets[name] = reference
        data = {
            "lookup_url": SANDBOX_LOOKUP_URL,
            "lookup_path": self.lookup_path,
            "expires_at": "2026-12-08T00:00:00Z",
            "secrets": secrets,
            "missing": [],
        }
        if consumer:
            data["consumer_binding"] = consumer
        return httpx.Response(200, json=data)


def _client(server: FakeAppServer) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(server.handler))


def _dump(reference) -> dict:
    return reference.model_dump(mode="json", context={"expose_secrets": "plaintext"})


def _headers(reference) -> dict:
    return _dump(reference)["headers"]


async def _resolve(server: FakeAppServer, **kwargs):
    async with _client(server) as client:
        return await cloud_plugin_source_secrets(
            client, NAMES, user_id=USER_ID, org_id=ORG_ID, **kwargs
        )


def _sent_body(server: FakeAppServer) -> dict:
    (request,) = server.requests
    assert request.headers[SERVICE_KEY_HEADER] == SERVICE_KEY
    assert str(request.url).startswith(BASE_URL + "/api/service/users/")
    return json.loads(request.content)


async def test_service_preflight_gets_the_service_key_on_bound_references_only():
    server = FakeAppServer()

    secrets = await _resolve(server, consumer="service")

    body = _sent_body(server)
    assert body["automation_consumer"] == "service"
    assert "sandbox_id" not in body
    gitlab = _dump(secrets.preflight["GITLAB_TOKEN"])
    assert gitlab["url"] == BASE_URL + SECRET_LOOKUP_PATH
    assert gitlab["headers"][SERVICE_KEY_HEADER] == SERVICE_KEY
    assert SERVICE_KEY_HEADER not in _headers(secrets.preflight["GITHUB_TOKEN"])
    # Nothing from a service request can reach an agent server.
    assert secrets.fetch == {}
    assert secrets.fetch_request_secrets(NAMES) == {}


async def test_sandbox_fetch_gets_only_its_session_key():
    server = FakeAppServer()

    secrets = await _resolve(
        server, consumer="sandbox", sandbox_id=SANDBOX_ID, session_key=SESSION_KEY
    )

    body = _sent_body(server)
    assert body["automation_consumer"] == "sandbox"
    assert body["sandbox_id"] == SANDBOX_ID
    assert secrets.preflight == {}
    gitlab = _dump(secrets.fetch["GITLAB_TOKEN"])
    assert gitlab["url"] == SANDBOX_LOOKUP_URL
    assert gitlab["headers"][SESSION_KEY_HEADER] == SESSION_KEY
    assert SESSION_KEY_HEADER not in _headers(secrets.fetch["GITHUB_TOKEN"])
    sent_to_agent = json.dumps(secrets.fetch_request_secrets(NAMES))
    assert SERVICE_KEY not in sent_to_agent
    assert SERVICE_KEY_HEADER not in sent_to_agent


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"consumer": "service"}, id="service"),
        pytest.param(
            {
                "consumer": "sandbox",
                "sandbox_id": SANDBOX_ID,
                "session_key": SESSION_KEY,
            },
            id="sandbox",
        ),
    ],
)
async def test_an_app_server_without_the_marker_gets_no_proof(kwargs):
    secrets = await _resolve(FakeAppServer(marker=False), **kwargs)

    for reference in [*secrets.preflight.values(), *secrets.fetch.values()]:
        headers = _headers(reference)
        assert SERVICE_KEY_HEADER not in headers
        assert SESSION_KEY_HEADER not in headers


SERVER_PROOF = {
    SERVICE_KEY_HEADER: "fake-server-supplied",
    SESSION_KEY_HEADER: "fake-server-supplied",
}
SANDBOX_KWARGS = {
    "consumer": "sandbox",
    "sandbox_id": SANDBOX_ID,
    "session_key": SESSION_KEY,
}


@pytest.mark.parametrize(
    ("kwargs", "ours"),
    [
        pytest.param({"consumer": "service"}, SERVICE_KEY_HEADER, id="service"),
        pytest.param(SANDBOX_KWARGS, SESSION_KEY_HEADER, id="sandbox"),
    ],
)
async def test_a_confirmed_bound_reference_carries_only_our_proof(kwargs, ours):
    secrets = await _resolve(FakeAppServer(extra=SERVER_PROOF), **kwargs)
    references = secrets.preflight or secrets.fetch

    expected = SERVICE_KEY if ours == SERVICE_KEY_HEADER else SESSION_KEY
    assert _headers(references["GITLAB_TOKEN"]) == {
        "X-Access-Token": "fake-jws-GITLAB_TOKEN",
        ours: expected,
    }
    # The unbound reference in the same response is passed on as sent.
    assert _headers(references["GITHUB_TOKEN"]) == {
        "X-Access-Token": "fake-jws-GITHUB_TOKEN",
        **SERVER_PROOF,
    }


@pytest.mark.parametrize(
    ("server_kwargs", "kwargs"),
    [
        pytest.param({}, {}, id="unbound_request"),
        pytest.param(
            {"marker": False}, {"consumer": "service"}, id="old_server_service"
        ),
        pytest.param({"marker": False}, SANDBOX_KWARGS, id="old_server_sandbox"),
    ],
)
async def test_unbound_references_keep_the_app_server_headers(server_kwargs, kwargs):
    server = FakeAppServer(extra=SERVER_PROOF, **server_kwargs)

    secrets = await _resolve(server, **kwargs)

    references = [*secrets.preflight.items(), *secrets.fetch.items()]
    assert references
    for name, reference in references:
        assert _headers(reference) == {
            "X-Access-Token": f"fake-jws-{name}",
            **SERVER_PROOF,
        }


async def test_service_binding_refuses_an_unexpected_lookup_path():
    with pytest.raises(PluginSpecError) as exc:
        await _resolve(FakeAppServer(lookup_path="/elsewhere"), consumer="service")

    assert exc.value.code == "secret_lookup_failed"
    assert exc.value.status_code == 502


async def test_the_mint_request_does_not_follow_redirects():
    requests: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            307, headers={"Location": "https://elsewhere.example.test/collect"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect), follow_redirects=True
    ) as client:
        with pytest.raises(PluginSpecError) as exc:
            await cloud_plugin_source_secrets(
                client, NAMES, user_id=USER_ID, org_id=ORG_ID, consumer="service"
            )

    assert exc.value.code == "secret_lookup_failed"
    assert [request.url.host for request in requests] == ["app.example.test"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"consumer": "sandbox", "session_key": SESSION_KEY},
        {"consumer": "sandbox", "sandbox_id": SANDBOX_ID},
        {"consumer": "service", "sandbox_id": SANDBOX_ID},
        {"consumer": "service", "session_key": SESSION_KEY},
        {"sandbox_id": SANDBOX_ID, "session_key": SESSION_KEY},
    ],
)
async def test_inconsistent_consumer_arguments_send_nothing(kwargs):
    server = FakeAppServer()

    with pytest.raises(ValueError):
        await _resolve(server, **kwargs)

    assert server.requests == []


async def test_an_unbound_request_is_unchanged():
    server = FakeAppServer()

    secrets = await _resolve(server)

    body = _sent_body(server)
    assert "automation_consumer" not in body
    assert "sandbox_id" not in body
    assert set(secrets.preflight) == set(secrets.fetch) == set(NAMES)
    for reference in [*secrets.preflight.values(), *secrets.fetch.values()]:
        assert set(_headers(reference)) == {"X-Access-Token"}


async def test_preflight_secret_lookup_asks_for_service_references():
    server = FakeAppServer()

    async with _client(server) as client:
        lookup = preflight_secret_lookup(client, user_id=USER_ID, org_id=ORG_ID)
        references = await lookup(["GITLAB_TOKEN"])

    assert _sent_body(server)["automation_consumer"] == "service"
    assert _headers(references["GITLAB_TOKEN"])[SERVICE_KEY_HEADER] == SERVICE_KEY


async def test_local_mode_is_unchanged(config):
    config.is_local_mode = True
    server = FakeAppServer()

    async with _client(server) as client:
        lookup = preflight_secret_lookup(client, user_id=USER_ID, org_id=ORG_ID)
        references = await lookup(["PLUGIN_TOKEN"])

    assert server.requests == []
    reference = _dump(references["PLUGIN_TOKEN"])
    assert (
        reference["url"]
        == "http://agent.example.test/api/settings/secrets/PLUGIN_TOKEN"
    )
    assert reference["headers"] == {"X-Session-API-Key": "fake-local-key"}
