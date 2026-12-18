"""Retire brokered run credentials using the saved owner and organization."""

import logging
from datetime import timedelta
from uuid import UUID

import httpx

from openhands.automation.config import ServiceSettings
from openhands.automation.models import AutomationRun
from openhands.automation.utils.time import utcnow


logger = logging.getLogger(__name__)


def _brokered_run_path(run: AutomationRun) -> str:
    intent = run.brokered_launch_intent or {}
    identity = intent.get("identity") or {}
    user_id = UUID(identity["user_id"])
    org_id = UUID(identity["org_id"])
    return f"/api/service/users/{user_id}/orgs/{org_id}/brokered-gitlab-runs/{run.id}"


def run_authorization_path(run: AutomationRun) -> str:
    return _brokered_run_path(run) + "/authorization"


async def reclaim_brokered_sandbox(
    run: AutomationRun, settings: ServiceSettings
) -> bool:
    """Ask Enterprise to stop the sandbox reserved for this exact run."""
    if not settings.service_key:
        return False
    try:
        url = (
            settings.openhands_api_base_url.rstrip("/")
            + _brokered_run_path(run)
            + "/sandbox"
        )
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.delete(
                url, headers={"X-Service-API-Key": settings.service_key}
            )
        if response.status_code == 204:
            return True
        logger.warning(
            "Sandbox reclaim for run %s returned %s", run.id, response.status_code
        )
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        logger.warning("Sandbox reclaim for run %s will retry", run.id)
    return False


async def retire_run_credentials(run: AutomationRun, settings: ServiceSettings) -> bool:
    """Leave a failed transfer pending so the watchdog can retry it."""
    intent = run.brokered_launch_intent
    if not intent or "identity" not in intent or run.brokered_credentials_retired_at:
        return False
    if not settings.service_key:
        return False
    now = utcnow()
    # A slow or failed endpoint must not starve newer terminal runs.
    run.brokered_credentials_retry_at = now + timedelta(minutes=1)
    try:
        url = settings.openhands_api_base_url.rstrip("/") + run_authorization_path(run)
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.delete(
                url, headers={"X-Service-API-Key": settings.service_key}
            )
            if response.status_code != 204:
                logger.warning(
                    "Credential retirement for run %s returned %s",
                    run.id,
                    response.status_code,
                )
                return False
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        logger.warning("Credential retirement for run %s will retry", run.id)
        return False
    run.brokered_credentials_retired_at = utcnow()
    run.brokered_credentials_retry_at = None
    return True
