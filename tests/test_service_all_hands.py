"""Enterprise's service-key lookup for All Hands Mode: whether the members of an
org may follow up on the conversation an automation run started."""

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.config import clear_config_cache
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
)


LOOKUP = "/api/automation/v1/service/all-hands"
SERVICE_KEY = "test-service-key"
HEADERS = {"X-Service-API-Key": SERVICE_KEY}
ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
OTHER_ORG_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")
NOT_ENABLED = {"enabled": False, "run_as_user_id": None, "run_active": False}


@pytest.fixture
def service_key(monkeypatch):
    monkeypatch.setenv("AUTOMATION_SERVICE_KEY", SERVICE_KEY)
    clear_config_cache()
    yield
    clear_config_cache()


async def _run(
    session: AsyncSession,
    status: AutomationRunStatus = AutomationRunStatus.COMPLETED,
    **automation_fields,
) -> AutomationRun:
    """A run of a service account automation that has All Hands Mode on, unless
    ``automation_fields`` say otherwise."""
    fields = {
        "user_id": SA_ID,
        "run_as_kind": AutomationRunAsKind.SERVICE,
        "org_id": ORG_ID,
        "all_hands_mode": True,
        **automation_fields,
    }
    automation = Automation(
        name="Nightly triage",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="uv run script.py",
        **fields,
    )
    session.add(automation)
    await session.flush()
    run = AutomationRun(automation_id=automation.id, status=status)
    session.add(run)
    await session.commit()
    return run


def _params(run: AutomationRun, org_id: uuid.UUID = ORG_ID) -> dict[str, str]:
    return {
        "org_id": str(org_id),
        "automation_id": str(run.automation_id),
        "run_id": str(run.id),
    }


@pytest.mark.usefixtures("service_key")
@pytest.mark.parametrize(
    ("status", "run_active"),
    [
        (AutomationRunStatus.PENDING, True),
        (AutomationRunStatus.RUNNING, True),
        (AutomationRunStatus.COMPLETED, False),
        (AutomationRunStatus.FAILED, False),
    ],
)
async def test_lookup_says_who_the_automation_runs_as_and_whether_the_run_ended(
    async_client: AsyncClient, async_session: AsyncSession, status, run_active
):
    run = await _run(async_session, status)

    response = await async_client.get(LOOKUP, params=_params(run), headers=HEADERS)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "enabled": True,
        "run_as_user_id": str(SA_ID),
        "run_active": run_active,
    }


@pytest.mark.usefixtures("service_key")
@pytest.mark.parametrize(
    "automation_fields",
    [
        pytest.param({"all_hands_mode": False}, id="mode-off"),
        pytest.param({"run_as_kind": AutomationRunAsKind.USER}, id="runs-as-a-person"),
        pytest.param({"org_id": OTHER_ORG_ID}, id="another-org"),
        pytest.param({"deleted_at": datetime.now(UTC)}, id="deleted"),
    ],
)
async def test_lookup_is_not_enabled_for_any_other_automation(
    async_client: AsyncClient, async_session: AsyncSession, automation_fields
):
    run = await _run(async_session, **automation_fields)

    response = await async_client.get(LOOKUP, params=_params(run), headers=HEADERS)

    assert response.status_code == 200, response.text
    assert response.json() == NOT_ENABLED


@pytest.mark.usefixtures("service_key")
async def test_lookup_is_not_enabled_for_a_run_of_another_automation(
    async_client: AsyncClient, async_session: AsyncSession
):
    run = await _run(async_session)
    other_run = await _run(async_session, all_hands_mode=False)

    response = await async_client.get(
        LOOKUP,
        params={**_params(run), "run_id": str(other_run.id)},
        headers=HEADERS,
    )

    assert response.status_code == 200, response.text
    assert response.json() == NOT_ENABLED


@pytest.mark.usefixtures("service_key")
async def test_lookup_is_401_without_the_service_key(
    async_client: AsyncClient, async_session: AsyncSession
):
    run = await _run(async_session)

    response = await async_client.get(LOOKUP, params=_params(run))

    assert response.status_code == 401, response.text
