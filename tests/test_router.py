"""Tests for API router endpoints."""

import contextlib
import io
import json
import re
import tarfile
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote_to_bytes

import httpx
import pytest
from sqlalchemy import delete, func, select

from openhands.automation.models import (
    Automation,
    AutomationChangeEvent,
    AutomationDisableEvent,
    AutomationGitSyncState,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
    AutomationState,
    AutomationVisibility,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.preset_router import (
    _build_storage_path,
    _generate_plugin_tarball,
    _generate_tarball,
)
from openhands.automation.storage import ObjectNotFoundError
from openhands.automation.utils import utcnow
from openhands.automation.utils.change_events import AuditActor, set_audit_actor
from openhands.automation.utils.tarball_validation import (
    build_internal_url,
    parse_internal_upload_id,
)
from openhands.sdk.plugin import PluginSource
from openhands.workspace import RepoSource


# Test UUIDs matching mock_authenticated_user fixture
TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
OTHER_USER_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
OTHER_ORG_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

# An automation an agent profile can be selected for: only the raw create
# endpoint accepts one.
PROFILE_AUTOMATION = {
    "name": "Independent reviewer",
    "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
    "tarball_path": "s3://bucket/reviewer.tar.gz",
    "entrypoint": "python3 main.py",
}


@pytest.fixture
def local_mode(monkeypatch):
    """Force local mode for tests asserting on a browser-supplied distinct id.

    Cloud must derive telemetry identity from auth, so
    `telemetry._trusted_telemetry_context()` discards the header outside local
    mode and the assertion only holds inside it. The config is cached, so it
    has to be cleared on the way in and on the way out; without this the tests
    happen to pass only when an earlier test file leaves a local-mode config in
    the cache, and fail whenever they run first.
    """
    from openhands.automation.config import clear_config_cache

    monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "http://localhost:3000")
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture
def preset_store(monkeypatch):
    """Stateful in-memory file store wired into the preset tarball helpers.

    The PATCH handler resolves the file store lazily via
    ``preset_router.get_file_store`` only when regenerating a preset tarball, so
    tests patch that name rather than overriding a FastAPI dependency.
    """
    from collections.abc import AsyncIterator

    from openhands.automation import preset_router

    store = MagicMock()
    store._storage = {}

    async def _write_stream(
        path: str,
        stream: AsyncIterator[bytes],
        max_size: int | None = None,
        content_type: str = "application/octet-stream",
    ) -> int:
        content = b""
        async for chunk in stream:
            content += chunk
        store._storage[path] = content
        return len(content)

    store.write_stream = AsyncMock(side_effect=_write_stream)
    store.read = MagicMock(side_effect=lambda path: store._storage[path])
    store.delete = MagicMock(side_effect=lambda path: store._storage.pop(path, None))
    monkeypatch.setattr(preset_router, "get_file_store", lambda: store)
    return store


async def _seed_prompt_preset_automation(
    async_session, store, prompt, *, tarball=None, preset_metadata=None
):
    """Insert a prompt-preset automation whose internal tarball bakes ``prompt``."""
    upload_id = uuid.uuid4()
    storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, upload_id)
    store._storage[storage_path] = tarball or _generate_tarball(prompt)

    async_session.add(
        TarballUpload(
            id=upload_id,
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="seed-upload",
            status=UploadStatus.COMPLETED,
            storage_path=storage_path,
        )
    )
    automation = Automation(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        name="Preset Automation",
        prompt=prompt,
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path=build_internal_url(upload_id),
        setup_script_path="setup.sh",
        entrypoint=".venv/bin/python main.py",
        preset_metadata=preset_metadata,
    )
    async_session.add(automation)
    await async_session.commit()
    return automation


async def _seed_upload(async_session, *, user_id, org_id):
    """Insert a COMPLETED internal upload owned by ``user_id`` in ``org_id``."""
    upload_id = uuid.uuid4()
    upload = TarballUpload(
        id=upload_id,
        user_id=user_id,
        org_id=org_id,
        name="seed-upload",
        status=UploadStatus.COMPLETED,
        storage_path=_build_storage_path(org_id, user_id, upload_id),
    )
    async_session.add(upload)
    await async_session.commit()
    return upload


async def _seed_s3_automation(async_session, *, tarball_path="s3://bucket/code.tar.gz"):
    """Insert an automation the test user created, with the given tarball_path."""
    automation = Automation(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        name="Custom Automation",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path=tarball_path,
        entrypoint="uv run script.py",
    )
    async_session.add(automation)
    await async_session.commit()
    return automation


def _tarball_files(store, tarball_path):
    """Read every file of an internal tarball the preset store holds."""
    upload_id = parse_internal_upload_id(tarball_path)
    assert upload_id is not None
    storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, upload_id)
    files = {}
    with tarfile.open(
        fileobj=io.BytesIO(store._storage[storage_path]), mode="r:gz"
    ) as tar:
        for member in tar.getmembers():
            extracted = tar.extractfile(member)
            if extracted is not None:
                files[member.name] = extracted.read()
    return files


@pytest.fixture
def _automation_for_permission_tests(async_session):
    """Create an automation owned by the test user for permission tests."""

    async def _create():
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Permission Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    return _create


class TestPermissionEnforcement:
    """Tests for permission enforcement on mutating endpoints.

    With the split permission model, write endpoints on a specific automation
    require either ``manage_automations`` (admins/owners) OR that the caller is
    the automation's creator.  The ``readonly_client`` fixture is a member with
    ``view_automations`` only, so it must be the *non-creator* to get a 403.
    """

    _OTHER_USER_ID = uuid.UUID("99999999-9999-9999-9999-999999999999")

    async def test_update_without_permission_returns_403(
        self, readonly_client, async_session
    ):
        """PATCH returns 403 when a non-creator member tries to update."""
        automation = Automation(
            user_id=self._OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Updated"},
        )

        assert response.status_code == 403
        assert "manage_automations" not in response.json()["detail"]

    async def test_delete_without_permission_returns_403(
        self, readonly_client, async_session
    ):
        """DELETE returns 403 when a non-creator member tries to delete."""
        automation = Automation(
            user_id=self._OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await readonly_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 403
        assert "manage_automations" not in response.json()["detail"]

    async def test_update_as_creator_succeeds(self, readonly_client, async_session):
        """A member who is the automation creator can update their own automation."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Updated by creator"},
        )

        assert response.status_code == 200
        assert response.json()["name"] == "Updated by creator"

    async def test_delete_as_creator_succeeds(self, readonly_client, async_session):
        """A member who is the automation creator can delete their own automation."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await readonly_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 204

    async def test_create_as_member_succeeds(self, readonly_client):
        """A member can create their own automation."""
        payload = {
            "name": "Member Automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "uv run script.py",
        }

        response = await readonly_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["user_id"] == str(TEST_USER_ID)

    async def _other_users_automation(
        self, async_session, *, enabled: bool = True
    ) -> Automation:
        """Persist an automation created by someone other than the caller."""
        automation = Automation(
            user_id=self._OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Teammate Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=enabled,
            state=AutomationState.ACTIVE if enabled else AutomationState.INACTIVE,
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    @pytest.fixture(params=["owner", "admin"])
    def manager_client(self, request, async_client, mock_authenticated_user):
        """``async_client`` acting as an org owner, then as an org admin."""
        mock_authenticated_user.role = request.param
        return async_client

    async def test_manager_can_edit_other_users_automation(
        self, manager_client, async_session
    ):
        """An admin or owner edits a teammate's automation; it still runs as
        the teammate, and the change is attributed to the editor."""
        automation = await self._other_users_automation(async_session)

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={
                "name": "Renamed by admin",
                "trigger": {"type": "cron", "schedule": "0 10 * * *"},
                "entrypoint": "uv run other.py",
                "timeout": 120,
            },
        )

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["name"] == "Renamed by admin"
        assert data["trigger"]["schedule"] == "0 10 * * *"
        assert data["entrypoint"] == "uv run other.py"
        assert data["user_id"] == str(self._OTHER_USER_ID)
        assert data["run_as_kind"] == "user"
        await async_session.refresh(automation)
        assert automation.user_id == self._OTHER_USER_ID
        assert automation.created_by_user_id == self._OTHER_USER_ID

        changes = await manager_client.get(
            f"/api/automation/v1/{automation.id}/changes"
        )
        latest = changes.json()["changes"][0]
        assert latest["actor_user_id"] == str(TEST_USER_ID)
        assert latest["actor_kind"] == "user"
        assert "name" in latest["changed_fields"]

    async def test_manager_can_edit_other_users_preset_prompt(
        self, manager_client, async_session, preset_store
    ):
        """The prompt edit rebuilds the tarball under the run-as identity."""
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, prompt="Original prompt"
        )
        automation.user_id = self._OTHER_USER_ID
        await async_session.commit()

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Edited by admin"},
        )

        assert response.status_code == 200, response.text
        assert response.json()["prompt"] == "Edited by admin"
        assert response.json()["user_id"] == str(self._OTHER_USER_ID)
        upload = await async_session.get(
            TarballUpload, parse_internal_upload_id(response.json()["tarball_path"])
        )
        assert upload is not None
        assert upload.user_id == self._OTHER_USER_ID

    async def test_manager_resending_creators_model_keeps_it(
        self, manager_client, async_session, mock_authenticated_user
    ):
        """The editor's own model profiles do not decide the creator's."""
        automation = await self._other_users_automation(async_session)
        automation.model = "creators-profile"
        await async_session.commit()
        mock_authenticated_user.model_profile_names = ["admins-profile"]
        mock_authenticated_user.active_model_profile_name = "admins-profile"

        resent = await manager_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Renamed", "model": "creators-profile"},
        )
        assert resent.status_code == 200, resent.text
        assert resent.json()["model"] == "creators-profile"

        cleared = await manager_client.patch(
            f"/api/automation/v1/{automation.id}", json={"model": None}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["model"] is None

    async def test_manager_tarball_edit_hands_upload_to_the_creator(
        self, manager_client, async_session
    ):
        """The run-as identity owns the code it runs, so the editor cannot
        delete the upload from under the automation."""
        automation = await self._other_users_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 200, response.text
        assert response.json()["user_id"] == str(self._OTHER_USER_ID)
        await async_session.refresh(upload)
        assert upload.user_id == self._OTHER_USER_ID
        deleted = await manager_client.delete(f"/api/automation/v1/uploads/{upload.id}")
        assert deleted.status_code == 404

    async def test_manager_cannot_use_another_users_upload(
        self, manager_client, async_session
    ):
        """A new tarball_path is still checked against the caller."""
        automation = await self._other_users_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=self._OTHER_USER_ID, org_id=TEST_ORG_ID
        )

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 403, response.text

    @pytest.mark.parametrize("body", [{"enabled": False}, {"state": "INACTIVE"}])
    async def test_manager_can_turn_off_other_users_automation(
        self, manager_client, async_session, body
    ):
        automation = await self._other_users_automation(async_session, enabled=True)

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}", json=body
        )

        assert response.status_code == 200
        data = response.json()
        assert data["enabled"] is False
        assert data["state"] == "INACTIVE"

    @pytest.mark.parametrize("body", [{"enabled": True}, {"state": "ACTIVE"}])
    async def test_manager_can_turn_on_other_users_automation(
        self, manager_client, async_session, body
    ):
        automation = await self._other_users_automation(async_session, enabled=False)

        response = await manager_client.patch(
            f"/api/automation/v1/{automation.id}", json=body
        )

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["enabled"] is True
        assert data["state"] == "ACTIVE"
        assert data["user_id"] == str(self._OTHER_USER_ID)

    async def test_manager_can_delete_other_users_automation(
        self, manager_client, async_session
    ):
        automation = await self._other_users_automation(async_session)

        response = await manager_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 204

    @pytest.mark.parametrize(
        "body", [{"enabled": False}, {"enabled": True}, {"state": "ACTIVE"}]
    )
    async def test_member_cannot_toggle_other_users_automation(
        self, readonly_client, async_session, body
    ):
        automation = await self._other_users_automation(
            async_session, enabled=body.get("enabled") is False
        )

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json=body
        )

        assert response.status_code == 403

    async def test_member_can_turn_own_automation_back_on(
        self, readonly_client, async_session
    ):
        automation = await self._other_users_automation(async_session, enabled=False)
        automation.user_id = TEST_USER_ID
        await async_session.commit()

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"enabled": True}
        )

        assert response.status_code == 200
        assert response.json()["state"] == "ACTIVE"


class TestServiceOwnedAutomations:
    """Edit rule for automations owned by a service account (SA).

    ``readonly_client`` is a member with ``view_automations`` only;
    ``async_client`` holds ``manage_automations``. Both act as TEST_USER_ID.
    """

    _SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")

    async def _sa_automation(
        self, async_session, *, user_id=None, enabled: bool = True
    ) -> Automation:
        automation = Automation(
            user_id=user_id or self._SA_ID,
            run_as_kind=AutomationRunAsKind.SERVICE,
            org_id=TEST_ORG_ID,
            name="SA Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=enabled,
            state=AutomationState.ACTIVE if enabled else AutomationState.INACTIVE,
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    async def test_response_has_run_as_kind(self, async_client, async_session):
        sa_owned = await self._sa_automation(async_session)

        response = await async_client.get(f"/api/automation/v1/{sa_owned.id}")

        assert response.json()["run_as_kind"] == "service"

    async def test_patch_tarball_path_reassigns_upload_to_the_sa(
        self, async_client, async_session
    ):
        sa_owned = await self._sa_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.patch(
            f"/api/automation/v1/{sa_owned.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 200
        await async_session.refresh(upload)
        assert upload.user_id == self._SA_ID

    async def test_patch_tarball_path_to_an_upload_another_automation_uses_returns_409(
        self, async_client, async_session
    ):
        sa_owned = await self._sa_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        await _seed_s3_automation(
            async_session, tarball_path=build_internal_url(upload.id)
        )

        response = await async_client.patch(
            f"/api/automation/v1/{sa_owned.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 409
        await async_session.refresh(upload)
        assert upload.user_id == TEST_USER_ID

    async def test_patch_tarball_path_of_a_run_as_user_automation_keeps_the_upload_user(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 200
        await async_session.refresh(upload)
        assert upload.user_id == TEST_USER_ID

    async def test_human_caller_defaults_to_user_run_as_kind(
        self, async_client, local_mode
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Mine",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                "tarball_path": "s3://bucket/code.tar.gz",
                "entrypoint": "uv run script.py",
            },
        )

        assert response.status_code == 201
        assert response.json()["run_as_kind"] == "user"

    async def test_manager_can_edit_run_as_service(self, async_client, async_session):
        automation = await self._sa_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"name": "Renamed"}
        )

        assert response.status_code == 200
        assert response.json()["name"] == "Renamed"

    async def test_manager_can_enable_run_as_service(self, async_client, async_session):
        automation = await self._sa_automation(async_session, enabled=False)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"enabled": True}
        )

        assert response.status_code == 200
        assert response.json()["state"] == "ACTIVE"

    async def test_member_cannot_edit_run_as_service(
        self, readonly_client, async_session
    ):
        automation = await self._sa_automation(async_session)

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"name": "Renamed"}
        )

        assert response.status_code == 403

    async def test_creator_demoted_to_member_cannot_edit_run_as_service(
        self, readonly_client, async_session
    ):
        """Creating it gives no edit right: the role decides. A member could
        otherwise change code that runs with the service account's secrets."""
        automation = await self._sa_automation(async_session)
        automation.created_by_user_id = TEST_USER_ID  # the readonly caller
        await async_session.commit()

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"name": "Renamed"}
        )

        assert response.status_code == 403

    async def test_service_principal_cannot_edit_own_automation(
        self, readonly_client, async_session
    ):
        """The SA's own run key must not edit the automation it runs."""
        automation = await self._sa_automation(async_session, user_id=TEST_USER_ID)

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"name": "Renamed"}
        )

        assert response.status_code == 403

    async def test_service_principal_cannot_delete_own_automation(
        self, readonly_client, async_session
    ):
        automation = await self._sa_automation(async_session, user_id=TEST_USER_ID)

        response = await readonly_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 403

    async def test_service_principal_cannot_dispatch_own_automation(
        self, readonly_client, async_session
    ):
        automation = await self._sa_automation(async_session, user_id=TEST_USER_ID)

        response = await readonly_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )

        assert response.status_code == 403

    async def test_patch_run_as_kind_returns_422(self, async_client, async_session):
        automation = await self._sa_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"run_as_kind": "user"}
        )

        assert response.status_code == 422

    async def test_patch_private_visibility_returns_422(
        self, async_client, async_session
    ):
        automation = await self._sa_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"visibility": "private"}
        )

        assert response.status_code == 422
        await async_session.refresh(automation)
        assert automation.visibility == AutomationVisibility.ORGANIZATION


@pytest.mark.usefixtures("local_file_store")
class TestAutomationVisibility:
    """Who can see a private automation: the person it runs as, and managers.

    ``readonly_client`` is a member with ``view_automations`` only;
    ``async_client`` holds ``manage_automations``. Both act as TEST_USER_ID, so
    a teammate's automation runs as ``_TEAMMATE_ID``.
    """

    _TEAMMATE_ID = uuid.UUID("99999999-9999-9999-9999-999999999999")
    _SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")

    def _body(self, **extra) -> dict:
        return {
            "name": "Daily digest",
            "trigger": {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "uv run script.py",
            **extra,
        }

    async def _automation(
        self, async_session, user_id, visibility=AutomationVisibility.PRIVATE
    ) -> Automation:
        automation = Automation(
            user_id=user_id,
            org_id=TEST_ORG_ID,
            name=f"{visibility.value} automation",
            visibility=visibility,
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    @pytest.mark.parametrize(
        ("requested", "stored"),
        [({}, "organization"), ({"visibility": "private"}, "private")],
        ids=["default", "private"],
    )
    async def test_create_stores_the_requested_visibility(
        self, readonly_client, requested, stored
    ):
        response = await readonly_client.post(
            "/api/automation/v1", json=self._body(**requested)
        )

        assert response.status_code == 201
        assert response.json()["visibility"] == stored

    async def test_create_private_for_a_service_account_returns_422(
        self, async_client, async_session
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(visibility="private", run_as_user_id=str(self._SA_ID)),
        )

        assert response.status_code == 422
        assert await async_session.scalar(select(func.count(Automation.id))) == 0

    async def test_list_leaves_out_a_teammates_private_automation(
        self, readonly_client, async_session
    ):
        await self._automation(async_session, self._TEAMMATE_ID)
        shared = await self._automation(
            async_session, self._TEAMMATE_ID, AutomationVisibility.ORGANIZATION
        )

        response = await readonly_client.get("/api/automation/v1")

        assert response.json()["total"] == 1
        assert [a["id"] for a in response.json()["automations"]] == [str(shared.id)]

    @pytest.mark.parametrize(
        ("method", "suffix", "body"),
        [
            ("GET", "", None),
            ("PATCH", "", {"name": "Renamed"}),
            ("DELETE", "", None),
            ("POST", "/dispatch", None),
            ("POST", "/run-as", {"to": "self"}),
            ("GET", "/runs", None),
            ("GET", "/changes", None),
            ("GET", "/tarball", None),
        ],
    )
    async def test_a_teammates_private_automation_is_not_found(
        self, readonly_client, async_session, method, suffix, body
    ):
        private = await self._automation(async_session, self._TEAMMATE_ID)

        response = await readonly_client.request(
            method, f"/api/automation/v1/{private.id}{suffix}", json=body
        )

        assert response.status_code == 404
        await async_session.refresh(private)
        assert private.name == "private automation"
        assert private.deleted_at is None

    async def test_member_sees_their_own_private_automation(
        self, readonly_client, async_session
    ):
        private = await self._automation(async_session, TEST_USER_ID)

        response = await readonly_client.get(f"/api/automation/v1/{private.id}")

        assert response.status_code == 200
        assert response.json()["visibility"] == "private"

    async def test_manager_sees_a_teammates_private_automation(
        self, async_client, async_session
    ):
        private = await self._automation(async_session, self._TEAMMATE_ID)

        response = await async_client.get("/api/automation/v1")

        assert [a["id"] for a in response.json()["automations"]] == [str(private.id)]

    async def test_owner_can_make_their_automation_private(
        self, readonly_client, async_session
    ):
        automation = await self._automation(
            async_session, TEST_USER_ID, AutomationVisibility.ORGANIZATION
        )

        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"visibility": "private"}
        )

        assert response.status_code == 200
        assert response.json()["visibility"] == "private"


class TestAllHandsMode:
    """All Hands Mode on an automation: only one that runs as a service account
    can have it on, and it then keeps the sandbox of each run.

    ``async_client`` holds ``manage_automations`` and acts as TEST_USER_ID;
    ``enterprise_api`` answers the service account lookup a create makes.
    """

    _SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")

    def _body(self, **extra) -> dict:
        return {
            "name": "Nightly triage",
            "trigger": {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "uv run script.py",
            **extra,
        }

    async def _automation(
        self, async_session, run_as_kind=AutomationRunAsKind.SERVICE, **fields
    ) -> Automation:
        automation = Automation(
            user_id=(
                self._SA_ID
                if run_as_kind == AutomationRunAsKind.SERVICE
                else TEST_USER_ID
            ),
            run_as_kind=run_as_kind,
            org_id=TEST_ORG_ID,
            name="Nightly triage",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            **fields,
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    @pytest.mark.parametrize(
        ("requested", "all_hands_mode", "keep_alive"),
        [({}, False, None), ({"all_hands_mode": True}, True, True)],
        ids=["default", "on"],
    )
    async def test_create_for_a_service_account_stores_the_requested_mode(
        self, async_client, enterprise_api, requested, all_hands_mode, keep_alive
    ):
        enterprise_api.add_member(self._SA_ID, TEST_ORG_ID)

        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(run_as_user_id=str(self._SA_ID), **requested),
        )

        assert response.status_code == 201
        assert response.json()["all_hands_mode"] is all_hands_mode
        # Members follow up after the run ended, so its sandbox is kept.
        assert response.json()["keep_alive"] is keep_alive

    async def test_create_for_an_automation_that_runs_as_the_caller_returns_422(
        self, async_client, async_session
    ):
        response = await async_client.post(
            "/api/automation/v1", json=self._body(all_hands_mode=True)
        )

        assert response.status_code == 422
        assert await async_session.scalar(select(func.count(Automation.id))) == 0

    async def test_create_that_also_gives_up_the_sandbox_returns_422(
        self, async_client, async_session
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(
                run_as_user_id=str(self._SA_ID), all_hands_mode=True, keep_alive=False
            ),
        )

        assert response.status_code == 422
        assert await async_session.scalar(select(func.count(Automation.id))) == 0

    async def test_patch_turns_it_on_and_keeps_the_sandbox(
        self, async_client, async_session
    ):
        automation = await self._automation(async_session, keep_alive=False)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"all_hands_mode": True}
        )

        assert response.status_code == 200
        assert response.json()["all_hands_mode"] is True
        assert response.json()["keep_alive"] is True

    async def test_patch_on_an_automation_that_runs_as_a_person_returns_422(
        self, async_client, async_session
    ):
        automation = await self._automation(async_session, AutomationRunAsKind.USER)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"all_hands_mode": True}
        )

        assert response.status_code == 422
        await async_session.refresh(automation)
        assert automation.all_hands_mode is False

    async def test_patch_cannot_give_up_the_sandbox_while_it_is_on(
        self, async_client, async_session
    ):
        automation = await self._automation(
            async_session, all_hands_mode=True, keep_alive=True
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"keep_alive": False}
        )

        assert response.status_code == 400
        await async_session.refresh(automation)
        assert automation.keep_alive is True


class TestCreateAutomation:
    """Tests for POST /v1 endpoint."""

    async def test_profile_round_trip(self, async_client, local_mode):
        selected, replacement = uuid.uuid4(), uuid.uuid4()
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Independent reviewer",
                "agent_profile_id": str(selected),
                "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
                "tarball_path": "s3://bucket/reviewer.tar.gz",
                "entrypoint": "python3 main.py",
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["agent_profile_id"] == str(selected)
        path = "/api/automation/v1/" + data["id"]
        changed = await async_client.patch(
            path, json={"agent_profile_id": str(replacement)}
        )
        assert changed.status_code == 200
        assert changed.json()["agent_profile_id"] == str(replacement)
        cleared = await async_client.patch(path, json={"agent_profile_id": None})
        assert cleared.status_code == 200
        assert cleared.json()["agent_profile_id"] is None
        assert (await async_client.get(path)).json()["agent_profile_id"] is None
        invalid = await async_client.patch(
            path, json={"agent_profile_id": "missing-profile"}
        )
        assert invalid.status_code == 422

    async def test_create_automation_success(
        self, async_client, async_session, local_mode
    ):
        """Valid request creates automation and returns 201."""
        payload = {
            "name": "My Test Automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * 5", "timezone": "UTC"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "setup_script_path": "setup.sh",
            "entrypoint": "uv run script.py",
        }

        response = await async_client.post(
            "/api/automation/v1",
            json=payload,
            headers={"X-OpenHands-Telemetry-Distinct-Id": "ph-fe-creator"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "My Test Automation"
        assert data["trigger"] == {
            "type": "cron",
            "schedule": "0 9 * * 5",
            "timezone": "UTC",
        }
        assert data["tarball_path"] == "s3://bucket/path/to/code.tar.gz"
        assert data["setup_script_path"] == "setup.sh"
        assert data["entrypoint"] == "uv run script.py"
        assert data["keep_alive"] is None
        assert data["enabled"] is True
        assert "id" in data
        assert data["user_id"] == str(TEST_USER_ID)
        automation = await async_session.get(Automation, uuid.UUID(data["id"]))
        assert automation is not None
        assert automation.telemetry_distinct_id == "ph-fe-creator"

    async def test_create_automation_rejects_draft_state(self, async_client):
        """Normal automation creation cannot create draft test artifacts."""
        payload = {
            "name": "Draft via public API",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
            "state": "DRAFT",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422
        assert "/v1/drafts" in str(response.json()["detail"])

    async def test_create_automation_preset_metadata_is_null(self, async_client):
        """Custom SDK automations are created without preset metadata."""
        payload = {
            "name": "My Test Automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * 5", "timezone": "UTC"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["preset_metadata"] is None

    async def test_create_automation_honors_explicit_enabled_state(self, async_client):
        """Custom SDK automations can be created disabled for a test run."""
        payload = {
            "name": "Test Before Enabling",
            "trigger": {"type": "cron", "schedule": "0 9 * * 5", "timezone": "UTC"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
            "enabled": False,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["enabled"] is False

    async def test_create_automation_stores_template_provenance(self, async_client):
        """A catalog entry shipping its own tarball records where it came from."""
        payload = {
            "name": "PR Reviewer Bundle",
            "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
            "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
            "entrypoint": "uv run main.py",
            "template": {
                "id": "github-pr-reviewer",
                "version": "1.2.0",
                "config": {"repos": ["OpenHands/automation"]},
            },
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["preset_metadata"] == {
            "template": {
                "id": "github-pr-reviewer",
                "version": "1.2.0",
                "config": {"repos": ["OpenHands/automation"]},
            }
        }

    async def test_create_automation_with_known_template_returns_existing(
        self, async_client
    ):
        """Enabling the same bundle twice returns the first automation, 200."""
        payload = {
            "name": "PR Reviewer Bundle",
            "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
            "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
            "entrypoint": "uv run main.py",
            "template": {"id": "github-pr-reviewer", "version": "1.2.0"},
        }
        first = await async_client.post("/api/automation/v1", json=payload)
        assert first.status_code == 201

        second = await async_client.post("/api/automation/v1", json=payload)

        assert second.status_code == 200
        assert second.json()["id"] == first.json()["id"]
        listing = await async_client.get("/api/automation/v1")
        assert listing.json()["total"] == 1

    async def test_create_automation_shares_template_identity_with_presets(
        self, async_client
    ):
        """A template enabled as a preset is not enabled again as a bundle."""
        first = await async_client.post(
            "/api/automation/v1/preset/prompt",
            json={
                "name": "Reviewer",
                "prompt": "Review open pull requests.",
                "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
                "template": {"id": "shared-entry", "version": "1.0.0"},
            },
        )
        assert first.status_code == 201

        second = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Reviewer Bundle",
                "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
                "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
                "entrypoint": "uv run main.py",
                "template": {"id": "shared-entry", "version": "2.0.0"},
            },
        )

        assert second.status_code == 200
        assert second.json()["id"] == first.json()["id"]

    async def test_create_automation_reports_name_and_first_in_org(self, async_client):
        """Telemetry names the automation and flags only the org's first one."""
        payload = {
            "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
            "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
            "entrypoint": "uv run main.py",
        }

        with patch(
            "openhands.automation.router.capture_automation_event",
            new_callable=AsyncMock,
        ) as capture:
            first = await async_client.post(
                "/api/automation/v1", json={**payload, "name": "First"}
            )
            second = await async_client.post(
                "/api/automation/v1", json={**payload, "name": "Second"}
            )

        assert (first.status_code, second.status_code) == (201, 201)
        first_props, second_props = (
            c.kwargs["properties"] for c in capture.call_args_list
        )
        assert first_props["automation_name"] == "First"
        assert first_props["is_first_automation_in_org"] is True
        assert second_props["automation_name"] == "Second"
        assert second_props["is_first_automation_in_org"] is False

    async def test_deleted_bundle_automation_does_not_block_reenabling(
        self, async_client
    ):
        """After deleting a bundle automation, the entry can be enabled again."""
        payload = {
            "name": "Recreate Me",
            "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
            "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
            "entrypoint": "uv run main.py",
            "template": {"id": "github-pr-reviewer", "version": "1.2.0"},
        }
        first = await async_client.post("/api/automation/v1", json=payload)
        deleted = await async_client.delete(f"/api/automation/v1/{first.json()['id']}")
        assert deleted.status_code == 204

        second = await async_client.post("/api/automation/v1", json=payload)

        assert second.status_code == 201
        assert second.json()["id"] != first.json()["id"]

    @staticmethod
    def _template_row(state: AutomationState) -> Automation:
        return Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="From template",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            state=state,
            enabled=state == AutomationState.ACTIVE,
            preset_metadata={"template": {"id": "tpl-drafted", "version": "1"}},
        )

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            (
                "/api/automation/v1",
                {
                    "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
                    "entrypoint": "uv run main.py",
                },
            ),
            ("/api/automation/v1/preset/prompt", {"prompt": "Review PRs."}),
        ],
        ids=["bundle", "preset-prompt"],
    )
    async def test_draft_test_artifact_does_not_count_as_template_install(
        self, async_client, async_session, path, payload
    ):
        """A DRAFT row from a draft test dispatch does not block the real create."""
        draft_artifact = self._template_row(AutomationState.DRAFT)
        async_session.add(draft_artifact)
        await async_session.commit()

        response = await async_client.post(
            path,
            json={
                **payload,
                "name": "Real",
                "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
                "template": {"id": "tpl-drafted", "version": "1"},
            },
        )

        assert response.status_code == 201
        assert response.json()["id"] != str(draft_artifact.id)
        assert response.json()["state"] == "ACTIVE"

    async def test_inactive_template_install_still_returns_existing(
        self, async_client, async_session
    ):
        """A disabled install is still an install: the create replays it, 200."""
        installed = self._template_row(AutomationState.INACTIVE)
        async_session.add(installed)
        await async_session.commit()

        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Again",
                "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
                "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
                "entrypoint": "uv run main.py",
                "template": {"id": "tpl-drafted", "version": "1"},
            },
        )

        assert response.status_code == 200
        assert response.json()["id"] == str(installed.id)

    async def test_create_automation_rejects_oversized_template_config(
        self, async_client
    ):
        """A template config over the serialized-size cap is a validation error."""
        payload = {
            "name": "Oversized Config",
            "trigger": {"type": "cron", "schedule": "*/5 * * * *"},
            "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
            "entrypoint": "uv run main.py",
            "template": {
                "id": "big-entry",
                "version": "1.0.0",
                "config": {"blob": "x" * 20_000},
            },
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_defaults_to_active_model_profile(
        self, async_client, mock_authenticated_user
    ):
        """Create stores the active model profile when none is requested."""
        mock_authenticated_user.model_profile_names = frozenset({"active-profile"})
        mock_authenticated_user.active_model_profile_name = "active-profile"

        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "My Test Automation",
                "trigger": {"type": "cron", "schedule": "0 9 * * 5"},
                "tarball_path": "s3://bucket/path/to/code.tar.gz",
                "entrypoint": "uv run script.py",
            },
        )

        assert response.status_code == 201
        assert response.json()["model"] == "active-profile"

    async def test_create_automation_without_setup_script(self, async_client):
        """Automation can be created without setup_script_path."""
        payload = {
            "name": "No Setup Script",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "python main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        data = response.json()
        assert data["setup_script_path"] is None
        assert data["entrypoint"] == "python main.py"

    async def test_create_automation_invalid_cron(self, async_client):
        """Invalid cron expression returns 422."""
        payload = {
            "name": "Bad Cron",
            "trigger": {"type": "cron", "schedule": "invalid-cron", "timezone": "UTC"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422
        detail = response.json()["detail"]
        # Discriminated union includes the tag name ("cron") in the path
        schedule_errors = [
            e for e in detail if e["loc"] == ["body", "trigger", "cron", "schedule"]
        ]
        assert len(schedule_errors) == 1
        assert "Invalid cron expression" in schedule_errors[0]["msg"]

    async def test_create_automation_impossible_cron(self, async_client):
        """Cron expressions that can never fire return 422."""
        payload = {
            "name": "Impossible Cron",
            "trigger": {"type": "cron", "schedule": "0 0 31 2 *", "timezone": "UTC"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422
        detail = response.json()["detail"]
        schedule_errors = [
            e for e in detail if e["loc"] == ["body", "trigger", "cron", "schedule"]
        ]
        assert len(schedule_errors) == 1
        assert "cannot produce any future fire times" in schedule_errors[0]["msg"]

    async def test_create_automation_invalid_timezone(self, async_client):
        """Invalid timezone names return 422."""
        payload = {
            "name": "Bad Timezone",
            "trigger": {
                "type": "cron",
                "schedule": "0 9 * * *",
                "timezone": "Not/A_Timezone",
            },
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
            "entrypoint": "uv run script.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422
        detail = response.json()["detail"]
        timezone_errors = [
            e for e in detail if e["loc"] == ["body", "trigger", "cron", "timezone"]
        ]
        assert len(timezone_errors) == 1
        assert "Invalid timezone" in timezone_errors[0]["msg"]

    async def test_create_automation_missing_fields(self, async_client):
        """Missing required fields returns 422."""
        payload = {"name": "Incomplete"}

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_missing_entrypoint(self, async_client):
        """Missing entrypoint returns 422."""
        payload = {
            "name": "No Entrypoint",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/path/to/code.tar.gz",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_invalid_tarball_path(self, async_client):
        """tarball_path without valid scheme returns 422."""
        payload = {
            "name": "Bad Path",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "/local/path/code.tar.gz",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422
        assert any(
            "tarball_path" in str(e.get("loc", [])) for e in response.json()["detail"]
        )

    async def test_create_automation_internal_upload_scheme_accepted(
        self, async_client
    ):
        """oh-internal:// scheme is accepted by schema validation."""
        payload = {
            "name": "Internal Upload Test",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "oh-internal://uploads/12345678-1234-1234-1234-123456789abc",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        # Should pass schema validation (422 would mean schema rejected it)
        # Will get 404 because the upload doesn't exist, but that's fine -
        # we're testing schema validation, not upload validation
        assert response.status_code == 404

    async def test_create_automation_entrypoint_shell_metachar(self, async_client):
        """entrypoint with shell metacharacters returns 422."""
        payload = {
            "name": "Shell Injection",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "uv run main.py; rm -rf /",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_entrypoint_absolute_path(self, async_client):
        """entrypoint with absolute path returns 422."""
        payload = {
            "name": "Absolute Path",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "/usr/bin/python main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_setup_script_path_traversal(self, async_client):
        """setup_script_path with path traversal returns 422."""
        payload = {
            "name": "Path Traversal",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "setup_script_path": "../../etc/shadow",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_setup_script_absolute_path(self, async_client):
        """setup_script_path with absolute path returns 422."""
        payload = {
            "name": "Absolute Setup",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "setup_script_path": "/etc/cron.d/backdoor",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_setup_script_shell_metachar(self, async_client):
        """setup_script_path with shell metacharacters returns 422."""
        payload = {
            "name": "Shell Metachar Setup",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "setup_script_path": "setup.sh; rm -rf /",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_setup_script_valid(self, async_client):
        """Valid setup_script_path is accepted."""
        payload = {
            "name": "Valid Setup",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "setup_script_path": "scripts/setup.sh",
            "entrypoint": "uv run main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["setup_script_path"] == "scripts/setup.sh"

    async def test_create_automation_with_timeout(self, async_client):
        """Automation can be created with a valid timeout above the default."""
        payload = {
            "name": "With Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "timeout": 1200,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        data = response.json()
        assert data["timeout"] == 1200

    async def test_create_automation_without_timeout(self, async_client):
        """Automation can be created without timeout (uses system default)."""
        payload = {
            "name": "No Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        data = response.json()
        assert data["timeout"] == 600

    async def test_create_automation_with_keep_alive_false(self, async_client):
        """Automation can opt into explicit sandbox cleanup."""
        payload = {
            "name": "Immediate Cleanup",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "keep_alive": False,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        assert response.json()["keep_alive"] is False

    async def test_create_automation_invalid_keep_alive_rejected(self, async_client):
        """Invalid keep_alive value returns 422."""
        payload = {
            "name": "Bad Keep Alive",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "keep_alive": "not-a-bool",
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_timeout_zero_rejected(self, async_client):
        """Timeout of zero is rejected."""
        payload = {
            "name": "Zero Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "timeout": 0,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_timeout_negative_rejected(self, async_client):
        """Negative timeout is rejected."""
        payload = {
            "name": "Negative Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "timeout": -100,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_timeout_exceeds_max_rejected(self, async_client):
        """Timeout exceeding the 30-minute user maximum is rejected."""
        payload = {
            "name": "Too Long Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "timeout": 1801,  # 30-minute maximum is 1800 seconds
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 422

    async def test_create_automation_timeout_at_max_allowed(self, async_client):
        """Timeout at exactly the 30-minute maximum is allowed."""
        payload = {
            "name": "Max Timeout",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "python main.py",
            "timeout": 1800,
        }

        response = await async_client.post("/api/automation/v1", json=payload)

        assert response.status_code == 201
        data = response.json()
        assert data["timeout"] == 1800


class TestAgentProfileInCloudMode:
    """A profile selected on a deployment whose profiles live in the OpenHands API."""

    async def test_create_accepts_a_profile_of_the_callers_organization(
        self, async_client, agent_profiles_api
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json={
                **PROFILE_AUTOMATION,
                "agent_profile_id": agent_profiles_api.profile_id,
            },
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 201
        assert response.json()["agent_profile_id"] == agent_profiles_api.profile_id
        # The profile is looked up as the caller, in the organization the
        # automation is stored under.
        [lookup] = agent_profiles_api.requests
        assert (
            lookup.headers["authorization"]
            == agent_profiles_api.caller_auth["Authorization"]
        )
        assert lookup.headers["x-org-id"] == str(TEST_ORG_ID)

    async def test_create_rejects_a_profile_the_organization_does_not_have(
        self, async_client, agent_profiles_api
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json={**PROFILE_AUTOMATION, "agent_profile_id": str(uuid.uuid4())},
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 422
        assert "not found" in response.json()["detail"]

    async def test_create_rejects_a_model_alongside_a_profile(
        self, async_client, agent_profiles_api
    ):
        response = await async_client.post(
            "/api/automation/v1",
            json={
                **PROFILE_AUTOMATION,
                "agent_profile_id": agent_profiles_api.profile_id,
                "model": "fast",
            },
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 422
        assert "already specifies the model" in response.json()["detail"]

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(httpx.Response(500), id="server-error"),
            pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
            pytest.param(httpx.Response(200, json=[]), id="unexpected-shape"),
        ],
    )
    async def test_create_reports_a_failing_openhands_api_as_a_bad_gateway(
        self, async_client, agent_profiles_api, response
    ):
        agent_profiles_api.response = response

        response = await async_client.post(
            "/api/automation/v1",
            json={
                **PROFILE_AUTOMATION,
                "agent_profile_id": agent_profiles_api.profile_id,
            },
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 502

    async def test_create_passes_on_a_credential_the_openhands_api_refuses(
        self, async_client, agent_profiles_api
    ):
        agent_profiles_api.response = httpx.Response(401)

        response = await async_client.post(
            "/api/automation/v1",
            json={
                **PROFILE_AUTOMATION,
                "agent_profile_id": agent_profiles_api.profile_id,
            },
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 401

    async def test_update_accepts_a_profile_of_the_callers_organization(
        self, async_client, agent_profiles_api
    ):
        created = await async_client.post(
            "/api/automation/v1",
            json=PROFILE_AUTOMATION,
            headers=agent_profiles_api.caller_auth,
        )

        response = await async_client.patch(
            f"/api/automation/v1/{created.json()['id']}",
            json={"agent_profile_id": agent_profiles_api.profile_id},
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 200
        assert response.json()["agent_profile_id"] == agent_profiles_api.profile_id

    async def test_update_that_keeps_the_profile_does_not_look_it_up_again(
        self, async_client, agent_profiles_api
    ):
        created = await async_client.post(
            "/api/automation/v1",
            json={
                **PROFILE_AUTOMATION,
                "agent_profile_id": agent_profiles_api.profile_id,
            },
            headers=agent_profiles_api.caller_auth,
        )
        # The profile is deleted, and the OpenHands API goes down.
        agent_profiles_api.response = httpx.Response(500)
        agent_profiles_api.requests.clear()

        response = await async_client.patch(
            f"/api/automation/v1/{created.json()['id']}",
            json={"name": "Renamed", "agent_profile_id": agent_profiles_api.profile_id},
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 200
        assert agent_profiles_api.requests == []

    async def test_update_rejects_a_profile_the_organization_does_not_have(
        self, async_client, agent_profiles_api
    ):
        created = await async_client.post(
            "/api/automation/v1",
            json=PROFILE_AUTOMATION,
            headers=agent_profiles_api.caller_auth,
        )

        response = await async_client.patch(
            f"/api/automation/v1/{created.json()['id']}",
            json={"agent_profile_id": str(uuid.uuid4())},
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 422
        assert "not found" in response.json()["detail"]


class TestListAutomations:
    """Tests for GET /v1 endpoint."""

    async def test_list_automations_empty(self, async_client):
        """No automations returns empty list."""
        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert data["automations"] == []
        assert data["total"] == 0

    async def test_list_automations_returns_own(self, async_client, async_session):
        """Returns automations for authenticated user."""
        # Create an automation for the test user
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert len(data["automations"]) == 1
        assert data["total"] == 1
        assert data["automations"][0]["name"] == "Test Automation"

    async def test_list_automations_includes_other_org_members(
        self, async_client, async_session
    ):
        """Automations owned by another member of the caller's org are listed."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Teammate Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["automations"][0]["name"] == "Teammate Automation"

    async def test_list_automations_excludes_deleted(self, async_client, async_session):
        """Soft-deleted automations are not returned."""
        # Create a deleted automation
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Deleted Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            deleted_at=utcnow(),
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert data["automations"] == []
        assert data["total"] == 0

    async def test_list_automations_cross_org_returns_empty(
        self, async_client, async_session
    ):
        """Automations from another organization are not visible."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert data["automations"] == []
        assert data["total"] == 0

    async def test_list_automations_pagination(self, async_client, async_session):
        """Pagination parameters work correctly."""
        # Create multiple automations
        for i in range(5):
            automation = Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name=f"Automation {i}",
                trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/path/to/code.tar.gz",
                entrypoint="uv run script.py",
            )
            async_session.add(automation)
        await async_session.commit()

        response = await async_client.get("/api/automation/v1?limit=2&offset=0")

        assert response.status_code == 200
        data = response.json()
        assert len(data["automations"]) == 2
        assert data["total"] == 5

    async def _seed_automation(
        self, async_session, *, user_id, org_id, name, age_minutes=0, created_at=None
    ) -> Automation:
        """Persist an automation by ``user_id``, created ``age_minutes`` ago or at
        ``created_at``."""
        automation = Automation(
            user_id=user_id,
            org_id=org_id,
            name=name,
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            created_at=created_at or utcnow() - timedelta(minutes=age_minutes),
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    async def _seed_mine_teammate_and_other_org(self, async_session):
        """Persist the caller's automation, a newer teammate's, and another org's."""
        await self._seed_automation(
            async_session,
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Mine",
            age_minutes=2,
        )
        await self._seed_automation(
            async_session,
            user_id=OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Teammate",
            age_minutes=1,
        )
        await self._seed_automation(
            async_session, user_id=OTHER_USER_ID, org_id=OTHER_ORG_ID, name="Other org"
        )

    async def test_list_automations_lists_every_creator_without_a_filter(
        self, async_client, async_session
    ):
        """Without created_by, the org's automations from every creator are listed."""
        await self._seed_mine_teammate_and_other_org(async_session)

        response = await async_client.get("/api/automation/v1")

        assert response.status_code == 200
        data = response.json()
        assert [a["name"] for a in data["automations"]] == ["Teammate", "Mine"]
        assert data["total"] == 2

    @pytest.mark.parametrize(
        ("created_by", "expected"),
        [("me", ["Mine"]), ("others", ["Teammate"])],
    )
    async def test_list_automations_filters_by_creator(
        self, async_client, async_session, created_by, expected
    ):
        """created_by keeps the caller's automations or the rest of the org's."""
        await self._seed_mine_teammate_and_other_org(async_session)

        response = await async_client.get(f"/api/automation/v1?created_by={created_by}")

        assert response.status_code == 200
        data = response.json()
        assert [a["name"] for a in data["automations"]] == expected
        assert data["total"] == len(expected)

    async def test_list_automations_creator_filter_pages_the_filtered_set(
        self, async_client, async_session
    ):
        """total counts only the filtered automations; pages keep newest-first."""
        for i in range(3):
            await self._seed_automation(
                async_session,
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name=f"Mine {i}",
                age_minutes=i,
            )
        for i in range(2):
            await self._seed_automation(
                async_session,
                user_id=OTHER_USER_ID,
                org_id=TEST_ORG_ID,
                name=f"Teammate {i}",
                age_minutes=i,
            )

        url = "/api/automation/v1?created_by=me&limit=2"
        first = (await async_client.get(url)).json()
        second = (await async_client.get(f"{url}&offset=2")).json()

        assert first["total"] == second["total"] == 3
        names = [a["name"] for a in first["automations"] + second["automations"]]
        assert names == ["Mine 0", "Mine 1", "Mine 2"]

    async def test_list_automations_pages_tied_created_at_by_id(
        self, async_client, async_session
    ):
        """Automations with one created_at (e.g. one Git Sync import) page by id, so
        each one is listed once across offsets."""
        created_at = utcnow()
        seeded = [
            await self._seed_automation(
                async_session,
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name=f"Imported {i}",
                created_at=created_at,
            )
            for i in range(5)
        ]

        pages = [
            (await async_client.get(f"/api/automation/v1?limit=2&offset={o}")).json()
            for o in (0, 2, 4)
        ]

        ids = [a["id"] for page in pages for a in page["automations"]]
        assert ids == sorted((str(a.id) for a in seeded), reverse=True)

    async def test_list_automations_filters_by_run_as_user_id(
        self, async_client, async_session
    ):
        """run_as_user_id keeps one identity's automations; total counts only those."""
        await self._seed_mine_teammate_and_other_org(async_session)

        response = await async_client.get(
            f"/api/automation/v1?run_as_user_id={OTHER_USER_ID}"
        )

        assert response.status_code == 200
        data = response.json()
        # "Other org" is also owned by OTHER_USER_ID but is not in the org.
        assert [a["name"] for a in data["automations"]] == ["Teammate"]
        assert data["total"] == 1

    async def test_list_automations_run_as_user_id_never_widens_the_listing(
        self, readonly_client, async_session
    ):
        """A member filtering on a run-as id sees no more than without it: not
        another org's automations, not the soft-deleted ones."""
        await self._seed_mine_teammate_and_other_org(async_session)
        deleted = await self._seed_automation(
            async_session, user_id=OTHER_USER_ID, org_id=TEST_ORG_ID, name="Deleted"
        )
        deleted.deleted_at = utcnow()
        await async_session.commit()
        unfiltered = (await readonly_client.get("/api/automation/v1")).json()

        filtered = (
            await readonly_client.get(
                f"/api/automation/v1?run_as_user_id={OTHER_USER_ID}"
            )
        ).json()

        assert {a["id"] for a in filtered["automations"]} <= {
            a["id"] for a in unfiltered["automations"]
        }
        assert [a["name"] for a in filtered["automations"]] == ["Teammate"]
        # An owner id that only exists in another org matches nothing here.
        other_org_owner = uuid.uuid4()
        await self._seed_automation(
            async_session, user_id=other_org_owner, org_id=OTHER_ORG_ID, name="Theirs"
        )
        empty = (
            await readonly_client.get(
                f"/api/automation/v1?run_as_user_id={other_org_owner}"
            )
        ).json()
        assert empty == {"automations": [], "total": 0}

    async def test_list_automations_run_as_user_id_combines_with_creator_filter(
        self, async_client, async_session
    ):
        """Both filters apply: created_by=me with another user's run-as id is empty."""
        await self._seed_mine_teammate_and_other_org(async_session)

        response = await async_client.get(
            f"/api/automation/v1?created_by=me&run_as_user_id={OTHER_USER_ID}"
        )

        assert response.json() == {"automations": [], "total": 0}

    async def test_created_by_filter_follows_the_creator_not_the_run_as(
        self, async_client, async_session
    ):
        """An automation the caller created to run as a service account is
        "mine", not "others"."""
        sa_run = await self._seed_automation(
            async_session, user_id=OTHER_USER_ID, org_id=TEST_ORG_ID, name="For SA"
        )
        sa_run.run_as_kind = AutomationRunAsKind.SERVICE
        sa_run.created_by_user_id = TEST_USER_ID
        await async_session.commit()

        mine = (await async_client.get("/api/automation/v1?created_by=me")).json()
        others = (await async_client.get("/api/automation/v1?created_by=others")).json()

        assert [a["name"] for a in mine["automations"]] == ["For SA"]
        assert others == {"automations": [], "total": 0}

    async def test_list_automations_run_as_user_id_pages_the_filtered_set(
        self, async_client, async_session
    ):
        """total counts only that identity's automations across pages."""
        for i in range(3):
            await self._seed_automation(
                async_session,
                user_id=OTHER_USER_ID,
                org_id=TEST_ORG_ID,
                name=f"Theirs {i}",
                age_minutes=i,
            )
        await self._seed_automation(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID, name="Mine"
        )

        url = f"/api/automation/v1?run_as_user_id={OTHER_USER_ID}&limit=2"
        first = (await async_client.get(url)).json()
        second = (await async_client.get(f"{url}&offset=2")).json()

        assert first["total"] == second["total"] == 3
        names = [a["name"] for a in first["automations"] + second["automations"]]
        assert names == ["Theirs 0", "Theirs 1", "Theirs 2"]

    async def test_list_automations_rejects_malformed_run_as_user_id(
        self, async_client
    ):
        response = await async_client.get(
            "/api/automation/v1?run_as_user_id=not-a-uuid"
        )

        assert response.status_code == 422

    async def test_list_automations_run_as_user_id_is_documented_in_openapi(
        self, async_client
    ):
        spec = (await async_client.get("/api/automation/openapi.json")).json()
        params = {
            p["name"]: p
            for p in spec["paths"]["/api/automation/v1"]["get"]["parameters"]
        }

        assert params["run_as_user_id"]["description"]

    async def test_list_automations_rejects_unknown_creator_filter(self, async_client):
        """An unknown created_by value is a 422, not a silently unfiltered list."""
        response = await async_client.get("/api/automation/v1?created_by=team")

        assert response.status_code == 422


class TestGetAutomation:
    """Tests for GET /v1/{id} endpoint."""

    async def test_get_automation_success(self, async_client, async_session):
        """Valid ID returns automation."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Test Automation"
        assert data["id"] == str(automation.id)

    async def test_get_automation_returns_prompt(self, async_client, async_session):
        """GET returns prompt field when set."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Prompt Automation",
            prompt="Summarize PRs daily",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="python main.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 200
        assert response.json()["prompt"] == "Summarize PRs daily"

    async def test_get_automation_without_prompt_returns_null(
        self, async_client, async_session
    ):
        """GET returns null prompt when not set."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="No Prompt Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="python main.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 200
        assert response.json()["prompt"] is None

    async def test_get_automation_not_found(self, async_client):
        """Invalid ID returns 404."""
        fake_id = uuid.uuid4()

        response = await async_client.get(f"/api/automation/v1/{fake_id}")

        assert response.status_code == 404
        assert "Automation not found" in response.json()["detail"]

    async def test_get_automation_deleted(self, async_client, async_session):
        """Soft-deleted automation returns 404."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Deleted Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            deleted_at=utcnow(),
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 404

    async def test_get_automation_cross_org_returns_404(
        self, async_client, async_session
    ):
        """Cannot access automation from another organization."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 404


class TestDeleteAutomation:
    """Tests for DELETE /v1/{id} endpoint."""

    async def test_delete_other_org_members_automation(
        self, async_client, async_session
    ):
        """A member can delete an automation owned by another member of their org."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Teammate Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=True,
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 204
        await async_session.refresh(automation)
        assert automation.enabled is False
        assert automation.deleted_at is not None

    async def test_delete_automation_soft_deletes(self, async_client, async_session):
        """DELETE sets enabled=False and deleted_at."""
        from openhands.automation.models import AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="To Delete",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=True,
        )
        async_session.add(automation)
        await async_session.flush()
        pending_run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.PENDING,
        )
        async_session.add(pending_run)
        await async_session.commit()
        automation_id = automation.id

        response = await async_client.delete(f"/api/automation/v1/{automation_id}")

        assert response.status_code == 204

        # Refresh from DB
        await async_session.refresh(automation)
        await async_session.refresh(pending_run)
        assert automation.enabled is False
        assert automation.deleted_at is not None
        assert automation.disabled_reason == "manual_delete"
        assert automation.disabled_detail == {
            "reason": "manual_delete",
            "source": "user",
        }
        assert automation.disabled_at == automation.deleted_at
        assert pending_run.status == AutomationRunStatus.SKIPPED
        assert pending_run.completed_at == automation.deleted_at
        assert pending_run.status_detail is not None
        assert pending_run.status_detail["detail"] == "Automation deleted by user"
        assert pending_run.status_detail["disabled_detail"] == {
            "reason": "manual_delete",
            "source": "user",
        }

        events = (
            (
                await async_session.execute(
                    select(AutomationDisableEvent).where(
                        AutomationDisableEvent.automation_id == automation.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1
        assert events[0].reason == "manual_delete"
        assert events[0].detail == {"reason": "manual_delete", "source": "user"}
        assert events[0].source == "manual_delete"

    async def test_delete_automation_not_found(self, async_client):
        """DELETE on non-existent ID returns 404."""
        fake_id = uuid.uuid4()

        response = await async_client.delete(f"/api/automation/v1/{fake_id}")

        assert response.status_code == 404

    async def test_delete_automation_cross_org_returns_404(
        self, async_client, async_session
    ):
        """Cannot delete automation from another organization."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 404

    async def test_delete_automation_already_deleted(self, async_client, async_session):
        """DELETE on already deleted automation returns 404."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Already Deleted",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
            deleted_at=utcnow(),
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 404


class TestUpdateAutomation:
    """Tests for PATCH /v1/{id} endpoint."""

    async def test_update_automation_name(self, async_client, async_session):
        """PATCH updates the automation name."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Original Name",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/path/to/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Updated Name"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Updated Name"
        assert data["entrypoint"] == "uv run script.py"

    async def test_update_automation_description_clear(
        self, async_client, async_session
    ):
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Original Name",
            description="Summarizes weekly support trends.",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        url = f"/api/automation/v1/{automation.id}"

        renamed = await async_client.patch(url, json={"name": "Updated Name"})
        assert renamed.status_code == 200
        assert renamed.json()["description"] == "Summarizes weekly support trends."

        cleared = await async_client.patch(url, json={"description": None})
        assert cleared.status_code == 200
        assert cleared.json()["name"] == "Updated Name"
        assert cleared.json()["description"] is None

        await async_session.refresh(automation)
        assert automation.description is None
        fetched = await async_client.get(url)
        assert fetched.status_code == 200
        assert fetched.json()["description"] is None

    @pytest.mark.parametrize(
        "field",
        ["name", "entrypoint", "tarball_path", "trigger", "enabled", "visibility"],
    )
    async def test_update_automation_null_on_required_field_is_422(
        self, async_client, async_session, field
    ):
        """Explicit null on a NOT NULL column is a 422 naming it, not a 500."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Required Fields",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        url = f"/api/automation/v1/{automation.id}"
        before = (await async_client.get(url)).json()
        stored_before = getattr(automation, field)

        response = await async_client.patch(url, json={field: None})

        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", field]
        await async_session.refresh(automation)
        assert getattr(automation, field) is not None
        assert getattr(automation, field) == stored_before
        after = await async_client.get(url)
        assert after.status_code == 200
        assert after.json()[field] == before[field]

    async def test_update_automation_null_state_is_ignored(
        self, async_client, async_session
    ):
        """state: null stays a no-op, as it always was."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Null State",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        url = f"/api/automation/v1/{automation.id}"

        response = await async_client.patch(url, json={"state": None})

        assert response.status_code == 200, response.text
        await async_session.refresh(automation)
        assert automation.state == AutomationState.ACTIVE
        assert automation.enabled is True
        fetched = await async_client.get(url)
        assert fetched.json()["state"] == "ACTIVE"
        assert fetched.json()["enabled"] is True

    async def test_update_automation_state_with_null_enabled_uses_state(
        self, async_client, async_session
    ):
        """A null enabled next to a state is derived from the state, as before."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="State Wins",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"state": "INACTIVE", "enabled": None},
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(automation)
        assert automation.state == AutomationState.INACTIVE
        assert automation.enabled is False

    async def test_update_automation_schedule(self, async_client, async_session):
        """PATCH updates the trigger schedule."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"trigger": {"type": "cron", "schedule": "*/5 * * * *"}},
        )

        assert response.status_code == 200
        assert response.json()["trigger"]["schedule"] == "*/5 * * * *"

    async def test_update_automation_disable(self, async_client, async_session):
        """PATCH can disable an automation."""
        from openhands.automation.models import AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=True,
        )
        async_session.add(automation)
        await async_session.flush()
        pending_run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.PENDING,
        )
        async_session.add(pending_run)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"enabled": False},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["enabled"] is False
        assert data["disabled_reason"] == "manual"
        assert data["disabled_detail"] == {"reason": "manual", "source": "user"}
        assert data["disabled_at"] is not None

        await async_session.refresh(automation)
        await async_session.refresh(pending_run)
        assert automation.disabled_reason == "manual"
        assert automation.disabled_detail == {"reason": "manual", "source": "user"}
        assert automation.disabled_at is not None
        assert pending_run.status == AutomationRunStatus.SKIPPED
        assert pending_run.completed_at == automation.disabled_at
        assert pending_run.status_detail is not None
        assert pending_run.status_detail["detail"] == "Automation disabled by user"
        assert pending_run.status_detail["disabled_detail"] == {
            "reason": "manual",
            "source": "user",
        }

        events = (
            (
                await async_session.execute(
                    select(AutomationDisableEvent).where(
                        AutomationDisableEvent.automation_id == automation.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1
        assert events[0].reason == "manual"
        assert events[0].detail == {"reason": "manual", "source": "user"}
        assert events[0].source == "manual"

    async def test_update_automation_rejects_draft_state(
        self, async_client, async_session
    ):
        """Normal automation updates cannot move rows into DRAFT."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=True,
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"state": "DRAFT"},
        )

        assert response.status_code == 422
        assert "/v1/drafts" in str(response.json()["detail"])
        await async_session.refresh(automation)
        assert automation.enabled is True

    async def test_update_automation_model_profile(self, async_client, async_session):
        """PATCH can update the selected model profile."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            model="original-profile",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"model": "new-profile"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["model"] == "new-profile"
        await async_session.refresh(automation)
        assert automation.model == "new-profile"

    async def test_update_automation_null_model_profile_resets_to_active(
        self, async_client, async_session, mock_authenticated_user
    ):
        """PATCH model=null stores the current active profile name."""
        mock_authenticated_user.model_profile_names = frozenset({"active-profile"})
        mock_authenticated_user.active_model_profile_name = "active-profile"
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            model="original-profile",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"model": None},
        )

        assert response.status_code == 200
        assert response.json()["model"] == "active-profile"
        await async_session.refresh(automation)
        assert automation.model == "active-profile"

    async def test_update_automation_unknown_model_profile_rejected(
        self, async_client, async_session, mock_authenticated_user
    ):
        """PATCH rejects unknown model profiles when auth metadata includes names."""
        mock_authenticated_user.model_profile_names = frozenset({"allowed-profile"})
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"model": "missing-profile"},
        )

        assert response.status_code == 422
        assert response.json()["detail"] == "Model profile `missing-profile` not found"

    async def test_update_automation_not_found(self, async_client):
        """PATCH on non-existent automation returns 404."""
        fake_id = uuid.uuid4()

        response = await async_client.patch(
            f"/api/automation/v1/{fake_id}",
            json={"name": "Updated"},
        )

        assert response.status_code == 404

    async def test_update_automation_cross_org_returns_404(
        self, async_client, async_session
    ):
        """Cannot update automation from another organization."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Hacked"},
        )

        assert response.status_code == 404

    async def test_update_automation_prompt(self, async_client, async_session):
        """PATCH updates the automation prompt."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Prompt Update Test",
            prompt="Original prompt",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="python main.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        assert response.status_code == 200
        assert response.json()["prompt"] == "Updated prompt"

    async def test_update_prompt_regenerates_preset_tarball(
        self, async_client, async_session, preset_store
    ):
        """Editing the prompt rebuilds the baked tarball the dispatcher executes."""
        # Arrange — a prompt-preset automation whose tarball bakes "Original prompt".
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        original_tarball_path = automation.tarball_path
        old_upload_id = parse_internal_upload_id(original_tarball_path)
        assert old_upload_id is not None
        old_storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, old_upload_id)

        # Act — edit the prompt.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        # Assert — both the stored prompt and the executable tarball reflect the edit.
        assert response.status_code == 200
        data = response.json()
        assert data["prompt"] == "Updated prompt"
        assert data["tarball_path"] != original_tarball_path

        new_upload_id = parse_internal_upload_id(data["tarball_path"])
        assert new_upload_id is not None
        new_storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, new_upload_id)
        with tarfile.open(
            fileobj=io.BytesIO(preset_store._storage[new_storage_path]), mode="r:gz"
        ) as tar:
            prompt_file = tar.extractfile("prompt.txt")
            assert prompt_file is not None
            assert prompt_file.read().decode() == "Updated prompt"

        # The superseded tarball file is removed so storage doesn't grow unbounded.
        assert old_storage_path not in preset_store._storage

    async def test_update_prompt_syncs_preset_metadata(
        self, async_client, async_session, preset_store
    ):
        """Editing the prompt updates the prompt recorded in preset metadata."""
        # Arrange — a preset automation whose metadata records the original prompt.
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        automation.preset_metadata = {
            "preset_type": "prompt",
            "prompt": "Original prompt",
            "repos": [{"url": "owner/repo"}],
        }
        await async_session.commit()

        # Act — edit the prompt.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        # Assert — the metadata prompt follows the edit; other keys are preserved.
        assert response.status_code == 200
        assert response.json()["preset_metadata"] == {
            "preset_type": "prompt",
            "prompt": "Updated prompt",
            "repos": [{"url": "owner/repo"}],
        }

    async def test_update_repos_rebuilds_preset_tarball(
        self, async_client, async_session, preset_store
    ):
        """Editing repos rewrites repos_config.json and the recorded repos."""
        # Arrange — a prompt preset that clones one repository.
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            tarball=_generate_tarball(
                "Same prompt", repos=[RepoSource(url="owner/old", provider="github")]
            ),
            preset_metadata={
                "preset_type": "prompt",
                "prompt": "Same prompt",
                "repos": [{"url": "owner/old", "provider": "github"}],
            },
        )
        original_tarball_path = automation.tarball_path

        # Act — replace the repository and pin a branch.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "owner/new", "provider": "github", "ref": "dev"}]},
        )

        # Assert — the record and the executable tarball both carry the new list.
        assert response.status_code == 200
        data = response.json()
        new_repos = [{"url": "owner/new", "ref": "dev", "provider": "github"}]
        assert data["preset_metadata"] == {
            "preset_type": "prompt",
            "prompt": "Same prompt",
            "repos": new_repos,
        }
        assert data["tarball_path"] != original_tarball_path
        files = _tarball_files(preset_store, data["tarball_path"])
        assert json.loads(files["repos_config.json"]) == new_repos
        assert files["prompt.txt"].decode() == "Same prompt"

    async def test_update_repos_accepts_a_single_repository(
        self, async_client, async_session, preset_store
    ):
        """A single repository object is accepted as a one-item list."""
        # Arrange — a prompt preset created without repositories.
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            preset_metadata={"preset_type": "prompt", "prompt": "Same prompt"},
        )

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": {"url": "owner/repo", "provider": "github"}},
        )

        # Assert — the missing repos_config.json is added.
        assert response.status_code == 200
        data = response.json()
        assert data["preset_metadata"]["repos"] == [
            {"url": "owner/repo", "provider": "github"}
        ]
        files = _tarball_files(preset_store, data["tarball_path"])
        assert json.loads(files["repos_config.json"]) == [
            {"url": "owner/repo", "provider": "github"}
        ]

    async def test_update_repos_empty_list_removes_them(
        self, async_client, async_session, preset_store
    ):
        """An empty list removes the repositories from the record and tarball."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            tarball=_generate_tarball(
                "Same prompt", repos=[RepoSource(url="owner/old", provider="github")]
            ),
            preset_metadata={
                "preset_type": "prompt",
                "prompt": "Same prompt",
                "repos": [{"url": "owner/old", "provider": "github"}],
            },
        )

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"repos": []}
        )

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["preset_metadata"] == {
            "preset_type": "prompt",
            "prompt": "Same prompt",
        }
        files = _tarball_files(preset_store, data["tarball_path"])
        assert "repos_config.json" not in files
        assert files["prompt.txt"].decode() == "Same prompt"

    async def test_update_prompt_and_repos_rebuilds_tarball_once(
        self, async_client, async_session, preset_store
    ):
        """Editing the prompt and repos together writes one new tarball."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Original prompt",
            preset_metadata={"preset_type": "prompt", "prompt": "Original prompt"},
        )

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={
                "prompt": "Updated prompt",
                "repos": [{"url": "owner/repo", "provider": "github"}],
            },
        )

        # Assert — one upload carries both edits.
        assert response.status_code == 200
        assert preset_store.write_stream.await_count == 1
        data = response.json()
        assert data["preset_metadata"] == {
            "preset_type": "prompt",
            "prompt": "Updated prompt",
            "repos": [{"url": "owner/repo", "provider": "github"}],
        }
        files = _tarball_files(preset_store, data["tarball_path"])
        assert files["prompt.txt"].decode() == "Updated prompt"
        assert json.loads(files["repos_config.json"]) == [
            {"url": "owner/repo", "provider": "github"}
        ]

    async def test_update_unchanged_repos_does_not_regenerate_tarball(
        self, async_client, async_session, preset_store
    ):
        """Re-sending the current repositories is a no-op."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            tarball=_generate_tarball(
                "Same prompt", repos=[RepoSource(url="owner/repo", provider="github")]
            ),
            preset_metadata={
                "preset_type": "prompt",
                "prompt": "Same prompt",
                "repos": [{"url": "owner/repo", "provider": "github"}],
            },
        )
        original_tarball_path = automation.tarball_path

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "owner/repo", "provider": "github"}]},
        )

        # Assert
        assert response.status_code == 200
        assert response.json()["tarball_path"] == original_tarball_path
        preset_store.write_stream.assert_not_called()

    async def test_update_repos_on_plugin_preset_keeps_plugins(
        self, async_client, async_session, preset_store
    ):
        """A plugin preset's repositories change without touching its plugins."""
        # Arrange
        original = _generate_plugin_tarball(
            [PluginSource(source="github:owner/plugin")], "Run the plugin"
        )
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Run the plugin",
            tarball=original,
            preset_metadata={
                "preset_type": "plugin",
                "prompt": "Run the plugin",
                "plugins": [{"source": "github:owner/plugin"}],
            },
        )

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "owner/repo", "provider": "github"}]},
        )

        # Assert
        assert response.status_code == 200
        files = _tarball_files(preset_store, response.json()["tarball_path"])
        assert json.loads(files["repos_config.json"]) == [
            {"url": "owner/repo", "provider": "github"}
        ]
        with tarfile.open(fileobj=io.BytesIO(original), mode="r:gz") as tar:
            plugins_file = tar.extractfile("plugins_config.json")
            assert plugins_file is not None
            assert files["plugins_config.json"] == plugins_file.read()

    @pytest.mark.parametrize(
        "preset_metadata",
        [None, {"template": {"id": "bundle"}}, {"preset_type": "plugin_spec"}],
    )
    async def test_update_repos_on_other_automations_returns_422(
        self, async_client, async_session, preset_metadata
    ):
        """Only prompt and plugin presets clone repositories they own."""
        # Arrange — a custom bundle, a template bundle and a plugin spec.
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Not A Preset",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            preset_metadata=preset_metadata,
        )
        async_session.add(automation)
        await async_session.commit()

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "owner/repo", "provider": "github"}]},
        )

        # Assert
        assert response.status_code == 422
        assert response.json()["detail"] == (
            "Only prompt and plugin preset automations can update repos"
        )

    async def test_update_repos_rejects_an_invalid_repository(
        self, async_client, async_session, preset_store
    ):
        """Repositories are validated as on creation."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            preset_metadata={"preset_type": "prompt", "prompt": "Same prompt"},
        )

        # Act — a path with spaces is neither owner/repo nor a git URL.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "org/Web Apps/repo", "provider": "github"}]},
        )

        # Assert
        assert response.status_code == 422
        preset_store.write_stream.assert_not_called()

    async def test_update_repos_fails_when_tarball_cannot_be_rebuilt(
        self, async_client, async_session, preset_store
    ):
        """Repositories are not recorded unless the tarball will clone them."""
        # Arrange — the current tarball object is confirmed absent.
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Same prompt",
            preset_metadata={"preset_type": "prompt", "prompt": "Same prompt"},
        )
        original_tarball_path = automation.tarball_path
        preset_store.read = MagicMock(side_effect=ObjectNotFoundError("File not found"))

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"repos": [{"url": "owner/repo", "provider": "github"}]},
        )

        # Assert — nothing changed.
        assert response.status_code == 422
        await async_session.refresh(automation)
        assert automation.tarball_path == original_tarball_path
        assert automation.preset_metadata == {
            "preset_type": "prompt",
            "prompt": "Same prompt",
        }

    async def test_update_repos_as_non_creator_member_returns_403(
        self, readonly_client, async_session
    ):
        """Changing repositories edits the definition, which a member may do
        only for an automation they created."""
        # Arrange — a teammate's preset in the same organization.
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            name="Teammate Preset",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint=".venv/bin/python main.py",
            preset_metadata={"preset_type": "prompt", "prompt": "hi"},
        )
        async_session.add(automation)
        await async_session.commit()

        # Act
        response = await readonly_client.patch(
            f"/api/automation/v1/{automation.id}", json={"repos": []}
        )

        # Assert
        assert response.status_code == 403

    async def test_update_name_does_not_regenerate_preset_tarball(
        self, async_client, async_session, preset_store
    ):
        """Editing a non-prompt field leaves the baked tarball untouched."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        original_tarball_path = automation.tarball_path

        # Act — edit only the name.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Renamed"},
        )

        # Assert — name changes, tarball reference is preserved.
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Renamed"
        assert data["tarball_path"] == original_tarball_path

    async def test_update_unchanged_prompt_does_not_regenerate_tarball(
        self, async_client, async_session, preset_store
    ):
        """Re-sending the same prompt is a no-op: no tarball rebuild, no new upload."""
        # Arrange
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Same prompt"
        )
        original_tarball_path = automation.tarball_path

        # Act — PATCH the prompt with the value it already has.
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Same prompt"},
        )

        # Assert — tarball untouched and no new upload was written.
        assert response.status_code == 200
        assert response.json()["tarball_path"] == original_tarball_path
        preset_store.write_stream.assert_not_called()

    async def test_update_prompt_upload_failure_returns_500(
        self, async_client, async_session, preset_store
    ):
        """If the regenerated tarball fails to upload, the edit fails cleanly.

        A 500 is returned and the automation still points at its original
        tarball — no half-committed state leaks through.
        """
        # Arrange — make the upload step fail.
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        original_tarball_path = automation.tarball_path
        preset_store.write_stream = AsyncMock(side_effect=RuntimeError("storage down"))

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        # Assert
        assert response.status_code == 500
        await async_session.refresh(automation)
        assert automation.tarball_path == original_tarball_path

    async def test_update_prompt_transient_storage_error_fails_the_edit(
        self, async_client, async_session, preset_store
    ):
        """A transient storage error during a prompt edit fails the request.

        Previously it was swallowed as "nothing to regenerate": the PATCH
        returned 200 and updated the prompt column while the tarball kept the
        old baked prompt, so the automation silently kept running the previous
        prompt.
        """
        # Arrange — reading the current tarball fails transiently (e.g. S3 5xx).
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        preset_store.read = MagicMock(
            side_effect=FileNotFoundError("S3 read failed (ServiceUnavailable)")
        )

        # Act & Assert — the request fails (rolling back the edit in
        # production) instead of succeeding with a stale tarball.
        with pytest.raises(FileNotFoundError):
            await async_client.patch(
                f"/api/automation/v1/{automation.id}",
                json={"prompt": "Updated prompt"},
            )
        preset_store.write_stream.assert_not_called()

    async def test_update_prompt_missing_source_tarball_skips_regeneration(
        self, async_client, async_session, preset_store
    ):
        """A confirmed-missing source tarball leaves the tarball untouched.

        Only genuine absence means "not a regenerable preset": the prompt
        column still updates, but no new upload is written and the automation
        keeps its existing tarball reference.
        """
        # Arrange — the current tarball object is confirmed absent.
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        original_tarball_path = automation.tarball_path
        preset_store.read = MagicMock(side_effect=ObjectNotFoundError("File not found"))

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["prompt"] == "Updated prompt"
        assert data["tarball_path"] == original_tarball_path
        preset_store.write_stream.assert_not_called()

    async def test_failed_update_does_not_delete_current_tarball(
        self, async_client, async_session, preset_store
    ):
        """A request that fails after regeneration keeps the current tarball.

        The superseded object may only be removed once the transaction commits.
        Deleting it earlier meant a later failure rolled the automation back to
        a tarball reference whose object was already destroyed, permanently
        breaking every future dispatch (OSS-9505).
        """
        # Arrange — fail the request after the tarball has been regenerated.
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        old_upload_id = parse_internal_upload_id(automation.tarball_path)
        assert old_upload_id is not None
        old_storage_path = _build_storage_path(TEST_ORG_ID, TEST_USER_ID, old_upload_id)

        # Act
        with patch(
            "openhands.automation.router.mark_git_sync_dirty",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with pytest.raises(RuntimeError):
                await async_client.patch(
                    f"/api/automation/v1/{automation.id}",
                    json={"prompt": "Updated prompt"},
                )

        # Assert — the object the automation still points at survives.
        assert old_storage_path in preset_store._storage

    async def test_update_prompt_does_not_regenerate_from_other_org_upload(
        self, async_client, async_session, preset_store
    ):
        """Regeneration never reads or deletes an upload outside the org."""
        # Arrange — a preset automation whose tarball_path names another org's upload.
        foreign = await _seed_upload(
            async_session, user_id=OTHER_USER_ID, org_id=OTHER_ORG_ID
        )
        foreign_storage_path = foreign.storage_path
        preset_store._storage[foreign_storage_path] = _generate_tarball("Foreign")
        automation = await _seed_prompt_preset_automation(
            async_session, preset_store, "Original prompt"
        )
        automation.tarball_path = build_internal_url(foreign.id)
        await async_session.commit()

        # Act
        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"prompt": "Updated prompt"},
        )

        # Assert — the foreign upload is untouched and nothing was rebuilt.
        assert response.status_code == 200
        assert response.json()["tarball_path"] == build_internal_url(foreign.id)
        await async_session.refresh(foreign)
        assert foreign.deleted_at is None
        assert foreign_storage_path in preset_store._storage
        preset_store.write_stream.assert_not_called()

    async def test_update_tarball_path_rejects_other_users_upload(
        self, async_client, async_session
    ):
        """PATCH may only point an automation at the caller's own upload."""
        automation = await _seed_s3_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=OTHER_USER_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 403
        await async_session.refresh(automation)
        assert automation.tarball_path == "s3://bucket/code.tar.gz"

    async def test_update_tarball_path_rejects_other_org_upload(
        self, async_client, async_session
    ):
        """An upload in another org is reported as not found."""
        automation = await _seed_s3_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=OTHER_ORG_ID
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 404
        await async_session.refresh(automation)
        assert automation.tarball_path == "s3://bucket/code.tar.gz"

    @pytest.mark.parametrize("state", ["deleted", "uploading"])
    async def test_update_tarball_path_rejects_unusable_own_upload(
        self, async_client, async_session, state
    ):
        """The caller's own upload is refused while deleted or not completed."""
        automation = await _seed_s3_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        if state == "deleted":
            upload.deleted_at = utcnow()
        else:
            upload.status = UploadStatus.UPLOADING
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 400
        await async_session.refresh(automation)
        assert automation.tarball_path == "s3://bucket/code.tar.gz"

    async def test_update_tarball_path_accepts_own_completed_upload(
        self, async_client, async_session
    ):
        """The caller's own completed upload is accepted."""
        automation = await _seed_s3_automation(async_session)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 200
        assert response.json()["tarball_path"] == build_internal_url(upload.id)

    @pytest.mark.parametrize(
        "tarball_path",
        [
            "https://example.com/code.tar.gz",
            "s3://bucket/other.tar.gz",
            "gs://bucket/other.tar.gz",
        ],
    )
    async def test_update_tarball_path_accepts_external_url(
        self, async_client, async_session, tarball_path
    ):
        """External URLs keep working; they are fetched at dispatch time."""
        automation = await _seed_s3_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": tarball_path},
        )

        assert response.status_code == 200
        assert response.json()["tarball_path"] == tarball_path

    async def test_update_unchanged_tarball_path_is_not_revalidated(
        self, async_client, async_session
    ):
        """Sending back the stored tarball_path does not fail the edit.

        An unchanged value grants nothing the row does not already have, so it
        is not re-validated: the stored upload need not be owned by the editor
        or still be live.
        """
        upload = await _seed_upload(
            async_session, user_id=OTHER_USER_ID, org_id=TEST_ORG_ID
        )
        automation = await _seed_s3_automation(
            async_session, tarball_path=build_internal_url(upload.id)
        )

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Renamed", "tarball_path": build_internal_url(upload.id)},
        )

        assert response.status_code == 200
        assert response.json()["name"] == "Renamed"

    async def test_update_automation_timeout(self, async_client, async_session):
        """Can update automation timeout."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Update Timeout",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            timeout=300,
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"timeout": 120},
        )

        assert response.status_code == 200
        assert response.json()["timeout"] == 120

    async def test_update_automation_timeout_invalid(self, async_client, async_session):
        """Cannot update timeout to invalid value."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Invalid Timeout Update",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"timeout": -10},
        )

        assert response.status_code == 422

    async def test_update_automation_timeout_exceeds_max(
        self, async_client, async_session
    ):
        """Cannot update timeout to exceed the 30-minute user maximum."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Max Timeout Update",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"timeout": 1801},  # 30-minute maximum is 1800 seconds
        )

        assert response.status_code == 422


class TestDispatchAutomation:
    """Tests for POST /v1/{id}/dispatch endpoint."""

    async def test_dispatch_automation_success(
        self, async_client, async_session, local_mode
    ):
        """Dispatching an automation creates a PENDING run."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Dispatch",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch",
            headers={"X-OpenHands-Telemetry-Distinct-Id": "ph-fe-dispatcher"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["automation_id"] == str(automation.id)
        assert data["status"] == "PENDING"
        assert data["error_detail"] is None
        assert "id" in data
        assert "created_at" in data
        assert data["started_at"] is None
        assert data["completed_at"] is None
        run = await async_session.get(AutomationRun, uuid.UUID(data["id"]))
        assert run is not None
        assert run.telemetry_distinct_id == "ph-fe-dispatcher"

    async def test_dispatch_automation_not_found(self, async_client):
        """Dispatching a nonexistent automation returns 404."""
        fake_id = uuid.uuid4()

        response = await async_client.post(f"/api/automation/v1/{fake_id}/dispatch")

        assert response.status_code == 404
        assert "Automation not found" in response.json()["detail"]

    async def test_dispatch_disabled_automation_creates_manual_run(
        self, async_client, async_session
    ):
        """Manual dispatch is allowed for inactive automations."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Disabled Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            enabled=False,
            disabled_reason="auth: Invalid API key",
            disabled_detail={"kind": "auth", "threshold": 3},
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )

        assert response.status_code == 201
        data = response.json()
        assert data["automation_id"] == str(automation.id)
        assert data["status"] == "PENDING"
        assert data["trigger_source"] == "manual"
        assert data["triggered_by_user_id"] == str(TEST_USER_ID)

    async def test_dispatch_automation_deleted(self, async_client, async_session):
        """Dispatching a soft-deleted automation returns 404."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Deleted Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            deleted_at=utcnow(),
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )

        assert response.status_code == 404

    async def test_dispatch_automation_cross_org_returns_404(
        self, async_client, async_session
    ):
        """Cannot dispatch automation from another organization."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )

        assert response.status_code == 404

    async def test_dispatch_automation_multiple_runs(self, async_client, async_session):
        """Multiple dispatches create multiple independent runs."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Multiple Runs",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        resp1 = await async_client.post(f"/api/automation/v1/{automation.id}/dispatch")
        resp2 = await async_client.post(f"/api/automation/v1/{automation.id}/dispatch")

        assert resp1.status_code == 201
        assert resp2.status_code == 201

        run1 = resp1.json()
        run2 = resp2.json()

        # Each dispatch creates a unique run
        assert run1["id"] != run2["id"]
        assert run1["automation_id"] == run2["automation_id"] == str(automation.id)
        assert run1["status"] == run2["status"] == "PENDING"

    async def test_dispatch_updates_last_triggered_at(
        self, async_client, async_session
    ):
        """Dispatching updates the automation's last_triggered_at."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Trigger Update",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        assert automation.last_triggered_at is None

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )

        assert response.status_code == 201

        # Refresh from DB to verify last_triggered_at was updated
        await async_session.refresh(automation)
        assert automation.last_triggered_at is not None


class TestListAutomationRuns:
    """Tests for GET /v1/{id}/runs endpoint."""

    async def test_list_runs_empty(self, async_client, async_session):
        """Listing runs for automation with no runs returns empty list."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 200
        data = response.json()
        assert data["runs"] == []
        assert data["total"] == 0
        assert data["status_counts"] == {}

    async def test_list_runs_returns_runs(self, async_client, async_session):
        """Listing runs after dispatch shows created runs."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Dispatch a run
        dispatch_resp = await async_client.post(
            f"/api/automation/v1/{automation.id}/dispatch"
        )
        assert dispatch_resp.status_code == 201
        run_id = dispatch_resp.json()["id"]

        # List runs
        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert len(data["runs"]) == 1
        assert data["runs"][0]["id"] == run_id
        assert data["runs"][0]["automation_id"] == str(automation.id)

    async def test_list_runs_ordered_by_latest(self, async_client, async_session):
        """Runs are returned in descending order by creation time."""
        from datetime import timedelta

        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create runs with explicit different timestamps to ensure ordering
        now = utcnow()
        run_ids = []
        for i in range(3):
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
                created_at=now + timedelta(seconds=i),  # Each run 1 second later
            )
            async_session.add(run)
            await async_session.flush()
            run_ids.append(str(run.id))
        await async_session.commit()

        # List runs
        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 3

        # Verify order: latest first (reverse of creation order)
        returned_ids = [r["id"] for r in data["runs"]]
        assert returned_ids == list(reversed(run_ids))

    async def test_list_runs_pagination(self, async_client, async_session):
        """Pagination works correctly."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Dispatch 5 runs
        for _ in range(5):
            resp = await async_client.post(
                f"/api/automation/v1/{automation.id}/dispatch"
            )
            assert resp.status_code == 201

        # Get first page
        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/runs",
            params={"limit": 2, "offset": 0},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 5
        assert len(data["runs"]) == 2

        # Get second page
        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/runs",
            params={"limit": 2, "offset": 2},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 5
        assert len(data["runs"]) == 2

    async def test_list_runs_counts_by_status(self, async_client, async_session):
        """status_counts reports lifetime per-status counts, sparsely."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        # Arrange — runs across three statuses; CANCELLED/SKIPPED never occur.
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        for status in [
            AutomationRunStatus.COMPLETED,
            AutomationRunStatus.COMPLETED,
            AutomationRunStatus.FAILED,
            AutomationRunStatus.PENDING,
        ]:
            async_session.add(AutomationRun(automation_id=automation.id, status=status))
        await async_session.commit()

        # Act
        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        # Assert — only statuses with runs appear, and total is their sum.
        assert response.status_code == 200
        data = response.json()
        assert data["status_counts"] == {
            "COMPLETED": 2,
            "FAILED": 1,
            "PENDING": 1,
        }
        assert data["total"] == 4

    async def test_list_runs_counts_unaffected_by_pagination(
        self, async_client, async_session
    ):
        """status_counts stays lifetime-wide on a paginated page."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        # Arrange
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()
        for _ in range(3):
            async_session.add(
                AutomationRun(
                    automation_id=automation.id,
                    status=AutomationRunStatus.COMPLETED,
                )
            )
        await async_session.commit()

        # Act
        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/runs",
            params={"limit": 1, "offset": 1},
        )

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert len(data["runs"]) == 1
        assert data["status_counts"] == {"COMPLETED": 3}

    async def test_list_runs_not_found(self, async_client):
        """Listing runs for nonexistent automation returns 404."""
        fake_id = uuid.uuid4()

        response = await async_client.get(f"/api/automation/v1/{fake_id}/runs")

        assert response.status_code == 404
        assert "Automation not found" in response.json()["detail"]

    async def test_list_runs_cross_org_returns_404(self, async_client, async_session):
        """Cannot list runs for automation from another organization."""
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other Org Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 404

    async def test_list_runs_deleted_automation(self, async_client, async_session):
        """Listing runs for deleted automation returns 404."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Deleted Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            deleted_at=utcnow(),
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 404

    async def test_list_runs_limit_exceeds_max(self, async_client, async_session):
        """Requesting more than 100 results returns 422."""
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/runs",
            params={"limit": 101},
        )

        assert response.status_code == 422

    async def test_list_runs_default_limit_is_50(self, async_client, async_session):
        """Default limit is 50 results."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create 60 runs directly in DB
        for _ in range(60):
            run = AutomationRun(
                automation_id=automation.id,
                status=AutomationRunStatus.PENDING,
            )
            async_session.add(run)
        await async_session.commit()

        # List runs without specifying limit
        response = await async_client.get(f"/api/automation/v1/{automation.id}/runs")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 60
        assert len(data["runs"]) == 50  # Default limit


class TestBackwardCompatibility:
    """Tests ensuring existing cron triggers work with discriminated union."""

    async def test_cron_trigger_create_and_retrieve(self, async_client):
        """Existing cron triggers should still work with discriminated union."""
        # Create automation with cron trigger using S3 path (valid scheme)
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Cron Backward Compat Test",
                "trigger": {"type": "cron", "schedule": "0 0 * * *", "timezone": "UTC"},
                "tarball_path": "s3://bucket/backward-compat-test.tar.gz",
                "entrypoint": "python main.py",
            },
        )
        assert response.status_code == 201
        automation_id = response.json()["id"]

        # Verify it can be retrieved with correct trigger type
        response = await async_client.get(f"/api/automation/v1/{automation_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["trigger"]["type"] == "cron"
        assert data["trigger"]["schedule"] == "0 0 * * *"

    async def test_cron_trigger_with_s3_path(self, async_client):
        """Cron trigger with S3 path creates and retrieves correctly."""
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Cron S3 Test",
                "trigger": {"type": "cron", "schedule": "0 0 * * *", "timezone": "UTC"},
                "tarball_path": "s3://bucket/code.tar.gz",
                "entrypoint": "python main.py",
            },
        )
        assert response.status_code == 201
        automation_id = response.json()["id"]

        # Verify it can be retrieved
        response = await async_client.get(f"/api/automation/v1/{automation_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["trigger"]["type"] == "cron"
        assert data["trigger"]["schedule"] == "0 0 * * *"

    async def test_trigger_missing_type_returns_422(self, async_client):
        """Trigger without type field returns 422 (fail fast)."""
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Missing Type",
                "trigger": {"schedule": "0 0 * * *"},  # No "type" field
                "tarball_path": "s3://bucket/code.tar.gz",
                "entrypoint": "python main.py",
            },
        )
        assert response.status_code == 422


class TestCompleteRun:
    """Tests for POST /runs/{run_id}/complete endpoint."""

    async def test_complete_run_saves_conversation_id_for_completed_runs(
        self, async_client, async_session
    ):
        """Complete endpoint saves conversation_id when status is COMPLETED."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create a RUNNING run
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        # Complete it as COMPLETED with a conversation_id
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED", "conversation_id": "conv-completed-123"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "COMPLETED"
        assert data["conversation_id"] == "conv-completed-123"

        # Verify in database
        await async_session.refresh(run)
        assert run.conversation_id == "conv-completed-123"
        assert run.status == AutomationRunStatus.COMPLETED

    async def test_complete_run_uses_propagated_parent_span_context(
        self, async_client, async_session
    ):
        """Complete endpoint attaches callback span to propagated trace context."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        with patch("openhands.automation.router.span") as mock_span:
            mock_span.return_value = contextlib.nullcontext(None)
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                headers={
                    "X-OpenHands-Observability-Parent-Span-Context": "parent-context"
                },
                json={"status": "COMPLETED"},
            )

        assert response.status_code == 200
        mock_span.assert_called_once()
        assert mock_span.call_args.args[0] == "automation.callback.received"
        assert mock_span.call_args.kwargs["parent_span_context"] == "parent-context"

    async def test_complete_run_ignores_task_result_metadata_for_status_detail(
        self, async_client, async_session
    ):
        """Task result metadata is not trusted for automation disablement."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Task Outcome Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "COMPLETED",
                "blocking_factor": {
                    "kind": "config",
                    "reason": "User-defined task outcome",
                    "source": "task",
                },
                "task_outcome": {
                    "success": False,
                    "message": "User-defined incomplete state",
                    "classification": {"kind": "auth", "user_action": "settings"},
                },
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "COMPLETED"
        assert data["status_detail"] is None

        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.COMPLETED
        assert run.status_detail is None

    async def test_failed_complete_run_uses_sdk_callback_error_classification(
        self, async_client, async_session
    ):
        """Only SDK callback errors classify failed callbacks for disablement."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Callback Error Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "error": {
                    "source": "environment",
                    "code": "MissingSecret",
                    "detail": "Missing GitHub token",
                    "classification": {
                        "kind": "auth",
                        "retryable": False,
                        "user_action": "settings",
                    },
                },
                "task_outcome": {
                    "success": False,
                    "classification": {"kind": "quota", "user_action": "settings"},
                },
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "FAILED"
        assert data["status_detail"]["kind"] == "auth"
        assert data["status_detail"]["source"] == "environment"
        assert data["status_detail"]["code"] == "MissingSecret"
        assert data["status_detail"]["user_action"] == "settings"
        assert "blocking_factor" not in data["status_detail"]

        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        assert run.status_detail is not None
        assert run.status_detail["kind"] == "auth"
        assert run.status_detail["source"] == "environment"

    async def test_failed_complete_run_ignores_task_outcome_without_sdk_error(
        self, async_client, async_session
    ):
        """User-defined task outcomes alone remain generic execution failures."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Generic Failure Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "task_outcome": {
                    "success": False,
                    "message": "User-defined failed task",
                    "classification": {"kind": "auth", "user_action": "settings"},
                },
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "FAILED"
        assert data["error_detail"] == "Completion callback reported failure"
        assert data["status_detail"]["kind"] == "execution_error"
        assert data["status_detail"]["source"] == "sdk_callback"
        assert "user_action" not in data["status_detail"]

        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        assert run.status_detail is not None
        assert run.status_detail["kind"] == "execution_error"

    async def test_complete_run_stores_finish_tool_response_metadata(
        self, async_client, async_session, monkeypatch
    ):
        """Complete endpoint stores the raw latest FinishTool response."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            run_metadata={"existing": "value"},
        )
        async_session.add(run)
        await async_session.commit()

        async def fake_fetch_latest_finish_tool_response_for_run(
            callback_run, conversation_id
        ):
            assert callback_run.id == run.id
            assert conversation_id == "conv-outcome-123"
            return {
                "status": "success",
                "outcome_summary": "Completed all requested work.",
                "confidence": 0.95,
                "terminal_reason": "finish_action",
            }

        monkeypatch.setattr(
            "openhands.automation.router.fetch_latest_finish_tool_response_for_run",
            fake_fetch_latest_finish_tool_response_for_run,
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED", "conversation_id": "conv-outcome-123"},
        )

        assert response.status_code == 200
        finish_tool_response = response.json()["run_metadata"]["finish_tool_response"]
        assert finish_tool_response == {
            "status": "success",
            "outcome_summary": "Completed all requested work.",
            "confidence": 0.95,
            "terminal_reason": "finish_action",
        }

        await async_session.refresh(run)
        assert run.run_metadata is not None
        assert run.run_metadata["existing"] == "value"
        assert run.run_metadata["finish_tool_response"]["status"] == "success"

        assert run.status == AutomationRunStatus.COMPLETED

    async def test_complete_run_saves_conversation_id_for_failed_runs(
        self, async_client, async_session
    ):
        """Complete endpoint saves conversation_id when status is FAILED."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create a RUNNING run
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        # Complete it as FAILED with a conversation_id and error
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": "conv-failed-456",
                "error": "Test error message",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "FAILED"
        assert data["conversation_id"] == "conv-failed-456"
        assert data["error_detail"] == "Test error message"

        # Verify in database
        await async_session.refresh(run)
        assert run.conversation_id == "conv-failed-456"
        assert run.status == AutomationRunStatus.FAILED
        assert run.error_detail == "Test error message"

    async def test_complete_run_without_conversation_id(
        self, async_client, async_session
    ):
        """Complete endpoint works without conversation_id."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create a RUNNING run
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        # Complete without conversation_id
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "COMPLETED"
        assert data["conversation_id"] is None

    async def test_complete_run_failed_with_structured_sdk_error(
        self, async_client, async_session
    ):
        """Complete endpoint accepts SDK ConversationErrorEvent callback errors."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": "conv-structured-789",
                "error": {
                    "source": "environment",
                    "code": "RuntimeError",
                    "detail": "script crashed",
                    "classification": {"kind": "unknown", "retryable": False},
                },
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "FAILED"
        assert data["conversation_id"] == "conv-structured-789"
        assert (
            data["error_detail"]
            == "RuntimeError: script crashed [kind=unknown, source=environment]"
        )
        assert data["status_detail"]["phase"] == "callback"
        assert data["status_detail"]["kind"] == "unknown"
        assert data["status_detail"]["source"] == "environment"

        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        assert (
            run.error_detail
            == "RuntimeError: script crashed [kind=unknown, source=environment]"
        )
        assert run.status_detail is not None
        assert run.status_detail["phase"] == "callback"
        assert run.status_detail["kind"] == "unknown"

    async def test_complete_run_keeps_sandbox_until_buffered_events_flush(
        self, async_client, async_session
    ):
        """The agent server posts a partial event batch only after 30 s idle.

        Neither a deletion nor a pause may start before then, or the app
        server's copy of the conversation loses its last events (#616).
        """
        import asyncio
        from datetime import timedelta

        from openhands.automation.models import AutomationRun, AutomationRunStatus

        agent_server_flush_delay = timedelta(seconds=30)

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Default Cleanup",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-default",
        )
        async_session.add(run)
        await async_session.commit()

        with (
            patch(
                "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
            ) as mock_cleanup,
            patch(
                "openhands.automation.router.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )
            await asyncio.sleep(0)

        assert response.status_code == 200
        mock_cleanup.assert_not_called()
        mock_pause.assert_not_called()

        await async_session.refresh(run)
        assert run.completed_at is not None
        assert run.sandbox_cleanup_due_at is not None
        assert run.sandbox_cleanup_due_at > run.completed_at + agent_server_flush_delay

    async def test_complete_run_keep_alive_true_does_not_cleanup_sandbox(
        self, async_client, async_session
    ):
        """keep_alive=true leaves cleanup to the runtime TTL reaper."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Keep Alive",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            keep_alive=True,
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-keep-alive",
        )
        async_session.add(run)
        await async_session.commit()

        with patch(
            "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
        ) as mock_cleanup:
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )

        assert response.status_code == 200
        mock_cleanup.assert_not_called()

    async def test_complete_run_leaves_a_shared_sandbox_alone(
        self, async_client, async_session
    ):
        """A sandbox other conversations use is not paused, deleted or booked."""
        import asyncio

        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Shared Sandbox",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-shared",
            sandbox_shared=True,
        )
        async_session.add(run)
        await async_session.commit()

        with (
            patch(
                "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
            ) as mock_cleanup,
            patch(
                "openhands.automation.router.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )
            await asyncio.sleep(0)

        assert response.status_code == 200
        mock_cleanup.assert_not_called()
        mock_pause.assert_not_called()
        await async_session.refresh(run)
        assert run.sandbox_cleanup_due_at is None

    async def test_complete_run_without_flush_grace_deletes_at_once(
        self, async_client, async_session, monkeypatch
    ):
        """With no grace and no delay, keep_alive=false deletes the sandbox now."""
        import asyncio

        from openhands.automation.config import get_config
        from openhands.automation.models import (
            AutomationRun,
            AutomationRunStatus,
        )

        monkeypatch.setattr(
            get_config().service, "sandbox_event_flush_grace_seconds", 0
        )

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Immediate Cleanup",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            keep_alive=False,
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-immediate",
        )
        async_session.add(run)
        await async_session.commit()

        with patch(
            "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
        ) as mock_cleanup:
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )
            await asyncio.sleep(0)

        assert response.status_code == 200
        mock_cleanup.assert_awaited_once()

        await async_session.refresh(run)
        assert run.sandbox_cleanup_due_at is None

    async def test_complete_run_with_cleanup_delay_pauses_and_stamps_due_at(
        self, async_client, async_session, monkeypatch
    ):
        """A configured delay pauses the sandbox and books its deletion.

        The pause waits out the flush grace: a paused agent server cannot post
        its buffered events either.
        """
        import asyncio
        from datetime import timedelta

        from openhands.automation.config import get_config
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        monkeypatch.setattr(get_config().service, "sandbox_cleanup_delay_seconds", 600)
        monkeypatch.setattr(
            get_config().service, "sandbox_event_flush_grace_seconds", 1
        )
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Deferred Cleanup",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-deferred",
        )
        async_session.add(run)
        await async_session.commit()

        with (
            patch(
                "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
            ) as mock_cleanup,
            patch(
                "openhands.automation.router.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )
            await asyncio.sleep(0.5)
            mock_pause.assert_not_called()
            await asyncio.sleep(1)

        assert response.status_code == 200
        mock_pause.assert_awaited_once_with(
            api_url=get_config().service.openhands_api_base_url,
            api_key="test-api-key",
            sandbox_id="sandbox-deferred",
            run_id=str(run.id),
        )
        mock_cleanup.assert_not_called()

        await async_session.refresh(run)
        assert run.completed_at is not None
        assert run.sandbox_cleanup_due_at == run.completed_at + timedelta(seconds=600)

    async def test_complete_run_keep_alive_true_ignores_cleanup_delay(
        self, async_client, async_session, monkeypatch
    ):
        """keep_alive=true still leaves the sandbox alone: no pause, no booking."""
        from openhands.automation.config import get_config
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        monkeypatch.setattr(get_config().service, "sandbox_cleanup_delay_seconds", 600)
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Keep Alive With Delay",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            keep_alive=True,
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
            sandbox_id="sandbox-kept",
        )
        async_session.add(run)
        await async_session.commit()

        with (
            patch(
                "openhands.automation.router.cleanup_sandbox", new_callable=AsyncMock
            ) as mock_cleanup,
            patch(
                "openhands.automation.router.pause_sandbox", new_callable=AsyncMock
            ) as mock_pause,
        ):
            response = await async_client.post(
                f"/api/automation/v1/runs/{run.id}/complete",
                json={"status": "COMPLETED"},
            )

        assert response.status_code == 200
        mock_pause.assert_not_called()
        mock_cleanup.assert_not_called()

        await async_session.refresh(run)
        assert run.sandbox_cleanup_due_at is None

    async def test_complete_run_not_running_returns_409(
        self, async_client, async_session
    ):
        """Complete endpoint returns 409 if run is not in RUNNING state."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        # Create a PENDING run (not RUNNING)
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.PENDING,
        )
        async_session.add(run)
        await async_session.commit()

        # Try to complete it
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 409
        assert "PENDING" in response.json()["detail"]

    async def _running_run(self, async_session):
        """Create an automation with a single RUNNING run."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()
        return run

    async def _seed_running_run(self, async_session, preset_metadata):
        """A RUNNING run on an automation carrying the given preset metadata."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Template Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            preset_metadata=preset_metadata,
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(run)
        await async_session.commit()
        return automation, run

    async def test_complete_run_saves_cost(self, async_client, async_session):
        """Complete endpoint stores the accumulated LLM cost reported by the SDK."""
        run = await self._running_run(async_session)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED", "cost": 0.4213},
        )

        assert response.status_code == 200
        assert response.json()["cost"] == 0.4213
        await async_session.refresh(run)
        assert run.cost == 0.4213

    async def test_complete_run_saves_cost_for_failed_runs(
        self, async_client, async_session
    ):
        """Failed runs record their cost too — they still spent money."""
        run = await self._running_run(async_session)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "FAILED", "error": "boom", "cost": 1.5},
        )

        assert response.status_code == 200
        assert response.json()["cost"] == 1.5

    async def test_complete_run_without_cost_leaves_it_unset(
        self, async_client, async_session
    ):
        """Callbacks from SDK versions that don't report cost still succeed."""
        run = await self._running_run(async_session)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        assert response.json()["cost"] is None
        await async_session.refresh(run)
        assert run.cost is None

    async def _terminal_run(self, async_session, status, error_detail=None):
        """Create an automation with a run already in a terminal state."""
        from openhands.automation.models import AutomationRun

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=status,
            error_detail=error_detail,
            completed_at=utcnow(),
        )
        async_session.add(run)
        await async_session.commit()
        return run

    async def test_complete_run_reconciles_watchdog_timeout_with_late_success(
        self, async_client, async_session
    ):
        """A COMPLETED callback overrides a watchdog-authored timeout FAILED."""
        from openhands.automation.models import AutomationRunStatus

        run = await self._terminal_run(
            async_session,
            AutomationRunStatus.FAILED,
            error_detail="Timed out: Command still running",
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "COMPLETED",
                "conversation_id": "conv-late-999",
                "cost": 0.25,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "COMPLETED"
        assert data["error_detail"] is None

        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.COMPLETED
        assert run.error_detail is None
        assert run.conversation_id == "conv-late-999"
        assert run.cost == 0.25

    async def test_complete_run_late_failure_does_not_reconcile(
        self, async_client, async_session
    ):
        """Only proof of success reconciles; a late FAILED callback still 409s."""
        from openhands.automation.models import AutomationRunStatus

        run = await self._terminal_run(
            async_session,
            AutomationRunStatus.FAILED,
            error_detail="Timed out: Command still running",
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "FAILED", "error": "wrapper crashed"},
        )

        assert response.status_code == 409
        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        assert run.error_detail == "Timed out: Command still running"

    async def test_complete_run_does_not_reconcile_dispatcher_failure(
        self, async_client, async_session
    ):
        """FAILED states not authored by the watchdog keep their 409."""
        from openhands.automation.models import AutomationRunStatus

        run = await self._terminal_run(
            async_session,
            AutomationRunStatus.FAILED,
            error_detail="Internal error",
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 409
        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        assert run.error_detail == "Internal error"

    async def test_complete_run_does_not_reconcile_cancelled_run(
        self, async_client, async_session
    ):
        """A cancelled run stays cancelled even if a success callback arrives."""
        from openhands.automation.models import AutomationRunStatus

        run = await self._terminal_run(async_session, AutomationRunStatus.CANCELLED)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 409
        assert "CANCELLED" in response.json()["detail"]
        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.CANCELLED

    async def test_first_completed_run_records_success_outcome(
        self, async_client, async_session
    ):
        """The first completed run stamps a one-time success outcome."""
        automation, run = await self._seed_running_run(
            async_session,
            {
                "preset_type": "prompt",
                "prompt": "p",
                "template": {"id": "tpl", "version": "1.2.0"},
            },
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        await async_session.refresh(automation)
        metadata = automation.preset_metadata
        assert metadata is not None
        first_run = metadata["first_run"]
        assert first_run["status"] == "success"
        assert first_run["failure_stage"] is None
        assert first_run["template_version"] == "1.2.0"
        assert first_run["recorded_at"]

    async def test_first_failed_run_records_execution_failure_stage(
        self, async_client, async_session
    ):
        """A first-run failure records the stage, and nothing sensitive."""
        automation, run = await self._seed_running_run(
            async_session,
            {
                "preset_type": "prompt",
                "prompt": "p",
                "template": {"id": "tpl", "version": "1.2.0"},
            },
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "FAILED", "error": "secret stack trace"},
        )

        assert response.status_code == 200
        await async_session.refresh(automation)
        metadata = automation.preset_metadata
        assert metadata is not None
        first_run = metadata["first_run"]
        assert first_run["status"] == "failure"
        assert first_run["failure_stage"] == "execution"
        # The record carries no error text or prompt by construction.
        assert set(first_run) == {
            "status",
            "failure_stage",
            "template_version",
            "recorded_at",
        }

    async def test_first_run_outcome_is_not_overwritten_by_later_runs(
        self, async_client, async_session
    ):
        """Only the first terminal run records; later outcomes leave it alone."""
        from openhands.automation.models import AutomationRun, AutomationRunStatus

        automation, run = await self._seed_running_run(
            async_session,
            {
                "preset_type": "prompt",
                "prompt": "p",
                "template": {"id": "tpl", "version": "1.2.0"},
            },
        )
        first = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "FAILED", "error": "boom"},
        )
        assert first.status_code == 200
        second_run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.RUNNING,
        )
        async_session.add(second_run)
        await async_session.commit()

        second = await async_client.post(
            f"/api/automation/v1/runs/{second_run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert second.status_code == 200
        await async_session.refresh(automation)
        metadata = automation.preset_metadata
        assert metadata is not None
        assert metadata["first_run"]["status"] == "failure"

    async def test_run_completion_without_template_records_no_outcome(
        self, async_client, async_session
    ):
        """Automations without template provenance never record a first run."""
        automation, run = await self._seed_running_run(
            async_session,
            {"preset_type": "prompt", "prompt": "p"},
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        await async_session.refresh(automation)
        metadata = automation.preset_metadata
        assert metadata is not None
        assert "first_run" not in metadata


class TestReportRunPhase:
    """Tests for POST /runs/{run_id}/phase endpoint."""

    async def _seed_run(self, async_session, status, *, user_id=None, org_id=None):
        """Create an automation + run in the given status; returns the run."""
        from openhands.automation.models import AutomationRunStatus

        automation = Automation(
            user_id=user_id or TEST_USER_ID,
            org_id=org_id or TEST_ORG_ID,
            name="Phase Test Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus(status),
        )
        async_session.add(run)
        await async_session.commit()
        return run

    async def test_report_phase_updates_in_flight_run(
        self, async_client, async_session
    ):
        """A phase posted while the run is RUNNING is stored and returned."""
        run = await self._seed_run(async_session, "RUNNING")

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": "Cloning repositories"},
        )

        assert response.status_code == 200
        assert response.json()["current_phase"] == "Cloning repositories"
        await async_session.refresh(run)
        assert run.current_phase == "Cloning repositories"

    async def test_report_phase_returns_409_for_terminal_run(
        self, async_client, async_session
    ):
        """A phase posted after the run reached a terminal state is rejected."""
        run = await self._seed_run(async_session, "COMPLETED")

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": "Too late"},
        )

        assert response.status_code == 409
        await async_session.refresh(run)
        assert run.current_phase is None

    async def test_report_phase_normalizes_control_characters_and_whitespace(
        self, async_client, async_session
    ):
        """Control chars/newlines and whitespace runs collapse to single spaces."""
        run = await self._seed_run(async_session, "RUNNING")

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": " Checking\nout\tPR   #123 "},
        )

        assert response.status_code == 200
        assert response.json()["current_phase"] == "Checking out PR #123"

    async def test_report_phase_rejects_blank_phase(self, async_client, async_session):
        """A phase that is empty after normalization fails validation."""
        run = await self._seed_run(async_session, "RUNNING")

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": " \n\t "},
        )

        assert response.status_code == 422

    async def test_report_phase_for_unknown_run_returns_404(self, async_client):
        """Reporting a phase on a run that does not exist returns 404."""
        response = await async_client.post(
            f"/api/automation/v1/runs/{uuid.uuid4()}/phase",
            json={"phase": "Ghost"},
        )

        assert response.status_code == 404

    async def test_report_phase_for_other_users_run_returns_403(
        self, async_client, async_session
    ):
        """Reporting a phase on another user's run is forbidden."""
        run = await self._seed_run(
            async_session, "RUNNING", user_id=OTHER_USER_ID, org_id=OTHER_ORG_ID
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": "Sneaky"},
        )

        assert response.status_code == 403

    async def test_last_phase_is_preserved_after_completion(
        self, async_client, async_session
    ):
        """Completion keeps the last reported phase (unlike status_detail)."""
        run = await self._seed_run(async_session, "RUNNING")
        await async_client.post(
            f"/api/automation/v1/runs/{run.id}/phase",
            json={"phase": "Running QA checks"},
        )

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        assert response.json()["current_phase"] == "Running QA checks"
        await async_session.refresh(run)
        assert run.current_phase == "Running QA checks"


class TestRegisterRunConversation:
    """Tests for POST /runs/{run_id}/conversation (issue #330)."""

    CONVERSATION_ID = "0a1b2c3d-0000-4000-8000-000000000330"

    async def _seed_run(
        self, async_session, status, *, user_id=None, org_id=None, **values
    ):
        from openhands.automation.models import AutomationRunStatus

        automation = Automation(
            user_id=user_id or TEST_USER_ID,
            org_id=org_id or TEST_ORG_ID,
            name="Conversation Link Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus(status),
            **values,
        )
        async_session.add(run)
        await async_session.commit()
        return run

    async def _register(self, async_client, run_id, conversation_id):
        return await async_client.post(
            f"/api/automation/v1/runs/{run_id}/conversation",
            json={"conversation_id": conversation_id},
        )

    async def test_links_a_running_run_and_changes_nothing_else(
        self, async_client, async_session
    ):
        run = await self._seed_run(async_session, "RUNNING", current_phase="Working")

        response = await self._register(async_client, run.id, self.CONVERSATION_ID)

        assert response.status_code == 200
        assert response.json()["conversation_id"] == self.CONVERSATION_ID
        await async_session.refresh(run)
        assert run.conversation_id == self.CONVERSATION_ID
        assert run.status.value == "RUNNING"
        assert run.completed_at is None
        assert run.cost is None
        assert run.sandbox_cleanup_due_at is None
        assert run.current_phase == "Working"

    async def test_the_same_conversation_again_is_a_no_op(
        self, async_client, async_session
    ):
        """The dispatcher may have linked it already when the app server started it."""
        run = await self._seed_run(
            async_session, "RUNNING", conversation_id=self.CONVERSATION_ID
        )

        response = await self._register(async_client, run.id, self.CONVERSATION_ID)

        assert response.status_code == 200
        assert response.json()["conversation_id"] == self.CONVERSATION_ID

    async def test_a_different_conversation_is_a_conflict(
        self, async_client, async_session
    ):
        run = await self._seed_run(
            async_session, "RUNNING", conversation_id=self.CONVERSATION_ID
        )

        response = await self._register(async_client, run.id, "other-conversation")

        assert response.status_code == 409
        assert "another conversation" in response.json()["detail"]
        await async_session.refresh(run)
        assert run.conversation_id == self.CONVERSATION_ID

    @pytest.mark.parametrize("status", ["PENDING", "COMPLETED", "FAILED", "CANCELLED"])
    async def test_a_run_that_is_not_running_is_a_conflict(
        self, async_client, async_session, status
    ):
        run = await self._seed_run(async_session, status)

        response = await self._register(async_client, run.id, self.CONVERSATION_ID)

        assert response.status_code == 409
        assert f"Run is {status}" in response.json()["detail"]
        await async_session.refresh(run)
        assert run.conversation_id is None

    @pytest.mark.parametrize(
        "conversation_id",
        ["", "../../api/sandboxes", "conv id", "a" * 256, "conv/1"],
        ids=["empty", "traversal", "space", "too-long", "slash"],
    )
    async def test_an_id_that_is_not_a_conversation_id_is_refused(
        self, async_client, async_session, conversation_id
    ):
        """The id is later put in agent-server and app-server URLs."""
        run = await self._seed_run(async_session, "RUNNING")

        response = await self._register(async_client, run.id, conversation_id)

        assert response.status_code == 422
        await async_session.refresh(run)
        assert run.conversation_id is None

    async def test_an_unknown_run_is_404(self, async_client):
        response = await self._register(
            async_client, uuid.uuid4(), self.CONVERSATION_ID
        )

        assert response.status_code == 404

    async def test_another_users_run_is_403(self, async_client, async_session):
        run = await self._seed_run(
            async_session, "RUNNING", user_id=OTHER_USER_ID, org_id=OTHER_ORG_ID
        )

        response = await self._register(async_client, run.id, self.CONVERSATION_ID)

        assert response.status_code == 403
        await async_session.refresh(run)
        assert run.conversation_id is None

    async def test_a_completion_without_an_id_keeps_the_early_link(
        self, async_client, async_session
    ):
        """Older runners and custom tarballs often send no conversation_id."""
        run = await self._seed_run(async_session, "RUNNING")
        await self._register(async_client, run.id, self.CONVERSATION_ID)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED"},
        )

        assert response.status_code == 200
        await async_session.refresh(run)
        assert run.status.value == "COMPLETED"
        assert run.conversation_id == self.CONVERSATION_ID

    async def test_the_completion_callback_still_reports_the_final_conversation(
        self, async_client, async_session
    ):
        run = await self._seed_run(async_session, "RUNNING")
        await self._register(async_client, run.id, self.CONVERSATION_ID)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={"status": "COMPLETED", "conversation_id": "final-conversation"},
        )

        assert response.status_code == 200
        await async_session.refresh(run)
        assert run.conversation_id == "final-conversation"


class TestDownloadTarball:
    """Tests for GET /{automation_id}/tarball endpoint."""

    @pytest.mark.parametrize(
        ("name", "sanitized_name", "fallback_name"),
        [
            ("My Automation", "My Automation", "My Automation"),
            ("Monday — review", "Monday — review", "Monday review"),
            ("Robot 🤖", "Robot 🤖", "Robot"),
            ("自动化", "自动化", "automation"),
            ("Café", "Café", "Cafe"),
            ("\"/\\\x00\x1f\x7f\r\nCafé 🤖;%'", "Café 🤖;%'", "Cafe ;%'"),
            ('"\\/\x00\n\r\t\x1f\x7f', "automation", "automation"),
            (
                "\uff02;filename*=UTF-8''spoofed",
                "\uff02;filename*=UTF-8''spoofed",
                ";filename*=UTF-8''spoofed",
            ),
            ("a\uff3cb\ufe68c\u2100d", "a\uff3cb\ufe68c\u2100d", "abcacd"),
        ],
        ids=[
            "ascii",
            "em-dash",
            "emoji",
            "cjk",
            "latin-1",
            "mixed",
            "empty",
            "nfkd-quote",
            "nfkd-solidus",
        ],
    )
    async def test_internal_url_encodes_download_filename(
        self, name, sanitized_name, fallback_name, mock_authenticated_user
    ):
        """Download names round-trip safely without changing the stored archive."""
        from openhands.automation.router import download_automation_tarball

        upload = TarballUpload(
            id=uuid.uuid4(),
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="test-tarball",
            status=UploadStatus.COMPLETED,
            storage_path="uploads/test/download.tar",
        )
        automation = Automation(
            id=uuid.uuid4(),
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name=name,
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=build_internal_url(upload.id),
            entrypoint="python main.py",
        )
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            content = b'print("hello")\n'
            member = tarfile.TarInfo("main.py")
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
        tarball_bytes = archive.getvalue()
        store = MagicMock()
        store.read.return_value = tarball_bytes
        result = MagicMock()
        result.scalars.return_value.first.return_value = upload
        session = AsyncMock()
        session.execute.return_value = result

        with patch(
            "openhands.automation.router._get_org_automation",
            new_callable=AsyncMock,
            return_value=automation,
        ):
            response = await download_automation_tarball(
                automation_id=automation.id,
                user=mock_authenticated_user,
                session=session,
                file_store=store,
            )

        assert response.status_code == 200
        assert response.body == tarball_bytes
        assert response.headers["content-type"] == "application/x-tar"
        store.read.assert_called_once_with(upload.storage_path)
        disposition = response.headers["content-disposition"]
        assert disposition.isascii()
        fallback_part, separator, extended = disposition.partition("; filename*=")
        fallback = re.fullmatch(r'attachment; filename="([^"\\/]+)"', fallback_part)
        assert fallback is not None
        assert all(32 <= ord(char) < 127 for char in fallback.group(1))
        assert fallback.group(1) == f"{fallback_name}.tar"
        if sanitized_name.isascii():
            assert separator == ""
        else:
            assert separator
            charset, language, encoded = extended.split("'", 2)
            assert charset.lower() == "utf-8"
            assert language == ""
            assert unquote_to_bytes(encoded).decode("utf-8") == f"{sanitized_name}.tar"

    async def test_internal_url_returns_tarball_bytes(
        self, async_client, async_session
    ):
        """Tarball bytes are returned for a completed internal upload."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.models import TarballUpload, UploadStatus
        from openhands.automation.storage import get_file_store

        upload = TarballUpload(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="test-tarball",
            status=UploadStatus.COMPLETED,
            storage_path=f"uploads/{TEST_ORG_ID}/{TEST_USER_ID}/upload.tar",
        )
        async_session.add(upload)
        await async_session.commit()

        tarball_bytes = b"fake tarball content"
        mock_store = MagicMock()
        mock_store.read.return_value = tarball_bytes
        app.dependency_overrides[get_file_store] = lambda: mock_store

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="My Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=f"oh-internal://uploads/{upload.id}",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 200
        assert response.content == tarball_bytes
        assert response.headers["content-type"] == "application/x-tar"
        assert 'filename="My Automation.tar"' in response.headers["content-disposition"]
        mock_store.read.assert_called_once_with(upload.storage_path)

    async def test_internal_url_other_org_upload_returns_404(
        self, async_client, async_session
    ):
        """An upload outside the automation's org is never served."""
        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        upload = await _seed_upload(
            async_session, user_id=OTHER_USER_ID, org_id=OTHER_ORG_ID
        )
        mock_store = MagicMock()
        mock_store.read.return_value = b"other org tarball"
        app.dependency_overrides[get_file_store] = lambda: mock_store
        automation = await _seed_s3_automation(
            async_session, tarball_path=build_internal_url(upload.id)
        )

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 404
        mock_store.read.assert_not_called()

    async def test_internal_url_upload_deleted_returns_404(
        self, async_client, async_session
    ):
        """404 is returned when the referenced internal upload has been soft-deleted."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.models import TarballUpload, UploadStatus
        from openhands.automation.storage import get_file_store

        upload = TarballUpload(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="deleted-upload",
            status=UploadStatus.COMPLETED,
            storage_path="uploads/test/deleted.tar",
            deleted_at=utcnow(),
        )
        async_session.add(upload)
        await async_session.commit()

        app.dependency_overrides[get_file_store] = lambda: MagicMock()

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="My Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=f"oh-internal://uploads/{upload.id}",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 404
        assert "deleted" in response.json()["detail"].lower()

    async def test_internal_url_file_missing_from_storage_returns_404(
        self, async_client, async_session
    ):
        """404 is returned when the file is missing from the storage backend."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.models import TarballUpload, UploadStatus
        from openhands.automation.storage import get_file_store

        upload = TarballUpload(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="missing-file",
            status=UploadStatus.COMPLETED,
            storage_path="uploads/test/missing.tar",
        )
        async_session.add(upload)
        await async_session.commit()

        mock_store = MagicMock()
        mock_store.read.side_effect = FileNotFoundError("file not found")
        app.dependency_overrides[get_file_store] = lambda: mock_store

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="My Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=f"oh-internal://uploads/{upload.id}",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 404
        assert "not found in storage" in response.json()["detail"]

    async def test_https_url_returns_redirect(self, async_client, async_session):
        """302 redirect is returned for an https:// tarball URL."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        app.dependency_overrides[get_file_store] = lambda: MagicMock()

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="External Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="https://example.com/tarball.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/tarball",
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["location"] == "https://example.com/tarball.tar.gz"

    async def test_s3_url_returns_422(self, async_client, async_session):
        """422 is returned for an s3:// tarball URL that cannot be proxied."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        app.dependency_overrides[get_file_store] = lambda: MagicMock()

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="S3 Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://my-bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 422
        assert "s3" in response.json()["detail"]

    async def test_automation_not_found_returns_404(self, async_client):
        """404 is returned for an unknown automation ID."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        app.dependency_overrides[get_file_store] = lambda: MagicMock()

        response = await async_client.get(f"/api/automation/v1/{uuid.uuid4()}/tarball")

        assert response.status_code == 404

    async def test_http_url_returns_redirect(self, async_client, async_session):
        """302 redirect is returned for an http:// tarball URL."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        app.dependency_overrides[get_file_store] = lambda: MagicMock()

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="HTTP External Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="http://example.com/tarball.tar.gz",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/tarball",
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["location"] == "http://example.com/tarball.tar.gz"

    async def test_internal_url_sanitizes_filename(self, async_client, async_session):
        """Control characters and path separators in automation name are stripped."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.models import TarballUpload, UploadStatus
        from openhands.automation.storage import get_file_store

        upload = TarballUpload(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="test-tarball",
            status=UploadStatus.COMPLETED,
            storage_path=f"uploads/{TEST_ORG_ID}/{TEST_USER_ID}/upload.tar",
        )
        async_session.add(upload)
        await async_session.commit()

        mock_store = MagicMock()
        mock_store.read.return_value = b"fake tarball"
        app.dependency_overrides[get_file_store] = lambda: mock_store

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name='My"Auto/mation\nName',
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=f"oh-internal://uploads/{upload.id}",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 200
        disposition = response.headers["content-disposition"]
        # Extract just the filename value (between the wrapper quotes)
        filename = disposition.split('filename="')[1].rstrip('"')
        assert "\n" not in filename
        assert "\r" not in filename
        assert '"' not in filename
        assert "/" not in filename

    async def test_internal_url_storage_error_returns_500(
        self, async_client, async_session
    ):
        """500 is returned when the storage backend raises an unexpected error."""
        from unittest.mock import MagicMock

        from openhands.automation.app import app
        from openhands.automation.models import TarballUpload, UploadStatus
        from openhands.automation.storage import get_file_store

        upload = TarballUpload(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="error-upload",
            status=UploadStatus.COMPLETED,
            storage_path="uploads/test/error.tar",
        )
        async_session.add(upload)
        await async_session.commit()

        mock_store = MagicMock()
        mock_store.read.side_effect = OSError("disk full")
        app.dependency_overrides[get_file_store] = lambda: mock_store

        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="My Automation",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=f"oh-internal://uploads/{upload.id}",
            entrypoint="uv run script.py",
        )
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.get(f"/api/automation/v1/{automation.id}/tarball")

        assert response.status_code == 500
        assert "retrieve" in response.json()["detail"].lower()


class TestCreateAsServiceAccount:
    """POST /v1 with ``run_as_user_id``: the automation is owned by a service account.

    ``async_client`` holds ``manage_automations``; ``enterprise_api`` answers the
    membership lookup the service makes before accepting the owner.
    """

    SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")

    def _body(self, **overrides):
        return {
            "name": "SA automation",
            "trigger": {"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            "tarball_path": "s3://bucket/code.tar.gz",
            "entrypoint": "uv run script.py",
            "run_as_user_id": str(self.SA_ID),
            **overrides,
        }

    async def test_create_as_service_account_sets_run_as(
        self, async_client, enterprise_api
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)

        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 201
        assert response.json()["user_id"] == str(self.SA_ID)
        assert response.json()["run_as_kind"] == "service"
        assert response.json()["created_by_user_id"] == str(TEST_USER_ID)
        lookup = enterprise_api.requests[0]
        assert lookup.url.path == (
            f"/api/service/users/{self.SA_ID}/orgs/{TEST_ORG_ID}/membership"
        )
        assert lookup.headers["X-Service-API-Key"] == "test-service-key"

    async def test_omitted_run_as_is_the_caller(self, async_client, enterprise_api):
        body = self._body()
        del body["run_as_user_id"]

        response = await async_client.post("/api/automation/v1", json=body)

        assert response.status_code == 201
        assert response.json()["user_id"] == str(TEST_USER_ID)
        assert response.json()["run_as_kind"] == "user"
        assert response.json()["created_by_user_id"] == str(TEST_USER_ID)
        assert enterprise_api.requests == []

    async def test_create_as_sa_without_manage_returns_403(
        self, readonly_client, async_session
    ):
        response = await readonly_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 403

    async def test_sa_caller_cannot_create_an_automation(
        self, service_account_client, async_session
    ):
        """A run's own key must not start new automations that run as itself:
        every automation needs a human creator."""
        body = self._body()
        del body["run_as_user_id"]

        response = await service_account_client.post("/api/automation/v1", json=body)

        assert response.status_code == 403
        assert (await async_session.scalar(select(func.count(Automation.id)))) == 0

    async def test_sa_caller_cannot_create_a_preset_automation(
        self, service_account_client
    ):
        response = await service_account_client.post(
            "/api/automation/v1/preset/prompt",
            json={
                "name": "SA preset",
                "prompt": "Say hi",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        )

        assert response.status_code == 403

    async def test_sa_caller_cannot_create_a_plugin_preset_automation(
        self, service_account_client
    ):
        response = await service_account_client.post(
            "/api/automation/v1/preset/plugin",
            json={
                "name": "SA plugin preset",
                "prompt": "Say hi",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                "plugins": [{"source": "github:OpenHands/extensions", "ref": "a" * 40}],
            },
        )

        assert response.status_code == 403

    async def test_sa_caller_cannot_create_a_plugin_spec_automation(
        self, service_account_client
    ):
        response = await service_account_client.post(
            "/api/automation/v1/plugin-spec",
            json={
                "name": "SA plugin spec",
                "plugin": {"source": "github:OpenHands/extensions", "ref": "a" * 40},
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        )

        assert response.status_code == 403

    async def test_sa_caller_gets_403_for_a_template_the_org_already_has(
        self, service_account_client, async_session
    ):
        """The refusal comes before the template lookup, not a 200 replay."""
        async_session.add(
            Automation(
                user_id=TEST_USER_ID,
                org_id=TEST_ORG_ID,
                name="From template",
                trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
                tarball_path="s3://bucket/code.tar.gz",
                entrypoint="uv run script.py",
                preset_metadata={"template": {"id": "tpl-known", "version": "1"}},
            )
        )
        await async_session.commit()
        body = self._body(template={"id": "tpl-known", "version": "1"})
        del body["run_as_user_id"]

        response = await service_account_client.post("/api/automation/v1", json=body)

        assert response.status_code == 403

    async def test_sa_caller_cannot_edit_the_automation_it_runs(
        self, service_account_client, async_session
    ):
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Runs as SA",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
            run_as_kind=AutomationRunAsKind.SERVICE,
        )
        async_session.add(automation)
        await async_session.commit()

        response = await service_account_client.patch(
            f"/api/automation/v1/{automation.id}", json={"name": "renamed"}
        )

        assert response.status_code == 403

    async def test_human_caller_without_run_as_user_id_runs_as_the_caller(
        self, async_client
    ):
        body = self._body()
        del body["run_as_user_id"]

        response = await async_client.post("/api/automation/v1", json=body)

        assert response.status_code == 201
        assert response.json()["run_as_kind"] == "user"

    async def test_create_as_non_sa_user_returns_422(
        self, async_client, enterprise_api
    ):
        enterprise_api.add_member(
            self.SA_ID, TEST_ORG_ID, account_type="human", role="member"
        )

        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 422
        assert "active service account" in response.json()["detail"]

    async def test_create_as_non_member_returns_422(self, async_client, enterprise_api):
        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 422
        assert "active service account" in response.json()["detail"]

    async def test_create_as_disabled_sa_returns_422(
        self, async_client, enterprise_api
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID, status="disabled")

        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 422
        assert "active service account" in response.json()["detail"]

    async def test_create_as_sa_of_another_org_returns_422(
        self, async_client, enterprise_api
    ):
        enterprise_api.add_member(self.SA_ID, OTHER_ORG_ID)

        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 422
        assert "active service account" in response.json()["detail"]

    async def test_enterprise_failure_returns_502_and_creates_nothing(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.error = 500

        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 502
        assert (await async_session.execute(select(Automation))).first() is None

    async def test_local_mode_returns_422(self, async_client, local_mode):
        response = await async_client.post("/api/automation/v1", json=self._body())

        assert response.status_code == 422
        assert "active service account" in response.json()["detail"]

    async def test_create_as_sa_reassigns_upload(
        self, async_client, async_session, enterprise_api
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(tarball_path=build_internal_url(upload.id)),
        )

        assert response.status_code == 201
        await async_session.refresh(upload)
        assert upload.user_id == self.SA_ID

    async def test_create_as_sa_with_an_upload_another_automation_uses_returns_409(
        self, async_client, async_session, enterprise_api
    ):
        # Moving the shared upload would take it from the caller's automation.
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        await _seed_s3_automation(
            async_session, tarball_path=build_internal_url(upload.id)
        )

        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(tarball_path=build_internal_url(upload.id)),
        )

        assert response.status_code == 409
        assert "another automation" in response.json()["detail"]
        await async_session.refresh(upload)
        assert upload.user_id == TEST_USER_ID

    async def test_upload_of_another_user_is_rejected_before_reassign(
        self, async_client, async_session, enterprise_api
    ):
        """The tarball is validated against the caller, not the service account."""
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=self.SA_ID, org_id=TEST_ORG_ID
        )

        response = await async_client.post(
            "/api/automation/v1",
            json=self._body(tarball_path=build_internal_url(upload.id)),
        )

        assert response.status_code == 403


class TestAutomationChangeEvents:
    """Audit rows in ``automation_change_events`` and ``GET /v1/{id}/changes``."""

    async def _events(self, async_session, automation_id, include_create=False):
        """The automation's events, without the ``create`` row that seeding the
        automation writes unless ``include_create``."""
        query = select(AutomationChangeEvent).where(
            AutomationChangeEvent.automation_id == automation_id
        )
        if not include_create:
            query = query.where(AutomationChangeEvent.action != "create")
        result = await async_session.execute(
            query.order_by(AutomationChangeEvent.created_at, AutomationChangeEvent.id)
        )
        return result.scalars().all()

    async def test_patch_writes_change_event_with_field_names(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"name": "Secret new name", "entrypoint": "uv run other.py"},
        )

        assert response.status_code == 200
        (event,) = await self._events(async_session, automation.id)
        assert event.action == "update"
        assert event.actor_user_id == TEST_USER_ID
        assert event.actor_kind == "user"
        assert event.changed_fields == ["entrypoint", "name"]
        # Names only: no value is stored anywhere on the row.
        assert "Secret new name" not in repr(event.changed_fields)

    async def test_patch_enable_and_disable_write_their_own_action(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)

        await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"enabled": False}
        )
        await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"enabled": True}
        )

        events = {e.action: e for e in await self._events(async_session, automation.id)}
        assert set(events) == {"disable", "enable"}
        assert events["disable"].changed_fields == [
            "disabled_at",
            "disabled_detail",
            "disabled_reason",
            "enabled",
            "state",
        ]

    async def test_failed_patch_writes_no_change_event(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}",
            json={"tarball_path": "ftp://bucket/code.tar.gz"},
        )

        assert response.status_code == 422
        assert await self._events(async_session, automation.id) == []

    async def test_delete_writes_change_event(self, async_client, async_session):
        automation = await _seed_s3_automation(async_session)

        response = await async_client.delete(f"/api/automation/v1/{automation.id}")

        assert response.status_code == 204
        (event,) = await self._events(async_session, automation.id)
        assert event.action == "delete"
        assert event.actor_user_id == TEST_USER_ID
        # The fields the soft delete changed, read from the ORM.
        assert {"deleted_at", "enabled", "state"} <= set(event.changed_fields)

    async def test_changes_endpoint_lists_newest_first_with_paging(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)
        for name in ("one", "two", "three"):
            await async_client.patch(
                f"/api/automation/v1/{automation.id}", json={"name": name}
            )

        response = await async_client.get(
            f"/api/automation/v1/{automation.id}/changes?limit=2&offset=1"
        )

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 4  # the seed's create row and three updates
        assert len(body["changes"]) == 2
        assert body["changes"][0]["action"] == "update"
        assert body["changes"][0]["changed_fields"] == ["name"]
        assert body["changes"][0]["actor_kind"] == "user"
        assert body["changes"][0]["actor_user_id"] == str(TEST_USER_ID)

    async def test_changes_endpoint_lists_back_to_back_changes_newest_first(
        self, async_client, async_session
    ):
        # Issue #739: CURRENT_TIMESTAMP gave these rows one created_at (one
        # transaction here, one second on SQLite) and the uuid4 tie-break
        # shuffled them.
        automation = await _seed_s3_automation(async_session)
        patches = [
            {"name": "Renamed"},
            {"description": "Described"},
            {"entrypoint": "uv run other.py"},
        ]
        for body in patches:
            response = await async_client.patch(
                f"/api/automation/v1/{automation.id}", json=body
            )
            assert response.status_code == 200

        response = await async_client.get(f"/api/automation/v1/{automation.id}/changes")

        changes = response.json()["changes"]
        assert [c["changed_fields"] for c in changes[:3]] == [
            ["entrypoint"],
            ["description"],
            ["name"],
        ]
        assert changes[3]["action"] == "create"

    async def test_changes_endpoint_orders_equal_timestamps_by_id(
        self, async_client, async_session
    ):
        automation = await _seed_s3_automation(async_session)
        same_time = utcnow()
        ids = [uuid.UUID(int=n) for n in (3, 1, 2)]  # inserted out of id order
        for event_id in ids:
            async_session.add(
                AutomationChangeEvent(
                    id=event_id,
                    automation_id=automation.id,
                    org_id=automation.org_id,
                    actor_user_id=TEST_USER_ID,
                    actor_kind="user",
                    action="update",
                    changed_fields=[],
                    created_at=same_time,
                )
            )
        await async_session.commit()

        seen = []
        for offset in range(3):
            response = await async_client.get(
                f"/api/automation/v1/{automation.id}/changes?limit=1&offset={offset}"
            )
            seen.append(response.json()["changes"][0]["id"])

        assert seen == [str(uuid.UUID(int=n)) for n in (3, 2, 1)]

    async def test_changes_endpoint_other_org_404(self, async_client, async_session):
        automation = Automation(
            user_id=OTHER_USER_ID,
            org_id=OTHER_ORG_ID,
            name="Other org",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="uv run script.py",
        )
        own = await _seed_s3_automation(async_session)
        async_session.add(automation)
        await async_session.commit()

        assert (
            await async_client.get(f"/api/automation/v1/{own.id}/changes")
        ).status_code == 200
        response = await async_client.get(f"/api/automation/v1/{automation.id}/changes")

        assert response.status_code == 404

    async def test_changes_unreadable_after_delete(self, async_client, async_session):
        # History of a soft-deleted automation stays unreadable through the API.
        automation = await _seed_s3_automation(async_session)
        assert (
            await async_client.get(f"/api/automation/v1/{automation.id}/changes")
        ).status_code == 200
        await async_client.delete(f"/api/automation/v1/{automation.id}")

        response = await async_client.get(f"/api/automation/v1/{automation.id}/changes")

        assert response.status_code == 404

    async def test_service_account_actor_is_recorded_as_service(self, async_session):
        from openhands.automation.auth import AuthenticatedUser, AuthMethod

        automation = await _seed_s3_automation(async_session)
        service = AuthenticatedUser(
            user_id=OTHER_USER_ID,
            org_id=TEST_ORG_ID,
            email="",
            role="service_account",
            permissions=["view_automations"],
            auth_method=AuthMethod.API_KEY,
        )

        set_audit_actor(async_session, AuditActor.from_user(service))
        automation.name = "Renamed by the service account"
        await async_session.commit()

        (event,) = await self._events(async_session, automation.id)
        assert (event.actor_kind, event.actor_user_id) == ("service", OTHER_USER_ID)

    async def test_seed_writes_a_create_row_with_the_automation_org(
        self, async_session
    ):
        automation = await _seed_s3_automation(async_session)

        (event,) = await self._events(async_session, automation.id, include_create=True)
        assert (event.action, event.org_id) == ("create", automation.org_id)

    async def test_change_events_outlive_a_hard_deleted_automation(self, async_session):
        # The audit trail must survive its automation, so there is no FK cascade.
        automation = await _seed_s3_automation(async_session)

        await async_session.execute(
            delete(Automation).where(Automation.id == automation.id)
        )
        await async_session.commit()

        assert (
            len(await self._events(async_session, automation.id, include_create=True))
            == 1
        )


class TestChangeRunAs:
    """POST /v1/{id}/run-as: move an automation to or from a service account.

    ``async_client`` holds ``manage_automations``; ``readonly_client`` is a
    view-only member. Both act as TEST_USER_ID.
    """

    SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")

    def _url(self, automation) -> str:
        return f"/api/automation/v1/{automation.id}/run-as"

    def _to_sa(self) -> dict:
        return {"to": "service", "service_account_id": str(self.SA_ID)}

    async def _owned_by(self, async_session, user_id, **overrides) -> Automation:
        fields = {
            "tarball_path": "s3://bucket/code.tar.gz",
            "enabled": True,
            "state": AutomationState.ACTIVE,
            **overrides,
        }
        automation = Automation(
            user_id=user_id,
            org_id=TEST_ORG_ID,
            name="Transferable",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            entrypoint="uv run script.py",
            **fields,
        )
        async_session.add(automation)
        await async_session.commit()
        return automation

    async def test_run_as_change_creator_to_sa_sets_run_as_and_inactive(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        automation = await self._owned_by(
            async_session,
            TEST_USER_ID,
            tarball_path=build_internal_url(upload.id),
        )
        async_session.add(
            AutomationGitSyncState(
                automation_id=automation.id,
                org_id=TEST_ORG_ID,
                slug="transferable",
                dirty=False,
            )
        )
        await async_session.commit()
        automation_id = automation.id

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(automation_id)
        assert body["user_id"] == str(self.SA_ID)
        assert body["run_as_kind"] == "service"
        # The creator stays: a run-as change is not a new creation.
        assert body["created_by_user_id"] == str(TEST_USER_ID)
        assert body["enabled"] is False
        assert body["state"] == "INACTIVE"
        assert body["disabled_reason"] == "run_as_changed"
        await async_session.refresh(upload)
        assert upload.user_id == self.SA_ID
        sync_state = (
            await async_session.execute(
                select(AutomationGitSyncState).where(
                    AutomationGitSyncState.automation_id == automation_id
                )
            )
        ).scalar_one()
        assert sync_state.dirty is True
        disable_event = (
            await async_session.execute(
                select(AutomationDisableEvent).where(
                    AutomationDisableEvent.automation_id == automation_id
                )
            )
        ).scalar_one()
        assert disable_event.reason == "run_as_changed"
        change = (
            await async_session.execute(
                select(AutomationChangeEvent).where(
                    AutomationChangeEvent.automation_id == automation_id,
                    AutomationChangeEvent.action != "create",
                )
            )
        ).scalar_one()
        assert change.action == "run_as_change"
        assert change.actor_user_id == TEST_USER_ID
        assert "user_id" in change.changed_fields
        assert str(self.SA_ID) not in repr(change.changed_fields)

    async def test_run_as_change_to_sa_makes_a_private_automation_visible(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(
            async_session, TEST_USER_ID, visibility=AutomationVisibility.PRIVATE
        )

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 200
        assert response.json()["visibility"] == "organization"

    async def test_run_as_change_by_manager_moves_another_members_automation(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(async_session, OTHER_USER_ID)

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 200
        assert response.json()["user_id"] == str(self.SA_ID)

    @pytest.mark.parametrize("creator_id", [TEST_USER_ID, OTHER_USER_ID])
    async def test_change_to_service_requires_manage_automations(
        self, readonly_client, member_enterprise_api, async_session, creator_id
    ):
        """Not even the creator may hand their automation to a service account."""
        member_enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(async_session, creator_id)

        response = await readonly_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 403
        await async_session.refresh(automation)
        assert automation.user_id == creator_id
        assert automation.run_as_kind == AutomationRunAsKind.USER
        assert automation.enabled is True

    async def test_run_as_change_with_an_upload_another_automation_uses_returns_409(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        tarball_path = build_internal_url(upload.id)
        automation = await self._owned_by(
            async_session, TEST_USER_ID, tarball_path=tarball_path
        )
        await _seed_s3_automation(async_session, tarball_path=tarball_path)

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 409
        await async_session.refresh(automation)
        await async_session.refresh(upload)
        assert automation.user_id == TEST_USER_ID
        assert upload.user_id == TEST_USER_ID

    async def test_run_as_change_ignores_a_deleted_automation_on_the_same_upload(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        upload = await _seed_upload(
            async_session, user_id=TEST_USER_ID, org_id=TEST_ORG_ID
        )
        tarball_path = build_internal_url(upload.id)
        automation = await self._owned_by(
            async_session, TEST_USER_ID, tarball_path=tarball_path
        )
        deleted = await _seed_s3_automation(async_session, tarball_path=tarball_path)
        deleted.deleted_at = utcnow()
        await async_session.commit()

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 200
        await async_session.refresh(upload)
        assert upload.user_id == self.SA_ID

    async def test_change_to_self_requires_manage(self, readonly_client, async_session):
        automation = await self._owned_by(
            async_session,
            TestServiceOwnedAutomations._SA_ID,
            run_as_kind=AutomationRunAsKind.SERVICE,
        )

        response = await readonly_client.post(
            self._url(automation), json={"to": "self"}
        )

        assert response.status_code == 403

    async def test_change_to_self_refuses_a_service_account(
        self, service_account_client, mock_service_account_user, async_session
    ):
        # Defence in depth: the role cannot hold manage_automations today. If
        # it ever could, it must still not make an automation run as itself.
        mock_service_account_user.permissions.append("manage_automations")
        automation = await self._owned_by(
            async_session, self.SA_ID, run_as_kind=AutomationRunAsKind.SERVICE
        )

        response = await service_account_client.post(
            self._url(automation), json={"to": "self"}
        )

        assert response.status_code == 403
        assert "service account" in response.json()["detail"]

    async def test_change_to_self_by_manager_runs_as_the_manager(
        self, async_client, async_session
    ):
        automation = await self._owned_by(
            async_session,
            self.SA_ID,
            run_as_kind=AutomationRunAsKind.SERVICE,
        )

        response = await async_client.post(self._url(automation), json={"to": "self"})

        assert response.status_code == 200
        assert response.json()["user_id"] == str(TEST_USER_ID)
        assert response.json()["run_as_kind"] == "user"
        assert response.json()["enabled"] is False

    async def test_change_to_self_turns_all_hands_mode_off(
        self, async_client, async_session
    ):
        automation = await self._owned_by(
            async_session,
            self.SA_ID,
            run_as_kind=AutomationRunAsKind.SERVICE,
            all_hands_mode=True,
        )

        response = await async_client.post(self._url(automation), json={"to": "self"})

        assert response.status_code == 200
        assert response.json()["all_hands_mode"] is False

    @pytest.mark.parametrize(
        "run_status", [AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING]
    )
    async def test_run_as_change_with_live_run_returns_409(
        self, async_client, enterprise_api, async_session, run_status
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(async_session, TEST_USER_ID)
        async_session.add(
            AutomationRun(
                automation_id=automation.id, status=run_status, trigger_source="manual"
            )
        )
        await async_session.commit()

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 409
        await async_session.refresh(automation)
        assert automation.user_id == TEST_USER_ID
        assert automation.enabled is True

    async def test_run_as_change_draft_state_returns_409(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(
            async_session, TEST_USER_ID, enabled=False, state=AutomationState.DRAFT
        )

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 409

    async def test_run_as_change_releases_subjects(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(async_session, TEST_USER_ID)
        run = AutomationRun(
            automation_id=automation.id,
            status=AutomationRunStatus.COMPLETED,
            subject_key="slack:C1:1.0",
        )
        async_session.add(run)
        await async_session.commit()

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 200
        await async_session.refresh(run)
        assert run.subject_released_at is not None
        assert run.subject_key == "slack:C1:1.0"

    async def test_change_to_human_target_returns_422(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(
            self.SA_ID, TEST_ORG_ID, account_type="human", role="member"
        )
        automation = await self._owned_by(async_session, TEST_USER_ID)

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 422
        await async_session.refresh(automation)
        assert automation.user_id == TEST_USER_ID

    async def test_run_as_change_enterprise_failure_returns_502(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.error = 500
        automation = await self._owned_by(async_session, TEST_USER_ID)

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 502
        await async_session.refresh(automation)
        assert automation.user_id == TEST_USER_ID

    async def test_change_to_current_run_as_returns_409(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(
            async_session, self.SA_ID, run_as_kind=AutomationRunAsKind.SERVICE
        )

        response = await async_client.post(self._url(automation), json=self._to_sa())

        assert response.status_code == 409

    async def test_run_as_change_other_org_returns_404(
        self, async_client, async_session
    ):
        automation = await self._owned_by(async_session, TEST_USER_ID)
        automation.org_id = OTHER_ORG_ID
        await async_session.commit()

        response = await async_client.post(self._url(automation), json={"to": "self"})

        assert response.status_code == 404
        assert response.json()["detail"] == "Automation not found"

    async def test_run_as_change_emits_telemetry_event(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        automation = await self._owned_by(async_session, TEST_USER_ID)

        with patch(
            "openhands.automation.router.capture_automation_event",
            new_callable=AsyncMock,
        ) as capture:
            response = await async_client.post(
                self._url(automation), json=self._to_sa()
            )

        assert response.status_code == 200
        assert capture.await_args is not None
        assert capture.await_args.args[0] == "automation_run_as_changed"

    async def test_run_as_change_rejects_malformed_body(
        self, async_client, async_session
    ):
        automation = await self._owned_by(async_session, TEST_USER_ID)

        for body in ({"to": "service"}, {"to": "nobody"}, {}):
            response = await async_client.post(self._url(automation), json=body)
            assert response.status_code == 422


class TestRunAsChangePresetPluginPinning:
    """A preset plugin bakes its refs into its tarball; a moving ref blocks a
    run-as change."""

    SA_ID = TestChangeRunAs.SA_ID
    SHA = "0123456789abcdef0123456789abcdef01234567"

    async def _run_as_change(self, client, async_session, plugins):
        automation = Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Plugin preset",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="python3 main.py",
            enabled=True,
            state=AutomationState.ACTIVE,
            preset_metadata={"preset_type": "plugin", "plugins": plugins},
        )
        async_session.add(automation)
        await async_session.commit()
        return await client.post(
            f"/api/automation/v1/{automation.id}/run-as",
            json={"to": "service", "service_account_id": str(self.SA_ID)},
        )

    async def test_sha_ref_allows_the_run_as_change(
        self, async_client, enterprise_api, async_session
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)

        response = await self._run_as_change(
            async_client, async_session, [{"source": "github:o/r", "ref": self.SHA}]
        )

        assert response.status_code == 200

    async def test_branch_ref_is_pinned_at_run_as_change(
        self, async_client, enterprise_api, async_session, preset_store, monkeypatch
    ):
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        monkeypatch.setattr(
            "openhands.automation.plugin_specs.validate_required_plugins",
            lambda plugins, **_: [
                {**p.model_dump(exclude_none=True), "resolved_ref": self.SHA}
                for p in plugins
            ],
        )
        plugins = [{"source": "github:o/r", "ref": "main"}]
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Do it",
            tarball=_generate_plugin_tarball(
                [PluginSource.model_validate(p) for p in plugins], "Do it"
            ),
            preset_metadata={"preset_type": "plugin", "plugins": plugins},
        )
        automation_id = automation.id

        response = await async_client.post(
            f"/api/automation/v1/{automation_id}/run-as",
            json={"to": "service", "service_account_id": str(self.SA_ID)},
        )

        assert response.status_code == 200
        pinned = [{"source": "github:o/r", "ref": self.SHA}]
        assert response.json()["preset_metadata"]["plugins"] == pinned
        upload = await async_session.scalar(
            select(TarballUpload).where(
                TarballUpload.id
                == uuid.UUID(response.json()["tarball_path"].rsplit("/", 1)[-1])
            )
        )
        assert upload is not None
        assert upload.user_id == self.SA_ID
        with tarfile.open(
            fileobj=io.BytesIO(preset_store._storage[upload.storage_path]), mode="r:gz"
        ) as tar:
            member = tar.extractfile("plugins_config.json")
            assert member is not None
            assert json.loads(member.read()) == pinned

    async def test_pinning_run_as_change_writes_one_row_with_the_pinned_columns(
        self, async_client, enterprise_api, async_session, preset_store, monkeypatch
    ):
        # Pinning flushes before the identity changes; the request still writes a
        # single run_as_change row, and it lists what pinning rewrote.
        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)
        monkeypatch.setattr(
            "openhands.automation.plugin_specs.validate_required_plugins",
            lambda plugins, **_: [
                {**p.model_dump(exclude_none=True), "resolved_ref": self.SHA}
                for p in plugins
            ],
        )
        plugins = [{"source": "github:o/r", "ref": "main"}]
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Do it",
            tarball=_generate_plugin_tarball(
                [PluginSource.model_validate(p) for p in plugins], "Do it"
            ),
            preset_metadata={"preset_type": "plugin", "plugins": plugins},
        )

        response = await async_client.post(
            f"/api/automation/v1/{automation.id}/run-as",
            json={"to": "service", "service_account_id": str(self.SA_ID)},
        )

        assert response.status_code == 200
        (change,) = (
            await async_session.scalars(
                select(AutomationChangeEvent).where(
                    AutomationChangeEvent.automation_id == automation.id,
                    AutomationChangeEvent.action != "create",
                )
            )
        ).all()
        assert change.action == "run_as_change"
        assert {"user_id", "run_as_kind", "tarball_path", "preset_metadata"} <= set(
            change.changed_fields
        )

    async def test_unresolvable_ref_returns_422_and_keeps_run_as(
        self, async_client, enterprise_api, async_session, preset_store, monkeypatch
    ):
        from openhands.automation.plugin_specs import PluginSpecError

        enterprise_api.add_member(self.SA_ID, TEST_ORG_ID)

        def unreachable(plugins, **_):
            raise PluginSpecError("Failed to preflight required plugin")

        monkeypatch.setattr(
            "openhands.automation.plugin_specs.validate_required_plugins", unreachable
        )
        plugins = [{"source": "github:o/r", "ref": "main"}]
        automation = await _seed_prompt_preset_automation(
            async_session,
            preset_store,
            "Do it",
            tarball=_generate_plugin_tarball(
                [PluginSource.model_validate(p) for p in plugins], "Do it"
            ),
            preset_metadata={"preset_type": "plugin", "plugins": plugins},
        )
        automation_id = automation.id

        response = await async_client.post(
            f"/api/automation/v1/{automation_id}/run-as",
            json={"to": "service", "service_account_id": str(self.SA_ID)},
        )

        assert response.status_code == 422
        await async_session.refresh(automation)
        assert automation.user_id == TEST_USER_ID
