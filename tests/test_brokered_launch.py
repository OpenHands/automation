"""Regression coverage for saved GitLab scope on both run creation paths."""

from uuid import uuid4

from openhands.automation.models import Automation
from openhands.automation.utils.run import create_pending_run
from openhands.automation.utils.webhook import create_automation_run


async def test_triggers_snapshot_the_same_saved_gitlab_scope(async_session):
    scope = {
        "provider": "gitlab",
        "host": "gitlab.example.test",
        "git_provider_id": 12,
        "project_id": 34,
        "repository": "test-group/project",
        "access": "read_write",
    }
    automation = Automation(
        user_id=uuid4(),
        org_id=uuid4(),
        name="Saved GitLab project",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        preset_metadata={"preset_type": "prompt"},
        tarball_path="s3://synthetic-bucket/prompt.tar.gz",
        entrypoint=".venv/bin/python main.py",
    )
    async_session.add(automation)
    await async_session.flush()
    direct = await create_pending_run(async_session, automation, trigger_source="cron")
    assert direct.brokered_launch_intent is None

    automation.brokered_git_scope = scope
    cron = await create_pending_run(async_session, automation, trigger_source="cron")
    webhook = await create_automation_run(
        automation,
        async_session,
        event_payload={"project": "other-group/other-project"},
    )
    continued = await create_automation_run(
        automation, async_session, subject_key="one-existing-conversation"
    )
    await async_session.commit()

    expected = {
        "version": 1,
        "mode": "brokered",
        "identity": {
            "user_id": str(automation.user_id),
            "org_id": str(automation.org_id),
        },
        "scope": scope,
    }
    for run, trigger in ((cron, "cron"), (webhook, "event")):
        await async_session.refresh(run)
        assert run.trigger_source == trigger
        assert run.brokered_launch_intent == expected
    await async_session.refresh(continued)
    assert continued.brokered_launch_intent == {
        "version": 1,
        "mode": "brokered",
        "refusal": "unsupported_runner",
    }


async def test_retirement_retries_an_unconfirmed_service_response(monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from openhands.automation import brokered_credentials
    from openhands.automation.config import ServiceSettings
    from openhands.automation.models import AutomationRun

    run_id, owner, org = uuid4(), uuid4(), uuid4()
    run = AutomationRun(
        id=run_id,
        brokered_launch_intent={
            "identity": {"user_id": str(owner), "org_id": str(org)}
        },
    )
    service = AsyncMock()
    service.delete.side_effect = [httpx.Response(503), httpx.Response(204)]
    monkeypatch.setattr(brokered_credentials.httpx, "AsyncClient", lambda **kw: service)
    service.__aenter__.return_value = service
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example.test",
        service_key="synthetic",
    )

    assert not await brokered_credentials.retire_run_credentials(run, settings)
    assert run.brokered_credentials_retired_at is None
    assert await brokered_credentials.retire_run_credentials(run, settings)
    assert run.brokered_credentials_retired_at is not None
    assert not await brokered_credentials.retire_run_credentials(run, settings)
    assert service.delete.await_count == 2
    assert service.delete.await_args.args[0].endswith(
        f"/users/{owner}/orgs/{org}/brokered-gitlab-runs/{run_id}/authorization"
    )


async def test_reclaim_uses_the_saved_run_identity(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    import httpx

    from openhands.automation import brokered_credentials
    from openhands.automation.config import ServiceSettings
    from openhands.automation.models import AutomationRun

    run_id, owner, org = uuid4(), uuid4(), uuid4()
    run = AutomationRun(
        id=run_id,
        sandbox_id="unused-synthetic-sandbox",
        brokered_launch_intent={
            "identity": {"user_id": str(owner), "org_id": str(org)}
        },
    )
    service = AsyncMock()
    service.delete.return_value = httpx.Response(204)
    service.__aenter__.return_value = service
    client_factory = Mock(return_value=service)
    monkeypatch.setattr(brokered_credentials.httpx, "AsyncClient", client_factory)
    settings = ServiceSettings(
        openhands_api_base_url="https://enterprise.example.test",
        service_key="synthetic",
    )

    assert await brokered_credentials.reclaim_brokered_sandbox(run, settings)
    client_factory.assert_called_once_with(timeout=10.0, follow_redirects=False)
    service.delete.assert_awaited_once_with(
        "https://enterprise.example.test/api/service"
        f"/users/{owner}/orgs/{org}/brokered-gitlab-runs/{run_id}/sandbox",
        headers={"X-Service-API-Key": "synthetic"},
    )
