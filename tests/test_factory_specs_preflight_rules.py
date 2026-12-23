"""Rules a factory spec preflight applies to what the factory author wrote."""

import json
import math
import threading
from pathlib import Path

import pytest

from openhands.automation import plugin_specs
from openhands.automation.factory import specs as factory_specs
from openhands.automation.factory.specs import (
    FactorySpecPreflightRequest,
    FactorySpecPreflightResponse,
    preflight_factory_spec,
)
from tests.private_git_server import PrivateGitServer, make_bare_repo


CRON = {"type": "cron", "schedule": "0 9 * * *"}
TOKEN = "ghp_test_token"


def _factory(automations: list[dict], inputs_schema: dict | None = None) -> str:
    factory: dict = {
        "schema_version": "openhands.factory.plugin.v1",
        "automations": automations,
    }
    if inputs_schema is not None:
        factory["inputs_schema"] = inputs_schema
    return json.dumps({"name": "factory", "version": "0.1.0", "factory": factory})


def _automation(config_schema: dict | None = None, **extra) -> dict:
    return {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python3 main.py"},
        "config_schema": config_schema or {"type": "object"},
        **extra,
    }


def _plugin(config_schema: dict | None = None, **extra) -> str:
    automation = _automation(config_schema, **extra)
    return json.dumps({"name": "member", "version": "0.1.0", "automation": automation})


def _factory_automation(factory_automation_key: str = "m", **extra) -> dict:
    return {
        "id": factory_automation_key,
        "plugin": {"repo_path": "m"},
        "trigger": CRON,
        **extra,
    }


async def _preflight_files(
    root: Path, files: dict[str, str], inputs: dict | None = None
) -> FactorySpecPreflightResponse:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return await preflight_factory_spec(
        FactorySpecPreflightRequest.model_validate(
            {
                "plugin": {"source": str(root), "repo_path": "factory"},
                "inputs": inputs or {},
            }
        )
    )


async def _preflight_factory_automation(
    root: Path,
    member: dict,
    plugin: str,
    *,
    inputs_schema: dict | None = None,
    inputs: dict | None = None,
) -> FactorySpecPreflightResponse:
    files = {
        "factory/.plugin/plugin.json": _factory([member], inputs_schema),
        "m/.plugin/plugin.json": plugin,
    }
    return await _preflight_files(root, files, inputs)


def _errors(response: FactorySpecPreflightResponse) -> list[tuple[str, str]]:
    return [(error.code, error.location) for error in response.errors]


@pytest.mark.parametrize("cap", [None, 0.5, 2])
async def test_factory_preflight_preserves_per_run_budget(tmp_path, cap):
    response = await _preflight_factory_automation(
        tmp_path, _factory_automation(max_budget_per_run=cap), _plugin()
    )

    assert response.valid, response.errors
    assert response.automations[0].max_budget_per_run == cap


@pytest.mark.parametrize("cap", [0, -1, math.inf, -math.inf, math.nan, "invalid"])
async def test_factory_preflight_rejects_invalid_per_run_budget(tmp_path, cap):
    response = await _preflight_factory_automation(
        tmp_path, _factory_automation(max_budget_per_run=cap), _plugin()
    )

    assert not response.valid
    assert _errors(response) == [
        ("factory_automations_invalid", "factory.automations.m.max_budget_per_run")
    ]
    assert response.automations == []


@pytest.mark.parametrize("trigger_source", ["trigger", "trigger_template", "suggested"])
@pytest.mark.parametrize("cap", [None, 0.5])
async def test_factory_budget_checks_the_resolved_trigger(
    tmp_path, trigger_source, cap
):
    continued = {
        "type": "event",
        "source": "github",
        "on": "pull_request.opened",
        "destination": "continue_conversation",
        "subject_key_expr": "number",
    }
    member = _factory_automation(trigger=None, max_budget_per_run=cap)
    plugin = _plugin()
    if trigger_source == "suggested":
        plugin = _plugin(suggested_trigger_template=continued)
    else:
        member[trigger_source] = continued
    response = await _preflight_factory_automation(tmp_path, member, plugin)

    if cap is None:
        assert response.valid, response.errors
    else:
        assert not response.valid
        assert _errors(response) == [
            (
                "factory_automation_budget_invalid",
                "factory.automations.m.max_budget_per_run",
            )
        ]
        assert "continue_conversation" in response.errors[0].message


class _Secrets:
    """A lookup that records which names were asked for."""

    def __init__(self) -> None:
        self.asked: set[str] = set()

    async def __call__(self, names):
        self.asked.update(names)
        return dict.fromkeys(names, TOKEN)


def _private(server: PrivateGitServer, name: str) -> str:
    return server.url.replace("://", "://x:${GIT_TOKEN}@") + f"/{name}.git"


async def _preflight_git(
    source: str, secrets: _Secrets, approved: list[str] | None = None
) -> FactorySpecPreflightResponse:
    return await preflight_factory_spec(
        FactorySpecPreflightRequest.model_validate(
            {
                "plugin": {"source": source, "repo_path": "factory", "ref": "main"},
                "approved_secret_sources": approved or [],
            }
        ),
        secrets=secrets,
    )


@pytest.mark.parametrize("where", ["factory_automation", "runtime_plugin"])
async def test_manifest_chosen_source_needs_approval_to_get_a_secret(tmp_path, where):
    with PrivateGitServer(tmp_path / "git", TOKEN) as server:
        private = _private(server, "other")
        make_bare_repo(
            tmp_path / "git",
            "other",
            {".plugin/plugin.json": _plugin(), "main.py": ""},
        )
        if where == "factory_automation":
            automation = {"id": "m", "plugin": {"source": private}, "trigger": CRON}
            plugin = _plugin()
        else:
            automation = _factory_automation()
            plugin = _plugin(runtime={"plugins": [{"source": private}]})
        make_bare_repo(
            tmp_path,
            "factory",
            {
                "factory/.plugin/plugin.json": _factory([automation]),
                "m/.plugin/plugin.json": plugin,
            },
        )
        factory = (tmp_path / "factory.git").as_uri()

        secrets = _Secrets()
        refused = await _preflight_git(factory, secrets)
        assert _errors(refused) == [
            (
                "factory_automation_secret_approval_required",
                "factory.automations.m.plugin",
            )
        ]
        assert "GIT_TOKEN" in refused.errors[0].message
        assert "127.0.0.1" in refused.errors[0].message
        # Nothing was looked up, and the host was not even contacted.
        assert secrets.asked == set()
        assert server.requests == []

        other = await _preflight_git(factory, secrets, [f"{private}/"])
        assert not other.valid
        assert server.requests == []

        approved = await _preflight_git(factory, secrets, [private])
        assert approved.valid, approved.errors
        assert secrets.asked == {"GIT_TOKEN"}


async def test_same_repository_members_share_one_authenticated_fetch(tmp_path):
    root = tmp_path / "git"
    catalog = {
        "name": "catalog",
        "setup": {
            "bundle": {
                "entrypoint": "python3 main.py",
                "files": {"main.py": "shared/main.py"},
            }
        },
    }
    sha = make_bare_repo(
        root,
        "factory",
        {
            "factory/.plugin/plugin.json": _factory(
                [
                    _factory_automation("plugin"),
                    _factory_automation("legacy", plugin={"repo_path": "legacy"}),
                    _factory_automation("catalog", plugin={"repo_path": "catalog"}),
                ]
            ),
            "m/.plugin/plugin.json": _plugin(),
            # A plain plugin.json next to the older automation manifest.
            "legacy/.plugin/plugin.json": '{"name": "legacy", "version": "0.1.0"}',
            "legacy/automation-plugin.json": json.dumps(
                {"name": "legacy", **_automation()}
            ),
            "catalog/manifest.json": json.dumps(catalog),
            "shared/main.py": "",
        },
    )
    with PrivateGitServer(root, TOKEN) as server:
        response = await _preflight_git(_private(server, "factory"), _Secrets())
        fetches = [
            path for path, ok in server.requests if ok and path.endswith("info/refs")
        ]

    assert response.valid, response.errors
    assert len(fetches) == 1
    assert {automation.plugin.resolved_ref for automation in response.automations} == {
        sha
    }
    assert all(
        automation.plugin.requested_ref == "main" for automation in response.automations
    )


@pytest.mark.parametrize("schema", ["inputs", "config"])
async def test_schema_references_are_never_fetched(tmp_path, schema):
    outside = tmp_path / "outside.json"
    outside.write_text('{"x": {"const": "file-content"}}')
    remote = {
        "type": "object",
        "properties": {"x": {"$ref": f"{outside.as_uri()}#/x"}},
    }
    response = await _preflight_factory_automation(
        tmp_path / "repo",
        _factory_automation(config_template={"x": "?"} if schema == "config" else {}),
        _plugin(remote if schema == "config" else None),
        inputs_schema=remote if schema == "inputs" else None,
        inputs={"x": "?"},
    )

    assert not response.valid
    assert "file-content" not in response.model_dump_json()


async def test_factory_automation_defaults_do_not_leak_into_others(tmp_path):
    closed = {
        "type": "object",
        "properties": {"settings": {"type": "object", "additionalProperties": False}},
    }
    with_default = {
        "type": "object",
        "properties": {
            "settings": {
                "type": "object",
                "properties": {"mode": {"type": "string", "default": "auto"}},
            }
        },
    }
    template = {"settings": "{{ inputs.settings }}"}
    factory_automations = [
        _factory_automation("closed", config_template=template),
        _factory_automation(
            "open", plugin={"repo_path": "open"}, config_template=template
        ),
    ]
    for index, automations in enumerate(
        [factory_automations, factory_automations[::-1]]
    ):
        response = await _preflight_files(
            tmp_path / str(index),
            {
                "factory/.plugin/plugin.json": _factory(automations),
                "m/.plugin/plugin.json": _plugin(closed),
                "open/.plugin/plugin.json": _plugin(with_default),
            },
            {"settings": {}},
        )
        assert response.valid, response.errors
        configs = {
            automation.id: automation.config for automation in response.automations
        }
        assert configs == {
            "closed": {"settings": {}},
            "open": {"settings": {"mode": "auto"}},
        }
        assert response.inputs == {"settings": {}}


@pytest.mark.parametrize(
    "template",
    ["{{ inputs.repo-name }}", "{{ input.repo }}", "a {{ inputs.repos.0 }} b"],
)
@pytest.mark.parametrize("field", ["config_template", "trigger_template", "trigger"])
async def test_unsupported_templates_are_errors(tmp_path, template, field):
    event = {
        "type": "event",
        "source": "github",
        "on": "push",
        "filter": f"repository.full_name == '{template}'",
    }
    extra = {
        "config_template": {"config_template": {"x": template}},
        "trigger_template": {"trigger": None, "trigger_template": event},
        "trigger": {"trigger": event},
    }[field]
    response = await _preflight_factory_automation(
        tmp_path,
        _factory_automation(**extra),
        _plugin(),
        inputs={"repo-name": "a", "repos": ["b"]},
    )

    expected = (
        (
            "factory_automation_config_template_invalid",
            "factory.automations.m.config_template",
        )
        if field == "config_template"
        else ("factory_automation_trigger_invalid", "factory.automations.m.trigger")
    )
    assert _errors(response) == [expected]


async def test_braces_in_an_input_value_are_kept(tmp_path):
    response = await _preflight_factory_automation(
        tmp_path,
        _factory_automation(config_template={"x": "say {{ inputs.text }}"}),
        _plugin(),
        inputs={"text": "{{ not.a.template }}"},
    )

    assert response.valid, response.errors
    assert response.automations[0].config == {"x": "say {{ not.a.template }}"}


@pytest.mark.parametrize(
    ("trigger", "runtime", "expected"),
    [
        (
            None,
            {},
            ("factory_automation_trigger_missing", "factory.automations.m.trigger"),
        ),
        (
            CRON,
            {"llm_profile": {"required": True}},
            ("factory_automation_profile_missing", "factory.automations.m.plugin"),
        ),
        (
            CRON,
            {"agent_profile": {"required": True}, "llm_profile": {"default_name": "d"}},
            ("factory_automation_profile_missing", "factory.automations.m.plugin"),
        ),
        (
            CRON,
            {"agent_profile": {"default_name": "d"}, "llm_profile": {"required": True}},
            None,
        ),
    ],
)
async def test_what_install_would_refuse_is_reported(
    tmp_path, trigger, runtime, expected
):
    response = await _preflight_factory_automation(
        tmp_path, _factory_automation(trigger=trigger), _plugin(runtime=runtime)
    )

    assert _errors(response) == ([expected] if expected else [])


@pytest.mark.parametrize(
    "broken",
    [
        {"$ref": "#/$defs/missing"},
        {"type": "strng"},
        {"type": "string", "pattern": "("},
        {"$ref": "#"},
    ],
)
async def test_a_broken_schema_is_a_factory_automation_error(tmp_path, broken):
    schema = {"type": "object", "properties": {"x": broken}}
    files = {
        "factory/.plugin/plugin.json": _factory(
            [
                _factory_automation("broken", config_template={"x": "v"}),
                _factory_automation("other", plugin={"repo_path": "missing"}),
            ]
        ),
        "m/.plugin/plugin.json": _plugin(schema),
    }
    response = await _preflight_files(tmp_path, files)

    # The other member's error is still reported.
    assert len(response.errors) == 2
    assert response.errors[0].location.startswith("factory.automations.broken")
    assert response.errors[1].location.startswith("factory.automations.other")


async def test_boolean_subschemas_are_valid(tmp_path):
    schema = {"type": "object", "properties": {"x": True}}
    response = await _preflight_factory_automation(
        tmp_path,
        _factory_automation(config_template={"x": "{{ inputs.x }}"}),
        _plugin(schema),
        inputs_schema=schema,
        inputs={"x": 1},
    )

    assert response.valid, response.errors


async def test_preflight_stops_at_its_timeout_without_blocking_the_loop(
    tmp_path, monkeypatch
):
    release = threading.Event()

    def hang(**kwargs):
        release.wait(10)
        raise OSError("released")

    monkeypatch.setattr(factory_specs, "fetch_plugin_strict", hang)
    try:
        # The timeout can only fire if the fetch leaves the event loop free.
        response = await preflight_factory_spec(
            FactorySpecPreflightRequest.model_validate(
                {"plugin": {"source": str(tmp_path)}}
            ),
            timeout_seconds=0.05,
        )
    finally:
        release.set()

    assert _errors(response) == [("factory_preflight_timeout", "plugin")]


def test_schema_defaults_are_copied():
    schema = {
        "type": "object",
        "properties": {
            "a": {
                "type": "object",
                "default": {},
                "properties": {"b": {"default": 1}},
            }
        },
    }
    config: dict = {}

    assert plugin_specs.apply_defaults_and_validate(schema, config) == []
    assert config == {"a": {"b": 1}}
    assert schema["properties"]["a"]["default"] == {}


async def test_install_and_update_need_the_same_secret_approval(
    async_client, tmp_path, monkeypatch
):
    secrets = _Secrets()
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    monkeypatch.setattr(
        "openhands.automation.router._plugin_secrets_for", lambda *_: secrets
    )
    make_bare_repo(
        tmp_path / "git", "other", {".plugin/plugin.json": _plugin(), "main.py": ""}
    )
    with PrivateGitServer(tmp_path / "git", TOKEN) as server:
        private = _private(server, "other")
        automation = {"id": "m", "plugin": {"source": private}, "trigger": CRON}
        make_bare_repo(
            tmp_path, "factory", {"factory/.plugin/plugin.json": _factory([automation])}
        )
        body = {
            "name": "Factory",
            "identifier": "factory",
            "plugin": {
                "source": (tmp_path / "factory.git").as_uri(),
                "repo_path": "factory",
            },
        }
        url = "/api/automation/v1/factory-spec"
        headers = {"Authorization": "Bearer test-api-key"}
        refused = await async_client.post(url, json=body, headers=headers)
        assert refused.status_code == 422, refused.text
        assert server.requests == []

        installed = await async_client.post(
            url,
            json={**body, "approved_secret_sources": [private]},
            headers=headers,
        )
        assert installed.status_code == 201, installed.text

        # An approval given at install is not reused by a later update.
        update = f"{url}/{installed.json()['factory']['id']}/update/preflight"
        seen = len(server.requests)
        refused = await async_client.post(update, json={}, headers=headers)
        assert [error["code"] for error in refused.json()["errors"]] == [
            "factory_automation_secret_approval_required"
        ]
        assert len(server.requests) == seen

        updated = await async_client.post(
            update,
            json={"approved_secret_sources": [private]},
            headers=headers,
        )
        assert updated.json()["valid"], updated.text
