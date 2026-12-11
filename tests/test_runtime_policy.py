"""Read policy from the Enterprise service and use it at runtime."""

import httpx
import pytest

from openhands.automation import runtime_policy
from openhands.automation.config import ServiceSettings
from openhands.automation.utils.timeout import (
    default_automation_timeout,
    resolve_automation_timeout_seconds,
    validate_automation_timeout,
)


@pytest.mark.asyncio
async def test_service_policy_controls_new_timeouts_and_preserves_zero(monkeypatch):
    monkeypatch.setattr(
        runtime_policy, "_policy", runtime_policy.AutomationRuntimePolicy()
    )
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example",
        service_key="synthetic-automation-key",
    )

    def enterprise(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/service/automation/runtime-policy"
        assert request.headers["X-Service-API-Key"] == settings.service_key
        return httpx.Response(
            200,
            json={
                "max_run_duration": 90,
                "default_run_duration": 120,
                "failure_disable_threshold": 0,
                "sandbox_cleanup_delay_seconds": 45,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(enterprise)) as client:
        await runtime_policy.refresh_policy(client, settings)

    assert default_automation_timeout(None) == 90
    assert resolve_automation_timeout_seconds(150) == 90
    with pytest.raises(ValueError, match="90 seconds"):
        validate_automation_timeout(150)
    assert runtime_policy.runtime_setting("failure_disable_threshold", 8) == 0
    assert runtime_policy.runtime_setting("sandbox_cleanup_delay_seconds", 0) == 45
    assert (
        runtime_policy.runtime_setting("consecutive_failure_disable_threshold", 9) == 9
    )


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
    )
    responses = iter([httpx.Response(503), httpx.Response(200, json={})])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: next(responses))
    ) as client:
        await runtime_policy.refresh_policy(client, settings)
        assert runtime_policy.runtime_setting("max_run_duration", 1800) == 90
        await runtime_policy.refresh_policy(client, settings)
        assert runtime_policy.runtime_setting("max_run_duration", 1800) == 1800
