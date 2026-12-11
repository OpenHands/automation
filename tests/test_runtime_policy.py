"""Read policy from the Enterprise service and use it at runtime."""

from types import SimpleNamespace

import httpx
import pytest

from openhands.automation import runtime_policy
from openhands.automation.config import ServiceSettings, get_config
from openhands.automation.utils import timeout
from openhands.automation.utils.timeout import (
    default_automation_timeout,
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
