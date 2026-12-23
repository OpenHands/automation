import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import openhands.automation.router as router_module
from openhands.automation.factory.metrics import FactoryMetricsDefinition
from openhands.automation.factory.specs import (
    FactorySpecPreflightError,
    FactorySpecPreflightResponse,
)
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    Factory,
    FactoryPageCardOptions,
)
from openhands.automation.schemas import CronTrigger
from openhands.automation.utils.run import create_pending_run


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


def _factory_automation_preview(
    factory_automation_key: str,
    *,
    source: str = "github:OpenHands/extensions",
    repo_path: str | None = None,
    requested_ref: str | None = "main",
    resolved_ref: str | None = "sha-new",
    config: dict[str, Any] | None = None,
    schedule: str = "0 9 * * *",
    secret: str | None = None,
    stream_name: str | None = None,
    max_budget_per_run: float | None = None,
) -> dict[str, Any]:
    return {
        "id": factory_automation_key,
        "plugin": {
            "source": source,
            "repo_path": repo_path or f"automations/{factory_automation_key}",
            "requested_ref": requested_ref,
            "resolved_ref": resolved_ref,
            "same_repository": source == "github:OpenHands/extensions",
        },
        "manifest": _automation_manifest(
            factory_automation_key, secret=secret, stream_name=stream_name
        ),
        "config": config or {"repository": "OpenHands/automation"},
        "trigger": _trigger(schedule),
        "runtime": _runtime(secret=secret),
        **(
            {"max_budget_per_run": max_budget_per_run}
            if max_budget_per_run is not None
            else {}
        ),
    }


def _preflight_response(
    automations: list[dict[str, Any]],
    *,
    valid: bool = True,
    errors: list[FactorySpecPreflightError] | None = None,
    factory_ref: str = "factory-sha-new",
    description: str | None = "Factory docs",
) -> FactorySpecPreflightResponse:
    declarations = [
        {
            "id": automation["id"],
            "plugin": {"repo_path": automation["plugin"]["repo_path"]},
            "config_template": automation["config"],
            "trigger": automation["trigger"],
            **(
                {"max_budget_per_run": automation["max_budget_per_run"]}
                if "max_budget_per_run" in automation
                else {}
            ),
        }
        for automation in automations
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
            "automations": automations if valid else [],
            "errors": [error.model_dump() for error in errors or []],
        }
    )


def _factory_automation_metadata(
    factory_automation_key: str,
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
    manifest = _automation_manifest(
        factory_automation_key, secret=secret, stream_name=stream_name
    )
    return {
        "kind": "factory_spec_automation",
        "identifier": "factory-instance",
        "factory_automation_key": factory_automation_key,
        "plugin": {
            "source": source,
            "repo_path": repo_path or f"automations/{factory_automation_key}",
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
    factory_automation_key: str,
    **metadata_overrides: Any,
) -> Automation:
    metadata = _factory_automation_metadata(
        factory_automation_key, **metadata_overrides
    )
    return Automation(
        user_id=USER_ID,
        created_by_user_id=USER_ID,
        org_id=ORG_ID,
        name=factory_automation_key,
        description=f"{factory_automation_key} automation",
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
        factory_spec_automation_key=factory_automation_key,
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
        factory_automation_key: _automation_row(
            factory.id, factory_automation_key, **spec
        )
        for factory_automation_key, spec in member_specs.items()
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


def _install_fake_runtime(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]] | None = None
):
    async def fake_runtime(*, member, **kwargs):
        if calls is not None:
            calls.append({"member": member.id, **kwargs})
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
                "outcome_stream_name": member.manifest.outcome_stream_name,
            },
            trigger,
            None,
        )

    monkeypatch.setattr(
        "openhands.automation.router._prepare_factory_spec_automation_runtime",
        fake_runtime,
    )


async def _update(client, factory_id, **body):
    return await client.post(
        f"{FACTORY_SPEC}/{factory_id}/update",
        json=body or {},
        headers=AUTH_HEADERS,
    )


async def _preview(client, factory_id, **body):
    response = await client.post(
        f"{FACTORY_SPEC}/{factory_id}/update/preflight",
        json=body or {},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    return response.json()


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
            _factory_automation_preview("unchanged", resolved_ref="sha-old"),
            _factory_automation_preview(
                "ref-moved", requested_ref="v2", resolved_ref="sha-v2"
            ),
            _factory_automation_preview(
                "commit-moved", requested_ref="main", resolved_ref="sha-new"
            ),
            _factory_automation_preview(
                "reused", source="github:new/source", resolved_ref="sha-new"
            ),
            _factory_automation_preview(
                "added", resolved_ref="sha-added", secret="NEW_TOKEN"
            ),
        ]
    )
    _install_fake_preflight(monkeypatch, target)
    before = {
        "factories": await _count(async_session, Factory),
        "automations": await _count(async_session, Automation),
    }

    response = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update/preflight",
        json={},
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
    changes = {change["factory_automation_key"]: change for change in body["changes"]}
    assert changes["added"]["type"] == "added"
    assert changes["commit-moved"]["type"] == "updated"
    assert changes["removed"]["type"] == "removed"
    assert changes["unchanged"]["type"] == "unchanged"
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
            _factory_automation_preview("keep", resolved_ref="sha-old"),
            _factory_automation_preview(
                "replace", source="github:new/source", resolved_ref="sha-new"
            ),
            _factory_automation_preview("add", resolved_ref="sha-add"),
        ],
        description=None,
    )
    _install_fake_preflight(monkeypatch, target)

    _install_fake_runtime(monkeypatch)

    rejected = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={},
        headers=AUTH_HEADERS,
    )
    assert rejected.status_code == 409, rejected.text

    applied = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={"confirm_destructive": True},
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
    live = {
        row.factory_spec_automation_key: row for row in rows if row.deleted_at is None
    }
    assert set(live) == {"keep", "replace", "add"}
    assert live["replace"].id != automations["replace"].id
    assert (
        live["replace"].factory_spec_metadata["plugin"]["source"] == "github:new/source"
    )
    assert automations["remove"].deleted_at is not None
    assert automations["replace"].deleted_at is not None

    second = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update/preflight",
        json={},
        headers=AUTH_HEADERS,
    )
    assert second.status_code == 200, second.text
    assert second.json()["summary"]["updated"] == 0
    assert second.json()["summary"]["destructive"] == 0


@pytest.mark.asyncio
async def test_update_removes_stale_metric_metadata_when_manifest_omits_metrics(
    async_client, async_session, monkeypatch
):
    factory, _automations = await _seed_factory(async_session, {"keep": {}})
    factory.spec_metadata = {
        **(factory.spec_metadata or {}),
        "metrics": {
            "cards": [
                {
                    "id": "merged-prs",
                    "type": "metric",
                    "title": "Merged PRs",
                    "query": {"key": "merged_prs", "operation": "sum"},
                }
            ]
        },
    }
    await async_session.commit()
    _install_fake_preflight(
        monkeypatch, _preflight_response([_factory_automation_preview("keep")])
    )
    _install_fake_runtime(monkeypatch)

    response = await _update(async_client, factory.id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert "metrics" not in body["factory"]["spec_metadata"]
    assert body["factory"]["metric_cards"] == []
    await async_session.refresh(factory)
    assert "metrics" not in (factory.spec_metadata or {})


@pytest.mark.asyncio
async def test_update_sweeps_the_options_of_a_card_the_spec_no_longer_declares(
    async_client, async_session, monkeypatch
):
    factory, _automations = await _seed_factory(async_session, {"keep": {}})
    factory.spec_metadata = {
        **(factory.spec_metadata or {}),
        "metrics": {
            "cards": [
                {
                    "id": card_id,
                    "type": "metric",
                    "title": card_id,
                    "query": {"key": "merged_prs", "operation": "sum"},
                }
                for card_id in ("merged-prs", "reviewed-prs")
            ]
        },
    }
    async_session.add_all(
        FactoryPageCardOptions(
            factory_id=factory.id,
            page_id="default",
            placement_id=placement,
            card_id=card_id,
            options={"window": "7d"},
        )
        for placement, card_id in (
            ("first", "merged-prs"),
            ("second", "merged-prs"),
            ("reviewed-prs", "reviewed-prs"),
            ("platform:runs", "platform:runs"),
        )
    )
    await async_session.commit()
    manifest = _preflight_response([_factory_automation_preview("keep")])
    assert manifest.factory is not None
    manifest.factory.manifest.metrics = FactoryMetricsDefinition.model_validate(
        {
            "cards": [
                {
                    "id": "reviewed-prs",
                    "type": "metric",
                    "title": "Reviewed",
                    "query": {"key": "merged_prs", "operation": "sum"},
                }
            ]
        }
    )
    _install_fake_preflight(monkeypatch, manifest)
    _install_fake_runtime(monkeypatch)

    response = await _update(async_client, factory.id)

    assert response.status_code == 200, response.text
    async_session.expire_all()
    kept = await async_session.scalars(select(FactoryPageCardOptions.placement_id))
    assert set(kept) == {"reviewed-prs", "platform:runs"}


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
            _factory_automation_preview(
                "review", resolved_ref="sha-old", stream_name="security-review"
            ),
            _factory_automation_preview(
                "triage", resolved_ref="sha-add", stream_name="triage"
            ),
        ]
    )
    _install_fake_preflight(monkeypatch, target)
    _install_fake_runtime(monkeypatch)

    preview = await _preview(async_client, factory.id)
    review = next(
        c for c in preview["changes"] if c["factory_automation_key"] == "review"
    )
    assert review["changed_fields"] == ["outcome_stream_name"]
    response = await _update(async_client, factory.id)

    assert response.status_code == 200, response.text
    rows = list(await async_session.scalars(select(Automation)))
    live = {
        row.factory_spec_automation_key: row for row in rows if row.deleted_at is None
    }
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
        code="factory_automation_plugin_ref_not_found",
        location="factory.automations.keep.plugin",
        message="Cannot resolve factory automation ref",
        hint="Check the ref.",
    )
    _install_fake_preflight(
        monkeypatch, _preflight_response([], valid=False, errors=[error])
    )
    before = automations["keep"].updated_at

    response = await async_client.post(
        f"{FACTORY_SPEC}/{factory.id}/update",
        json={},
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
async def test_delete_factory_spec_cleans_factory_automations_preserves_manual(
    async_client, async_session
):
    factory, automations = await _seed_factory(async_session, {"one": {}, "two": {}})
    non_automation = Automation(
        user_id=USER_ID,
        created_by_user_id=USER_ID,
        org_id=ORG_ID,
        name="manual automation",
        trigger=_trigger(),
        tarball_path="https://example.com/manual.tgz",
        entrypoint="python main.py",
        factory_id=factory.id,
    )
    async_session.add(non_automation)
    await async_session.commit()

    response = await async_client.delete(
        f"{FACTORY_SPEC}/{factory.id}", headers=AUTH_HEADERS
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body["deleted_automation_ids"]) == {
        str(item.id) for item in automations.values()
    }
    assert body["preserved_automation_ids"] == [str(non_automation.id)]
    async_session.expunge(factory)
    assert await async_session.get(Factory, factory.id) is None
    for automation in automations.values():
        await async_session.refresh(automation)
        assert automation.deleted_at is not None
        assert automation.factory_id is None
    await async_session.refresh(non_automation)
    assert non_automation.deleted_at is None
    assert non_automation.factory_id is None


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
        kwargs["json"] = {}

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
        kwargs["json"] = {}

    response = await client_method(url, **kwargs)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_stores_factory_automation_keys_and_reports_no_change_afterwards(
    async_client, async_session, monkeypatch
):
    factory, _automations = await _seed_factory(async_session, {"keep": {}})
    factory_automation = _factory_automation_preview("keep", resolved_ref="sha-old")
    factory_automation["runtime"]["plugin_source_secrets"] = ["TOKEN"]
    factory_automation["runtime"]["required_plugins"] = [
        {"source": "github:o/r", "ref": "main", "resolved_ref": "sha-plugin"}
    ]
    _install_fake_preflight(monkeypatch, _preflight_response([factory_automation]))
    _install_fake_runtime(monkeypatch)

    applied = await _update(async_client, factory.id)

    assert applied.status_code == 200, applied.text
    await async_session.refresh(factory)
    assert factory.spec_metadata is not None
    [entry] = factory.spec_metadata["automations"]
    [row] = applied.json()["automations"]
    assert entry["automation_id"] == row["id"]
    again = await _preview(async_client, factory.id)
    assert again["summary"]["unchanged"] == 1, again


@pytest.mark.asyncio
async def test_update_refuses_changes_the_user_did_not_confirm(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(async_session, {"a": {}, "b": {}})
    _install_fake_runtime(monkeypatch)
    _install_fake_preflight(
        monkeypatch,
        _preflight_response([_factory_automation_preview("b", resolved_ref="sha-old")]),
    )
    shown = await _preview(async_client, factory.id)
    # The author pushes again while the user reads the preview.
    _install_fake_preflight(monkeypatch, _preflight_response([]))

    stale = await _update(
        async_client,
        factory.id,
        confirm_destructive=True,
        fingerprint=shown["fingerprint"],
    )

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["preview"]["summary"]["removed"] == 2
    for automation in automations.values():
        await async_session.refresh(automation)
        assert automation.deleted_at is None
    current = stale.json()["detail"]["preview"]["fingerprint"]
    applied = await _update(
        async_client, factory.id, confirm_destructive=True, fingerprint=current
    )
    assert applied.status_code == 200, applied.text


@pytest.mark.asyncio
async def test_update_refuses_when_members_change_before_the_lock(
    async_client, async_session, async_session_factory, monkeypatch
):
    factory, automations = await _seed_factory(async_session, {"keep": {}})
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [_factory_automation_preview("keep"), _factory_automation_preview("new")]
        ),
    )
    _install_fake_runtime(monkeypatch)
    fake_runtime = router_module._prepare_factory_spec_automation_runtime

    async def concurrent_update(**kwargs):
        # Another update adds the factory automation while this one is fetching.
        if kwargs["member"].id == "new":
            async with async_session_factory() as other:
                other.add(_automation_row(factory.id, "new"))
                await other.commit()
        return await fake_runtime(**kwargs)

    monkeypatch.setattr(
        router_module, "_prepare_factory_spec_automation_runtime", concurrent_update
    )

    response = await _update(async_client, factory.id)

    assert response.status_code == 409, response.text
    assert "changed since it was previewed" in response.json()["detail"]["message"]
    rows = await async_session.scalars(
        select(Automation).where(Automation.factory_spec_automation_key == "new")
    )
    assert len(list(rows)) == 1


def _install_profile_lists(
    monkeypatch: pytest.MonkeyPatch, profiles: dict[uuid.UUID, uuid.UUID]
) -> None:
    """As the app server: each caller sees only its own (personal) profile."""

    async def validate(agent_profile_id, agent_profile_name, _tools, _req, user, **_):
        own = profiles[user.user_id]
        if agent_profile_id is not None:
            if agent_profile_id != own:
                raise HTTPException(
                    422, f"Agent profile `{agent_profile_id}` not found"
                )
            return agent_profile_id
        return own if agent_profile_name else None

    monkeypatch.setattr(
        "openhands.automation.router.validate_agent_profile_allowlists", validate
    )


async def _seed_factory_automation_of_another_user(async_session, owner, profile):
    factory, automations = await _seed_factory(
        async_session, {"keep": {"secret": "TOKEN"}}
    )
    automations["keep"].user_id = owner
    automations["keep"].agent_profile_id = profile
    automations["keep"].model = "owner-model"
    await async_session.commit()
    return factory, automations["keep"]


@pytest.mark.asyncio
async def test_update_keeps_the_owners_personal_profile(
    async_client, async_session, monkeypatch
):
    owner, owner_profile, my_profile = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    _install_profile_lists(monkeypatch, {owner: owner_profile, USER_ID: my_profile})
    factory, kept = await _seed_factory_automation_of_another_user(
        async_session, owner, owner_profile
    )
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [
                _factory_automation_preview("keep", secret="TOKEN"),
                _factory_automation_preview("new", secret="TOKEN"),
            ]
        ),
    )

    response = await _update(async_client, factory.id)

    assert response.status_code == 200, response.text
    await async_session.refresh(kept)
    assert (kept.user_id, kept.agent_profile_id, kept.model) == (
        owner,
        owner_profile,
        "owner-model",
    )
    new = await async_session.scalar(
        select(Automation).where(Automation.factory_spec_automation_key == "new")
    )
    assert new is not None
    assert (new.user_id, new.agent_profile_id) == (USER_ID, my_profile)


@pytest.mark.asyncio
async def test_update_refuses_new_profile_requirements_it_cannot_check(
    async_client, async_session, monkeypatch
):
    owner, owner_profile = uuid.uuid4(), uuid.uuid4()
    _install_profile_lists(monkeypatch, {owner: owner_profile, USER_ID: uuid.uuid4()})
    factory, kept = await _seed_factory_automation_of_another_user(
        async_session, owner, owner_profile
    )
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [_factory_automation_preview("keep", secret="OTHER_TOKEN")]
        ),
    )

    response = await _update(async_client, factory.id)

    assert response.status_code == 422, response.text
    assert "changes its profile requirements" in response.json()["detail"]
    await async_session.refresh(kept)
    await async_session.refresh(factory)
    assert kept.factory_spec_metadata is not None
    assert kept.factory_spec_metadata["plugin"]["resolved_ref"] == "sha-old"
    assert (kept.agent_profile_id, kept.deleted_at) == (owner_profile, None)
    assert factory.spec_metadata is not None
    assert factory.spec_metadata["factory_plugin"]["resolved_ref"] == "factory-sha-old"


@pytest.mark.asyncio
async def test_update_uses_new_inputs_when_given(
    async_client, async_session, monkeypatch
):
    factory, _automations = await _seed_factory(async_session, {"keep": {}})
    requests: list[Any] = []
    response = _preflight_response([_factory_automation_preview("keep")])

    async def fake_preflight(request, **kwargs):
        requests.append(request)
        return response

    monkeypatch.setattr(
        "openhands.automation.router.preflight_factory_spec", fake_preflight
    )

    await _preview(async_client, factory.id)
    await _preview(async_client, factory.id, inputs={"team": "platform"})

    assert requests[0].inputs == {"repository": "OpenHands/automation"}
    assert requests[1].inputs == {"team": "platform"}


@pytest.mark.asyncio
async def test_removed_factory_automation_stays_attached_for_its_running_runs(
    async_client, async_session, monkeypatch
):
    factory, automations = await _seed_factory(async_session, {"keep": {}, "gone": {}})
    automations["gone"].max_budget_per_run = 0.5
    run = await create_pending_run(async_session, automations["gone"])
    await async_session.commit()
    _install_fake_preflight(
        monkeypatch, _preflight_response([_factory_automation_preview("keep")])
    )
    _install_fake_runtime(monkeypatch)

    response = await _update(async_client, factory.id, confirm_destructive=True)

    assert response.status_code == 200, response.text
    await async_session.refresh(automations["gone"])
    assert automations["gone"].deleted_at is not None
    assert automations["gone"].factory_id == factory.id
    assert automations["gone"].max_budget_per_run is None
    await async_session.refresh(run)
    assert run.max_budget_per_run == 0.5


@pytest.mark.parametrize("cap", [None, 0.5])
async def test_factory_install_persists_and_snapshots_budget(
    async_client, async_session, monkeypatch, cap
):
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [_factory_automation_preview("review", max_budget_per_run=cap)]
        ),
    )
    _install_fake_runtime(monkeypatch)
    response = await async_client.post(
        FACTORY_SPEC,
        json={
            "name": "Budgeted factory",
            "identifier": "budgeted-factory",
            "plugin": {
                "source": "github:OpenHands/extensions",
                "repo_path": "factories/pr-review",
            },
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 201, response.text
    [installed] = response.json()["automations"]
    assert installed["max_budget_per_run"] == cap
    row = await async_session.get(Automation, uuid.UUID(installed["id"]))
    assert row is not None
    await async_session.refresh(row)
    assert row.max_budget_per_run == cap
    listed = await async_client.get(BASE, headers=AUTH_HEADERS)
    assert listed.status_code == 200, listed.text
    assert listed.json()["automations"][0]["max_budget_per_run"] == cap

    run = await create_pending_run(async_session, row)
    await async_session.commit()
    row.max_budget_per_run = 2.5
    await async_session.commit()
    await async_session.refresh(run)
    assert run.max_budget_per_run == cap


@pytest.mark.parametrize(
    ("before_cap", "after_cap"),
    [(None, 0.5), (0.5, 1.5), (0.5, None), (0.5, 0.5), (None, None)],
)
async def test_factory_update_previews_and_persists_budget(
    async_client, async_session, monkeypatch, before_cap, after_cap
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    row = members["review"]
    row.max_budget_per_run = before_cap
    if before_cap is not None:
        row.factory_spec_metadata = {
            **(row.factory_spec_metadata or {}),
            "max_budget_per_run": before_cap,
        }
    await async_session.commit()
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [
                _factory_automation_preview(
                    "review", resolved_ref="sha-old", max_budget_per_run=after_cap
                )
            ]
        ),
    )
    _install_fake_runtime(monkeypatch)
    preview = await _preview(async_client, factory.id)

    [change] = preview["changes"]
    changed = before_cap != after_cap
    assert change["type"] == ("updated" if changed else "unchanged")
    assert change["changed_fields"] == (["max_budget_per_run"] if changed else [])
    assert change["before_max_budget_per_run"] == before_cap
    assert change["after_max_budget_per_run"] == after_cap
    await async_session.refresh(row)
    assert row.max_budget_per_run == before_cap
    response = await _update(
        async_client, factory.id, fingerprint=preview["fingerprint"]
    )
    assert response.status_code == 200, response.text
    assert response.json()["automations"][0]["max_budget_per_run"] == after_cap
    await async_session.refresh(row)
    assert row.max_budget_per_run == after_cap
    assert (await _preview(async_client, factory.id))["summary"]["unchanged"] == 1


@pytest.mark.parametrize("change_side", ["stored", "proposed"])
async def test_factory_budget_changes_invalidate_update_fingerprint(
    async_client, async_session, monkeypatch, change_side
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    row = members["review"]
    row.max_budget_per_run = 0.5
    await async_session.commit()
    target = _factory_automation_preview("review", max_budget_per_run=1.5)
    _install_fake_preflight(monkeypatch, _preflight_response([target]))
    _install_fake_runtime(monkeypatch)
    preview = await _preview(async_client, factory.id)
    if change_side == "stored":
        row.max_budget_per_run = 0.75
        await async_session.commit()
    else:
        target["max_budget_per_run"] = 2.5
        _install_fake_preflight(monkeypatch, _preflight_response([target]))

    response = await _update(
        async_client, factory.id, fingerprint=preview["fingerprint"]
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["preview"]["fingerprint"] != preview["fingerprint"]
    await async_session.refresh(row)
    assert row.max_budget_per_run == (0.75 if change_side == "stored" else 0.5)


@pytest.mark.parametrize("cap", [None, 1.5])
async def test_factory_recreated_automation_receives_proposed_budget(
    async_client, async_session, monkeypatch, cap
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    original = members["review"]
    original.max_budget_per_run = 0.5
    run = await create_pending_run(async_session, original)
    await async_session.commit()
    _install_fake_preflight(
        monkeypatch,
        _preflight_response(
            [
                _factory_automation_preview(
                    "review", source="github:new/source", max_budget_per_run=cap
                )
            ]
        ),
    )
    _install_fake_runtime(monkeypatch)

    response = await _update(async_client, factory.id, confirm_destructive=True)

    assert response.status_code == 200, response.text
    [recreated] = response.json()["automations"]
    assert recreated["id"] != str(original.id)
    assert recreated["max_budget_per_run"] == cap
    await async_session.refresh(original)
    assert original.deleted_at is not None
    assert original.max_budget_per_run is None
    await async_session.refresh(run)
    assert run.max_budget_per_run == 0.5


@pytest.mark.parametrize("declared_cap", [None, 0.5])
async def test_unchanged_factory_budget_preserves_a_member_override(
    async_client, async_session, monkeypatch, declared_cap
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    row = members["review"]
    row.max_budget_per_run = 0.75
    if declared_cap is not None:
        row.factory_spec_metadata = {
            **(row.factory_spec_metadata or {}),
            "max_budget_per_run": declared_cap,
        }
    await async_session.commit()
    target = _factory_automation_preview(
        "review", resolved_ref="sha-old", max_budget_per_run=declared_cap
    )
    _install_fake_preflight(monkeypatch, _preflight_response([target]))
    _install_fake_runtime(monkeypatch)

    preview = await _preview(async_client, factory.id)

    [change] = preview["changes"]
    assert change["type"] == "unchanged"
    assert change["after_max_budget_per_run"] == 0.75
    applied = await _update(
        async_client, factory.id, fingerprint=preview["fingerprint"]
    )
    assert applied.status_code == 200, applied.text
    await async_session.refresh(row)
    assert row.max_budget_per_run == 0.75


async def test_factory_explicit_null_clears_an_undeclared_member_override(
    async_client, async_session, monkeypatch
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    row = members["review"]
    row.max_budget_per_run = 0.75
    await async_session.commit()
    target = _factory_automation_preview("review", resolved_ref="sha-old")
    target["max_budget_per_run"] = None
    _install_fake_preflight(monkeypatch, _preflight_response([target]))
    _install_fake_runtime(monkeypatch)

    preview = await _preview(async_client, factory.id)

    assert preview["changes"][0]["changed_fields"] == ["max_budget_per_run"]
    applied = await _update(
        async_client, factory.id, fingerprint=preview["fingerprint"]
    )
    assert applied.status_code == 200, applied.text
    await async_session.refresh(row)
    assert row.max_budget_per_run is None


async def test_factory_update_checks_a_preserved_budget_against_the_new_trigger(
    async_client, async_session, monkeypatch
):
    factory, members = await _seed_factory(async_session, {"review": {}})
    members["review"].max_budget_per_run = 0.5
    await async_session.commit()
    target = _factory_automation_preview("review")
    target["trigger"] = {
        "type": "event",
        "source": "github",
        "on": "pull_request.opened",
        "destination": "continue_conversation",
        "subject_key_expr": "number",
    }
    _install_fake_preflight(monkeypatch, _preflight_response([target]))

    preview = await _preview(async_client, factory.id)

    assert preview["valid"] is False
    [error] = preview["errors"]
    assert error["location"] == "factory.automations.review.max_budget_per_run"
    assert "continue_conversation" in error["message"]
    applied = await _update(async_client, factory.id)
    assert applied.status_code == 422, applied.text
    await async_session.refresh(members["review"])
    assert members["review"].max_budget_per_run == 0.5
