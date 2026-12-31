import json
import shutil
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from openhands.automation.config import clear_config_cache
from openhands.automation.models import Automation, ConcurrencyPool
from openhands.automation.plugin_specs import AutomationPluginSource
from openhands.automation.router import (
    _resolve_plugin_spec_update_fields_reusing_existing_profiles,
)


TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
SLACK_TEAM_ID = "T12345678"
SLACK_BOT_USER_ID = "U87654321"


def configure_slack_stream(monkeypatch, org_id: uuid.UUID = TEST_ORG_ID) -> None:
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
    monkeypatch.setenv(
        "AUTOMATION_SLACK_APPS",
        json.dumps(
            [
                {
                    "org_id": str(org_id),
                    "app_token": "xapp-1",
                    "bot_token": "xoxb-1",
                    "team_id": SLACK_TEAM_ID,
                    "bot_user_id": SLACK_BOT_USER_ID,
                }
            ]
        ),
    )
    clear_config_cache()


@pytest.fixture(autouse=True)
def allow_local_plugin_sources_in_router_tests(monkeypatch):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources",
        lambda: True,
    )


def test_preflight_manifest_preserves_retryable_plugin_source_error(monkeypatch):
    from contextlib import contextmanager

    from openhands.automation.plugin_specs import preflight_manifest
    from openhands.sdk.plugin import PluginSourceError

    @contextmanager
    def fail_preflight(**kwargs):
        raise PluginSourceError("source_unavailable", "GitHub unavailable")
        yield

    monkeypatch.setattr(
        "openhands.automation.plugin_specs.preflight_plugin", fail_preflight
    )

    with pytest.raises(Exception) as exc_info:
        preflight_manifest(AutomationPluginSource(source="github:org/plugin"))

    exc = exc_info.value
    assert getattr(exc, "code") == "source_unavailable"
    assert getattr(exc, "status_code") == 502
    assert "GitHub unavailable" in str(exc)


def write_plugin(root: Path) -> Path:
    plugin = root / "plugin"
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "scripts" / "main.py").write_text("print('hello')\n")
    automation = {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python3 scripts/main.py"},
        "runtime": {
            "agent_profile": {
                "required": True,
                "default_name": "agent-default",
            },
            "llm_profile": {"required": True, "default_name": "default"},
        },
        "config_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"message": {"type": "string"}},
        },
    }
    (plugin / ".plugin").mkdir()
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "hello-world-automation",
                "version": "0.1.0",
                "description": "test plugin",
                "automation": automation,
            }
        )
    )
    (plugin / "automation-plugin.json").write_text(
        json.dumps({"name": "hello-world-automation", **automation})
    )
    return plugin


def write_conversation_plugin(root: Path) -> Path:
    plugin = root / "conversation-plugin"
    (plugin / "commands").mkdir(parents=True)
    (plugin / "commands" / "hello.md").write_text("Say hello from the automation.\n")
    (plugin / ".plugin").mkdir()
    automation = {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"runner": "conversation", "command": "hello"},
        "runtime": {
            "agent_profile": {
                "required": True,
                "default_name": "agent-default",
            },
        },
    }
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "hello-world-automation",
                "version": "0.1.0",
                "description": "test plugin",
                "automation": automation,
            }
        )
    )
    (plugin / "automation-plugin.json").write_text(
        json.dumps({"name": "hello-world-automation", **automation})
    )
    return plugin


def _write_plugin_automation(plugin: Path, manifest: dict) -> None:
    (plugin / "automation-plugin.json").write_text(json.dumps(manifest))
    metadata = json.loads((plugin / ".plugin" / "plugin.json").read_text())
    metadata["automation"] = {
        key: value for key, value in manifest.items() if key != "name"
    }
    (plugin / ".plugin" / "plugin.json").write_text(json.dumps(metadata))


def _write_plugin_with_outcomes(root: Path, outcomes: dict) -> Path:
    plugin = write_plugin(root)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    _write_plugin_automation(plugin, {**manifest, "outcomes": outcomes})
    return plugin


def write_suggested_trigger_plugin(root: Path, suggested_trigger: dict) -> Path:
    plugin = write_conversation_plugin(root)
    data = json.loads((plugin / "automation-plugin.json").read_text())
    data["suggested_trigger"] = suggested_trigger
    _write_plugin_automation(plugin, data)
    return plugin


@pytest.mark.asyncio
async def test_create_plugin_spec_automation(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "config": {"message": "hi"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "Hello Plugin"
    assert data["tarball_path"] == "plugin-spec://runtime"
    assert (
        data["entrypoint"] == 'cd "$AUTOMATION_PLUGIN_ROOT" && python3 scripts/main.py'
    )
    assert data["plugin_spec"] == {
        "plugin": {"source": str(plugin)},
        "config": {"message": "hi"},
    }
    assert data["outcome_stream_name"] is None
    assert data["agent_profile_id"] == agent_profiles_api.profile_id
    assert data["model"] is None


@pytest.mark.asyncio
async def test_create_plugin_spec_stores_manifest_outcome_stream_name(
    async_client, tmp_path, agent_profiles_api
):
    plugin = _write_plugin_with_outcomes(tmp_path, {"stream_name": "code-review"})

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201, response.text
    assert response.json()["outcome_stream_name"] == "code-review"


@pytest.mark.asyncio
async def test_patch_plugin_spec_updates_and_clears_outcome_stream_name(
    async_client, tmp_path, agent_profiles_api
):
    plugin_v1 = write_plugin(tmp_path / "v1")
    plugin_v2 = _write_plugin_with_outcomes(
        tmp_path / "v2", {"stream_name": "code-review"}
    )
    plugin_v3 = _write_plugin_with_outcomes(
        tmp_path / "v3", {"stream_name": "security-review"}
    )
    plugin_v4 = write_plugin(tmp_path / "v4")

    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin_v1)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201, created.text
    assert created.json()["outcome_stream_name"] is None

    for plugin, expected in (
        (plugin_v2, "code-review"),
        (plugin_v3, "security-review"),
        (plugin_v4, None),
    ):
        response = await async_client.patch(
            f"/api/automation/v1/{created.json()['id']}",
            json={"plugin": {"source": str(plugin)}},
            headers=agent_profiles_api.caller_auth,
        )
        assert response.status_code == 200, response.text
        assert response.json()["outcome_stream_name"] == expected


@pytest.mark.asyncio
async def test_create_plugin_spec_uses_manifest_suggested_trigger(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_suggested_trigger_plugin(
        tmp_path, {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"}
    )

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={"name": "Hello Plugin", "plugin": {"source": str(plugin)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["trigger"] == {
        "type": "cron",
        "schedule": "0 9 * * *",
        "timezone": "UTC",
    }
    assert data["keep_alive"] is None


@pytest.mark.asyncio
async def test_create_plugin_spec_renders_suggested_trigger_template(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["config_schema"] = {
        "type": "object",
        "required": ["repository"],
        "properties": {
            "repository": {"type": "string"},
            "label": {"type": "string", "default": "ready-for-review"},
        },
    }
    manifest["suggested_trigger_template"] = {
        "type": "event",
        "source": "github",
        "on": "pull_request.labeled",
        "filter": (
            "repository.full_name == {{ json config.repository }} && "
            "contains(pull_request.labels[].name, {{ json config.label }})"
        ),
    }
    _write_plugin_automation(plugin, manifest)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "config": {"repository": "OpenHands/automation"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["plugin_spec"]["config"] == {
        "repository": "OpenHands/automation",
        "label": "ready-for-review",
    }
    assert data["trigger"] == {
        "type": "event",
        "source": "github",
        "on": "pull_request.labeled",
        "filter": (
            'repository.full_name == "OpenHands/automation" && '
            'contains(pull_request.labels[].name, "ready-for-review")'
        ),
        "destination": "dispatch_run",
        "subject_key_expr": None,
        "turn_text_expr": None,
        "wake_agent": True,
    }


@pytest.mark.asyncio
async def test_create_plugin_spec_continue_conversation_defaults_keep_alive_true(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_suggested_trigger_plugin(
        tmp_path,
        {
            "type": "event",
            "source": "github",
            "on": "issue_comment.created",
            "destination": "continue_conversation",
            "subject_key_expr": "repository.full_name",
        },
    )

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={"name": "Hello Plugin", "plugin": {"source": str(plugin)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["trigger"]["destination"] == "continue_conversation"
    assert data["keep_alive"] is True


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_keep_alive_false_for_continue_conversation(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_suggested_trigger_plugin(
        tmp_path,
        {
            "type": "event",
            "source": "github",
            "on": "issue_comment.created",
            "destination": "continue_conversation",
            "subject_key_expr": "repository.full_name",
        },
    )

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "keep_alive": False,
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 400
    assert "keep_alive cannot be false" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_unconfigured_suggested_event_source(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_suggested_trigger_plugin(
        tmp_path,
        {
            "type": "event",
            "source": "linear",
            "on": "Issue",
        },
    )

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={"name": "Hello Plugin", "plugin": {"source": str(plugin)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "Event source `linear` is not configured" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_accepts_configured_stream_source(
    async_client, tmp_path, agent_profiles_api, monkeypatch
):
    configure_slack_stream(monkeypatch)
    plugin = write_suggested_trigger_plugin(
        tmp_path,
        {
            "type": "event",
            "source": "slack",
            "on": "app_mention",
            "filter": f"team_id == '{SLACK_TEAM_ID}'",
        },
    )

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={"name": "Hello Plugin", "plugin": {"source": str(plugin)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["trigger"]["source"] == "slack"
    assert data["trigger"]["on"] == "app_mention"


@pytest.mark.asyncio
async def test_create_plugin_spec_conversation_runner_uses_stock_runner(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_conversation_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    data = response.json()
    assert data["tarball_path"] == "plugin-spec://runtime"
    assert data["setup_script_path"] == "setup.sh"
    assert data["entrypoint"].endswith(" main.py")
    assert data["plugin_spec"] == {
        "plugin": {"source": str(plugin)},
        "config": {},
    }
    assert data["agent_profile_id"] == agent_profiles_api.profile_id


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_runtime_overrides(async_client, tmp_path):
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "agent_profile_name": "agent-default",
            "model": "default",
        },
    )

    assert response.status_code == 422
    assert "Extra inputs are not permitted" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_validates_manifest_config_defaults(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["config_schema"]["required"] = ["message"]
    _write_plugin_automation(plugin, manifest)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "Plugin automation config is invalid" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_applies_config_defaults(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["config_schema"]["properties"]["message"]["default"] = "hello"
    _write_plugin_automation(plugin, manifest)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["plugin_spec"]["config"] == {"message": "hello"}


@pytest.mark.asyncio
async def test_patch_plugin_config_and_trigger_in_place(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["config_schema"]["properties"]["repos"] = {
        "type": "array",
        "items": {"type": "string"},
    }
    _write_plugin_automation(plugin, manifest)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Reviewer",
            "plugin": {"source": str(plugin)},
            "config": {"message": "old", "repos": ["OpenHands/OpenHands"]},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )
    original = created.json()
    endpoint = f"/api/automation/v1/{original['id']}"
    trigger = {"type": "cron", "schedule": "0 10 * * *"}
    config = {"message": "new", "repos": ["OpenHands/OpenHands", "OpenHands/docs"]}
    response = await async_client.patch(
        endpoint, json={"config": config, "trigger": trigger}
    )
    assert response.status_code == 200
    saved = (await async_client.get(endpoint)).json()
    assert saved["plugin_spec"] == {**original["plugin_spec"], "config": config}
    assert saved["trigger"]["schedule"] == trigger["schedule"]
    for field in ("id", "user_id", "created_at", "agent_profile_id", "entrypoint"):
        assert saved[field] == original[field]

    for invalid_config in (None, {"message": 123}, {"unknown": True}):
        rejected = await async_client.patch(
            endpoint,
            json={"config": invalid_config, "trigger": original["trigger"]},
        )
        assert rejected.status_code == 422
        unchanged = (await async_client.get(endpoint)).json()
        assert unchanged["trigger"] == saved["trigger"]
        assert unchanged["plugin_spec"] == saved["plugin_spec"]

    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["config_schema"]["properties"]["message"]["default"] = "default"
    _write_plugin_automation(plugin, manifest)
    cleared = await async_client.patch(endpoint, json={"config": {}})
    assert cleared.status_code == 200
    assert cleared.json()["plugin_spec"]["config"] == {"message": "default"}


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [None, {"message": "new config"}, {}])
async def test_patch_plugin_spec_updates_plugin_source(
    async_client, tmp_path, agent_profiles_api, config
):
    plugin_v1 = write_plugin(tmp_path / "v1")
    plugin_v2 = write_plugin(tmp_path / "v2")
    (plugin_v2 / "setup.sh").write_text("#!/usr/bin/env bash\n")
    manifest = json.loads((plugin_v2 / "automation-plugin.json").read_text())
    manifest["entrypoint"] = {
        "command": "python3 scripts/main_v2.py",
        "setup_script": "setup.sh",
    }
    _write_plugin_automation(plugin_v2, manifest)

    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin_v1)},
            "config": {"message": "original"},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={
            "plugin": {"source": str(plugin_v2), "ref": "main"},
            **({"config": config} if config is not None else {}),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["plugin_spec"] == {
        "plugin": {"source": str(plugin_v2), "ref": "main"},
        "config": config if config is not None else {"message": "original"},
    }
    assert data["tarball_path"] == "plugin-spec://runtime"
    assert data["setup_script_path"] == "setup.sh"
    assert (
        data["entrypoint"]
        == 'cd "$AUTOMATION_PLUGIN_ROOT" && python3 scripts/main_v2.py'
    )
    assert data["agent_profile_id"] == agent_profiles_api.profile_id


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["plugin", "config"])
async def test_patch_plugin_spec_rejects_runtime_overrides(
    async_client, tmp_path, agent_profiles_api, change
):
    plugin = write_plugin(tmp_path)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={
            change: {"source": str(plugin)} if change == "plugin" else {},
            "model": "default",
        },
    )

    assert response.status_code == 422
    assert "derive runtime fields from the plugin manifest" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["plugin", "config"])
async def test_patch_plugin_source_rejects_non_plugin_spec_automation(
    async_client, tmp_path, change
):
    plugin = write_plugin(tmp_path)
    created = await async_client.post(
        "/api/automation/v1",
        json={
            "name": "Raw Automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "https://example.com/code.tar.gz",
            "entrypoint": "python3 main.py",
        },
    )
    assert created.status_code == 201

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={change: {"source": str(plugin)} if change == "plugin" else {}},
    )

    assert response.status_code == 422
    assert "Only plugin-spec automations can update" in response.text


@pytest.mark.parametrize("config", [None, {"message": "updated"}, {}])
async def test_plugin_spec_update_fallback_reuses_existing_profile(tmp_path, config):
    plugin_v1 = write_plugin(tmp_path / "v1")
    plugin_v2 = write_plugin(tmp_path / "v2")
    manifest = json.loads((plugin_v2 / "automation-plugin.json").read_text())
    manifest["entrypoint"] = {"command": "python3 scripts/main_v2.py"}
    _write_plugin_automation(plugin_v2, manifest)
    profile_id = uuid.uuid4()
    automation = Automation(
        plugin_spec={
            "plugin": {"source": str(plugin_v1)},
            "config": {"message": "old"},
        },
        model=None,
        agent_profile_id=profile_id,
    )

    fields = await _resolve_plugin_spec_update_fields_reusing_existing_profiles(
        plugin=AutomationPluginSource(source=str(plugin_v2)),
        automation=automation,
        plugin_config=config,
    )

    assert fields["plugin_spec"] == {
        "plugin": {"source": str(plugin_v2)},
        "config": config if config is not None else {"message": "old"},
    }
    assert fields["agent_profile_id"] == profile_id
    assert fields["model"] is None
    assert (
        fields["entrypoint"]
        == 'cd "$AUTOMATION_PLUGIN_ROOT" && python3 scripts/main_v2.py'
    )


async def test_plugin_spec_update_fallback_rejects_profile_requirement_changes(
    tmp_path,
):
    plugin_v1 = write_plugin(tmp_path / "v1")
    plugin_v2 = write_plugin(tmp_path / "v2")
    manifest = json.loads((plugin_v2 / "automation-plugin.json").read_text())
    manifest["runtime"]["agent_profile"]["allowed_tools"] = ["terminal"]
    _write_plugin_automation(plugin_v2, manifest)
    automation = Automation(
        plugin_spec={"plugin": {"source": str(plugin_v1)}, "config": {}},
        model=None,
        agent_profile_id=uuid.uuid4(),
    )

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_plugin_spec_update_fields_reusing_existing_profiles(
            plugin=AutomationPluginSource(source=str(plugin_v2)),
            automation=automation,
        )

    assert exc_info.value.status_code == 403
    assert "changes profile requirements" in exc_info.value.detail


SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")


@pytest.mark.asyncio
async def test_create_plugin_spec_as_service_account(
    async_client, tmp_path, agent_profiles_api, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["user_id"] == str(SA_ID)
    assert response.json()["run_as_kind"] == "service"


@pytest.mark.asyncio
async def test_create_plugin_spec_as_non_sa_user_returns_422(
    async_client, tmp_path, agent_profiles_api, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID, account_type="human", role="member")
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "active service account" in response.json()["detail"]


PINNED_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def resolve_plugin_refs_to_pinned_sha(monkeypatch):
    """Make preflight report PINNED_SHA as the commit a branch ref resolves to."""
    from openhands.automation import plugin_specs

    real_preflight = plugin_specs.preflight_manifest

    def preflight(plugin, **kwargs):
        _resolved_ref, manifest = real_preflight(plugin, **kwargs)
        return PINNED_SHA, manifest

    monkeypatch.setattr("openhands.automation.router.preflight_manifest", preflight)


@pytest.mark.asyncio
async def test_sa_owned_plugin_stores_resolved_sha(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin), "ref": "main"},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["plugin_spec"]["plugin"] == {
        "source": str(plugin),
        "ref": PINNED_SHA,
    }
    # The caller (the default test user) created it; it runs as the SA.
    assert response.json()["created_by_user_id"] == (
        "12345678-1234-5678-1234-567812345678"
    )


@pytest.mark.asyncio
async def test_sa_owned_plugin_without_ref_stores_resolved_sha(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["plugin_spec"]["plugin"]["ref"] == PINNED_SHA


@pytest.mark.asyncio
async def test_run_as_user_plugin_keeps_the_requested_ref(
    async_client, tmp_path, agent_profiles_api, resolve_plugin_refs_to_pinned_sha
):
    plugin = write_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Plugin",
            "plugin": {"source": str(plugin), "ref": "main"},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["plugin_spec"]["plugin"]["ref"] == "main"


@pytest.mark.asyncio
async def test_patch_sa_owned_plugin_source_stores_resolved_sha(
    async_client,
    async_session,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    """A manager changing the ref of an SA-owned plugin pins the new one too."""
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin), "ref": "main"},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={"plugin": {"source": str(plugin), "ref": "release"}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert response.json()["plugin_spec"]["plugin"]["ref"] == PINNED_SHA


SECONDARY_SHA = "abcdefabcdefabcdefabcdefabcdefabcdefabcd"


@pytest.fixture
def resolve_secondary_plugin_refs_to_sha(monkeypatch, tmp_path):
    """Make preflight report SECONDARY_SHA as the commit a secondary ref resolves to."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from openhands.automation import plugin_specs

    real_preflight = plugin_specs.preflight_plugin
    secondary_source = str(tmp_path / "secondary" / "plugin")

    @contextmanager
    def preflight(**kwargs):
        if kwargs["source"] != secondary_source:
            with real_preflight(**kwargs) as checked:
                yield checked
            return
        with real_preflight(**{**kwargs, "ref": None}):
            yield SimpleNamespace(resolved_ref=SECONDARY_SHA)

    monkeypatch.setattr(plugin_specs, "preflight_plugin", preflight)


def _write_plugin_with_secondary(tmp_path: Path) -> tuple[Path, Path]:
    plugin = write_plugin(tmp_path)
    secondary = write_plugin(tmp_path / "secondary")
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest.setdefault("runtime", {})["plugins"] = [
        {"source": str(secondary), "ref": "main"}
    ]
    _write_plugin_automation(plugin, manifest)
    return plugin, secondary


@pytest.mark.asyncio
async def test_sa_owned_plugin_stores_resolved_sha_of_secondary_plugins(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
    resolve_secondary_plugin_refs_to_sha,
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin, secondary = _write_plugin_with_secondary(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "SA Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["plugin_spec"]["required_plugins"] == [
        {"source": str(secondary), "ref": SECONDARY_SHA}
    ]


@pytest.mark.asyncio
async def test_run_as_user_plugin_stores_no_secondary_pins(
    async_client,
    tmp_path,
    agent_profiles_api,
    resolve_secondary_plugin_refs_to_sha,
):
    plugin, _secondary = _write_plugin_with_secondary(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert "required_plugins" not in response.json()["plugin_spec"]


async def _create_human_plugin_spec(client, plugin, headers, ref="main"):
    created = await client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Plugin",
            "plugin": {"source": str(plugin), "ref": ref},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=headers,
    )
    assert created.status_code == 201
    return created.json()["id"]


@pytest.mark.asyncio
async def test_change_to_service_account_pins_branch_ref(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
    resolve_secondary_plugin_refs_to_sha,
):
    """A human-owned plugin on a branch is pinned to its commit at the run-as change."""
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin, secondary = _write_plugin_with_secondary(tmp_path)
    automation_id = await _create_human_plugin_spec(
        async_client, plugin, agent_profiles_api.caller_auth
    )

    response = await async_client.post(
        f"/api/automation/v1/{automation_id}/run-as",
        json={"to": "service", "service_account_id": str(SA_ID)},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    plugin_spec = response.json()["plugin_spec"]
    assert plugin_spec["plugin"]["ref"] == PINNED_SHA
    assert plugin_spec["required_plugins"] == [
        {"source": str(secondary), "ref": SECONDARY_SHA}
    ]
    stored = await async_client.get(
        f"/api/automation/v1/{automation_id}", headers=agent_profiles_api.caller_auth
    )
    assert stored.json()["plugin_spec"] == plugin_spec


@pytest.mark.asyncio
async def test_change_to_service_account_stores_the_pinned_manifest_fields(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    """The branch moved since create: the stored entrypoint follows the pin."""
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)
    automation_id = await _create_human_plugin_spec(
        async_client, plugin, agent_profiles_api.caller_auth
    )
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["entrypoint"] = {
        "command": "python3 scripts/main_v2.py",
        "setup_script": "scripts/setup.sh",
    }
    (plugin / "scripts" / "main_v2.py").write_text("print('v2')\n")
    (plugin / "scripts" / "setup.sh").write_text("true\n")
    _write_plugin_automation(plugin, manifest)

    response = await async_client.post(
        f"/api/automation/v1/{automation_id}/run-as",
        json={"to": "service", "service_account_id": str(SA_ID)},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert (
        response.json()["entrypoint"]
        == 'cd "$AUTOMATION_PLUGIN_ROOT" && python3 scripts/main_v2.py'
    )
    assert response.json()["setup_script_path"] == "scripts/setup.sh"


@pytest.mark.asyncio
async def test_change_to_service_account_accepts_full_sha_ref(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)
    automation_id = await _create_human_plugin_spec(
        async_client, plugin, agent_profiles_api.caller_auth, ref=PINNED_SHA
    )

    response = await async_client.post(
        f"/api/automation/v1/{automation_id}/run-as",
        json={"to": "service", "service_account_id": str(SA_ID)},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert response.json()["plugin_spec"]["plugin"]["ref"] == PINNED_SHA
    assert response.json()["plugin_spec"]["required_plugins"] == []


@pytest.mark.asyncio
async def test_change_to_service_account_fails_when_manifest_unavailable(
    async_client, tmp_path, agent_profiles_api, enterprise_api
):
    """No manifest, no pin: the run-as change is refused and the identity stays."""
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)
    automation_id = await _create_human_plugin_spec(
        async_client, plugin, agent_profiles_api.caller_auth
    )
    shutil.rmtree(plugin)

    response = await async_client.post(
        f"/api/automation/v1/{automation_id}/run-as",
        json={"to": "service", "service_account_id": str(SA_ID)},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "preflight automation plugin" in response.json()["detail"]
    stored = await async_client.get(
        f"/api/automation/v1/{automation_id}", headers=agent_profiles_api.caller_auth
    )
    assert stored.json()["run_as_kind"] == "user"
    assert stored.json()["plugin_spec"]["plugin"]["ref"] == "main"


@pytest.mark.asyncio
async def test_change_to_self_keeps_plugin_spec(
    async_client,
    tmp_path,
    agent_profiles_api,
    enterprise_api,
    resolve_plugin_refs_to_pinned_sha,
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    plugin = write_plugin(tmp_path)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Plugin",
            "plugin": {"source": str(plugin), "ref": "main"},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "run_as_user_id": str(SA_ID),
        },
        headers=agent_profiles_api.caller_auth,
    )

    response = await async_client.post(
        f"/api/automation/v1/{created.json()['id']}/run-as",
        json={"to": "self"},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert response.json()["plugin_spec"]["plugin"]["ref"] == PINNED_SHA


CHOSEN_PROFILE_ID = "0a1b2c3d-0000-4000-8000-000000000002"


def _serve_two_profiles(agent_profiles_api) -> None:
    import httpx

    agent_profiles_api.response = httpx.Response(
        200,
        json={
            "profiles": [
                {"id": agent_profiles_api.profile_id, "name": "agent-default"},
                {"id": CHOSEN_PROFILE_ID, "name": "with-sub-agents"},
            ]
        },
    )


def write_prompt_plugin(root: Path, *, default_name: str | None = None) -> Path:
    plugin = write_conversation_plugin(root)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["entrypoint"]["arguments"] = "{{ config.prompt }}"
    manifest["runtime"]["agent_profile"] = {"required": True}
    if default_name:
        manifest["runtime"]["agent_profile"]["default_name"] = default_name
    manifest["config_schema"] = {
        "type": "object",
        "properties": {"prompt": {"type": "string", "minLength": 1}},
    }
    _write_plugin_automation(plugin, manifest)
    return plugin


@pytest.mark.asyncio
async def test_create_plugin_spec_uses_the_chosen_agent_profile(
    async_client, tmp_path, agent_profiles_api
):
    _serve_two_profiles(agent_profiles_api)
    plugin = write_conversation_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "agent_profile_id": CHOSEN_PROFILE_ID,
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    assert response.json()["agent_profile_id"] == CHOSEN_PROFILE_ID
    assert response.json()["model"] is None


@pytest.mark.asyncio
async def test_create_plugin_spec_without_default_name_needs_a_chosen_profile(
    async_client, tmp_path, agent_profiles_api
):
    _serve_two_profiles(agent_profiles_api)
    plugin = write_prompt_plugin(tmp_path)
    body = {
        "name": "Prompt",
        "plugin": {"source": str(plugin)},
        "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        "config": {"prompt": "Summarize open issues"},
    }

    missing = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=body,
        headers=agent_profiles_api.caller_auth,
    )
    chosen = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={**body, "agent_profile_id": CHOSEN_PROFILE_ID},
        headers=agent_profiles_api.caller_auth,
    )

    assert missing.status_code == 422
    assert "requires an agent profile selection" in missing.text
    assert chosen.status_code == 201
    assert chosen.json()["agent_profile_id"] == CHOSEN_PROFILE_ID


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_an_unknown_chosen_profile(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_conversation_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "agent_profile_id": CHOSEN_PROFILE_ID,
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert f"Agent profile `{CHOSEN_PROFILE_ID}` not found" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_a_profile_for_a_profileless_plugin(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["runtime"] = {}
    _write_plugin_automation(plugin, manifest)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "agent_profile_id": agent_profiles_api.profile_id,
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "does not run on an agent profile" in response.text


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_arguments_missing_their_config(
    async_client, tmp_path, agent_profiles_api
):
    plugin = write_prompt_plugin(tmp_path, default_name="agent-default")

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Prompt",
            "plugin": {"source": str(plugin)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 422
    assert "Template references missing config value: config.prompt" in response.text


@pytest.mark.parametrize("default_name", ["agent-default", None])
@pytest.mark.asyncio
async def test_patch_plugin_source_keeps_the_chosen_agent_profile(
    async_client, tmp_path, agent_profiles_api, default_name
):
    _serve_two_profiles(agent_profiles_api)
    plugin_v1 = write_prompt_plugin(tmp_path / "v1", default_name=default_name)
    plugin_v2 = write_prompt_plugin(tmp_path / "v2", default_name=default_name)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Prompt",
            "plugin": {"source": str(plugin_v1)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "config": {"prompt": "Summarize open issues"},
            "agent_profile_id": CHOSEN_PROFILE_ID,
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={"plugin": {"source": str(plugin_v2)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert response.json()["plugin_spec"]["plugin"] == {"source": str(plugin_v2)}
    assert response.json()["agent_profile_id"] == CHOSEN_PROFILE_ID


@pytest.mark.asyncio
async def test_patch_plugin_source_drops_the_profile_for_a_profileless_plugin(
    async_client, tmp_path, agent_profiles_api
):
    plugin_v1 = write_plugin(tmp_path / "v1")
    plugin_v2 = write_plugin(tmp_path / "v2")
    manifest = json.loads((plugin_v2 / "automation-plugin.json").read_text())
    manifest["runtime"] = {}
    _write_plugin_automation(plugin_v2, manifest)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json={
            "name": "Hello Plugin",
            "plugin": {"source": str(plugin_v1)},
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
        headers=agent_profiles_api.caller_auth,
    )
    assert created.json()["agent_profile_id"] == agent_profiles_api.profile_id

    response = await async_client.patch(
        f"/api/automation/v1/{created.json()['id']}",
        json={"plugin": {"source": str(plugin_v2)}},
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 200
    assert response.json()["agent_profile_id"] is None


@pytest.mark.asyncio
async def test_preflight_plugin_spec_returns_manifest_and_suggested_trigger(
    async_client, tmp_path
):
    plugin = write_plugin(tmp_path)
    manifest = json.loads((plugin / "automation-plugin.json").read_text())
    manifest["suggested_trigger"] = {
        "type": "cron",
        "schedule": "0 9 * * *",
        "timezone": "UTC",
    }
    _write_plugin_automation(plugin, manifest)

    response = await async_client.get(
        "/api/automation/v1/plugin-spec/preflight",
        params={"source": str(plugin)},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["manifest"]["name"] == "hello-world-automation"
    assert data["manifest"]["description"] == "test plugin"
    assert data["manifest"]["config_schema"] == {
        "type": "object",
        "additionalProperties": False,
        "properties": {"message": {"type": "string"}},
    }
    assert data["suggested_trigger"] == {
        "type": "cron",
        "schedule": "0 9 * * *",
        "timezone": "UTC",
    }


@pytest.mark.asyncio
async def test_preflight_plugin_spec_returns_manifest_outcome_stream_name(
    async_client, tmp_path
):
    plugin = _write_plugin_with_outcomes(tmp_path, {"stream_name": "code-review"})

    response = await async_client.get(
        "/api/automation/v1/plugin-spec/preflight",
        params={"source": str(plugin)},
    )

    assert response.status_code == 200, response.text
    assert response.json()["manifest"]["outcomes"] == {"stream_name": "code-review"}


@pytest.mark.parametrize(
    "outcomes",
    [
        {"stream_name": ""},
        {"stream_name": "   "},
        {"stream_name": "Code-Review"},
        {"stream_name": "-code-review"},
        {"stream_name": "code-review-"},
        {"stream_name": "code--review"},
        {"stream_name": "a" * 51},
        {"stream_name": "code-review", "extra": True},
    ],
)
@pytest.mark.asyncio
async def test_preflight_plugin_spec_rejects_invalid_outcome_stream_name(
    async_client, tmp_path, outcomes
):
    plugin = _write_plugin_with_outcomes(tmp_path, outcomes)

    response = await async_client.get(
        "/api/automation/v1/plugin-spec/preflight",
        params={"source": str(plugin)},
    )

    assert response.status_code == 422, response.text
    assert "outcomes" in response.text


@pytest.mark.asyncio
async def test_preflight_plugin_spec_422_on_invalid_source(async_client, tmp_path):
    response = await async_client.get(
        "/api/automation/v1/plugin-spec/preflight",
        params={"source": "github:does/not-exist-no-such-branch-xyz"},
    )

    assert response.status_code == 422


async def _seed_pool(
    session, name: str = "agents", limit: int = 2, *, org_id=TEST_ORG_ID
) -> ConcurrencyPool:
    pool = ConcurrencyPool(org_id=org_id, name=name, max_concurrent_runs=limit)
    session.add(pool)
    await session.commit()
    return pool


def _write_profileless_plugin(root: Path) -> Path:
    """A plugin whose runtime needs no agent or LLM profile."""
    plugin = root / "profileless-plugin"
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "main.py").write_text("print('hello')\n")
    automation = {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python3 scripts/main.py"},
    }
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": "profileless-automation", "automation": automation})
    )
    (plugin / "automation-plugin.json").write_text(
        json.dumps({"name": "profileless-automation", **automation})
    )
    return plugin


def _plugin_spec_body(plugin: Path, **extra) -> dict:
    return {
        "name": "Pooled plugin",
        "plugin": {"source": str(plugin)},
        "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        **extra,
    }


@pytest.mark.asyncio
async def test_create_plugin_spec_assigns_a_concurrency_pool(
    async_client, async_session, tmp_path, agent_profiles_api
):
    pool = await _seed_pool(async_session, "agents")
    pool_id = pool.id
    plugin = write_plugin(tmp_path)

    assigned = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin, concurrency_pool_id=str(pool.id)),
        headers=agent_profiles_api.caller_auth,
    )
    unpooled = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin, name="Unpooled plugin"),
        headers=agent_profiles_api.caller_auth,
    )

    assert assigned.status_code == 201, assigned.text
    assert assigned.json()["concurrency_pool_id"] == str(pool_id)
    assert unpooled.status_code == 201, unpooled.text
    assert unpooled.json()["concurrency_pool_id"] is None
    async_session.expire_all()
    automation = await async_session.get(Automation, uuid.UUID(assigned.json()["id"]))
    assert automation is not None
    assert automation.concurrency_pool_id == pool_id


@pytest.mark.asyncio
async def test_create_plugin_spec_rejects_an_unknown_concurrency_pool(
    async_client, async_session, tmp_path
):
    plugin = _write_profileless_plugin(tmp_path)

    response = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin, concurrency_pool_id=str(uuid.uuid4())),
    )

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Concurrency pool not found"
    assert await async_session.scalar(select(func.count(Automation.id))) == 0


@pytest.mark.asyncio
async def test_create_plugin_spec_with_pool_requires_manage_automations(
    readonly_client, async_session, tmp_path
):
    pool = await _seed_pool(async_session, "agents")
    plugin = _write_profileless_plugin(tmp_path)

    response = await readonly_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin, concurrency_pool_id=str(pool.id)),
    )

    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_patch_plugin_spec_assigns_moves_and_clears_concurrency_pool(
    async_client, async_session, tmp_path, agent_profiles_api
):
    first = await _seed_pool(async_session, "first")
    second = await _seed_pool(async_session, "second")
    plugin = write_plugin(tmp_path)
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin),
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201, created.text
    url = f"/api/automation/v1/{created.json()['id']}"

    assigned = await async_client.patch(
        url, json={"concurrency_pool_id": str(first.id)}
    )
    moved = await async_client.patch(url, json={"concurrency_pool_id": str(second.id)})
    unknown = await async_client.patch(
        url, json={"concurrency_pool_id": str(uuid.uuid4())}
    )
    cleared = await async_client.patch(url, json={"concurrency_pool_id": None})

    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["concurrency_pool_id"] == str(first.id)
    assert moved.status_code == 200, moved.text
    assert moved.json()["concurrency_pool_id"] == str(second.id)
    assert unknown.status_code == 404, unknown.text
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["concurrency_pool_id"] is None
    async_session.expire_all()
    automation = await async_session.get(Automation, uuid.UUID(created.json()["id"]))
    assert automation is not None
    assert automation.concurrency_pool_id is None


@pytest.mark.asyncio
async def test_resending_the_stored_pool_needs_no_manage_permissions(
    readonly_client, async_session
):
    pool = await _seed_pool(async_session, "agents")
    pool_id = pool.id
    other = await _seed_pool(async_session, "other")
    automation = Automation(
        user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        created_by_user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        org_id=TEST_ORG_ID,
        name="Pooled plugin",
        trigger={"type": "cron", "schedule": "0 9 * * *"},
        tarball_path="plugin-spec://runtime",
        entrypoint="python main.py",
        plugin_spec={"plugin": {"source": "github:example/plugin"}, "config": {}},
        concurrency_pool_id=pool.id,
    )
    async_session.add(automation)
    await async_session.commit()
    url = f"/api/automation/v1/{automation.id}"
    automation_id = automation.id

    resent = await readonly_client.patch(
        url, json={"concurrency_pool_id": str(pool.id)}
    )
    changed = await readonly_client.patch(
        url, json={"concurrency_pool_id": str(other.id)}
    )

    assert resent.status_code == 200, resent.text
    assert changed.status_code == 403, changed.text
    async_session.expire_all()
    stored = await async_session.get(Automation, automation_id)
    assert stored is not None
    assert stored.concurrency_pool_id == pool_id


@pytest.mark.asyncio
async def test_plugin_spec_template_reenable_conflicts_on_a_different_pool(
    async_client, async_session, tmp_path, agent_profiles_api
):
    first = await _seed_pool(async_session, "first")
    first_id = first.id
    second = await _seed_pool(async_session, "second")
    plugin = write_plugin(tmp_path)
    template = {"id": "pool-template", "version": "1.0.0"}
    created = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(
            plugin, template=template, concurrency_pool_id=str(first.id)
        ),
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201, created.text
    existing_id = created.json()["id"]

    same = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(
            plugin, template=template, concurrency_pool_id=str(first.id)
        ),
        headers=agent_profiles_api.caller_auth,
    )
    omitted = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(plugin, template=template),
        headers=agent_profiles_api.caller_auth,
    )
    conflict = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(
            plugin, template=template, concurrency_pool_id=str(second.id)
        ),
        headers=agent_profiles_api.caller_auth,
    )

    assert same.status_code == 200, same.text
    assert same.json()["id"] == existing_id
    assert omitted.status_code == 200, omitted.text
    assert omitted.json()["id"] == existing_id
    assert conflict.status_code == 409, conflict.text
    assert "different concurrency pool" in conflict.json()["detail"]
    async_session.expire_all()
    stored = await async_session.get(Automation, uuid.UUID(existing_id))
    assert stored is not None
    assert stored.concurrency_pool_id == first_id

    other_plugin = _write_profileless_plugin(tmp_path / "other")
    no_pool_template = {"id": "no-pool-template", "version": "1.0.0"}
    installed = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(other_plugin, template=no_pool_template),
        headers=agent_profiles_api.caller_auth,
    )
    assert installed.status_code == 201, installed.text
    asking = await async_client.post(
        "/api/automation/v1/plugin-spec",
        json=_plugin_spec_body(
            other_plugin,
            template=no_pool_template,
            concurrency_pool_id=str(first_id),
        ),
        headers=agent_profiles_api.caller_auth,
    )
    assert asking.status_code == 409, asking.text
    assert "different concurrency pool" in asking.json()["detail"]
