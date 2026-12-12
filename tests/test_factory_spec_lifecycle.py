import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openhands.automation.factory_specs import (
    FactorySpecPreflightError,
    FactorySpecPreflightResponse,
)
from openhands.automation.models import Automation, AutomationOutcomeValue, Factory
from openhands.automation.schemas import CronTrigger


BASE = "/api/automation/v1"
FACTORY_SPEC = f"{BASE}/factory-spec"
AUTH_HEADERS = {"Authorization": "Bearer test-api-key"}
USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


def _trigger(schedule: str = "0 9 * * *") -> dict[str, str]:
    return {"type": "cron", "schedule": schedule, "timezone": "UTC"}


def _runtime(*, secret: str | None = None) -> dict[str, Any]:
    agent_profile = None
    if secret is not None:
        agent_profile = {
            "required": True,
            "default_name": "agent-default",
            "allowed_tools": ["terminal"],
            "allowed_mcp_server_refs": ["github"],
            "allowed_secret_refs": [secret],
        }
    return {
        "agent_profile": agent_profile,
        "llm_profile": {"required": False},
        "required_tools": ["terminal"] if secret else [],
        "required_mcp_servers": ["github"] if secret else [],
        "required_secrets": [secret] if secret else [],
        "plugin_source_secrets": [],
        "required_plugins": [],
    }


def _automation_manifest(
    name: str, *, secret: str | None = None, stream_name: str | None = None
) -> dict[str, Any]:
    runtime: dict[str, Any] = {"llm_profile": {"required": False}}
    if secret is not None:
        runtime["agent_profile"] = {
            "required": True,
            "default_name": "agent-default",
            "allowed_tools": ["terminal"],
            "allowed_mcp_server_refs": ["github"],
            "allowed_secret_refs": [secret],
        }
    manifest = {
        "name": name,
        "description": f"{name} automation",
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python main.py"},
        "runtime": runtime,
        "config_schema": {"type": "object"},
    }
    if stream_name is not None:
        manifest["outcomes"] = {"stream_name": stream_name}
    return manifest


def _member_preview(
    member_id: str,
    *,
    source: str = "github:OpenHands/extensions",
    repo_path: str | None = None,
    requested_ref: str | None = "main",
    resolved_ref: str | None = "sha-new",
    config: dict[str, Any] | None = None,
    schedule: str = "0 9 * * *",
    secret: str | None = None,
    stream_name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": member_id,
        "plugin": {
            "source": source,
            "repo_path": repo_path or f"automations/{member_id}",
            "requested_ref": requested_ref,
            "resolved_ref": resolved_ref,
            "same_repository": source == "github:OpenHands/extensions",
        },
        "manifest": _automation_manifest(
            member_id, secret=secret, stream_name=stream_name
        ),
        "config": config or {"repository": "OpenHands/automation"},
        "trigger": _trigger(schedule),
        "runtime": _runtime(secret=secret),
    }


def _preflight_response(
    members: list[dict[str, Any]],
    *,
    valid: bool = True,
    errors: list[FactorySpecPreflightError] | None = None,
    factory_ref: str = "factory-sha-new",
    description: str | None = "Factory docs",
) -> FactorySpecPreflightResponse:
    declarations = [
        {
            "id": member["id"],
            "plugin": {"repo_path": member["plugin"]["repo_path"]},
            "config_template": member["config"],
            "trigger": member["trigger"],
        }
        for member in members
    ]
    return FactorySpecPreflightResponse.model_validate(
        {
            "valid": valid,
            "factory": {
                "source": "github:OpenHands/extensions",
                "repo_path": "factories/pr-review",
                "requested_ref": "main",
                "resolved_ref": factory_ref,
                "description": description,
                "manifest": {
                    "name": "pr-review-factory",
                    "description": "PR review factory",
                    "schema_version": "openhands.factory.plugin.v1",
                    "inputs_schema": {"type": "object"},
                    "automations": declarations
                    or [
                        {
                            "id": "placeholder",
                            "plugin": {"repo_path": "placeholder"},
                        }
                    ],
                },
            },
            "inputs": {"repository": "OpenHands/automation"},
            "members": members if valid else [],
            "errors": [error.model_dump() for error in errors or []],
        }
    )


def _member_metadata(
    member_id: str,
    *,
    source: str = "github:OpenHands/extensions",
    repo_path: str | None = None,
    requested_ref: str | None = "main",
    resolved_ref: str | None = "sha-old",
    config: dict[str, Any] | None = None,
    schedule: str = "0 9 * * *",
    secret: str | None = None,
    stream_name: str | None = None,
) -> dict[str, Any]:
    manifest = _automation_manifest(member_id, secret=secret, stream_name=stream_name)
    return {
        "kind": "factory_spec_member",
        "identifier": "factory-instance",
        "member_id": member_id,
        "plugin": {
            "source": source,
            "repo_path": repo_path or f"automations/{member_id}",
            "requested_ref": requested_ref,
            "resolved_ref": resolved_ref,
            "same_repository": source == "github:OpenHands/extensions",
        },
        "config": config or {"repository": "OpenHands/automation"},
        "trigger": _trigger(schedule),
        "manifest": manifest,
    }


def _automation_row(
    factory_id: uuid.UUID,
    member_id: str,
    **metadata_overrides: Any,
) -> Automation:
    metadata = _member_metadata(member_id, **metadata_overrides)
    return Automation(
        user_id=USER_ID,
        created_by_user_id=USER_ID,
        org_id=ORG_ID,
        name=member_id,
        description=f"{member_id} automation",
        trigger=metadata["trigger"],
        tarball_path="plugin-spec://runtime",
        entrypoint="python main.py",
        plugin_spec={
            "plugin": {
                "source": metadata["plugin"]["source"],
                "repo_path": metadata["plugin"]["repo_path"],
                "ref": metadata["plugin"]["resolved_ref"],
            },
            "config": metadata["config"],
        },
        factory_id=factory_id,
        factory_spec_member_id=member_id,
        factory_spec_metadata=metadata,
        outcome_stream_name=metadata["manifest"].get("outcomes", {}).get("stream_name"),
    )


async def _seed_factory(
    session: AsyncSession, member_specs: dict[str, dict[str, Any]]
) -> tuple[Factory, dict[str, Automation]]:
    factory = Factory(
        org_id=ORG_ID,
        name="PR Review Factory",
        description="Old docs",
        spec_identifier="factory-instance",
        spec_metadata={
            "kind": "factory_spec",
            "identifier": "factory-instance",
            "factory_plugin": {
                "source": "github:OpenHands/extensions",
                "repo_path": "factories/pr-review",
                "requested_ref": "main",
                "resolved_ref": "factory-sha-old",
            },
            "inputs": {"repository": "OpenHands/automation"},
            "automations": [],
        },
    )
    session.add(factory)
    await session.flush()
    automations = {
        member_id: _automation_row(factory.id, member_id, **spec)
        for member_id, spec in member_specs.items()
    }
    session.add_all(automations.values())
    await session.commit()
    return factory, automations


async def _count(session: AsyncSession, model: Any) -> int:
    return await session.scalar(select(func.count()).select_from(model)) or 0


def _install_fake_preflight(monkeypatch: pytest.MonkeyPatch, response):
    async def fake_preflight(*args, **kwargs):
        return response

    monkeypatch.setattr(
        "openhands.automation.router.preflight_factory_spec", fake_preflight
    )


@pytest.mark.asyncio
async def test_update_preflight_diff_is_read_only(
    async_client, async_session, monkeypatch
):
    factory, _automations = await _seed_factory(
        async_session,
        {
            "unchanged": {},
            "ref-moved": {"requested_ref": "v1", "resolved_ref": "sha-v1"},
            "commit-moved": {"requested_ref": "main", "resolved_ref": "sha-old"},
            "removed": {},
            "reused": {"source": "github:old/source"},
        },
    )
    target = _preflight_response(
        [
            _member_preview("unchanged", resolved_ref="sha-old"),
            _member_preview("ref-moved", requested_ref="v2", resolved_ref="sha-v2"),
            _member_preview(
                "commit-moved", requested_ref="main", resolved_ref="sha-new"
            ),
            _member_preview(
                "reused", source="github:new/source", resolved_ref="sha-new"
            ),
            _member_preview("added", resolved_ref="sha-added", secret="NEW_TOKEN"),
        ]
    )
    _install_fake_preflight(monkeypatch, target)
    before = {
        "factories": await _count(async_session, Factory),
        "automations": await _count(async_session, Automation),
    }

    response = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update/preflight",
        json={"mode": "repull"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["valid"] is True
    assert body["summary"] == {
        "added": 1,
        "updated": 3,
        "removed": 1,
        "unchanged": 1,
        "destructive": 2,
        "warnings": 1,
    }
    changes = {change["member_id"]: change for change in body["changes"]}
    assert changes["commit-moved"]["before"]["requested_ref"] == "main"
    assert changes["commit-moved"]["after"]["requested_ref"] == "main"
    assert changes["commit-moved"]["changed_fields"] == ["resolved_sha"]
    assert changes["ref-moved"]["destructive"] is False
    assert set(changes["ref-moved"]["changed_fields"]) == {
        "requested_ref",
        "resolved_sha",
    }
    assert changes["removed"]["destructive"] is True
    assert changes["reused"]["destructive"] is True
    assert "secrets: NEW_TOKEN" in changes["added"]["warnings"][0]
    after = {
        "factories": await _count(async_session, Factory),
        "automations": await _count(async_session, Automation),
    }
    assert after == before


@pytest.mark.asyncio
async def test_update_apply_requires_destructive_confirmation_and_then_applies(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(
        async_session,
        {"keep": {}, "replace": {"source": "github:old/source"}, "remove": {}},
    )
    target = _preflight_response(
        [
            _member_preview("keep", resolved_ref="sha-old"),
            _member_preview(
                "replace", source="github:new/source", resolved_ref="sha-new"
            ),
            _member_preview("add", resolved_ref="sha-add"),
        ],
        description=None,
    )
    _install_fake_preflight(monkeypatch, target)

    async def fake_runtime(*, member, **kwargs):
        trigger = CronTrigger.model_validate(member.trigger.model_dump())
        return (
            {
                "plugin_spec": {
                    "plugin": {
                        "source": member.plugin.source,
                        "repo_path": member.plugin.repo_path,
                        "ref": member.plugin.resolved_ref,
                    },
                    "config": member.config,
                },
                "manifest": member.manifest,
                "model": None,
                "agent_profile_id": None,
                "tarball_path": "plugin-spec://runtime",
                "setup_script_path": None,
                "entrypoint": "python main.py",
                "outcome_stream_name": member.manifest.outcomes.stream_name
                if member.manifest.outcomes is not None
                else None,
            },
            trigger,
            None,
        )

    monkeypatch.setattr(
        "openhands.automation.router._prepare_factory_spec_member_runtime", fake_runtime
    )

    rejected = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={"mode": "repull"},
        headers=AUTH_HEADERS,
    )
    assert rejected.status_code == 409, rejected.text

    applied = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={"mode": "repull", "confirm_destructive": True},
        headers=AUTH_HEADERS,
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["factory"]["description"] is None
    assert (
        body["factory"]["spec_metadata"]["factory_plugin"]["resolved_ref"]
        == "factory-sha-new"
    )
    rows = list(await async_session.scalars(select(Automation)))
    live = {row.factory_spec_member_id: row for row in rows if row.deleted_at is None}
    assert set(live) == {"keep", "replace", "add"}
    assert live["replace"].id != automations["replace"].id
    assert (
        live["replace"].factory_spec_metadata["plugin"]["source"] == "github:new/source"
    )
    assert automations["remove"].deleted_at is not None
    assert automations["replace"].deleted_at is not None

    second = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update/preflight",
        json={"mode": "repull"},
        headers=AUTH_HEADERS,
    )
    assert second.status_code == 200, second.text
    assert second.json()["summary"]["updated"] == 0
    assert second.json()["summary"]["destructive"] == 0


@pytest.mark.asyncio
async def test_update_apply_refreshes_stream_names_and_preserves_historic_facts(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(
        async_session, {"review": {"stream_name": "code-review"}}
    )
    historic = AutomationOutcomeValue(
        org_id=ORG_ID,
        factory_id=factory.id,
        automation_id=automations["review"].id,
        source="user",
        key="reviews_posted",
        stream_name="code-review",
        value_type="number",
        numeric_value=1.0,
    )
    async_session.add(historic)
    await async_session.commit()
    target = _preflight_response(
        [
            _member_preview(
                "review", resolved_ref="sha-new", stream_name="security-review"
            ),
            _member_preview("triage", resolved_ref="sha-add", stream_name="triage"),
        ]
    )
    _install_fake_preflight(monkeypatch, target)

    async def fake_runtime(*, member, **kwargs):
        trigger = CronTrigger.model_validate(member.trigger.model_dump())
        return (
            {
                "plugin_spec": {
                    "plugin": {
                        "source": member.plugin.source,
                        "repo_path": member.plugin.repo_path,
                        "ref": member.plugin.resolved_ref,
                    },
                    "config": member.config,
                },
                "manifest": member.manifest,
                "model": None,
                "agent_profile_id": None,
                "tarball_path": "plugin-spec://runtime",
                "setup_script_path": None,
                "entrypoint": "python main.py",
                "outcome_stream_name": member.manifest.outcomes.stream_name
                if member.manifest.outcomes is not None
                else None,
            },
            trigger,
            None,
        )

    monkeypatch.setattr(
        "openhands.automation.router._prepare_factory_spec_member_runtime", fake_runtime
    )

    response = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={"mode": "repull"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200, response.text
    rows = list(await async_session.scalars(select(Automation)))
    live = {row.factory_spec_member_id: row for row in rows if row.deleted_at is None}
    assert live["review"].outcome_stream_name == "security-review"
    assert live["triage"].outcome_stream_name == "triage"
    await async_session.refresh(historic)
    assert historic.stream_name == "code-review"


@pytest.mark.asyncio
async def test_update_apply_preflight_failure_has_no_writes(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(async_session, {"keep": {}})
    error = FactorySpecPreflightError(
        code="member_plugin_ref_not_found",
        location="factory.automations.keep.plugin",
        message="Cannot resolve member ref",
        hint="Check the ref.",
    )
    _install_fake_preflight(
        monkeypatch, _preflight_response([], valid=False, errors=[error])
    )
    before = automations["keep"].updated_at

    response = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={"mode": "repull"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 422, response.text
    await async_session.refresh(automations["keep"])
    await async_session.refresh(factory)
    assert automations["keep"].deleted_at is None
    assert automations["keep"].updated_at == before
    metadata = factory.spec_metadata
    assert isinstance(metadata, dict)
    assert metadata["factory_plugin"]["resolved_ref"] == "factory-sha-old"


@pytest.mark.asyncio
async def test_delete_factory_spec_instance_cleans_members_and_preserves_non_members(
    async_client, async_session
):
    factory, automations = await _seed_factory(async_session, {"one": {}, "two": {}})
    non_member = Automation(
        user_id=USER_ID,
        created_by_user_id=USER_ID,
        org_id=ORG_ID,
        name="manual member",
        trigger=_trigger(),
        tarball_path="https://example.com/manual.tgz",
        entrypoint="python main.py",
        factory_id=factory.id,
    )
    async_session.add(non_member)
    await async_session.commit()

    response = await async_client.delete(
        f"{FACTORY_SPEC}/{factory.id}", headers=AUTH_HEADERS
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body["deleted_automation_ids"]) == {
        str(item.id) for item in automations.values()
    }
    assert body["preserved_automation_ids"] == [str(non_member.id)]
    async_session.expunge(factory)
    assert await async_session.get(Factory, factory.id) is None
    for automation in automations.values():
        await async_session.refresh(automation)
        assert automation.deleted_at is not None
        assert automation.factory_id is None
    await async_session.refresh(non_member)
    assert non_member.deleted_at is None
    assert non_member.factory_id is None


@pytest.mark.asyncio
async def test_delete_factory_spec_failure_rolls_back_all_cleanup(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(async_session, {"one": {}, "two": {}})
    factory_id = factory.id

    async def fail_dirty(*args, **kwargs):
        raise RuntimeError("git sync failed")

    monkeypatch.setattr("openhands.automation.router.mark_git_sync_dirty", fail_dirty)

    with pytest.raises(RuntimeError, match="git sync failed"):
        await async_client.delete(f"{FACTORY_SPEC}/{factory_id}", headers=AUTH_HEADERS)
    await async_session.rollback()

    assert await async_session.get(Factory, factory_id) is not None
    for automation in automations.values():
        await async_session.refresh(automation)
        assert automation.deleted_at is None
        assert automation.factory_id == factory_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path", [("post", "update/preflight"), ("post", "update"), ("delete", "")]
)
async def test_lifecycle_routes_require_manage_automations(
    readonly_client, async_session, method, path
):
    factory, _automations = await _seed_factory(async_session, {"one": {}})
    url = f"{FACTORY_SPEC}/{factory.id}" + (f"/{path}" if path else "")
    client_method = getattr(readonly_client, method)
    kwargs: dict[str, Any] = {"headers": AUTH_HEADERS}
    if method == "post":
        kwargs["json"] = {"mode": "repull"}

    response = await client_method(url, **kwargs)

    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path", [("post", "update/preflight"), ("post", "update"), ("delete", "")]
)
async def test_lifecycle_routes_404_for_non_spec_factories(
    async_client, async_session, method, path
):
    factory = Factory(org_id=ORG_ID, name="Manual factory")
    async_session.add(factory)
    await async_session.commit()
    url = f"{FACTORY_SPEC}/{factory.id}" + (f"/{path}" if path else "")
    client_method = getattr(async_client, method)
    kwargs: dict[str, Any] = {"headers": AUTH_HEADERS}
    if method == "post":
        kwargs["json"] = {"mode": "repull"}

    response = await client_method(url, **kwargs)

    assert response.status_code == 404
