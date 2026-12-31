import httpx
import pytest

from openhands.automation.app import app
from openhands.automation.config import get_config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_default", "expected_default"), [(420, 420), (1800, 1500)]
)
async def test_service_reports_inherited_run_times(
    monkeypatch, configured_default, expected_default
):
    config = get_config()
    monkeypatch.setattr(config.service, "service_key", "synthetic-key")
    monkeypatch.setattr(config.sandbox, "default_run_duration", configured_default)
    monkeypatch.setattr(config.sandbox, "max_run_duration", 1500)
    path = f"{config.service.base_path}/v1/service/deployment-timeouts"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(path)).status_code == 401
        response = await client.get(
            path, headers={"X-Service-API-Key": "synthetic-key"}
        )

    assert response.status_code == 200
    assert response.json() == {
        "default_run_duration": expected_default,
        "max_run_duration": 1500,
    }
