"""Instance automation overrides from the authenticated Enterprise service API."""

import asyncio
import logging
from typing import Annotated, cast

import httpx
from pydantic import BaseModel, Field, ValidationError

from openhands.automation.config import ServiceSettings


logger = logging.getLogger(__name__)
POLICY_PATH = "/api/service/automation/runtime-policy"
REFRESH_INTERVAL = 5.0
REQUEST_TIMEOUT = 2.0
RUN_TIMEOUT_METADATA_KEY = "effective_timeout_seconds"

Positive = Annotated[int, Field(strict=True, gt=0)]
Nonnegative = Annotated[int, Field(strict=True, ge=0)]


class AutomationRuntimePolicy(BaseModel):
    max_run_duration: Positive | None = None
    default_run_duration: Positive | None = None
    failure_disable_threshold: Nonnegative | None = None
    consecutive_failure_disable_threshold: Nonnegative | None = None
    consecutive_failure_disable_window_hours: (
        Annotated[float, Field(gt=0, le=87600)] | None
    ) = None
    sandbox_cleanup_delay_seconds: Nonnegative | None = None


_policy = AutomationRuntimePolicy()


def runtime_setting[Number](name: str, deployment_value: Number) -> Number:
    value = getattr(_policy, name)
    return deployment_value if value is None else cast(Number, value)


async def fetch_policy(
    client: httpx.AsyncClient, settings: ServiceSettings
) -> AutomationRuntimePolicy | None:
    response = await client.get(
        settings.openhands_api_base_url.rstrip("/") + POLICY_PATH,
        headers={"X-Service-API-Key": settings.service_key},
        follow_redirects=False,
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code == 404:
        # Older app servers do not expose policy. Keep the last override.
        return None
    response.raise_for_status()
    return AutomationRuntimePolicy.model_validate(response.json())


async def refresh_policy(client: httpx.AsyncClient, settings: ServiceSettings) -> None:
    global _policy
    if settings.is_local_mode or not settings.service_key:
        return
    try:
        policy = await fetch_policy(client, settings)
    except (httpx.HTTPError, httpx.InvalidURL, ValidationError, ValueError) as exc:
        # Keep the last complete, validated snapshot during transient failures.
        logger.warning("Could not refresh automation policy (%s)", type(exc).__name__)
        return
    if policy is not None:
        _policy = policy


async def runtime_policy_loop(
    client: httpx.AsyncClient, settings: ServiceSettings, shutdown_event: asyncio.Event
) -> None:
    if settings.is_local_mode or not settings.service_key:
        return
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=REFRESH_INTERVAL)
        except TimeoutError:
            await refresh_policy(client, settings)
