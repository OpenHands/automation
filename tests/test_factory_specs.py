import asyncio
import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from openhands.automation.app import app
from openhands.automation.auth import (
    AuthenticatedUser,
    AuthMethod,
    authenticate_request,
    create_http_client,
)
from openhands.automation.db import get_session, set_sqlite_mode, using_sqlite
from openhands.automation.factory.specs import (
    FACTORY_DESCRIPTION_MAX_BYTES,
    FactorySpecError,
    FactorySpecPreflightRequest,
    load_factory_description_markdown,
    preflight_factory_spec,
)
from openhands.automation.models import (
    Automation,
    AutomationRun,
    Base,
    Factory,
    TarballUpload,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.change_events import bind_request
from tests.private_git_server import _git, make_bare_repo


@pytest.fixture
async def async_engine(tmp_path):
    previous_sqlite_mode = using_sqlite()
    set_sqlite_mode(True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
    finally:
        await engine.dispose()
        set_sqlite_mode(previous_sqlite_mode)


def _preflight_request(
    plugin: dict[str, str], inputs: dict | None = None
) -> FactorySpecPreflightRequest:
    data = {"plugin": plugin}
    if inputs is not None:
        data["inputs"] = inputs
    return FactorySpecPreflightRequest.model_validate(data)


def _write_automation_plugin(
    root: Path,
    name: str,
    *,
    config_schema: dict | None = None,
    suggested_trigger_template: dict | None = None,
    runtime: dict | None = None,
    outcomes: dict | None = None,
) -> Path:
    plugin = root / name
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "main.py").write_text("print('hello')\n")
    automation = {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python3 scripts/main.py"},
        "config_schema": config_schema
        or {
            "type": "object",
            "additionalProperties": False,
            "required": ["repository"],
            "properties": {
                "repository": {"type": "string"},
                "label": {"type": "string"},
            },
        },
        "runtime": runtime
        or {
            "agent_profile": {
                "required": True,
                "default_name": "agent-default",
                "allowed_tools": ["terminal"],
                "allowed_mcp_server_refs": ["github"],
                "allowed_secret_refs": ["GITHUB_TOKEN"],
            },
            "llm_profile": {"required": True, "default_name": "default"},
        },
    }
    if suggested_trigger_template is not None:
        automation["suggested_trigger_template"] = suggested_trigger_template
    if outcomes is not None:
        automation["outcomes"] = outcomes
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "0.1.0", "automation": automation})
    )
    return plugin


def _write_factory_plugin(
    root: Path,
    factory: dict,
    *,
    name: str = "factory",
    factory_md: str | bytes | None = None,
) -> Path:
    plugin = root / name
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "0.1.0", "factory": factory})
    )
    if isinstance(factory_md, bytes):
        (plugin / "FACTORY.md").write_bytes(factory_md)
    elif factory_md is not None:
        (plugin / "FACTORY.md").write_text(factory_md)
    return plugin


@pytest.mark.asyncio
async def test_preflight_factory_spec_returns_success_preview(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "review",
        suggested_trigger_template={
            "type": "event",
            "source": "github",
            "on": "pull_request.labeled",
            "filter": "repository.full_name == {{ json config.repository }}",
        },
    )
    external = _write_automation_plugin(tmp_path, "external")
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {
                "type": "object",
                "required": ["repository"],
                "properties": {
                    "repository": {"type": "string"},
                    "label": {"type": "string", "default": "ready-for-review"},
                },
            },
            "automations": [
                {
                    "id": "review",
                    "plugin": {"repo_path": "review"},
                    "config_template": {
                        "repository": "{{ inputs.repository }}",
                        "label": "{{ inputs.label }}",
                    },
                },
                {
                    "id": "external",
                    "plugin": {"source": str(external)},
                    "config_template": {"repository": "{{ inputs.repository }}"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                },
            ],
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            },
            inputs={"repository": "OpenHands/automation"},
        ),
        allow_local_sources=True,
    )

    assert response.valid is True
    assert response.errors == []
    assert response.inputs == {
        "repository": "OpenHands/automation",
        "label": "ready-for-review",
    }
    assert response.factory is not None
    assert response.factory.source == str(repo)
    assert response.factory.repo_path == "factory"
    assert [automation.id for automation in response.automations] == [
        "review",
        "external",
    ]

    review = response.automations[0]
    assert review.plugin.same_repository is True
    assert review.plugin.source == str(repo)
    assert review.plugin.repo_path == "review"
    assert review.config == {
        "repository": "OpenHands/automation",
        "label": "ready-for-review",
    }
    assert review.trigger is not None
    assert review.trigger.model_dump() == {
        "type": "event",
        "source": "github",
        "on": "pull_request.labeled",
        "filter": 'repository.full_name == "OpenHands/automation"',
        "destination": "dispatch_run",
        "subject_key_expr": None,
        "turn_text_expr": None,
        "wake_agent": True,
    }
    assert review.runtime.required_tools == ["terminal"]
    assert review.runtime.required_mcp_servers == ["github"]
    assert review.runtime.required_secrets == ["GITHUB_TOKEN"]

    external_preview = response.automations[1]
    assert external_preview.plugin.same_repository is False
    assert external_preview.plugin.source == str(external)
    assert external_preview.trigger is not None
    assert external_preview.trigger.model_dump() == {
        "type": "cron",
        "schedule": "0 9 * * *",
        "timezone": "UTC",
    }


def _one_factory_automation_manifest() -> dict:
    return {
        "schema_version": "openhands.factory.plugin.v1",
        "automations": [
            {
                "id": "member",
                "plugin": {"repo_path": "member"},
                "config_template": {"repository": "OpenHands/automation"},
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            }
        ],
    }


async def _preflight_one_factory_automation_factory(
    repo: Path, factory: Path, *, ref: str | None = None, source: str | None = None
):
    return await preflight_factory_spec(
        _preflight_request(
            {
                "source": source or str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
                **({"ref": ref} if ref is not None else {}),
            }
        ),
        allow_local_sources=True,
    )


@pytest.mark.asyncio
async def test_preflight_factory_spec_reads_factory_description_markdown(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    markdown = '# Human title\n\nUse [docs](./docs.md).\n\n<img src="image.png">\n'
    factory = _write_factory_plugin(
        repo,
        _one_factory_automation_manifest(),
        factory_md=markdown,
    )

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is True
    assert response.factory is not None
    assert response.factory.description == markdown
    assert response.factory.manifest.name == "factory"


@pytest.mark.asyncio
async def test_preflight_factory_spec_allows_missing_factory_description(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(repo, _one_factory_automation_manifest())

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is True
    assert response.factory is not None
    assert response.factory.description is None


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_factory_description_over_limit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(
        repo,
        _one_factory_automation_manifest(),
        factory_md=b"a" * (FACTORY_DESCRIPTION_MAX_BYTES + 1),
    )

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is False
    assert response.factory is not None
    assert response.errors[0].code == "factory_description_too_large"
    assert response.errors[0].location == "FACTORY.md"
    assert "64 KiB" in response.errors[0].message


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_invalid_factory_description_text(
    tmp_path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(
        repo,
        _one_factory_automation_manifest(),
        factory_md=b"# ok\n\xff\xfe",
    )

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is False
    assert response.factory is not None
    assert response.errors[0].code == "factory_description_unreadable"
    assert response.errors[0].location == "FACTORY.md"
    assert "UTF-8" in response.errors[0].message
    assert "codec" not in response.errors[0].message


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_nul_in_factory_description(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(
        repo,
        _one_factory_automation_manifest(),
        factory_md="# Title\n".encode("utf-16-le"),
    )

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is False
    assert response.errors[0].code == "factory_description_unreadable"
    assert response.errors[0].location == "FACTORY.md"
    assert "NUL" in response.errors[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["FACTORY.md", "factory.md", "Factory.md", "Factory.MD", "FACTORY.MD"]
)
async def test_preflight_factory_spec_loads_description_in_any_case(tmp_path, name):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(repo, _one_factory_automation_manifest())
    (factory / name).write_text("# Title\n")

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is True, response.errors
    assert response.factory is not None
    assert response.factory.description == "# Title\n"
    assert response.warnings == []


def test_load_factory_description_picks_first_in_ascii_order(tmp_path):
    for name in ("factory.md", "Factory.md", "FACTORY.md"):
        (tmp_path / name).write_text(f"from {name}\n")

    assert load_factory_description_markdown(tmp_path) == "from FACTORY.md\n"


def test_load_factory_description_ascii_order_puts_upper_before_lower(tmp_path):
    for name in ("factory.md", "Factory.md"):
        (tmp_path / name).write_text(f"from {name}\n")

    assert load_factory_description_markdown(tmp_path) == "from Factory.md\n"


def test_load_factory_description_ignores_other_names(tmp_path):
    for name in ("FACTORY.txt", "FACTORY.markdown", "factory-notes.md", "README.md"):
        (tmp_path / name).write_text("# Not it\n")

    assert load_factory_description_markdown(tmp_path) is None


def test_load_factory_description_ignores_directory_in_subfolder(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "FACTORY.md").write_text("# Nested\n")

    assert load_factory_description_markdown(tmp_path) is None


def test_load_factory_description_error_names_the_chosen_file(tmp_path):
    (tmp_path / "factory.md").write_bytes(b"# ok\n\xff\xfe")

    with pytest.raises(FactorySpecError) as exc_info:
        load_factory_description_markdown(tmp_path)

    assert exc_info.value.errors[0].location == "factory.md"


@pytest.mark.asyncio
async def test_preflight_factory_spec_warns_about_ignored_description_spellings(
    tmp_path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(repo, _one_factory_automation_manifest())
    (factory / "FACTORY.md").write_text("# Used\n")
    (factory / "factory.md").write_text("# Ignored\n")
    (factory / "Factory.md").write_text("# Ignored too\n")

    response = await _preflight_one_factory_automation_factory(repo, factory)

    assert response.valid is True, response.errors
    assert response.factory is not None
    assert response.factory.description == "# Used\n"
    assert response.warnings == [
        "Factory.md is ignored: FACTORY.md sorts first and is used as the "
        "factory description.",
        "factory.md is ignored: FACTORY.md sorts first and is used as the "
        "factory description.",
    ]


def test_load_factory_description_checks_size_before_reading(tmp_path, monkeypatch):
    path = tmp_path / "FACTORY.md"
    path.write_bytes(b"a" * (FACTORY_DESCRIPTION_MAX_BYTES + 1))

    def read_bytes(self):
        raise AssertionError("read before the size check")

    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    with pytest.raises(FactorySpecError) as exc_info:
        load_factory_description_markdown(tmp_path)

    assert exc_info.value.errors[0].code == "factory_description_too_large"


@pytest.mark.asyncio
async def test_preflight_factory_description_tracks_resolved_git_refs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    _git("config", "user.name", "OpenHands Test", cwd=repo)
    _git("config", "user.email", "openhands@example.com", cwd=repo)
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(
        repo,
        _one_factory_automation_manifest(),
        factory_md="# Version one\n",
    )
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "version one", cwd=repo)
    first_ref = _git("rev-parse", "HEAD", cwd=repo)

    (factory / "FACTORY.md").write_text("# Version two\n")
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "version two", cwd=repo)
    second_ref = _git("rev-parse", "HEAD", cwd=repo)

    (factory / "FACTORY.md").unlink()
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "remove description", cwd=repo)
    removed_ref = _git("rev-parse", "HEAD", cwd=repo)

    source = f"file://{repo}"
    first = await _preflight_one_factory_automation_factory(
        repo, factory, ref=first_ref, source=source
    )
    second = await _preflight_one_factory_automation_factory(
        repo, factory, ref=second_ref, source=source
    )
    removed = await _preflight_one_factory_automation_factory(
        repo, factory, ref=removed_ref, source=source
    )

    assert first.factory is not None
    assert second.factory is not None
    assert removed.factory is not None
    assert first.factory.description == "# Version one\n"
    assert second.factory.description == "# Version two\n"
    assert removed.factory.description is None


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_manifest_kinds(tmp_path):
    both = tmp_path / "both"
    (both / ".plugin").mkdir(parents=True)
    (both / ".plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "both",
                "version": "0.1.0",
                "factory": {
                    "schema_version": "openhands.factory.plugin.v1",
                    "automations": [{"id": "a", "plugin": {"repo_path": "a"}}],
                },
                "automation": {
                    "schema_version": "openhands.automation.plugin.v1",
                    "entrypoint": {"command": "python3 scripts/main.py"},
                },
            }
        )
    )

    response = await preflight_factory_spec(
        _preflight_request({"source": str(both)}),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert response.errors[0].code == "manifest_declares_factory_and_automation"

    neither = tmp_path / "neither"
    (neither / ".plugin").mkdir(parents=True)
    (neither / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": "neither", "version": "0.1.0"})
    )

    response = await preflight_factory_spec(
        _preflight_request({"source": str(neither)}),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert response.errors[0].code == "manifest_declares_neither_factory_nor_automation"


@pytest.mark.asyncio
async def test_preflight_factory_spec_collects_factory_automation_errors(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "bad-config")
    _write_automation_plugin(repo, "bad-template")
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {
                "type": "object",
                "required": ["repository"],
                "properties": {"repository": {"type": "string"}},
            },
            "automations": [
                {
                    "id": "bad-config",
                    "plugin": {"repo_path": "bad-config"},
                    "config_template": {"repository": 42},
                },
                {
                    "id": "bad-template",
                    "plugin": {"repo_path": "bad-template"},
                    "config_template": {"repository": "{{ inputs.missing }}"},
                },
            ],
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            },
            inputs={"repository": "OpenHands/automation"},
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert {error.code for error in response.errors} == {
        "factory_automation_config_invalid",
        "factory_automation_config_template_invalid",
    }
    assert all(error.message for error in response.errors)
    assert all(
        error.location.startswith("factory.automations.") for error in response.errors
    )


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_nested_duplicate_and_limit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "automations": [{"id": "inner", "plugin": {"repo_path": "unused"}}],
        },
        name="nested",
    )
    duplicate_factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "automations": [
                {"id": "dup", "plugin": {"repo_path": "nested"}},
                {"id": "dup", "plugin": {"repo_path": "nested"}},
            ],
        },
        name="duplicate-factory",
    )

    duplicate_only_response = await preflight_factory_spec(
        _preflight_request(
            {
                "source": str(repo),
                "repo_path": duplicate_factory.relative_to(repo).as_posix(),
            }
        ),
        allow_local_sources=True,
        max_automations=3,
    )

    assert duplicate_only_response.valid is False
    assert {error.code for error in duplicate_only_response.errors} == {
        "duplicate_factory_automation_key"
    }

    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "automations": [
                {"id": "nested", "plugin": {"repo_path": "nested"}},
                {"id": "other", "plugin": {"repo_path": "nested"}},
            ],
        },
    )

    duplicate_response = await preflight_factory_spec(
        _preflight_request(
            {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            }
        ),
        allow_local_sources=True,
        max_automations=1,
    )

    assert duplicate_response.valid is False
    assert {error.code for error in duplicate_response.errors} == {
        "factory_automation_limit_exceeded"
    }

    nested_response = await preflight_factory_spec(
        _preflight_request(
            {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            }
        ),
        allow_local_sources=True,
        max_automations=2,
    )

    assert nested_response.valid is False
    assert {error.code for error in nested_response.errors} == {
        "nested_factory_automation"
    }


@pytest.mark.asyncio
async def test_factory_spec_preflight_endpoint_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_automation_plugin(repo, "member")
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "automations": [
                {
                    "id": "member",
                    "plugin": {"repo_path": "member"},
                    "config_template": {"repository": "OpenHands/automation"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
        },
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    session = session_factory()

    async def override_get_session(request):
        bind_request(session, request)
        yield session

    user = AuthenticatedUser(
        user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        org_id=uuid.UUID("87654321-4321-8765-4321-876543218765"),
        email="test@example.com",
        role="owner",
        permissions=["view_automations", "manage_automations"],
        auth_method=AuthMethod.API_KEY,
        api_key="test-api-key",
    )

    async def override_authenticate():
        return user

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[authenticate_request] = override_authenticate
    app.state.http_client = create_http_client()

    async def count(model):
        return await session.scalar(select(func.count()).select_from(model))

    try:
        before = {
            "automations": await count(Automation),
            "runs": await count(AutomationRun),
            "uploads": await count(TarballUpload),
        }
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/automation/v1/factory-spec/preflight",
                json={
                    "plugin": {
                        "source": str(repo),
                        "repo_path": factory.relative_to(repo).as_posix(),
                    },
                    "inputs": {},
                },
            )
        after = {
            "automations": await count(Automation),
            "runs": await count(AutomationRun),
            "uploads": await count(TarballUpload),
        }
    finally:
        await app.state.http_client.aclose()
        await session.close()
        await engine.dispose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["valid"] is True
    assert after == before


@pytest.mark.asyncio
async def test_factory_spec_preflight_requires_view_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "automations": [{"id": "missing", "plugin": {"repo_path": "missing"}}],
        },
    )

    user = AuthenticatedUser(
        user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        org_id=uuid.UUID("87654321-4321-8765-4321-876543218765"),
        email="test@example.com",
        role="member",
        permissions=[],
        auth_method=AuthMethod.API_KEY,
        api_key="test-api-key",
    )

    async def override_authenticate():
        return user

    app.dependency_overrides[authenticate_request] = override_authenticate
    app.state.http_client = create_http_client()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/automation/v1/factory-spec/preflight",
                json={"plugin": {"source": str(repo), "repo_path": "factory"}},
            )
    finally:
        await app.state.http_client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 403


BASE = "/api/automation/v1"
FACTORY_SPEC = f"{BASE}/factory-spec"
AUTH_HEADERS = {"Authorization": "Bearer test-api-key"}


def _install_runtime() -> dict:
    return {"llm_profile": {"required": False}}


def _single_repo_factory(
    tmp_path: Path, *, automations: int = 2, factory_md: str | None = None
) -> tuple[Path, Path, dict]:
    repo = tmp_path / "install-repo"
    repo.mkdir()
    automation_entries = []
    for index in range(automations):
        name = f"member-{index}"
        _write_automation_plugin(
            repo,
            name,
            config_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["repository"],
                "properties": {"repository": {"type": "string"}},
            },
            runtime=_install_runtime(),
            outcomes={"stream_name": "code-review"} if index == 0 else None,
        )
        automation_entries.append(
            {
                "id": name,
                "plugin": {"repo_path": name},
                "config_template": {"repository": "{{ inputs.repository }}"},
                "trigger": {"type": "cron", "schedule": f"{index} 9 * * *"},
            }
        )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {
                "type": "object",
                "required": ["repository"],
                "properties": {"repository": {"type": "string"}},
            },
            "automations": automation_entries,
        },
        factory_md=factory_md,
    )
    body = {
        "name": "PR Review Factory",
        "identifier": "openhands-pr-review-factory",
        "plugin": {
            "source": str(repo),
            "repo_path": factory.relative_to(repo).as_posix(),
        },
        "inputs": {"repository": "OpenHands/automation"},
    }
    return repo, factory, body


async def _install_single_repo_factory(
    async_client, tmp_path, monkeypatch, *, automations=2
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path, automations=automations)
    response = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    assert response.status_code == 201, response.text
    return response.json(), body


def _factory_spec_conflict_detail() -> str:
    return (
        "This automation is managed by a factory spec. "
        "Update the factory spec instance instead of editing this automation directly."
    )


def _factory_spec_factory_conflict_detail() -> str:
    return (
        "This factory is managed by a factory spec. "
        "Update the factory spec instance instead of editing this factory directly."
    )


CRON_TRIGGER = {"type": "cron", "schedule": "0 9 * * *"}


def _factory_automation_plugin_json(runtime: dict | None = None) -> str:
    automation = {
        "schema_version": "openhands.automation.plugin.v1",
        "entrypoint": {"command": "python3 main.py"},
        "runtime": runtime or {},
    }
    return json.dumps({"name": "m", "version": "0.1.0", "automation": automation})


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model)) or 0


@pytest.mark.asyncio
async def test_install_factory_spec_creates_factory_automations_and_attribution(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path)

    response = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert response.status_code == 201, response.text
    payload = response.json()
    factory = payload["factory"]
    assert factory["name"] == "PR Review Factory"
    assert factory["spec_managed"] is True
    assert factory["spec_identifier"] == body["identifier"]
    assert factory["automation_count"] == 2
    assert factory["description"] is None

    factory_plugin = factory["spec_metadata"]["factory_plugin"]
    assert {
        key: factory_plugin[key]
        for key in ("source", "repo_path", "requested_ref", "resolved_ref")
    } == {
        "source": body["plugin"]["source"],
        "repo_path": "factory",
        "requested_ref": None,
        "resolved_ref": None,
    }
    assert [
        item["factory_automation_key"]
        for item in factory["spec_metadata"]["automations"]
    ] == [
        "member-0",
        "member-1",
    ]
    assert {item["automation_id"] for item in factory["spec_metadata"]["automations"]}

    automations = payload["automations"]
    assert {automation["factory_id"] for automation in automations} == {factory["id"]}
    assert {
        automation["factory_spec_automation_key"] for automation in automations
    } == {
        "member-0",
        "member-1",
    }
    first = automations[0]
    assert first["outcome_stream_name"] == "code-review"
    second = automations[1]
    assert second["outcome_stream_name"] is None
    assert first["plugin_spec"]["config"] == {"repository": "OpenHands/automation"}
    assert (
        first["factory_spec_metadata"]["factory_automation_key"]
        == first["factory_spec_automation_key"]
    )
    assert first["factory_spec_metadata"]["config_template"] == {
        "repository": "{{ inputs.repository }}"
    }
    assert first["factory_spec_metadata"]["config"] == {
        "repository": "OpenHands/automation"
    }
    assert first["factory_spec_metadata"]["plugin"]["same_repository"] is True
    assert await _count(async_session, Factory) == 1
    assert await _count(async_session, Automation) == 2


@pytest.mark.asyncio
async def test_install_factory_spec_stores_factory_description_markdown(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    markdown = "# PR Review Factory\n\nKeep **links** like [docs](./docs.md).\n"
    _repo, _factory, body = _single_repo_factory(
        tmp_path, automations=1, factory_md=markdown
    )

    response = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert response.status_code == 201, response.text
    factory = response.json()["factory"]
    assert factory["name"] == "PR Review Factory"
    assert factory["description"] == markdown
    row = await async_session.get(Factory, uuid.UUID(factory["id"]))
    assert row is not None
    assert row.description == markdown

    fetched = await async_client.get(f"{BASE}/factories/{factory['id']}")
    listed = await async_client.get(f"{BASE}/factories")

    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["description"] == markdown
    assert listed.status_code == 200, listed.text
    assert listed.json()["factories"][0]["description"] == markdown


@pytest.mark.asyncio
async def test_install_factory_spec_registers_metric_outcome_keys_and_cards(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    repo = tmp_path / "metrics-install"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "reviewer",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "code-review",
            "keys": {
                "merged_prs": {
                    "type": "number",
                    "kind": "flow",
                    "reporting": "events",
                }
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "reviewer",
                    "plugin": {"repo_path": "reviewer"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "merged-prs",
                        "type": "metric",
                        "title": "Merged PRs",
                        "query": {
                            "key": "merged_prs",
                            "stream_name": "code-review",
                            "operation": "sum",
                        },
                        "display": {
                            "format": "number",
                            "unit": "PRs",
                            "footnote": "merged to main",
                            "count_unit": "PRs",
                        },
                        "sizes": ["small", "tall", "large"],
                        "link": {"url": "/factories/merged"},
                        "default_view": {
                            "headline": "last_full_bucket",
                            "chart": "bars",
                            "group_by": "day",
                            "size": "tall",
                        },
                    }
                ]
            },
        },
    )
    response = await async_client.post(
        FACTORY_SPEC,
        json={
            "name": "Metrics factory",
            "identifier": "metrics-factory",
            "plugin": {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            },
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["factory"]["outcome_keys"]["merged_prs"]["type"] == "number"
    assert (
        payload["factory"]["spec_metadata"]["metrics"]["cards"][0]["id"] == "merged-prs"
    )
    expected_card = {
        "id": "merged-prs",
        "type": "metric",
        "title": "Merged PRs",
        "query": {
            "key": "merged_prs",
            "stream_name": "code-review",
            "operation": "sum",
        },
        "display": {
            "format": "number",
            "unit": "PRs",
            "footnote": "merged to main",
            "count_unit": "PRs",
        },
        "sizes": ["small", "tall", "large"],
        "link": {"url": "/factories/merged"},
        "default_view": {
            "headline": "last_full_bucket",
            "chart": "bars",
            "group_by": "day",
            "size": "tall",
        },
    }
    assert payload["factory"]["metric_cards"] == [expected_card]
    fetched = await async_client.get(
        f"{BASE}/factories/{payload['factory']['id']}", headers=AUTH_HEADERS
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["metric_cards"] == [expected_card]
    stored = await async_session.get(Factory, uuid.UUID(payload["factory"]["id"]))
    assert stored.spec_metadata["metrics"]["cards"] == [expected_card]
    assert stored.outcome_keys == {"merged_prs": {"type": "number", "contract": 1}}


@pytest.mark.asyncio
async def test_install_factory_spec_registers_ratio_metric_cards(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    repo = tmp_path / "ratio-metrics-install"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "reviewer",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "code-review",
            "keys": {
                "pr_needed_fix_round": {"type": "boolean"},
                "testing_worker_retried": {"type": "boolean"},
                "merge_retried": {"type": "boolean"},
                "llm_cache_hits": {"type": "number", "kind": "flow"},
                "llm_cache_lookups": {"type": "number", "kind": "flow"},
            },
        },
    )

    def same_key_boolean_ratio(key: str) -> dict:
        return {
            "operation": "ratio",
            "numerator": {
                "key": key,
                "stream_name": "code-review",
                "operation": "count_true",
            },
            "denominator": {
                "key": key,
                "stream_name": "code-review",
                "operation": "count",
            },
        }

    cards = [
        {
            "id": "rework-rate",
            "type": "metric",
            "title": "Rework rate",
            "query": same_key_boolean_ratio("pr_needed_fix_round"),
            "display": {"format": "percent", "precision": 1},
        },
        {
            "id": "testing-worker-retry-rate",
            "type": "metric",
            "title": "Testing worker retry rate",
            "query": same_key_boolean_ratio("testing_worker_retried"),
            "display": {"format": "percent", "precision": 1},
        },
        {
            "id": "merge-retry-rate",
            "type": "metric",
            "title": "Merge retry rate",
            "query": same_key_boolean_ratio("merge_retried"),
            "display": {"format": "percent", "precision": 1},
        },
        {
            "id": "llm-cache-hit-rate",
            "type": "metric",
            "title": "LLM cache hit rate",
            "query": {
                "operation": "ratio",
                "numerator": {
                    "key": "llm_cache_hits",
                    "stream_name": "code-review",
                    "operation": "sum",
                },
                "denominator": {
                    "key": "llm_cache_lookups",
                    "stream_name": "code-review",
                    "operation": "sum",
                },
            },
            "display": {"format": "percent", "precision": 1},
        },
    ]
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "reviewer",
                    "plugin": {"repo_path": "reviewer"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {"cards": cards},
        },
    )

    response = await async_client.post(
        FACTORY_SPEC,
        json={
            "name": "Ratio metrics factory",
            "identifier": "ratio-metrics-factory",
            "plugin": {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            },
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["factory"]["metric_cards"] == cards
    fetched = await async_client.get(
        f"{BASE}/factories/{payload['factory']['id']}", headers=AUTH_HEADERS
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["metric_cards"] == cards
    stored = await async_session.get(Factory, uuid.UUID(payload["factory"]["id"]))
    assert stored.outcome_keys == {
        "pr_needed_fix_round": {"type": "boolean", "contract": 1},
        "testing_worker_retried": {"type": "boolean", "contract": 1},
        "merge_retried": {"type": "boolean", "contract": 1},
        "llm_cache_hits": {"type": "number", "contract": 1},
        "llm_cache_lookups": {"type": "number", "contract": 1},
    }


@pytest.mark.asyncio
async def test_preflight_factory_spec_rejects_metric_unknown_stream(tmp_path):
    repo = tmp_path / "metrics-preflight"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "reviewer",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "code-review",
            "keys": {
                "merged_prs": {
                    "type": "number",
                    "kind": "flow",
                    "reporting": "events",
                }
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "reviewer",
                    "plugin": {"repo_path": "reviewer"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "merged-prs",
                        "type": "metric",
                        "title": "Merged PRs",
                        "query": {
                            "key": "merged_prs",
                            "stream_name": "security-review",
                            "operation": "sum",
                        },
                    }
                ]
            },
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert [error.code for error in response.errors] == ["metric_card_stream_unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card", "expected_code"),
    [
        pytest.param(
            {
                "id": "bad-stream",
                "type": "metric",
                "title": "Bad stream",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "security-review",
                        "operation": "count_true",
                    },
                    "denominator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count",
                    },
                },
                "display": {"format": "percent"},
            },
            "metric_card_numerator_stream_unknown",
            id="unknown-numerator-stream",
        ),
        pytest.param(
            {
                "id": "missing-denominator",
                "type": "metric",
                "title": "Missing denominator",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count_true",
                    },
                    "denominator": {
                        "key": "missing_key",
                        "stream_name": "code-review",
                        "operation": "count",
                    },
                },
                "display": {"format": "percent"},
            },
            "metric_card_denominator_key_unknown",
            id="unknown-denominator-key",
        ),
        pytest.param(
            {
                "id": "bad-display",
                "type": "metric",
                "title": "Bad display",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count_true",
                    },
                    "denominator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count",
                    },
                },
                "display": {"format": "number"},
            },
            "metric_card_display_unsupported",
            id="non-percent-display",
        ),
        pytest.param(
            {
                "id": "bad-numerator",
                "type": "metric",
                "title": "Bad numerator",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "sum",
                    },
                    "denominator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count",
                    },
                },
                "display": {"format": "percent"},
            },
            "metric_card_ratio_operation_unsupported",
            id="invalid-numerator-operation",
        ),
        pytest.param(
            {
                "id": "bad-denominator",
                "type": "metric",
                "title": "Bad denominator",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count_true",
                    },
                    "denominator": {
                        "key": "merged_prs",
                        "stream_name": "code-review",
                        "operation": "count_true",
                    },
                },
                "display": {"format": "percent"},
            },
            "metric_card_ratio_operation_unsupported",
            id="invalid-denominator-operation",
        ),
        pytest.param(
            {
                "id": "bad-denominator-shape",
                "type": "metric",
                "title": "Bad denominator shape",
                "query": {
                    "operation": "ratio",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "stream_name": "code-review",
                        "operation": "count_true",
                    },
                    "denominator": "count",
                },
                "display": {"format": "percent"},
            },
            "factory_manifest_invalid",
            id="invalid-denominator-shape",
        ),
        pytest.param(
            {
                "id": "aggregate-ratio-fields",
                "type": "metric",
                "title": "Aggregate ratio fields",
                "query": {
                    "key": "pr_needed_fix_round",
                    "stream_name": "code-review",
                    "operation": "count",
                    "numerator": {
                        "key": "pr_needed_fix_round",
                        "operation": "count_true",
                    },
                    "denominator": {
                        "key": "pr_needed_fix_round",
                        "operation": "count",
                    },
                },
            },
            "factory_manifest_invalid",
            id="ratio-fields-on-aggregate-query",
        ),
        pytest.param(
            {
                "id": "daily-over-events",
                "type": "metric",
                "title": "daily-over-events",
                "query": {
                    "operation": "ratio",
                    "numerator": {"key": "daily_prs", "operation": "sum"},
                    "denominator": {"key": "merged_prs", "operation": "sum"},
                },
                "display": {"format": "percent"},
            },
            "metric_card_ratio_reporting_mismatch",
            id="daily-over-events",
        ),
        pytest.param(
            {
                "id": "events-over-daily",
                "type": "metric",
                "title": "events-over-daily",
                "query": {
                    "operation": "ratio",
                    "numerator": {"key": "merged_prs", "operation": "sum"},
                    "denominator": {"key": "daily_prs", "operation": "sum"},
                },
                "display": {"format": "percent"},
            },
            "metric_card_ratio_reporting_mismatch",
            id="events-over-daily",
        ),
        pytest.param(
            {
                "id": "daily-over-weekly",
                "type": "metric",
                "title": "daily-over-weekly",
                "query": {
                    "operation": "ratio",
                    "numerator": {"key": "daily_prs", "operation": "sum"},
                    "denominator": {"key": "weekly_prs", "operation": "sum"},
                },
                "display": {"format": "percent"},
            },
            "metric_card_ratio_reporting_mismatch",
            id="daily-over-weekly",
        ),
    ],
)
async def test_preflight_factory_spec_rejects_invalid_ratio_metric_cards(
    tmp_path, card, expected_code
):
    repo = tmp_path / "ratio-metrics-preflight"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "reviewer",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "code-review",
            "keys": {
                "merged_prs": {"type": "number", "kind": "flow"},
                "pr_needed_fix_round": {"type": "boolean"},
                "daily_prs": {"type": "number", "reporting": "periods", "grain": "day"},
                "weekly_prs": {
                    "type": "number",
                    "reporting": "periods",
                    "grain": "week",
                },
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "reviewer",
                    "plugin": {"repo_path": "reviewer"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {"cards": [card]},
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert response.errors[0].code == expected_code


TABLE_COLUMNS = [
    {"name": "worker_type", "title": "Worker type", "type": "string"},
    {"name": "conversations", "title": "Conversations", "type": "integer"},
]


@pytest.mark.asyncio
async def test_install_factory_spec_registers_table_metric_cards(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    repo = tmp_path / "table-metrics-install"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "telemetry",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "telemetry",
            "keys": {
                "active_conversations": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                },
                "conversations_by_worker": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                },
                "conversation_count": {"type": "number"},
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "telemetry",
                    "plugin": {"repo_path": "telemetry"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": {
                            "key": "active_conversations",
                            "stream_name": "telemetry",
                        },
                        "default_view": {"size": "tall", "max_rows": 10},
                    },
                    {
                        "id": "conversations-by-worker",
                        "type": "table",
                        "title": "Conversations by worker type",
                        "query": {
                            "key": "conversations_by_worker",
                            "stream_name": "telemetry",
                            "headline_key": "conversation_count",
                        },
                        "default_view": {"size": "tall", "max_rows": 10},
                    },
                ]
            },
        },
    )

    response = await async_client.post(
        FACTORY_SPEC,
        json={
            "name": "Table metrics factory",
            "identifier": "table-metrics-factory",
            "plugin": {
                "source": str(repo),
                "repo_path": factory.relative_to(repo).as_posix(),
            },
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 201, response.text
    cards = response.json()["factory"]["metric_cards"]
    assert cards == [
        {
            "id": "active-conversations",
            "type": "table",
            "title": "Active conversations",
            "query": {
                "key": "active_conversations",
                "stream_name": "telemetry",
            },
            "default_view": {"size": "tall", "max_rows": 10},
        },
        {
            "id": "conversations-by-worker",
            "type": "table",
            "title": "Conversations by worker type",
            "query": {
                "key": "conversations_by_worker",
                "stream_name": "telemetry",
                "headline_key": "conversation_count",
            },
            "default_view": {"size": "tall", "max_rows": 10},
        },
    ]
    stored = await async_session.get(
        Factory, uuid.UUID(response.json()["factory"]["id"])
    )
    assert stored.outcome_keys["active_conversations"]["shape"] == "table.v1"
    assert stored.outcome_keys["active_conversations"]["columns"] == TABLE_COLUMNS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card", "expected_code"),
    [
        pytest.param(
            {
                "id": "wrong-shape",
                "type": "table",
                "title": "Wrong shape",
                "query": {"key": "conversation_count", "stream_name": "telemetry"},
            },
            "metric_card_table_key_invalid",
            id="non-table-key",
        ),
        pytest.param(
            {
                "id": "bad-stream",
                "type": "table",
                "title": "Bad stream",
                "query": {"key": "active_conversations", "stream_name": "security"},
            },
            "metric_card_stream_unknown",
            id="unknown-stream",
        ),
        pytest.param(
            {
                "id": "missing-headline",
                "type": "table",
                "title": "Missing headline",
                "query": {
                    "key": "active_conversations",
                    "stream_name": "telemetry",
                    "headline_key": "missing",
                },
            },
            "metric_card_headline_key_unknown",
            id="unknown-headline",
        ),
        pytest.param(
            {
                "id": "bad-headline",
                "type": "table",
                "title": "Bad headline",
                "query": {
                    "key": "active_conversations",
                    "stream_name": "telemetry",
                    "headline_key": "active_conversations",
                },
            },
            "metric_card_headline_key_invalid",
            id="non-numeric-headline",
        ),
        pytest.param(
            {
                "id": "bad-view",
                "type": "table",
                "title": "Bad view",
                "query": {"key": "active_conversations", "stream_name": "telemetry"},
                "default_view": {"max_rows": 21},
            },
            "factory_manifest_invalid",
            id="invalid-view",
        ),
        pytest.param(
            {
                "id": "with-operation",
                "type": "table",
                "title": "With operation",
                "query": {
                    "key": "active_conversations",
                    "stream_name": "telemetry",
                    "operation": "last",
                },
            },
            "factory_manifest_invalid",
            id="table-with-operation",
        ),
        pytest.param(
            {
                "id": "table-chart",
                "type": "table",
                "title": "Table chart",
                "query": {"key": "active_conversations", "stream_name": "telemetry"},
                "default_view": {"chart": "sparkline"},
            },
            "metric_card_view_unsupported",
            id="table-with-chart",
        ),
        pytest.param(
            {
                "id": "metric-rows",
                "type": "metric",
                "title": "Metric rows",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "default_view": {"max_rows": 5},
            },
            "metric_card_view_unsupported",
            id="metric-with-max-rows",
        ),
        pytest.param(
            {
                "id": "no-buckets-headline",
                "type": "metric",
                "title": "No buckets headline",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "default_view": {"headline": "last_full_bucket"},
            },
            "metric_card_view_unsupported",
            id="last-full-bucket-without-group-by",
        ),
        pytest.param(
            {
                "id": "no-buckets-bars",
                "type": "metric",
                "title": "No buckets bars",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "default_view": {"chart": "bars", "group_by": "none"},
            },
            "metric_card_view_unsupported",
            id="bars-without-group-by",
        ),
        pytest.param(
            {
                "id": "table-footnote",
                "type": "table",
                "title": "Table footnote",
                "query": {"key": "active_conversations", "stream_name": "telemetry"},
                "display": {"footnote": "median"},
            },
            "metric_card_display_unsupported",
            id="table-with-footnote",
        ),
        pytest.param(
            {
                "id": "table-link",
                "type": "table",
                "title": "Table link",
                "query": {"key": "active_conversations", "stream_name": "telemetry"},
                "link": {"url": "/conversations"},
            },
            "factory_manifest_invalid",
            id="table-with-link",
        ),
        pytest.param(
            {
                "id": "bad-size",
                "type": "metric",
                "title": "Bad size",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "sizes": ["small", "medium"],
            },
            "factory_manifest_invalid",
            id="unknown-size",
        ),
        pytest.param(
            {
                "id": "default-size-outside-sizes",
                "type": "metric",
                "title": "Default size outside sizes",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "sizes": ["small", "tall"],
                "default_view": {"size": "large"},
            },
            "factory_manifest_invalid",
            id="default-size-not-in-sizes",
        ),
        pytest.param(
            {
                "id": "javascript-link",
                "type": "metric",
                "title": "Javascript link",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "link": {"url": "javascript:alert(1)"},
            },
            "factory_manifest_invalid",
            id="unsafe-link",
        ),
        pytest.param(
            {
                "id": "link-with-extra",
                "type": "metric",
                "title": "Link with extra",
                "query": {
                    "key": "conversation_count",
                    "stream_name": "telemetry",
                    "operation": "sum",
                },
                "link": {"url": "/x", "target": "_blank"},
            },
            "factory_manifest_invalid",
            id="link-extra-field",
        ),
    ],
)
async def test_preflight_factory_spec_rejects_invalid_table_metric_cards(
    tmp_path, card, expected_code
):
    repo = tmp_path / "table-metrics-preflight"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "telemetry",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "telemetry",
            "keys": {
                "active_conversations": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                },
                "conversation_count": {"type": "number"},
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "telemetry",
                    "plugin": {"repo_path": "telemetry"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {"cards": [card]},
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert response.errors[0].code == expected_code


@pytest.mark.asyncio
async def test_preflight_factory_spec_omits_unset_metric_card_fields(tmp_path):
    repo = tmp_path / "table-metrics-echo"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "telemetry",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "telemetry",
            "keys": {
                "active_conversations": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                },
                "conversation_count": {"type": "number"},
            },
        },
    )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "telemetry",
                    "plugin": {"repo_path": "telemetry"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "conversations",
                        "type": "metric",
                        "title": "Conversations",
                        "query": {"key": "conversation_count", "operation": "sum"},
                        "default_view": {"size": "small"},
                    },
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": {"key": "active_conversations"},
                        "default_view": {"max_rows": 5},
                    },
                ]
            },
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is True
    cards = response.model_dump(mode="json")["factory"]["manifest"]["metrics"]["cards"]
    assert cards == [
        {
            "id": "conversations",
            "type": "metric",
            "title": "Conversations",
            "query": {"key": "conversation_count", "operation": "sum"},
            "default_view": {"size": "small"},
        },
        {
            "id": "active-conversations",
            "type": "table",
            "title": "Active conversations",
            "query": {"key": "active_conversations"},
            "default_view": {"max_rows": 5},
        },
    ]


@pytest.mark.asyncio
async def test_preflight_factory_spec_requires_stream_for_ambiguous_table_key(tmp_path):
    repo = tmp_path / "table-metrics-ambiguous"
    repo.mkdir()
    table_key = {"type": "json", "shape": "table.v1", "columns": TABLE_COLUMNS}
    for plugin, stream in (("first", "first-stream"), ("second", "second-stream")):
        _write_automation_plugin(
            repo,
            plugin,
            runtime=_install_runtime(),
            config_schema={"type": "object", "additionalProperties": False},
            outcomes={
                "stream_name": stream,
                "keys": {"active_conversations": table_key},
            },
        )
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": plugin,
                    "plugin": {"repo_path": plugin},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
                for plugin in ("first", "second")
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": {"key": "active_conversations"},
                    }
                ]
            },
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert [error.code for error in response.errors] == ["metric_card_stream_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_name", [None, "tracker"], ids=["no-stream", "stream"])
async def test_preflight_factory_spec_accepts_one_plugin_written_twice_to_a_table_key(
    tmp_path, stream_name
):
    """Pins today's rule, which is still open in OpenHands/OpenHands#20068.

    The stream name comes from the plugin, so one plugin installed twice writes
    one stream from two automations. Preflight counts streams, not automations,
    and accepts the card; the card then shows the newest snapshot of either.
    """
    repo = tmp_path / "table-metrics-same-plugin"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "tracker",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "tracker",
            "keys": {
                "active_conversations": {
                    "type": "json",
                    "shape": "table.v1",
                    "columns": TABLE_COLUMNS,
                }
            },
        },
    )
    query = {"key": "active_conversations"}
    if stream_name is not None:
        query["stream_name"] = stream_name
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": member,
                    "plugin": {"repo_path": "tracker"},
                    "trigger": {"type": "cron", "schedule": f"{index} 9 * * *"},
                }
                for index, member in enumerate(("repo-a", "repo-b"))
            ],
            "metrics": {
                "cards": [
                    {
                        "id": "active-conversations",
                        "type": "table",
                        "title": "Active conversations",
                        "query": query,
                    }
                ]
            },
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.errors == []
    assert response.valid is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metrics",
    [None, {"cards": []}],
    ids=["without-metrics", "with-empty-cards"],
)
async def test_preflight_factory_spec_rejects_conflicting_outcome_keys_without_cards(
    tmp_path, metrics
):
    repo = tmp_path / "outcome-conflict-preflight"
    repo.mkdir()
    for member, definition in (
        ("first", {"type": "number"}),
        ("second", {"type": "string"}),
    ):
        _write_automation_plugin(
            repo,
            member,
            runtime=_install_runtime(),
            config_schema={"type": "object", "additionalProperties": False},
            outcomes={
                "stream_name": f"{member}-stream",
                "keys": {"shared_key": definition},
            },
        )
    factory_definition = {
        "schema_version": "openhands.factory.plugin.v1",
        "inputs_schema": {"type": "object"},
        "automations": [
            {
                "id": member,
                "plugin": {"repo_path": member},
                "trigger": {"type": "cron", "schedule": f"{index} 9 * * *"},
            }
            for index, member in enumerate(("first", "second"))
        ],
    }
    if metrics is not None:
        factory_definition["metrics"] = metrics
    factory = _write_factory_plugin(repo, factory_definition)

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    assert response.valid is False
    assert [error.code for error in response.errors] == ["metric_outcome_key_conflict"]
    error = response.errors[0]
    details = " ".join((error.location, error.message, error.hint or ""))
    assert "shared_key" in details
    assert (
        "factory.automations.first.plugin.automation.outcomes.keys.shared_key"
        in details
    )
    assert (
        "factory.automations.second.plugin.automation.outcomes.keys.shared_key"
        in details
    )


@pytest.mark.asyncio
async def test_generic_delete_rejects_factory_spec_automation(
    async_client, async_session, tmp_path, monkeypatch
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    automation = payload["automations"][0]

    response = await async_client.delete(f"{BASE}/{automation['id']}")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _factory_spec_conflict_detail()
    row = await async_session.get(Automation, uuid.UUID(automation["id"]))
    assert row is not None
    assert row.deleted_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch_body",
    [
        {"name": "Renamed member"},
        {"description": "changed"},
        {"tags": ["changed"]},
        {"enabled": False},
        {"factory_id": None},
        {"plugin": {"source": "changed", "repo_path": "member-0", "ref": "main"}},
        {"config": {"repository": "Other/repo"}},
        {"trigger": {"type": "cron", "schedule": "5 9 * * *"}},
        {"entrypoint": "python changed.py"},
        {"setup_script_path": "scripts/setup.sh"},
        {"model": "other-model"},
        {"agent_profile_id": str(uuid.UUID("00000000-0000-4000-8000-000000000123"))},
        {"tarball_path": "https://example.com/other.tar.gz"},
        {"prompt": "changed prompt"},
    ],
)
async def test_generic_patch_rejects_any_factory_spec_automation_field(
    async_client, tmp_path, monkeypatch, patch_body
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    automation = payload["automations"][0]

    response = await async_client.patch(f"{BASE}/{automation['id']}", json=patch_body)

    assert response.status_code == 409, (patch_body, response.text)
    assert response.json()["detail"] == _factory_spec_conflict_detail()


@pytest.mark.asyncio
async def test_generic_patch_rejects_factory_spec_automation_move(
    async_client, tmp_path, monkeypatch
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    other_factory = await async_client.post(
        f"{BASE}/factories", json={"name": "Other factory"}
    )
    assert other_factory.status_code == 201, other_factory.text
    automation = payload["automations"][0]

    response = await async_client.patch(
        f"{BASE}/{automation['id']}",
        json={"factory_id": other_factory.json()["id"]},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _factory_spec_conflict_detail()


@pytest.mark.asyncio
async def test_spec_automation_creator_without_manage_gets_conflict_for_protected_edit(
    readonly_client, async_session
):
    identifier = "openhands-pr-review-factory"
    factory = Factory(
        org_id=uuid.UUID("87654321-4321-8765-4321-876543218765"),
        name="Spec factory",
        spec_identifier=identifier,
        spec_metadata={"kind": "factory_spec", "identifier": identifier},
    )
    async_session.add(factory)
    await async_session.flush()
    automation = Automation(
        user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        created_by_user_id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        org_id=uuid.UUID("87654321-4321-8765-4321-876543218765"),
        name="Member",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path="plugin-spec://runtime",
        entrypoint="python main.py",
        factory_id=factory.id,
        factory_spec_automation_key="member-0",
        factory_spec_metadata={"identifier": identifier, "trigger": {}},
    )
    async_session.add(automation)
    await async_session.commit()

    response = await readonly_client.patch(
        f"{BASE}/{automation.id}", json={"factory_id": None}
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _factory_spec_conflict_detail()


@pytest.mark.asyncio
async def test_generic_patch_rejects_noop_factory_spec_automation_edits(
    async_client, tmp_path, monkeypatch
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    automation = payload["automations"][0]

    response = await async_client.patch(
        f"{BASE}/{automation['id']}",
        json={
            "factory_id": automation["factory_id"],
            "trigger": automation["trigger"],
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _factory_spec_conflict_detail()


@pytest.mark.asyncio
async def test_generic_patch_still_allows_non_spec_managed_detach_and_runtime_edit(
    async_client,
):
    factory = await async_client.post(f"{BASE}/factories", json={"name": "Plain"})
    assert factory.status_code == 201, factory.text
    automation = await async_client.post(
        BASE,
        json={
            "name": "Plain automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            "tarball_path": "https://example.com/automation.tar.gz",
            "entrypoint": "python main.py",
            "factory_id": factory.json()["id"],
        },
    )
    assert automation.status_code == 201, automation.text

    response = await async_client.patch(
        f"{BASE}/{automation.json()['id']}",
        json={"factory_id": None, "entrypoint": "python changed.py"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["factory_id"] is None
    assert response.json()["entrypoint"] == "python changed.py"


@pytest.mark.asyncio
async def test_generic_factory_delete_rejects_spec_managed_factory(
    async_client, async_session, tmp_path, monkeypatch
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    automation_id = uuid.UUID(payload["automations"][0]["id"])
    automation = await async_session.get(Automation, automation_id)
    assert automation is not None
    automation.deleted_at = utcnow()
    await async_session.commit()

    response = await async_client.delete(f"{BASE}/factories/{payload['factory']['id']}")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _factory_spec_factory_conflict_detail()
    await async_session.refresh(automation)
    assert automation.factory_id == uuid.UUID(payload["factory"]["id"])


@pytest.mark.asyncio
async def test_generic_factory_operations_reject_spec_managed_factory(
    async_client, tmp_path, monkeypatch
):
    payload, _body = await _install_single_repo_factory(
        async_client, tmp_path, monkeypatch, automations=1
    )
    factory_id = payload["factory"]["id"]

    responses = [
        await async_client.patch(
            f"{BASE}/factories/{factory_id}", json={"name": "Renamed factory"}
        ),
        await async_client.put(
            f"{BASE}/factories/{factory_id}/outcome-keys/prs",
            json={"type": "number"},
        ),
        await async_client.delete(f"{BASE}/factories/{factory_id}/outcome-keys/prs"),
        await async_client.delete(f"{BASE}/factories/{factory_id}"),
    ]

    for response in responses:
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == _factory_spec_factory_conflict_detail()


@pytest.mark.asyncio
async def test_install_factory_spec_failed_preflight_leaves_no_partial_rows(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path)
    body["inputs"] = {}

    response = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["errors"][0]["code"] == "factory_inputs_invalid"
    assert await _count(async_session, Factory) == 0
    assert await _count(async_session, Automation) == 0


@pytest.mark.asyncio
async def test_install_factory_spec_retry_same_identifier_is_idempotent(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path)

    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    second = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert first.status_code == 201, first.text
    assert second.status_code == 200, second.text
    assert first.json()["factory"]["id"] == second.json()["factory"]["id"]
    assert [a["id"] for a in first.json()["automations"]] == [
        a["id"] for a in second.json()["automations"]
    ]
    assert await _count(async_session, Factory) == 1
    assert await _count(async_session, Automation) == 2


@pytest.mark.asyncio
async def test_install_factory_spec_same_identifier_changed_commit_conflicts(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path)
    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    assert first.status_code == 201, first.text
    factory = await async_session.scalar(select(Factory))
    assert factory is not None
    metadata = dict(factory.spec_metadata or {})
    metadata["factory_plugin"] = {
        **metadata["factory_plugin"],
        "resolved_ref": "a" * 40,
    }
    factory.spec_metadata = metadata
    await async_session.commit()

    response = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert response.status_code == 409, response.text
    assert "update flow" in response.json()["detail"]
    assert await _count(async_session, Factory) == 1
    assert await _count(async_session, Automation) == 2


@pytest.mark.asyncio
async def test_install_factory_spec_same_identifier_other_factory_conflicts(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    manifest = {
        "schema_version": "openhands.factory.plugin.v1",
        "automations": [
            {"id": "m", "plugin": {"repo_path": "m"}, "trigger": CRON_TRIGGER}
        ],
    }
    # Two factories of one repository share its commit.
    make_bare_repo(
        tmp_path,
        "repo",
        {
            "review/.plugin/plugin.json": json.dumps(
                {"name": "review", "version": "0.1.0", "factory": manifest}
            ),
            "triage/.plugin/plugin.json": json.dumps(
                {"name": "triage", "version": "0.1.0", "factory": manifest}
            ),
            "m/.plugin/plugin.json": _factory_automation_plugin_json(),
            "m/main.py": "",
        },
    )
    body = {
        "name": "Factory",
        "identifier": "factory",
        "plugin": {
            "source": (tmp_path / "repo.git").as_uri(),
            "repo_path": "review",
        },
    }
    other = {**body, "plugin": {**body["plugin"], "repo_path": "triage"}}

    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    second = await async_client.post(FACTORY_SPEC, json=other, headers=AUTH_HEADERS)

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text
    assert await _count(async_session, Factory) == 1


@pytest.mark.asyncio
async def test_install_factory_spec_edited_local_folder_conflicts(
    async_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, factory, body = _single_repo_factory(tmp_path)
    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    plugin_json = factory / ".plugin" / "plugin.json"
    plugin = json.loads(plugin_json.read_text())
    plugin["factory"]["automations"].pop()
    plugin_json.write_text(json.dumps(plugin))

    second = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text


@pytest.mark.asyncio
async def test_install_factory_spec_edited_local_description_conflicts(
    async_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, factory, body = _single_repo_factory(tmp_path, factory_md="old\n")
    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    (factory / "FACTORY.md").write_text("new\n")

    second = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text


@pytest.mark.asyncio
async def test_install_factory_spec_retry_returns_outcome_keys(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path, automations=1)
    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    url = f"{BASE}/factories/{first.json()['factory']['id']}"
    factory = await async_session.get(Factory, uuid.UUID(first.json()["factory"]["id"]))
    assert factory is not None
    factory.outcome_keys = {"prs": {"type": "number"}}
    await async_session.commit()

    retry = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)

    stored = (await async_client.get(url, headers=AUTH_HEADERS)).json()
    assert retry.status_code == 200, retry.text
    assert retry.json()["factory"] == stored
    assert "prs" in stored["outcome_keys"]


@pytest.mark.asyncio
async def test_install_factory_spec_telemetry_runs_after_commit_and_flags_first(
    async_client, async_session_factory, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path)
    visible_counts: list[int] = []

    async def capture_after_commit(*args, **kwargs):
        async with async_session_factory() as session:
            visible_counts.append(
                await session.scalar(select(func.count()).select_from(Automation)) or 0
            )

    with patch(
        "openhands.automation.router.capture_automation_event",
        new_callable=AsyncMock,
        side_effect=capture_after_commit,
    ) as capture:
        response = await async_client.post(
            FACTORY_SPEC, json=body, headers=AUTH_HEADERS
        )

    assert response.status_code == 201, response.text
    assert visible_counts == [2, 2]
    properties = [call.kwargs["properties"] for call in capture.call_args_list]
    assert [item["automation_name"] for item in properties] == [
        "member-0",
        "member-1",
    ]
    assert [item["is_first_automation_in_org"] for item in properties] == [
        True,
        False,
    ]


@pytest.mark.asyncio
async def test_install_factory_spec_blank_fields_name_the_field(async_client):
    response = await async_client.post(
        FACTORY_SPEC,
        json={"name": " ", "identifier": " ", "plugin": {"source": "x"}},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    messages = {tuple(error["loc"]): error["msg"] for error in errors}
    assert messages[("body", "name")] == "Value error, name must not be blank"
    assert (
        messages[("body", "identifier")] == "Value error, identifier must not be blank"
    )


@pytest.mark.asyncio
async def test_install_factory_spec_stores_the_commits_preflight_resolved(
    async_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    tool_sha = make_bare_repo(
        tmp_path,
        "tool",
        {".plugin/plugin.json": json.dumps({"name": "tool", "version": "0.1.0"})},
    )
    tool = {"source": (tmp_path / "tool.git").as_uri(), "ref": "main"}
    manifest = {
        "schema_version": "openhands.factory.plugin.v1",
        "automations": [
            {"id": "m", "plugin": {"repo_path": "m"}, "trigger": CRON_TRIGGER}
        ],
    }
    make_bare_repo(
        tmp_path,
        "repo",
        {
            "factory/.plugin/plugin.json": json.dumps(
                {"name": "factory", "version": "0.1.0", "factory": manifest}
            ),
            "m/.plugin/plugin.json": _factory_automation_plugin_json(
                {"plugins": [tool]}
            ),
            "m/main.py": "",
        },
    )

    async def preflight_then_sources_go_away(*args, **kwargs):
        result = await preflight_factory_spec(*args, **kwargs)
        for name in ("tool", "repo"):
            shutil.rmtree(tmp_path / f"{name}.git")
        return result

    monkeypatch.setattr(
        "openhands.automation.router.preflight_factory_spec",
        preflight_then_sources_go_away,
    )

    response = await async_client.post(
        FACTORY_SPEC,
        json={
            "name": "Factory",
            "identifier": "factory",
            "plugin": {
                "source": (tmp_path / "repo.git").as_uri(),
                "repo_path": "factory",
            },
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 201, response.text
    (automation,) = response.json()["automations"]
    (required,) = automation["plugin_spec"]["required_plugins"]
    assert required["ref"] == tool_sha


@pytest.mark.asyncio
async def test_install_factory_spec_different_identifier_creates_separate_factory(
    async_client, async_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path, automations=1)
    other = {**body, "identifier": "openhands-pr-review-factory-copy"}

    first = await async_client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS)
    second = await async_client.post(FACTORY_SPEC, json=other, headers=AUTH_HEADERS)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["factory"]["id"] != second.json()["factory"]["id"]
    assert await _count(async_session, Factory) == 2
    assert await _count(async_session, Automation) == 2


@pytest.mark.asyncio
async def test_concurrent_factory_spec_installs_create_one_factory(
    mock_authenticated_user, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "openhands.automation.router._allow_local_plugin_sources", lambda: True
    )
    _repo, _factory, body = _single_repo_factory(tmp_path, automations=1)
    previous_sqlite_mode = using_sqlite()
    set_sqlite_mode(True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db")
    app.state.engine = engine
    app.state.session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    app.state.http_client = create_http_client()
    app.dependency_overrides[authenticate_request] = lambda: mock_authenticated_user
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            first, second = await asyncio.gather(
                client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS),
                client.post(FACTORY_SPEC, json=body, headers=AUTH_HEADERS),
            )
        assert sorted([first.status_code, second.status_code]) == [200, 201], (
            first.text,
            second.text,
        )
        async with app.state.session_factory() as session:
            assert await _count(session, Factory) == 1
            assert await _count(session, Automation) == 1
    finally:
        await app.state.http_client.aclose()
        app.dependency_overrides.pop(authenticate_request, None)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        set_sqlite_mode(previous_sqlite_mode)


def test_ratio_operands_reported_the_same_way_are_aligned():
    from openhands.automation.factory.metrics import ratio_alignment_error
    from openhands.automation.schemas import OutcomeKeyDefinition

    daily = OutcomeKeyDefinition(type="number", reporting="periods", grain="day")
    events = OutcomeKeyDefinition(type="number")

    assert ratio_alignment_error(("a", daily), ("b", daily)) is None
    assert ratio_alignment_error(("a", events), ("b", events)) is None


RATE_QUERY = {"key": "merged_prs", "stream_name": "code", "operation": "sum"}
RATE_LEVEL_QUERY = {"key": "queue_depth", "stream_name": "code", "operation": "last"}
RATE_RATIO_QUERY = {
    "operation": "ratio",
    "numerator": {"key": "merged_prs", "stream_name": "code", "operation": "sum"},
    "denominator": {"key": "opened_prs", "stream_name": "code", "operation": "sum"},
}


@pytest.mark.parametrize(
    ("query", "view", "expected"),
    [
        pytest.param(RATE_QUERY, {"headline": "rate", "per": "day"}, None, id="rate"),
        pytest.param(
            RATE_QUERY,
            {"headline": "rate", "per": "week", "rate_of": "count", "window": "7d"},
            None,
            id="rate-of-count",
        ),
        pytest.param(RATE_QUERY, {"headline": "rate"}, "needs per", id="no-per"),
        pytest.param(
            RATE_QUERY,
            {"headline": "rate", "per": "day", "window": "all"},
            "over all",
            id="over-all",
        ),
        pytest.param(
            RATE_LEVEL_QUERY,
            {"headline": "rate", "per": "day"},
            "a level",
            id="level",
        ),
        pytest.param(
            RATE_QUERY, {"per": "day"}, "only to a rate", id="per-without-rate"
        ),
        pytest.param(
            RATE_QUERY, {"rate_of": "sum"}, "only to a rate", id="rate-of-alone"
        ),
        pytest.param(
            RATE_QUERY,
            {"headline": "rate", "per": "day", "rate_of": "avg"},
            "rate_of must be",
            id="rate-of-avg",
        ),
        pytest.param(
            RATE_RATIO_QUERY,
            {"headline": "rate", "per": "day"},
            "ratio card",
            id="ratio",
        ),
    ],
)
async def test_preflight_factory_spec_checks_a_rate_headline(
    tmp_path, query, view, expected
):
    repo = tmp_path / "rate-preflight"
    repo.mkdir()
    _write_automation_plugin(
        repo,
        "code",
        runtime=_install_runtime(),
        config_schema={"type": "object", "additionalProperties": False},
        outcomes={
            "stream_name": "code",
            "keys": {
                "merged_prs": {"type": "number"},
                "opened_prs": {"type": "number"},
                "queue_depth": {"type": "number", "kind": "level"},
            },
        },
    )
    card = {
        "id": "rate-card",
        "type": "metric",
        "title": "Rate",
        "query": query,
        "default_view": view,
    }
    if query is RATE_RATIO_QUERY:
        card["display"] = {"format": "percent"}
    factory = _write_factory_plugin(
        repo,
        {
            "schema_version": "openhands.factory.plugin.v1",
            "inputs_schema": {"type": "object"},
            "automations": [
                {
                    "id": "code",
                    "plugin": {"repo_path": "code"},
                    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                }
            ],
            "metrics": {"cards": [card]},
        },
    )

    response = await preflight_factory_spec(
        _preflight_request(
            {"source": str(repo), "repo_path": factory.relative_to(repo).as_posix()}
        ),
        allow_local_sources=True,
    )

    if expected is None:
        assert response.valid is True, response.errors
        return
    assert response.valid is False
    assert [error.code for error in response.errors] == ["metric_card_view_unsupported"]
    assert expected in response.errors[0].message
