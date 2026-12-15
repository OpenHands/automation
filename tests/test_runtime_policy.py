"""Read policy from the Enterprise service and use it at runtime."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from openhands.automation import runtime_policy
from openhands.automation.config import ServiceSettings, get_config
from openhands.automation.utils import timeout
from openhands.automation.utils.timeout import (
    default_automation_timeout,
    get_max_automation_timeout_seconds,
    resolve_automation_timeout_seconds,
    validate_automation_timeout,
)


@pytest.mark.asyncio
async def test_service_policy_controls_new_timeouts(monkeypatch):
    monkeypatch.setattr(
        runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
    )
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-automation-key",
        runtime_timeout_policy_enabled=True,
    )

    config = SimpleNamespace(service=settings, sandbox=get_config().sandbox)
    monkeypatch.setattr(runtime_policy, "get_config", lambda: config)
    monkeypatch.setattr(timeout, "get_config", lambda: config)

    def enterprise(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/service/automation/runtime-policy"
        assert request.headers["X-Service-API-Key"] == settings.service_key
        return httpx.Response(
            200,
            json={
                "max_run_duration": 90,
                "default_run_duration": 60,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(enterprise)) as client:
        await runtime_policy.refresh_policy(client, settings)

    assert default_automation_timeout(None) == 60
    assert resolve_automation_timeout_seconds(None) == 60
    assert resolve_automation_timeout_seconds(150) == 90
    with pytest.raises(ValueError, match="90 seconds"):
        validate_automation_timeout(150)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deployment_max", "factory_ttl", "expected"),
    [(90_000, 90_000, 86_400), (3_600, 86_400, 3_600), (7_200, 3_600, 3_600)],
)
async def test_service_policy_stays_within_runtime_limits(
    monkeypatch, caplog, deployment_max, factory_ttl, expected
):
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-key",
        runtime_timeout_policy_enabled=True,
        factory_token_ttl_seconds=factory_ttl,
    )
    sandbox = get_config().sandbox.model_copy(
        update={"max_run_duration": deployment_max}
    )
    config = SimpleNamespace(service=settings, sandbox=sandbox)
    monkeypatch.setattr(
        runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
    )
    monkeypatch.setattr(runtime_policy, "get_config", lambda: config)
    monkeypatch.setattr(timeout, "get_config", lambda: config)
    responses = iter(
        [
            httpx.Response(
                200, json={"max_run_duration": 90_000, "default_run_duration": 900}
            ),
            httpx.Response(
                200,
                json={
                    "max_run_duration": 2_147_483_647,
                    "default_run_duration": 2_147_483_647,
                },
            ),
            httpx.Response(200, json={"max_run_duration": 2_147_483_648}),
            httpx.Response(200, json={"default_run_duration": 2_147_483_648}),
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: next(responses))
    ) as client:
        await runtime_policy.refresh_policy(client, settings)
        assert runtime_policy._policy.max_run_duration == 90_000
        assert get_max_automation_timeout_seconds() == expected
        assert default_automation_timeout(None) == 900
        assert resolve_automation_timeout_seconds(90_000) == expected

        await runtime_policy.refresh_policy(client, settings)
        accepted = runtime_policy._policy
        assert accepted.max_run_duration == 2_147_483_647
        assert default_automation_timeout(None) == expected
        assert resolve_automation_timeout_seconds(2_147_483_647) == expected
        assert validate_automation_timeout(expected) == expected
        with pytest.raises(ValueError, match=f"{expected} seconds"):
            validate_automation_timeout(expected + 1)
        for field in ("max_run_duration", "default_run_duration"):
            caplog.clear()
            await runtime_policy.refresh_policy(client, settings)
            assert runtime_policy._policy is accepted
            assert f"invalid fields: {field}" in caplog.text
            assert "2147483648" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_opt_in", [False, True])
async def test_discovers_policy_after_enterprise_upgrades_without_worker_restart(
    monkeypatch,
    explicit_opt_in,
):
    monkeypatch.delenv("AUTOMATION_RUNTIME_TIMEOUT_POLICY_ENABLED", raising=False)
    if explicit_opt_in:
        monkeypatch.setenv("AUTOMATION_RUNTIME_TIMEOUT_POLICY_ENABLED", "true")
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-key",
        factory_token_ttl_seconds=90_000,
    )
    sandbox = get_config().sandbox.model_copy(
        update={"max_run_duration": 90_000, "default_run_duration": 600}
    )
    config = SimpleNamespace(service=settings, sandbox=sandbox)
    monkeypatch.setattr(runtime_policy, "get_config", lambda: config)
    monkeypatch.setattr(timeout, "get_config", lambda: config)
    monkeypatch.setattr(
        runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
    )
    monkeypatch.setattr(runtime_policy, "_endpoint_missing", False)
    responses = iter(
        [
            httpx.Response(404),
            httpx.Response(200, json={}),
            httpx.Response(
                200, json={"max_run_duration": 90_000, "default_run_duration": 900}
            ),
            httpx.Response(503),
            httpx.Response(200, json={}),
        ]
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: next(responses))
    ) as client:
        fallback_maximum = 86_400 if explicit_opt_in else 90_000
        for expected_maximum, expected_default in (
            (fallback_maximum, 600),
            (fallback_maximum, 600),
            (86_400, 900),
            (86_400, 900),
            (fallback_maximum, 600),
        ):
            await runtime_policy.refresh_policy(client, settings)
            assert get_max_automation_timeout_seconds() == expected_maximum
            assert default_automation_timeout(None) == expected_default
            assert resolve_automation_timeout_seconds(90_000) == expected_maximum


@pytest.mark.asyncio
async def test_transport_fault_retains_policy_until_enterprise_clears_it(monkeypatch):
    monkeypatch.setattr(
        runtime_policy,
        "_policy",
        runtime_policy.AutomationRuntimePolicy(max_run_duration=90),
    )
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-automation-key",
        runtime_timeout_policy_enabled=True,
    )
    config = SimpleNamespace(service=settings, sandbox=get_config().sandbox)
    monkeypatch.setattr(runtime_policy, "get_config", lambda: config)
    monkeypatch.setattr(timeout, "get_config", lambda: config)
    responses = iter([httpx.Response(503), httpx.Response(200, json={})])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: next(responses))
    ) as client:
        await runtime_policy.refresh_policy(client, settings)
        assert runtime_policy.runtime_setting("max_run_duration", 1800) == 90
        await runtime_policy.refresh_policy(client, settings)
        assert runtime_policy.runtime_setting("max_run_duration", 1800) == 1800


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_unconfigured_or_local_service_does_not_fetch_policy(monkeypatch, local):
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-automation-key",
        runtime_timeout_policy_enabled=local,
        agent_server_url="http://local.example" if local else "",
    )
    monkeypatch.setattr(
        runtime_policy, "get_config", lambda: SimpleNamespace(service=settings)
    )
    monkeypatch.setattr(
        runtime_policy,
        "_policy",
        runtime_policy.AutomationRuntimePolicy(max_run_duration=90),
    )

    def unexpected(_request):
        pytest.fail("Disabled integration must not contact the app API")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        await runtime_policy.refresh_policy(client, settings)
    assert runtime_policy.runtime_setting("max_run_duration", 1800) == 1800


@pytest.mark.asyncio
async def test_loop_recovers_after_unexpected_failure_and_keeps_snapshot_on_404(
    monkeypatch, caplog
):
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-key",
        runtime_timeout_policy_enabled=True,
    )
    old = runtime_policy.AutomationRuntimePolicy(max_run_duration=90)
    monkeypatch.setattr(runtime_policy, "_policy", old)
    monkeypatch.setattr(runtime_policy, "_endpoint_missing", False)
    monkeypatch.setattr(runtime_policy, "REFRESH_INTERVAL", 0.01)
    shutdown = asyncio.Event()
    attempts = 0

    def response(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("synthetic transport failure")
        if attempts in (2, 3):
            assert runtime_policy._policy == old
            return httpx.Response(404)
        assert runtime_policy._policy == old
        shutdown.set()
        return httpx.Response(200, json={"max_run_duration": 60})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        await asyncio.wait_for(
            runtime_policy.runtime_policy_loop(client, settings, shutdown), timeout=2
        )

    assert attempts == 4
    assert runtime_policy._policy.max_run_duration == 60
    assert "Unexpected error refreshing automation policy" in caplog.text
    assert caplog.text.count("endpoint returned HTTP 404") == 1
