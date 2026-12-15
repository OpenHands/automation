"""Optional automation timeouts from the configured app service API."""

import asyncio
import logging
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from openhands.automation.config import ServiceSettings, get_config


logger = logging.getLogger(__name__)
POLICY_PATH = "/api/service/automation/runtime-policy"
REFRESH_INTERVAL = 30.0
REQUEST_TIMEOUT = 2.0
RUN_TIMEOUT_METADATA_KEY = "effective_timeout_seconds"

# Match Enterprise's persisted wire format. Enforce token and deployment
# lifetimes when resolving the effective timeout, not when reading a snapshot.
RunDuration = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class AutomationRuntimePolicy(BaseModel):
    max_run_duration: RunDuration | None = None
    default_run_duration: RunDuration | None = None

    @property
    def has_overrides(self) -> bool:
        return (
            self.max_run_duration is not None or self.default_run_duration is not None
        )


_policy = AutomationRuntimePolicy()
_endpoint_missing = False


def runtime_policy_applies() -> bool:
    settings = get_config().service
    # Explicit opt-ins already used the policy's safety ceilings when empty.
    # Automatic discovery preserves deployment-only behavior until it has data.
    return settings.uses_runtime_timeout_policy and (
        _policy.has_overrides
        or "runtime_timeout_policy_enabled" in settings.model_fields_set
    )


def runtime_setting(
    name: Literal["max_run_duration", "default_run_duration"], deployment_value: int
) -> int:
    if not get_config().service.uses_runtime_timeout_policy:
        return deployment_value
    value = (
        _policy.max_run_duration
        if name == "max_run_duration"
        else _policy.default_run_duration
    )
    return deployment_value if value is None else value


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
    global _policy, _endpoint_missing
    if not settings.uses_runtime_timeout_policy:
        return
    try:
        policy = await fetch_policy(client, settings)
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Could not refresh automation policy (HTTP %s)", exc.response.status_code
        )
        return
    except ValidationError as exc:
        errors = exc.errors(include_input=False)
        fields = sorted(
            {str(error["loc"][0]) if error["loc"] else "response" for error in errors}
        )
        logger.warning(
            "Could not refresh automation policy (invalid fields: %s)",
            ", ".join(fields),
        )
        return
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # Keep the last complete, validated snapshot during transient failures.
        logger.warning("Could not refresh automation policy (%s)", type(exc).__name__)
        return
    except Exception:
        # Keep polling even if a collaborator raises an unexpected error.
        logger.exception("Unexpected error refreshing automation policy")
        return
    if policy is None:
        if not _endpoint_missing:
            log = logger.warning if _policy.has_overrides else logger.info
            log(
                "Automation policy endpoint returned HTTP 404. "
                "Keeping last known or deployment timeouts."
            )
            _endpoint_missing = True
        return
    _endpoint_missing = False
    _policy = policy


async def runtime_policy_loop(
    client: httpx.AsyncClient, settings: ServiceSettings, shutdown_event: asyncio.Event
) -> None:
    if not settings.uses_runtime_timeout_policy:
        return
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=REFRESH_INTERVAL)
        except TimeoutError:
            await refresh_policy(client, settings)
