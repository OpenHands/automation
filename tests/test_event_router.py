"""Tests for the event router endpoint."""

import hashlib
import hmac
import json
import logging
import time
import uuid

import jmespath
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from openhands.automation.auth import AuthenticatedUser
from openhands.automation.config import clear_config_cache
from openhands.automation.models import (
    Automation,
    AutomationRun,
    CustomWebhook,
    IntegrationEvent,
)
from openhands.automation.utils import utcnow


@pytest.fixture
def org_id(mock_authenticated_user: AuthenticatedUser) -> uuid.UUID:
    """Get org_id from authenticated user fixture."""
    return mock_authenticated_user.org_id


@pytest.fixture(autouse=True)
def clear_settings_cache():
    """Clear settings cache before and after each test."""
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture
def github_push_payload() -> dict:
    """Sample GitHub push event payload."""
    return {
        "event_type": "push",
        "payload": {
            "ref": "refs/heads/main",
            "before": "abc123",
            "after": "def456",
            "commits": [
                {
                    "id": "def456",
                    "message": "Test commit",
                    "author": {"name": "Test", "email": "test@example.com"},
                }
            ],
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        },
    }


@pytest.fixture
def github_pr_payload() -> dict:
    """Sample GitHub pull_request event payload."""
    return {
        "event_type": "pull_request",
        "payload": {
            "action": "opened",
            "pull_request": {
                "id": 1,
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "draft": False,
                "merged": False,
                "head": {"ref": "feature/test", "sha": "abc123"},
                "base": {"ref": "main", "sha": "def456"},
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        },
    }


@pytest.fixture
def github_workflow_run_payload() -> dict:
    """Sample GitHub workflow_run.completed event payload for a failed run."""
    return {
        "event_type": "workflow_run",
        "payload": {
            "action": "completed",
            "workflow": {
                "id": 2823525,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
            },
            "workflow_run": {
                "id": 289782451,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "head_branch": "feature/test",
                "head_sha": "abc123",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "failure",
                "run_number": 163,
                "run_attempt": 1,
                "workflow_id": 2823525,
                "html_url": "https://github.com/org/test-repo/actions/runs/289782451",
                "pull_requests": [],
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        },
    }


@pytest.fixture
def github_status_payload() -> dict:
    """Sample GitHub status event payload for a failed commit status."""
    return {
        "event_type": "status",
        "payload": {
            "id": 9216538,
            "sha": "abc123",
            "name": "org/test-repo",
            "state": "failure",
            "context": "ci/build",
            "description": "Build failed",
            "target_url": "https://ci.example.com/builds/7",
            "branches": [{"name": "feature/test"}],
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        },
    }


@pytest.fixture
def azure_devops_pr_payload() -> dict:
    """Sample OpenHands-forwarded Azure DevOps pull request event payload."""
    return {
        "organization": {
            "git_org": "fabrikam",
            "openhands_org_id": "00000000-0000-0000-0000-000000000123",
        },
        "payload": {
            "id": "2ab4e3d3-b7a6-425e-92b1-5a9982c1269e",
            "eventType": "git.pullrequest.created",
            "publisherId": "tfs",
            "resource": {
                "repository": {
                    "name": "fabrikam-web",
                    "project": {"name": "Fabrikam Fiber"},
                },
                "pullRequestId": 42,
                "status": "active",
            },
            "resourceContainers": {
                "account": {"baseUrl": "https://dev.azure.com/fabrikam/"},
            },
        },
    }


@pytest.fixture
def jira_dc_comment_payload() -> dict:
    """Sample OpenHands-forwarded Jira DC comment event payload."""
    return {
        "organization": {
            "jira_dc_workspace": "jira.company.com",
            "openhands_org_id": "00000000-0000-0000-0000-000000000123",
        },
        "payload": {
            "webhookEvent": "comment_created",
            "comment": {"body": "please review @openhands"},
            "issue": {
                "id": "12345",
                "key": "PROJ-123",
                "self": "https://jira.company.com/rest/api/2/issue/12345",
            },
        },
    }


@pytest.fixture
def bitbucket_data_center_pr_payload() -> dict:
    """Sample OpenHands-forwarded Bitbucket Data Center PR event payload."""
    return {
        "organization": {
            "git_org": "PROJ",
            "openhands_org_id": "00000000-0000-0000-0000-000000000123",
        },
        "payload": {
            "eventKey": "pr:opened",
            "pullRequest": {
                "id": 1,
                "title": "Test PR",
                "toRef": {
                    "repository": {
                        "slug": "myrepo",
                        "project": {"key": "PROJ"},
                    }
                },
            },
        },
    }


def sign_payload(payload: dict, secret: str) -> tuple[str, bytes]:
    """Generate HMAC signature for payload.

    Returns tuple of (signature, body_bytes) since we need to send the exact
    same bytes that were signed.
    """
    body = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={sig}", body


def sign_text(text: str, secret: str) -> str:
    """Generate HMAC signature for a UTF-8 text payload."""
    sig = hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()
    return f"sha256={sig}"


@pytest.mark.asyncio
async def test_requested_github_event_types_returns_supported_event_families(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    response = await async_client.get(
        "/api/automation/v1/events/github/requested-types",
        headers={"X-Hub-Signature-256": sign_text("github", "test-secret")},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "github"
    assert data["event_types"] == [
        "pull_request",
        "pull_request_review",
        "issues",
        "issue_comment",
        "push",
        "release",
        "workflow_run",
        "check_suite",
        "check_run",
        "status",
    ]
    assert data["event_detection_rules"][0] == {
        "event_type": "pull_request_review",
        "jmespath": "contains(keys(@), 'pull_request') && contains(keys(@), 'review')",
    }
    assert {rule["event_type"] for rule in data["event_detection_rules"]} >= {
        "pull_request",
        "issue_comment",
        "push",
    }


@pytest.mark.asyncio
async def test_requested_github_event_types_rejects_invalid_signature(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    response = await async_client.get(
        "/api/automation/v1/events/github/requested-types",
        headers={"X-Hub-Signature-256": "sha256=invalid"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid signature"


@pytest.mark.asyncio
async def test_requested_bitbucket_data_center_event_types_detect_each_key(
    async_client: AsyncClient,
    bitbucket_data_center_pr_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """The forwarder can filter Bitbucket DC events instead of sending all."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    source = "bitbucket_data_center"

    response = await async_client.get(
        f"/api/automation/v1/events/{source}/requested-types",
        headers={"X-Hub-Signature-256": sign_text(source, "test-secret")},
    )

    assert response.status_code == 200
    data = response.json()
    assert "pr:opened" in data["event_types"]
    assert "repo:refs_changed" in data["event_types"]
    assert [rule["event_type"] for rule in data["event_detection_rules"]] == (
        data["event_types"]
    )
    detected = [
        rule["event_type"]
        for rule in data["event_detection_rules"]
        if jmespath.search(
            rule["jmespath"], bitbucket_data_center_pr_payload["payload"]
        )
    ]
    assert detected == ["pr:opened"]
    assert not any(
        jmespath.search(rule["jmespath"], {"eventKey": "diagnostics:ping"})
        for rule in data["event_detection_rules"]
    )
    assert data["org_ids"] is None


@pytest.mark.asyncio
async def test_requested_azure_devops_event_types_are_the_installed_hooks(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """The catalog names the Service Hooks the OpenHands server installs."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    source = "azure_devops"

    response = await async_client.get(
        f"/api/automation/v1/events/{source}/requested-types",
        headers={"X-Hub-Signature-256": sign_text(source, "test-secret")},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["event_types"] == [
        "git.pullrequest.created",
        "git.pullrequest.merged",
        "git.pullrequest.updated",
        "ms.vss-code.git-pullrequest-comment-event",
        "workitem.commented",
    ]
    assert [rule["event_type"] for rule in data["event_detection_rules"]] == (
        data["event_types"]
    )
    pull_request_created = {
        "eventType": "git.pullrequest.created",
        "resource": {"pullRequestId": 42},
    }
    detected = [
        rule["event_type"]
        for rule in data["event_detection_rules"]
        if jmespath.search(rule["jmespath"], pull_request_created)
    ]
    assert detected == ["git.pullrequest.created"]
    assert not any(
        jmespath.search(rule["jmespath"], {"eventType": "git.push"})
        for rule in data["event_detection_rules"]
    )
    assert data["org_ids"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["github", "bitbucket_data_center", "azure_devops"])
async def test_requested_event_types_name_orgs_when_the_forwarder_asks(
    source: str,
    async_client: AsyncClient,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """A forwarder that fans a Git source out can ask which orgs to deliver to."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    org, other_org, jira_org, disabled_org, existing_org = (
        uuid.uuid4() for _ in range(5)
    )

    def automation(org_id: uuid.UUID, on: str, **values) -> Automation:
        return Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name=f"{on} automation",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": on, "on": "*"},
            **values,
        )

    async_session.add_all(
        [
            automation(org, source),
            # One automation that accepts broadcast events is enough.
            automation(org, source, accepts_broadcast_events=False),
            automation(other_org, source),
            automation(jira_org, "jira_dc"),
            automation(disabled_org, source, enabled=False),
            automation(existing_org, source, accepts_broadcast_events=False),
        ]
    )
    await async_session.commit()
    url = f"/api/automation/v1/events/{source}/requested-types"
    headers = {"X-Hub-Signature-256": sign_text(source, "test-secret")}

    asked = await async_client.get(
        url, params={"include_org_ids": "true"}, headers=headers
    )
    not_asked = await async_client.get(url, headers=headers)

    assert asked.status_code == 200
    assert asked.json()["org_ids"] == sorted(
        [str(org), str(other_org), str(existing_org)]
    )
    assert asked.json()["broadcast_org_ids"] == sorted([str(org), str(other_org)])
    assert not_asked.status_code == 200
    assert not_asked.json()["org_ids"] is None
    assert not_asked.json()["broadcast_org_ids"] is None
    assert asked.json()["event_types"] == not_asked.json()["event_types"]


@pytest.mark.asyncio
async def test_requested_jira_dc_event_types_name_orgs_with_automations(
    async_client: AsyncClient,
    async_session,
    jira_dc_comment_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Jira DC events reach every org with an enabled Jira DC automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    jira_org, other_jira_org, github_org, disabled_org = (
        uuid.uuid4() for _ in range(4)
    )

    def automation(org: uuid.UUID, source: str, enabled: bool = True) -> Automation:
        return Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org,
            name=f"{source} automation",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            enabled=enabled,
            trigger={"type": "event", "source": source, "on": "comment_created"},
        )

    async_session.add_all(
        [
            automation(jira_org, "jira_dc"),
            automation(jira_org, "jira_dc"),
            automation(other_jira_org, "jira_dc"),
            automation(github_org, "github"),
            automation(disabled_org, "jira_dc", enabled=False),
        ]
    )
    await async_session.commit()

    response = await async_client.get(
        "/api/automation/v1/events/jira_dc/requested-types",
        headers={"X-Hub-Signature-256": sign_text("jira_dc", "test-secret")},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["org_ids"] == sorted([str(jira_org), str(other_jira_org)])
    assert "comment_created" in data["event_types"]
    assert "jira:issue_created" in data["event_types"]
    detected = [
        rule["event_type"]
        for rule in data["event_detection_rules"]
        if jmespath.search(rule["jmespath"], jira_dc_comment_payload["payload"])
    ]
    assert detected == ["comment_created"]


@pytest.mark.asyncio
async def test_receive_github_event_no_matching_automations(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test receiving GitHub event with no matching automations."""
    # Set up the GitHub webhook secret
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    signature, body = sign_payload(github_push_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 0
    assert data["runs_created"] == []


@pytest.mark.asyncio
async def test_receive_github_event_with_matching_automation(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Test receiving GitHub event that matches an automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    # Create an event-triggered automation
    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Test Push Automation",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "github",
            "on": "push",  # Match push events
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(github_push_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1


@pytest.mark.asyncio
async def test_receive_github_workflow_run_failure_creates_run(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_workflow_run_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """A forwarded workflow_run.completed event reaches a CI-remediation automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Fix failing CI",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "github",
            "on": "workflow_run.completed",
            "filter": "workflow_run.conclusion == 'failure'",
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(github_workflow_run_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1


@pytest.mark.asyncio
async def test_receive_github_status_failure_creates_run(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_status_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """A forwarded failed commit status reaches a CI-gate automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Send failed CI back to development",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "github",
            "on": "status",
            "filter": "state == 'failure'",
        },
    )
    async_session.add(automation)
    await async_session.commit()
    signature, body = sign_payload(github_status_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1


@pytest.mark.asyncio
async def test_receive_jira_dc_event_with_matching_automation(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    jira_dc_comment_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Test receiving Jira DC event that matches an automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Test Jira DC Automation",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "jira_dc",
            "on": "comment_created",
            "filter": "icontains(comment.body, '@openhands')",
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(jira_dc_comment_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/jira_dc",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1


@pytest.mark.asyncio
async def test_receive_azure_devops_event_with_matching_automation(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    azure_devops_pr_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Test receiving an Azure DevOps event that matches an automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Test Azure DevOps Automation",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "azure_devops",
            "on": "git.pullrequest.created",
            "filter": "resource.repository.name == 'fabrikam-web'",
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(azure_devops_pr_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/azure_devops",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1
    # The run carries the raw Service Hook payload for the automation to read.
    run = (await async_session.execute(select(AutomationRun))).scalars().one()
    assert run.event_payload is not None
    assert run.event_payload["event_key"] == "git.pullrequest.created"
    assert run.event_payload["payload"] == azure_devops_pr_payload["payload"]


@pytest.mark.asyncio
async def test_receive_azure_devops_event_without_event_type_is_ignored(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    azure_devops_pr_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """An Azure DevOps delivery without eventType is acknowledged, not run."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    del azure_devops_pr_payload["payload"]["eventType"]

    signature, body = sign_payload(azure_devops_pr_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/azure_devops",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    assert response.json()["matched"] == 0


@pytest.mark.asyncio
async def test_receive_bitbucket_data_center_event_with_matching_automation(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    bitbucket_data_center_pr_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Test receiving Bitbucket Data Center event that matches an automation."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Test Bitbucket DC Automation",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "bitbucket_data_center",
            "on": "pr:opened",
            "filter": "pullRequest.toRef.repository.project.key == 'PROJ'",
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(bitbucket_data_center_pr_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/bitbucket_data_center",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 1
    assert len(data["runs_created"]) == 1


@pytest.mark.asyncio
async def test_receive_github_event_invalid_signature(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that invalid signature is rejected."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    _, body = sign_payload(github_push_payload, "test-secret")

    # Wrong signature
    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": "sha256=invalid",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 401
    assert "Invalid signature" in response.json()["detail"]


@pytest.mark.asyncio
async def test_receive_github_event_missing_signature(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that missing signature is rejected."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    _, body = sign_payload(github_push_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={"Content-Type": "application/json"},
        # No X-Hub-Signature-256 header
    )

    assert response.status_code == 401
    assert "Missing signature" in response.json()["detail"]


@pytest.mark.asyncio
async def test_receive_github_event_undetectable_payload_returns_200(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
):
    """Payload whose structure doesn't match any known GitHub event is treated
    as an unrecognized event type. We acknowledge the webhook with matched=0
    rather than failing with 400, since the payload is structurally valid - the
    service just doesn't have a detection rule for it. See APP-2668.
    """
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    # Payload with payload that doesn't match any known GitHub event structure
    payload = {"payload": {"data": "test"}}
    signature, body = sign_payload(payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["received"] is True
    assert body["matched"] == 0
    assert body["runs_created"] == []


@pytest.mark.asyncio
async def test_receive_github_event_missing_payload(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that missing payload returns 400."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    # Payload with event_type but no payload
    payload = {"event_type": "push"}
    signature, body = sign_payload(payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 400
    assert "Missing payload" in response.json()["detail"]


@pytest.mark.asyncio
async def test_receive_github_event_unrecognised_payload_shape_returns_200(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
):
    """A claim of a known event_type with a payload that doesn't match the
    service's detection rules is treated as an unrecognized event type and
    acknowledged with matched=0 rather than failing with 400. See APP-2668.
    """
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    # event_type says "push" but the inner payload doesn't have ref/commits,
    # so the service can't recognise the event type
    payload = {
        "event_type": "push",
        "payload": {"invalid": "data"},
    }
    signature, body = sign_payload(payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["received"] is True
    assert body["matched"] == 0
    assert body["runs_created"] == []


@pytest.mark.asyncio
async def test_receive_github_event_unknown_event_type(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
):
    """Unknown GitHub event types are acknowledged with matched=0. The webhook
    is well-formed and authenticated; the service simply doesn't have a
    detection rule for the event type. See APP-2668.
    """
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    payload = {
        "event_type": "workflow_job",
        "payload": {
            "action": "in_progress",
            "workflow_job": {"id": 1},
            "repository": {"id": 1, "name": "r", "full_name": "o/r", "private": False},
            "sender": {"id": 1, "login": "u"},
            "installation": {"id": 1},
        },
    }
    signature, body = sign_payload(payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["received"] is True
    assert body["matched"] == 0
    assert body["runs_created"] == []


@pytest.mark.asyncio
async def test_receive_github_event_filter_mismatch(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """Test that events not matching filters don't create runs."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    # Create automation that filters on different repo (using JMESPath filter)
    automation = Automation(
        id=uuid.uuid4(),
        user_id=mock_authenticated_user.user_id,
        org_id=org_id,
        name="Test Push Automation",
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={
            "type": "event",
            "source": "github",
            "on": "push",
            "filter": "repository.full_name == 'different/repo'",
        },
    )
    async_session.add(automation)
    await async_session.commit()

    signature, body = sign_payload(github_push_payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["received"] is True
    assert data["matched"] == 0  # No match due to filter


@pytest.mark.asyncio
async def test_receive_unknown_source(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that unknown source without custom webhook returns 404."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    payload = {"data": "test"}
    signature, body = sign_payload(payload, "test-secret")

    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/unknown-source",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 404
    assert "Unknown webhook source" in response.json()["detail"]


@pytest.mark.asyncio
async def test_redelivered_github_event_creates_runs_once(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """A repeated X-GitHub-Delivery is acknowledged 2XX but not routed again."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name="Test Push Automation",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": "github", "on": "push"},
        )
    )
    await async_session.commit()

    signature, body = sign_payload(github_push_payload, "test-secret")
    headers = {
        "X-Hub-Signature-256": signature,
        "X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
        "Content-Type": "application/json",
    }
    url = f"/api/automation/v1/events/{org_id}/github"

    first = await async_client.post(url, content=body, headers=headers)
    second = await async_client.post(url, content=body, headers=headers)

    assert first.status_code == 200
    assert first.json()["matched"] == 1
    assert len(first.json()["runs_created"]) == 1

    assert second.status_code == 200
    assert second.json()["matched"] == 0
    assert second.json()["runs_created"] == []

    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert len(runs) == 1
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert len(events) == 1
    assert events[0].provider_event_id == "72d3162e-cc78-11e3-81ab-4c9367dc0958"


@pytest.mark.asyncio
async def test_github_event_without_a_delivery_header_is_still_recorded(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
):
    """No delivery id: recorded with a NULL key, and never deduplicated."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")

    signature, body = sign_payload(github_push_payload, "test-secret")
    headers = {
        "X-Hub-Signature-256": signature,
        "Content-Type": "application/json",
    }
    url = f"/api/automation/v1/events/{org_id}/github"

    first = await async_client.post(url, content=body, headers=headers)
    second = await async_client.post(url, content=body, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200

    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert len(events) == 2
    assert {event.provider_event_id for event in events} == {None}
    assert {event.matched_count for event in events} == {0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "payload_fixture", "on", "delivery_id"),
    [
        (
            "bitbucket_data_center",
            "bitbucket_data_center_pr_payload",
            "pr:opened",
            # Bitbucket DC's X-Request-Id, forwarded by the OpenHands server.
            "@1AB2CD3x4EF5GH6x7IJ8KL9x0",
        ),
        (
            "jira_dc",
            "jira_dc_comment_payload",
            "comment_created",
            # The body signature the OpenHands server already dedupes on.
            "9c1f2e8d7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f2e1d0c9b8a7f6e5d4c3b2a1f0e",
        ),
    ],
)
async def test_redelivered_data_center_event_creates_runs_once(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
    request: pytest.FixtureRequest,
    source: str,
    payload_fixture: str,
    on: str,
    delivery_id: str,
):
    """Both Data Center sources dedupe on the delivery id in the shared header.

    A repeat with the same id is acknowledged 2XX but routed to nothing; the
    same body under a new id is a new delivery and routes again.
    """
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    payload = request.getfixturevalue(payload_fixture)

    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name=f"On {source} {on}",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": source, "on": on},
        )
    )
    await async_session.commit()

    signature, body = sign_payload(payload, "test-secret")
    headers = {
        "X-Hub-Signature-256": signature,
        "X-GitHub-Delivery": delivery_id,
        "Content-Type": "application/json",
    }
    url = f"/api/automation/v1/events/{org_id}/{source}"

    first = await async_client.post(url, content=body, headers=headers)
    second = await async_client.post(url, content=body, headers=headers)

    assert first.status_code == 200
    assert first.json()["matched"] == 1
    assert len(first.json()["runs_created"]) == 1

    assert second.status_code == 200
    assert second.json()["matched"] == 0
    assert second.json()["runs_created"] == []

    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert len(runs) == 1
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert [event.provider_event_id for event in events] == [delivery_id]

    third = await async_client.post(
        url, content=body, headers={**headers, "X-GitHub-Delivery": f"{delivery_id}-2"}
    )
    assert third.status_code == 200
    assert third.json()["matched"] == 1
    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert len(runs) == 2


@pytest.mark.asyncio
async def test_jira_dc_delivery_fanned_out_to_two_orgs_runs_in_each(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    jira_dc_comment_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """The OpenHands server forwards one Jira DC delivery to every org with a
    Jira DC automation under the same id; dedupe is per org, so each runs."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    other_org = uuid.uuid4()
    for target in (org_id, other_org):
        async_session.add(
            Automation(
                id=uuid.uuid4(),
                user_id=mock_authenticated_user.user_id,
                org_id=target,
                name="On Jira DC comments",
                tarball_path="oh-internal://uploads/test.tar.gz",
                entrypoint="python main.py",
                trigger={"type": "event", "source": "jira_dc", "on": "comment_created"},
            )
        )
    await async_session.commit()

    signature, body = sign_payload(jira_dc_comment_payload, "test-secret")
    headers = {
        "X-Hub-Signature-256": signature,
        "X-GitHub-Delivery": "same-delivery",
        "Content-Type": "application/json",
    }
    for target in (org_id, other_org):
        response = await async_client.post(
            f"/api/automation/v1/events/{target}/jira_dc", content=body, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["matched"] == 1

    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert len(runs) == 2
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert {event.org_id for event in events} == {org_id, other_org}
    assert {event.provider_event_id for event in events} == {"same-delivery"}


def _github_push_automation(
    user_id: uuid.UUID, org_id: uuid.UUID, name: str, **values
) -> Automation:
    return Automation(
        id=uuid.uuid4(),
        user_id=user_id,
        org_id=org_id,
        name=name,
        tarball_path="oh-internal://uploads/test.tar.gz",
        entrypoint="python main.py",
        trigger={"type": "event", "source": "github", "on": "push"},
        **values,
    )


@pytest.mark.asyncio
async def test_broadcast_event_reaches_only_automations_that_accept_it(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """An automation older than broadcast events keeps receiving only the
    events sent to its own organization."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    user_id = mock_authenticated_user.user_id
    existing = _github_push_automation(
        user_id, org_id, "existing", accepts_broadcast_events=False
    )
    created = _github_push_automation(user_id, org_id, "created since")
    async_session.add_all([existing, created])
    await async_session.commit()
    url = f"/api/automation/v1/events/{org_id}/github"

    async def deliver(payload: dict, delivery_id: str) -> dict:
        signature, body = sign_payload(payload, "test-secret")
        response = await async_client.post(
            url,
            content=body,
            headers={
                "X-Hub-Signature-256": signature,
                "X-GitHub-Delivery": delivery_id,
                "Content-Type": "application/json",
            },
        )
        assert response.status_code == 200
        return response.json()

    broadcast = await deliver({**github_push_payload, "broadcast": True}, "one")
    direct = await deliver(github_push_payload, "two")
    # Only the forwarder's own `true` marks a delivery.
    unmarked = await deliver({**github_push_payload, "broadcast": "true"}, "three")

    assert broadcast["matched"] == 1
    assert direct["matched"] == 2
    assert unmarked["matched"] == 2
    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    broadcast_runs = [run for run in runs if str(run.id) in broadcast["runs_created"]]
    assert [run.automation_id for run in broadcast_runs] == [created.id]


@pytest.mark.asyncio
async def test_custom_webhook_payload_cannot_mark_itself_broadcast(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    mock_authenticated_user,
):
    """`broadcast` is the built-in forwarder's; in a provider's own payload it
    is only data."""
    await _add_custom_webhook(async_session, org_id, "orders")
    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name="existing",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": "orders", "on": "order.created"},
            accepts_broadcast_events=False,
        )
    )
    await async_session.commit()

    signature, body = sign_payload(
        {"type": "order.created", "broadcast": True}, "s3cret-value"
    )
    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/orders",
        content=body,
        headers={"X-Signature-256": signature, "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["matched"] == 1


@pytest.mark.asyncio
async def test_accept_broadcast_turns_on_an_orgs_automations_on_the_source(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    github_push_payload: dict,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    """A forwarder that stops delivering an org's events to it directly keeps
    its existing automations receiving them."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    user_id = mock_authenticated_user.user_id
    other_org = uuid.uuid4()

    def existing(target: uuid.UUID, name: str, **values) -> Automation:
        return _github_push_automation(
            user_id, target, name, accepts_broadcast_events=False, **values
        )

    enabled = existing(org_id, "enabled")
    disabled = existing(org_id, "disabled", enabled=False)
    deleted = existing(org_id, "deleted", deleted_at=utcnow())
    other_source = existing(org_id, "other source")
    other_source.trigger = {"type": "event", "source": "azure_devops", "on": "*"}
    elsewhere = existing(other_org, "another org")
    async_session.add_all([enabled, disabled, deleted, other_source, elsewhere])
    await async_session.commit()
    url = f"/api/automation/v1/events/{org_id}/github/accept-broadcast"
    headers = {
        "X-Hub-Signature-256": sign_text(
            f"{org_id}/github/accept-broadcast", "test-secret"
        )
    }

    first = await async_client.post(url, headers=headers)
    second = await async_client.post(url, headers=headers)

    assert first.status_code == 200
    assert first.json() == {"updated": 2}
    assert second.json() == {"updated": 0}
    async_session.expire_all()
    accepting = {
        automation.name
        for automation in (await async_session.execute(select(Automation))).scalars()
        if automation.accepts_broadcast_events
    }
    assert accepting == {"enabled", "disabled"}

    signature, body = sign_payload(
        {**github_push_payload, "broadcast": True}, "test-secret"
    )
    delivered = await async_client.post(
        f"/api/automation/v1/events/{org_id}/github",
        content=body,
        headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"},
    )
    assert delivered.json()["matched"] == 1


@pytest.mark.asyncio
async def test_accept_broadcast_requires_the_forwarders_signature_for_that_org(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    monkeypatch: pytest.MonkeyPatch,
    mock_authenticated_user,
):
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "test-secret")
    existing = _github_push_automation(
        mock_authenticated_user.user_id,
        org_id,
        "existing",
        accepts_broadcast_events=False,
    )
    async_session.add(existing)
    await async_session.commit()
    url = f"/api/automation/v1/events/{org_id}/github/accept-broadcast"

    def signed(text: str, secret: str = "test-secret") -> dict[str, str]:
        return {"X-Hub-Signature-256": sign_text(text, secret)}

    unsigned = await async_client.post(url)
    wrong_secret = await async_client.post(
        url, headers=signed(f"{org_id}/github/accept-broadcast", "another-secret")
    )
    # A signature made for another organization, or for reading the source's
    # event types, does not open this one.
    another_org = await async_client.post(
        url, headers=signed(f"{uuid.uuid4()}/github/accept-broadcast")
    )
    read_signature = await async_client.post(url, headers=signed("github"))
    custom_source = await async_client.post(
        f"/api/automation/v1/events/{org_id}/orders/accept-broadcast",
        headers=signed(f"{org_id}/orders/accept-broadcast"),
    )

    assert unsigned.status_code == 401
    assert wrong_secret.status_code == 401
    assert another_org.status_code == 401
    assert read_signature.status_code == 401
    assert custom_source.status_code == 404
    await async_session.refresh(existing)
    assert existing.accepts_broadcast_events is False


async def _add_custom_webhook(
    async_session,
    org_id: uuid.UUID,
    source: str,
    *,
    secret: str = "s3cret-value",
    event_id_header: str | None = None,
) -> None:
    async_session.add(
        CustomWebhook(
            org_id=org_id,
            name=source,
            source=source,
            webhook_secret=secret,
            event_key_expr="type",
            signature_header="X-Signature-256",
            event_id_header=event_id_header,
        )
    )
    await async_session.commit()


@pytest.mark.asyncio
async def test_redelivered_custom_event_creates_runs_once(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    mock_authenticated_user,
):
    """A custom source's configured delivery header dedupes through the same path."""
    await _add_custom_webhook(
        async_session, org_id, "canvas", event_id_header="X-GitHub-Delivery"
    )
    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name="On canvas events",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": "canvas", "on": "review_requested"},
        )
    )
    await async_session.commit()

    body = json.dumps({"type": "review_requested"}).encode()
    digest = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    headers = {
        "X-Signature-256": f"sha256={digest}",
        "X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
        "Content-Type": "application/json",
    }
    url = f"/api/automation/v1/events/{org_id}/canvas"

    first = await async_client.post(url, content=body, headers=headers)
    second = await async_client.post(url, content=body, headers=headers)

    assert first.status_code == 200
    assert first.json()["matched"] == 1
    assert len(first.json()["runs_created"]) == 1

    # The redelivery is acknowledged but not routed again.
    assert second.status_code == 200
    assert second.json()["matched"] == 0
    assert second.json()["runs_created"] == []

    runs = (await async_session.execute(select(AutomationRun))).scalars().all()
    assert len(runs) == 1
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert len(events) == 1
    assert events[0].provider_event_id == "72d3162e-cc78-11e3-81ab-4c9367dc0958"


def _slack_headers(body: bytes, secret: str = "s3cret-value") -> dict[str, str]:
    """Sign a body the way Slack's Events API does."""
    now = str(int(time.time()))
    signed = b"v0:" + now.encode() + b":" + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return {
        "X-Slack-Signature": f"v0={digest}",
        "X-Slack-Request-Timestamp": now,
        "Content-Type": "application/json",
    }


async def _add_slack_webhook(async_session, org_id: uuid.UUID, source: str) -> None:
    """A Slack Events API webhook: v0 signing and a body-derived delivery id."""
    async_session.add(
        CustomWebhook(
            org_id=org_id,
            name=source,
            source=source,
            webhook_secret="s3cret-value",
            event_key_expr="event.type",
            signature_header="X-Slack-Signature",
            signature_scheme="slack_v0",
            # Slack's delivery id. event.ts is not one: a mention's message and
            # app_mention events share it. A URL verification carries neither.
            event_id_expr="event_id",
        )
    )
    await async_session.commit()


def _slack_event(event_id: str, event_type: str) -> dict:
    """An Events API delivery, as Slack wraps every event."""
    return {
        "type": "event_callback",
        "team_id": "T123ABC456",
        "event_id": event_id,
        "event": {
            "type": event_type,
            "channel": "C123ABC456",
            "ts": "1725864000.000100",
            "text": "<@U0LAN0Z89> hello",
        },
    }


async def _post_slack(async_client: AsyncClient, org_id: uuid.UUID, payload):
    body = json.dumps(payload).encode()
    return await async_client.post(
        f"/api/automation/v1/events/{org_id}/slack",
        content=body,
        headers=_slack_headers(body),
    )


@pytest.mark.asyncio
async def test_slack_url_verification_challenge_is_echoed(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    mock_authenticated_user,
    caplog: pytest.LogCaptureFixture,
):
    """A signed URL verification is answered with its challenge, verbatim.

    Slack's first delivery to a new webhook URL must be answered with the raw
    challenge string, before any event parsing or body-ID extraction (the
    verification payload has no event_id).
    """
    await _add_slack_webhook(async_session, org_id, "slack")
    caplog.set_level(logging.INFO, logger="automation.event_router")

    response = await _post_slack(
        async_client,
        org_id,
        {"type": "url_verification", "challenge": "3eZbrw1a6mfsZjFAdZuk"},
    )

    assert response.status_code == 200
    assert response.text == "3eZbrw1a6mfsZjFAdZuk"
    assert response.headers["content-type"].startswith("text/plain")
    assert "Answered URL verification for source=slack" in caplog.text

    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"type": "url_verification"},
        {"type": "url_verification", "challenge": ""},
        {"type": "url_verification", "challenge": 123},
    ],
    ids=["missing", "empty", "not-a-string"],
)
async def test_slack_url_verification_rejects_an_invalid_challenge(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    payload: dict,
):
    """A verification without a usable challenge is a bad request, not a run."""
    await _add_slack_webhook(async_session, org_id, "slack")

    response = await _post_slack(async_client, org_id, payload)

    assert response.status_code == 400
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert events == []


@pytest.mark.asyncio
async def test_slack_url_verification_requires_a_valid_signature(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
):
    """The challenge is echoed only to a delivery Slack signed."""
    await _add_slack_webhook(async_session, org_id, "slack")

    body = json.dumps(
        {"type": "url_verification", "challenge": "3eZbrw1a6mfsZjFAdZuk"}
    ).encode()
    headers = _slack_headers(body)
    headers["X-Slack-Signature"] = "v0=" + "0" * 64
    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/slack",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_slack_url_verification_is_only_read_from_an_object(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
):
    """A signed non-object body is not a handshake and does not crash it."""
    await _add_slack_webhook(async_session, org_id, "slack")

    response = await _post_slack(
        async_client, org_id, [{"type": "url_verification", "challenge": "c"}]
    )

    assert response.status_code != 500
    assert response.text != "c"


@pytest.mark.asyncio
async def test_url_verification_is_an_ordinary_event_for_other_schemes(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    mock_authenticated_user,
):
    """Only slack_v0 answers the handshake; other schemes route the payload."""
    async_session.add(
        CustomWebhook(
            org_id=org_id,
            name="hooks",
            source="hooks",
            webhook_secret="s3cret-value",
            event_key_expr="type",
            signature_header="X-Signature-256",
        )
    )
    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name="On url_verification",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": "hooks", "on": "url_verification"},
        )
    )
    await async_session.commit()

    body = json.dumps({"type": "url_verification", "challenge": "c"}).encode()
    digest = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    response = await async_client.post(
        f"/api/automation/v1/events/{org_id}/hooks",
        content=body,
        headers={
            "X-Signature-256": f"sha256={digest}",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200
    assert response.json()["matched"] == 1


@pytest.mark.asyncio
async def test_slack_events_still_route_after_verification(
    async_client: AsyncClient,
    org_id: uuid.UUID,
    async_session,
    mock_authenticated_user,
):
    """After the handshake, signed events on the webhook parse, dedupe and route.

    A mention arrives twice when the app subscribes to messages too: as a
    message event and as an app_mention, with the same ts but distinct
    event_ids. Only a retry of the same event_id is a duplicate.
    """
    await _add_slack_webhook(async_session, org_id, "slack")
    async_session.add(
        Automation(
            id=uuid.uuid4(),
            user_id=mock_authenticated_user.user_id,
            org_id=org_id,
            name="On slack mentions",
            tarball_path="oh-internal://uploads/test.tar.gz",
            entrypoint="python main.py",
            trigger={"type": "event", "source": "slack", "on": "app_mention"},
        )
    )
    await async_session.commit()

    verification = await _post_slack(
        async_client, org_id, {"type": "url_verification", "challenge": "c"}
    )
    message = await _post_slack(async_client, org_id, _slack_event("Ev1", "message"))
    mention = await _post_slack(
        async_client, org_id, _slack_event("Ev2", "app_mention")
    )
    retry = await _post_slack(async_client, org_id, _slack_event("Ev2", "app_mention"))

    assert verification.text == "c"
    assert message.json()["matched"] == 0
    assert mention.json()["matched"] == 1
    assert retry.json()["matched"] == 0
    events = (await async_session.execute(select(IntegrationEvent))).scalars().all()
    assert sorted(event.provider_event_id for event in events) == ["Ev1", "Ev2"]
