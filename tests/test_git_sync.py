"""Integration tests for the git sync cycle (run_sync_cycle + mark_git_sync_dirty).

Uses an in-memory SQLite engine and a real bare repo under tmp_path, not mocks.
"""

import asyncio
import base64
import io
import logging
import shutil
import subprocess
import tarfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from openhands.automation.auth import _get_local_user
from openhands.automation.config import GitSyncSettings, ServiceSettings
from openhands.automation.git_sync import (
    git_sync_loop,
    is_git_sync_active,
    mark_git_sync_dirty,
    run_sync_cycle,
)
from openhands.automation.git_sync.client import (
    GitAuthError,
    GitSyncError,
    commit_and_push,
    ensure_repo,
    pull,
)
from openhands.automation.git_sync.config_override import (
    apply_git_sync_config_override,
    effective_settings_for,
    get_or_create_org_config,
)
from openhands.automation.git_sync.loop import (
    TarballUnavailableError,
    _delete_superseded_upload,
    _read_tarball_bytes,
)
from openhands.automation.git_sync.serializer import (
    decrypt_file_tree,
    encrypt_file_tree,
)
from openhands.automation.models import (
    Automation,
    AutomationChangeEvent,
    AutomationGitSyncOrgConfig,
    AutomationGitSyncState,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
    Base,
    CustomWebhook,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.scheduler import poll_and_schedule
from openhands.automation.schemas import CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR
from openhands.automation.storage.local import LocalFileStore
from openhands.automation.utils import utcnow
from openhands.automation.utils.run import disable_automation
from openhands.automation.utils.tarball_validation import parse_internal_upload_id
from openhands.automation.utils.unhealthy import maybe_disable_unhealthy_automation


# The one org local mode syncs. `run_sync_cycle` is per org, so the
# automations these tests create must belong to it to be exported.
_LOCAL_USER = _get_local_user()
LOCAL_USER_ID = _LOCAL_USER.user_id
LOCAL_ORG_ID = _LOCAL_USER.org_id


async def _aiter(data: bytes):
    yield data


async def test_import_rejects_continuation_on_deadline_webhook(
    sqlite_session_factory, file_store, git_settings, service_settings, origin, caplog
):
    automation_id = await _create_internal_automation(
        sqlite_session_factory, file_store
    )
    async with sqlite_session_factory() as session:
        automation = await session.get(Automation, automation_id)
        assert automation is not None
        original_trigger = dict(automation.trigger)
        session.add(
            CustomWebhook(
                org_id=LOCAL_ORG_ID,
                name="Synthetic Teams source",
                source="teams-demo",
                webhook_secret=base64.b64encode(b"synthetic-git-sync-token").decode(),
                signature_scheme="teams_hmac_sha256",
                signature_header="Authorization",
                acknowledgement="teams_message",
                event_id_expr="id",
                admission_expr="allowed",
            )
        )
        await session.commit()
    await run_sync_cycle(
        sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
    )
    editor = origin.parent / "guard-editor"
    await ensure_repo(editor, f"file://{origin}", "main", "", 30)
    await pull(editor, "main", "", 30)
    path = editor / "automations" / "my-first-automation" / "automation.yaml"
    data = yaml.safe_load(path.read_text())
    data["trigger"] = {
        "type": "event",
        "source": "teams-demo",
        "on": "message",
        "destination": "continue_conversation",
        "subject_key_expr": "id",
    }
    data["keep_alive"] = True
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    await commit_and_push(
        editor,
        "automations",
        "Synthetic continuation edit",
        "Synthetic",
        "synthetic@example.com",
        "main",
        "",
        30,
    )
    result = await run_sync_cycle(
        sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
    )
    assert result.imported == 0
    assert "Deadline-bound" in caplog.text
    async with sqlite_session_factory() as session:
        automation = await session.get(Automation, automation_id)
        assert automation is not None and automation.trigger == original_trigger


async def _org_config(
    session_factory, org_id: uuid.UUID = LOCAL_ORG_ID
) -> AutomationGitSyncOrgConfig | None:
    """The org's row, where a cycle records its last commit, run and error."""
    async with session_factory() as session:
        return await session.get(AutomationGitSyncOrgConfig, org_id)


async def _apply_override(session, updates: dict) -> None:
    await apply_git_sync_config_override(
        session, LOCAL_ORG_ID, updates, configured_by_user_id=LOCAL_USER_ID
    )


def _make_tarball(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def origin(tmp_path):
    origin_dir = tmp_path / "origin"
    origin_dir.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main"], cwd=origin_dir, check=True
    )
    return origin_dir


@pytest.fixture
def file_store(tmp_path):
    return LocalFileStore(str(tmp_path / "filestore"))


@pytest.fixture
def git_settings(tmp_path, origin, monkeypatch):
    """Also sets matching env vars: mark_git_sync_dirty() reads the cached
    global config, not the settings returned here.
    """
    from openhands.automation.config import clear_config_cache

    monkeypatch.setenv("AUTOMATION_GIT_SYNC_REPO_URL", f"file://{origin}")
    monkeypatch.setenv("AUTOMATION_GIT_SYNC_BRANCH", "main")
    monkeypatch.setenv("AUTOMATION_GIT_SYNC_PATH", "automations")
    monkeypatch.setenv("AUTOMATION_GIT_SYNC_LOCAL_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "http://localhost:3000")
    monkeypatch.setenv("AUTOMATION_LOCAL_API_KEY", "x")
    clear_config_cache()
    yield GitSyncSettings(
        git_sync_repo_url=f"file://{origin}",
        git_sync_branch="main",
        git_sync_path="automations",
        git_sync_local_workdir=str(tmp_path / "workdir"),
    )
    clear_config_cache()


@pytest.fixture
def service_settings(git_settings):
    return ServiceSettings(agent_server_url="http://localhost:3000", local_api_key="x")


@pytest.fixture
async def sqlite_session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _patch_file_store(monkeypatch, file_store):
    """git_sync/loop.py resolves its own FileStore via get_file_store()."""
    monkeypatch.setattr(
        "openhands.automation.git_sync.loop.get_file_store", lambda: file_store
    )


async def _create_internal_automation(
    session_factory,
    file_store,
    *,
    name: str = "My First Automation",
    tarball_files: dict[str, bytes] | None = None,
    user_id: uuid.UUID = LOCAL_USER_ID,
    org_id: uuid.UUID = LOCAL_ORG_ID,
) -> uuid.UUID:
    tarball_files = tarball_files or {"main.py": b"print(1)"}
    tarball_bytes = _make_tarball(tarball_files)
    upload_id = uuid.uuid4()
    storage_path = f"uploads/test/{upload_id}.tar"
    await file_store.write_stream(
        path=storage_path,
        stream=_aiter(tarball_bytes),
        content_type="application/x-tar",
    )

    async with session_factory() as session:
        upload = TarballUpload(
            id=upload_id,
            user_id=user_id,
            org_id=org_id,
            name="t",
            status=UploadStatus.COMPLETED,
            storage_path=storage_path,
            size_bytes=len(tarball_bytes),
        )
        session.add(upload)
        automation = Automation(
            id=uuid.uuid4(),
            user_id=user_id,
            org_id=org_id,
            name=name,
            trigger={"type": "cron", "schedule": "0 9 * * 1"},
            tarball_path=f"oh-internal://uploads/{upload_id}",
            entrypoint="python main.py",
            enabled=True,
        )
        session.add(automation)
        await session.flush()
        await mark_git_sync_dirty(session, automation)
        await session.commit()
        return automation.id


class TestIsGitSyncActive:
    def test_inactive_without_local_mode(self, monkeypatch):
        monkeypatch.setenv(
            "AUTOMATION_GIT_SYNC_REPO_URL", "https://example.com/repo.git"
        )
        from openhands.automation.config import clear_config_cache

        clear_config_cache()
        try:
            assert is_git_sync_active() is False
        finally:
            clear_config_cache()

    def test_active_with_local_mode_and_repo(self, monkeypatch):
        monkeypatch.setenv(
            "AUTOMATION_GIT_SYNC_REPO_URL", "https://example.com/repo.git"
        )
        monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "http://localhost:3000")
        from openhands.automation.config import clear_config_cache

        clear_config_cache()
        try:
            assert is_git_sync_active() is True
        finally:
            clear_config_cache()


class TestMarkGitSyncDirty:
    async def test_creates_dirty_state_row(
        self, sqlite_session_factory, file_store, git_settings
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        async with sqlite_session_factory() as session:
            state = await session.get(AutomationGitSyncState, automation_id)
            assert state is not None
            assert state.dirty is True
            assert state.slug == "my-first-automation"

    async def test_unexpected_failure_is_swallowed_and_does_not_lose_the_automation(
        self, sqlite_session_factory, git_settings, monkeypatch
    ):
        """An error inside mark_git_sync_dirty must not propagate -- some
        callers treat any exception here as a failed automation creation, so
        the row must survive and stay committable.
        """
        import openhands.automation.git_sync.loop as loop_module

        async def broken_inner(session, automation):
            raise RuntimeError("simulated unexpected DB error")

        monkeypatch.setattr(loop_module, "_mark_git_sync_dirty_inner", broken_inner)

        async with sqlite_session_factory() as session:
            automation = Automation(
                id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                name="Survives",
                trigger={"type": "cron", "schedule": "0 9 * * 1"},
                tarball_path="oh-internal://uploads/" + str(uuid.uuid4()),
                entrypoint="python main.py",
                enabled=True,
            )
            session.add(automation)
            await session.flush()

            # Must not raise.
            await mark_git_sync_dirty(session, automation)

            await session.commit()
            automation_id = automation.id

        async with sqlite_session_factory() as session:
            persisted = await session.get(Automation, automation_id)
            assert persisted is not None
            assert persisted.name == "Survives"
            state = await session.get(AutomationGitSyncState, automation_id)
            assert state is None

    async def test_colliding_slug_falls_back_without_losing_either_automation(
        self, sqlite_session_factory, file_store, git_settings
    ):
        """Colliding slugs (same name) must not corrupt either automation row."""
        async with sqlite_session_factory() as session:
            user_id, org_id = uuid.uuid4(), uuid.uuid4()
            auto1 = Automation(
                id=uuid.uuid4(),
                user_id=user_id,
                org_id=org_id,
                name="New Automation",
                trigger={"type": "cron", "schedule": "0 9 * * 1"},
                tarball_path="oh-internal://uploads/" + str(uuid.uuid4()),
                entrypoint="python main.py",
                enabled=True,
            )
            auto2 = Automation(
                id=uuid.uuid4(),
                user_id=user_id,
                org_id=org_id,
                name="New Automation",
                trigger={"type": "cron", "schedule": "0 9 * * 1"},
                tarball_path="oh-internal://uploads/" + str(uuid.uuid4()),
                entrypoint="python main.py",
                enabled=True,
            )
            session.add(auto1)
            session.add(auto2)
            await session.flush()

            await mark_git_sync_dirty(session, auto1)
            await mark_git_sync_dirty(session, auto2)
            await session.commit()

        async with sqlite_session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert len(automations) == 2
            assert len(states) == 2
            slugs = {s.slug for s in states}
            assert len(slugs) == 2
            assert "new-automation" in slugs


class TestRunSyncCycle:
    async def test_export_creates_commit_with_expected_layout(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        await _create_internal_automation(sqlite_session_factory, file_store)

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.exported == 1
        assert result.pushed_commit is not None

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert len(states) == 1
            assert states[0].dirty is False

        verify_dir = origin.parent / "verify"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        slug_dir = verify_dir / "automations" / "my-first-automation"
        assert (slug_dir / "automation.yaml").is_file()
        assert (slug_dir / "tarball" / "main.py").read_text() == "print(1)"

    async def test_db_writes_are_committed_before_the_push_is_attempted(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        monkeypatch,
    ):
        """DB changes must commit before commit_and_push runs, not stay open
        across the slow network push.
        """
        await _create_internal_automation(sqlite_session_factory, file_store)

        import openhands.automation.git_sync.loop as loop_module

        async def failing_commit_and_push(*args, **kwargs):
            raise GitSyncError("simulated push failure")

        monkeypatch.setattr(loop_module, "commit_and_push", failing_commit_and_push)

        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )

        # The push failed, but the cycle's DB writes must already be committed
        # and queryable from a fresh session -- proving the transaction wasn't
        # held open across the push.
        async with sqlite_session_factory() as session:
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            assert org_config.last_synced_path == "automations"
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert len(states) == 1
            # Git never got the export, so the row stays dirty for a retry.
            assert states[0].dirty is True

    async def test_failed_push_is_exported_again_from_a_fresh_checkout(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        monkeypatch,
        origin,
    ):
        """A push rejected by the remote, followed by a pod restart that wipes
        the checkout, must not lose the export.
        """
        await _create_internal_automation(sqlite_session_factory, file_store)

        import openhands.automation.git_sync.loop as loop_module

        real_commit_and_push = loop_module.commit_and_push

        async def failing_commit_and_push(*args, **kwargs):
            raise GitSyncError("simulated push failure")

        monkeypatch.setattr(loop_module, "commit_and_push", failing_commit_and_push)
        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )

        monkeypatch.setattr(loop_module, "commit_and_push", real_commit_and_push)
        shutil.rmtree(git_settings.git_sync_local_workdir)
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.exported == 1
        assert result.pushed_commit is not None
        verify_dir = origin.parent / "verify_after_failed_push"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        slug_dir = verify_dir / "automations" / "my-first-automation"
        assert (slug_dir / "tarball" / "main.py").read_text() == "print(1)"
        async with sqlite_session_factory() as session:
            state = (await session.execute(select(AutomationGitSyncState))).scalar_one()
            assert state.dirty is False

    async def test_edit_during_the_push_stays_dirty(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        monkeypatch,
        origin,
    ):
        """An API edit that lands while the push runs was not in that push, so
        the cycle must not clear its mark.
        """
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )

        import openhands.automation.git_sync.loop as loop_module

        real_commit_and_push = loop_module.commit_and_push

        async def edit_then_push(*args, **kwargs):
            async with sqlite_session_factory() as session:
                automation = await session.get(Automation, automation_id)
                automation.entrypoint = "python main.py --edited-mid-push"
                await mark_git_sync_dirty(session, automation)
                await session.commit()
            return await real_commit_and_push(*args, **kwargs)

        monkeypatch.setattr(loop_module, "commit_and_push", edit_then_push)
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            state = (await session.execute(select(AutomationGitSyncState))).scalar_one()
            assert state.dirty is True

        monkeypatch.setattr(loop_module, "commit_and_push", real_commit_and_push)
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.pushed_commit is not None
        verify_dir = origin.parent / "verify_mid_push_edit"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        exported = (
            verify_dir / "automations" / "my-first-automation" / "automation.yaml"
        ).read_text()
        assert "--edited-mid-push" in exported

    async def test_delete_with_a_failed_push_keeps_the_row_until_pushed(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        monkeypatch,
        origin,
    ):
        """Dropping the state row before the push lands would let a later
        import read the still-present directory as a new automation.
        """
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.enabled = False
            automation.deleted_at = utcnow()
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        import openhands.automation.git_sync.loop as loop_module

        real_commit_and_push = loop_module.commit_and_push

        async def failing_commit_and_push(*args, **kwargs):
            raise GitSyncError("simulated push failure")

        monkeypatch.setattr(loop_module, "commit_and_push", failing_commit_and_push)
        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )
        async with sqlite_session_factory() as session:
            state = (await session.execute(select(AutomationGitSyncState))).scalar_one()
            assert state.dirty is True

        monkeypatch.setattr(loop_module, "commit_and_push", real_commit_and_push)
        shutil.rmtree(git_settings.git_sync_local_workdir)
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.imported == 0
        assert result.pushed_commit is not None
        verify_dir = origin.parent / "verify_failed_delete"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        assert not (verify_dir / "automations" / "my-first-automation").exists()
        async with sqlite_session_factory() as session:
            remaining = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert remaining == []

    async def test_second_cycle_is_a_noop(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        await _create_internal_automation(sqlite_session_factory, file_store)
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.exported == 0
        assert result.imported == 0
        assert result.pushed_commit is None

    async def test_changing_path_re_exports_under_the_new_path(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        """Changing `git_sync_path` must relocate the automations.

        Nothing about them changes, so none are dirty and the export would
        write nothing under the new path, leaving it empty while the old path
        kept the only copy. The old directory is left behind on purpose, so
        both must be present.
        """
        await _create_internal_automation(sqlite_session_factory, file_store)
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        moved = git_settings.model_copy(update={"git_sync_path": "custom-path"})
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, moved, service_settings
        )

        assert result.exported == 1
        assert result.pushed_commit is not None
        assert result.deleted_in_db == 0, "a path change must not delete anything"

        verify_dir = origin.parent / "verify_moved_path"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        moved_dir = verify_dir / "custom-path" / "my-first-automation"
        assert (moved_dir / "automation.yaml").is_file()
        assert (moved_dir / "tarball" / "main.py").read_text() == "print(1)"
        # Left in place on purpose; the cycle warns about it instead.
        assert (
            verify_dir / "automations" / "my-first-automation" / "automation.yaml"
        ).is_file()

    async def test_changing_path_does_not_soft_delete_automations(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        """A path change must never be read as a deletion.

        The import runs first and scans the new, still-empty path. With an
        unreachable base commit it falls back to a full scan, dropping the
        "untouched by this range" guard, so its "directory disappeared" branch
        would soft-delete every automation at once. Only `dirty` stops it.
        """
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        # Unreachable base -> diff fails -> full-scan fallback.
        async with sqlite_session_factory() as session:
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            org_config.last_synced_commit = "0" * 40
            await session.commit()

        moved = git_settings.model_copy(update={"git_sync_path": "elsewhere"})
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, moved, service_settings
        )

        assert result.deleted_in_db == 0
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation is not None
            assert automation.deleted_at is None
            assert automation.enabled is True

    async def test_repointing_repo_url_pushes_without_newly_dirty_work(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        tmp_path,
    ):
        """Changing `git_sync_repo_url` must carry already-exported automations
        over to the new remote.

        Nothing is dirty by this point, so a cycle that pushes only when it
        exported something would report success while leaving the new remote
        permanently empty -- silence, not an error. Same shape as a failed push
        followed by no further DB changes.
        """
        await _create_internal_automation(sqlite_session_factory, file_store)
        first = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert first.pushed_commit is not None

        new_origin = tmp_path / "new_origin"
        new_origin.mkdir()
        subprocess.run(
            ["git", "init", "--bare", "-q", "-b", "main"], cwd=new_origin, check=True
        )
        repointed = git_settings.model_copy(
            update={"git_sync_repo_url": f"file://{new_origin}"}
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, repointed, service_settings
        )

        assert result.exported == 0, "nothing should be newly dirty"
        assert result.pushed_commit is not None, (
            "the existing commit never reached the repointed remote"
        )

        new_origin_head = subprocess.run(
            ["git", "rev-parse", "main"],
            cwd=new_origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert new_origin_head == result.pushed_commit

        verify_dir = tmp_path / "verify_new_origin"
        subprocess.run(
            ["git", "clone", f"file://{new_origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        slug_dir = verify_dir / "automations" / "my-first-automation"
        assert (slug_dir / "automation.yaml").is_file()
        assert (slug_dir / "tarball" / "main.py").read_text() == "print(1)"

    async def test_missing_tarball_storage_preserves_previously_synced_content(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        """A missing tarball must not overwrite already-synced git content: the
        export is skipped (the automation stays dirty) rather than replaced
        with a metadata-only one.
        """
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        result1 = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result1.exported == 1

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            upload_id = parse_internal_upload_id(automation.tarball_path)
            upload = await session.get(TarballUpload, upload_id)
            file_store.delete(upload.storage_path)

            # Mark dirty via an unrelated field edit, as a normal API update
            # would; the tarball itself is untouched.
            automation.timeout = 999
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        result2 = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result2.exported == 0
        assert result2.pushed_commit is None

        async with sqlite_session_factory() as session:
            state = await session.get(AutomationGitSyncState, automation_id)
            assert state.dirty is True

        verify_dir = origin.parent / "verify_missing_tarball"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        slug_dir = verify_dir / "automations" / "my-first-automation"
        assert (slug_dir / "tarball" / "main.py").read_text() == "print(1)"

    async def test_git_side_edit_is_imported(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        editor_dir = origin.parent / "editor"
        await ensure_repo(editor_dir, f"file://{origin}", "main", "", 30)
        await pull(editor_dir, "main", "", 30)
        yaml_path = (
            editor_dir / "automations" / "my-first-automation" / "automation.yaml"
        )
        yaml_path.write_text(
            yaml_path.read_text().replace(
                "entrypoint: python main.py", "entrypoint: python main.py --flag"
            )
        )
        await commit_and_push(
            editor_dir,
            "automations",
            "edit",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.imported == 0  # matched an existing slug, not a new automation

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.entrypoint == "python main.py --flag"

    async def test_git_update_writes_change_event(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        editor_dir = origin.parent / "editor"
        await ensure_repo(editor_dir, f"file://{origin}", "main", "", 30)
        await pull(editor_dir, "main", "", 30)
        yaml_path = (
            editor_dir / "automations" / "my-first-automation" / "automation.yaml"
        )
        yaml_path.write_text(
            yaml_path.read_text().replace(
                "entrypoint: python main.py", "entrypoint: python main.py --flag"
            )
        )
        await commit_and_push(
            editor_dir,
            "automations",
            "edit",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            (event,) = (
                (
                    await session.execute(
                        select(AutomationChangeEvent).where(
                            AutomationChangeEvent.automation_id == automation_id,
                            AutomationChangeEvent.action != "create",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert event.action == "git_sync_update"
        assert event.actor_kind == "git_sync"
        assert event.actor_user_id is None
        assert event.changed_fields == ["entrypoint"]

    async def test_import_only_reads_directories_that_actually_changed(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        origin,
        monkeypatch,
    ):
        """A commit touching one automation must not re-read every other
        tracked automation's tarball tree.
        """
        await _create_internal_automation(
            sqlite_session_factory, file_store, name="Automation A"
        )
        await _create_internal_automation(
            sqlite_session_factory, file_store, name="Automation B"
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        editor_dir = origin.parent / "editor"
        await ensure_repo(editor_dir, f"file://{origin}", "main", "", 30)
        await pull(editor_dir, "main", "", 30)
        yaml_path = editor_dir / "automations" / "automation-b" / "automation.yaml"
        yaml_path.write_text(
            yaml_path.read_text().replace(
                "entrypoint: python main.py", "entrypoint: python main.py --flag"
            )
        )
        await commit_and_push(
            editor_dir,
            "automations",
            "edit b",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        import openhands.automation.git_sync.loop as loop_module

        read_slugs = []
        real_read = loop_module._read_directory_files

        def instrumented_read(directory):
            read_slugs.append(directory.name)
            return real_read(directory)

        monkeypatch.setattr(loop_module, "_read_directory_files", instrumented_read)

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert read_slugs == ["automation-b"]

    async def test_dirty_automation_wins_over_conflicting_git_edit(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        # Git-side edit, not yet synced back.
        editor_dir = origin.parent / "editor"
        await ensure_repo(editor_dir, f"file://{origin}", "main", "", 30)
        await pull(editor_dir, "main", "", 30)
        yaml_path = (
            editor_dir / "automations" / "my-first-automation" / "automation.yaml"
        )
        yaml_path.write_text(
            yaml_path.read_text().replace(
                "entrypoint: python main.py", "entrypoint: python main.py --from-git"
            )
        )
        await commit_and_push(
            editor_dir,
            "automations",
            "git edit",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        # VM-side edit via the API, marking the automation dirty again.
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.entrypoint = "python main.py --from-vm"
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.entrypoint == "python main.py --from-vm"

    async def test_delete_via_api_removes_directory_from_git(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.enabled = False
            automation.deleted_at = utcnow()
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.deleted_in_git == 1

        async with sqlite_session_factory() as session:
            remaining = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert remaining == []

        verify_dir = origin.parent / "verify2"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        assert not (verify_dir / "automations" / "my-first-automation").exists()

    async def test_deleting_directory_in_git_soft_deletes_automation(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        editor_dir = origin.parent / "editor"
        await ensure_repo(editor_dir, f"file://{origin}", "main", "", 30)
        await pull(editor_dir, "main", "", 30)
        subprocess.run(
            ["git", "rm", "-r", "automations/my-first-automation"],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        await commit_and_push(
            editor_dir,
            "automations",
            "remove",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.deleted_in_db == 1

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.deleted_at is not None
            assert automation.enabled is False
            (event,) = await session.scalars(
                select(AutomationChangeEvent).where(
                    AutomationChangeEvent.automation_id == automation_id,
                    AutomationChangeEvent.action == "git_sync_delete",
                )
            )
            assert (event.actor_kind, event.actor_user_id) == ("git_sync", None)

    async def test_new_automation_authored_directly_in_git_is_imported(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        seed_dir = origin.parent / "seed"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "hand-written"
        autodir.mkdir(parents=True)
        (autodir / "automation.yaml").write_text(
            "name: Hand Written\n"
            "entrypoint: python main.py\n"
            "trigger:\n"
            "  type: cron\n"
            "  schedule: '0 12 * * *'\n"
            "  timezone: UTC\n"
            "enabled: true\n"
        )
        (autodir / "tarball").mkdir()
        (autodir / "tarball" / "main.py").write_text('print("hi")')
        await commit_and_push(
            seed_dir,
            "automations",
            "seed",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.imported == 1

        async with sqlite_session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            assert len(automations) == 1
            assert automations[0].name == "Hand Written"
            assert automations[0].entrypoint == "python main.py"

    async def test_symlinked_tarball_member_does_not_leak_host_files(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        """A symlink in a synced commit must not be followed into the resulting
        tarball, which would leak host files."""
        secret_path = origin.parent / "secret.txt"
        secret_path.write_text("TOP SECRET HOST FILE")

        seed_dir = origin.parent / "seed"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "evil"
        (autodir / "tarball").mkdir(parents=True)
        (autodir / "automation.yaml").write_text(
            "name: Evil\n"
            "entrypoint: python main.py\n"
            "trigger: {type: cron, schedule: '0 9 * * *'}\n"
            "enabled: true\n"
        )
        (autodir / "tarball" / "main.py").write_text("print(1)")
        (autodir / "tarball" / "leaked.txt").symlink_to(secret_path)
        await commit_and_push(
            seed_dir,
            "automations",
            "evil commit",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.imported == 1

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().first()
            upload_id = parse_internal_upload_id(automation.tarball_path)
            upload = await session.get(TarballUpload, upload_id)
            tarball_bytes = file_store.read(upload.storage_path)
            with tarfile.open(fileobj=io.BytesIO(tarball_bytes)) as tar:
                names = tar.getnames()
                assert "leaked.txt" not in names
                for name in names:
                    extracted = tar.extractfile(name)
                    assert extracted is not None
                    assert b"TOP SECRET" not in extracted.read()

    async def test_invalid_git_directory_is_skipped_not_fatal(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        seed_dir = origin.parent / "seed"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "broken"
        autodir.mkdir(parents=True)
        # Missing required 'entrypoint'.
        (autodir / "automation.yaml").write_text(
            "name: Broken\ntrigger: {type: cron, schedule: '0 9 * * *'}\n"
        )
        await commit_and_push(
            seed_dir,
            "automations",
            "seed broken",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.imported == 0
        async with sqlite_session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            assert automations == []

    async def test_concurrent_cycles_are_serialized(
        self, sqlite_session_factory, git_settings, service_settings, monkeypatch
    ):
        """A manual cycle must not run concurrently with the periodic loop's
        against the same org: the one that loses the lease skips."""
        import openhands.automation.git_sync.loop as loop_module

        concurrency = {"active": 0, "max": 0}
        real_ensure_repo = loop_module.ensure_repo

        async def instrumented_ensure_repo(*args, **kwargs):
            concurrency["active"] += 1
            concurrency["max"] = max(concurrency["max"], concurrency["active"])
            await asyncio.sleep(0.05)
            try:
                return await real_ensure_repo(*args, **kwargs)
            finally:
                concurrency["active"] -= 1

        monkeypatch.setattr(loop_module, "ensure_repo", instrumented_ensure_repo)

        results = await asyncio.gather(
            run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            ),
            run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            ),
        )

        assert concurrency["max"] == 1
        assert sorted(result.skipped for result in results) == [False, True]


class TestEncryption:
    async def test_export_is_opaque_and_stable_across_cycles(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        encrypted_settings = git_settings.model_copy(
            update={"git_sync_encryption_key": "super-secret-key"}
        )
        await _create_internal_automation(
            sqlite_session_factory, file_store, name="Secret Automation"
        )

        first = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, encrypted_settings, service_settings
        )
        assert first.exported == 1
        assert first.pushed_commit is not None

        verify_dir = origin.parent / "verify"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        slug_dir = verify_dir / "automations" / "secret-automation"
        yaml_bytes = (slug_dir / "automation.yaml").read_bytes()
        tarball_bytes = (slug_dir / "tarball" / "main.py").read_bytes()
        assert b"entrypoint" not in yaml_bytes
        assert b"print(1)" not in tarball_bytes

        # A second cycle with nothing new must not touch the repo: Fernet's
        # random per-encryption IV must not make identical content look
        # changed and trigger a needless commit.
        second = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, encrypted_settings, service_settings
        )
        assert second.exported == 0
        assert second.pushed_commit is None

    async def test_encrypted_automation_authored_in_git_is_imported(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        encrypted_settings = git_settings.model_copy(
            update={"git_sync_encryption_key": "super-secret-key"}
        )
        plaintext_files = {
            "automation.yaml": (
                b"name: Hand Written\n"
                b"entrypoint: python main.py\n"
                b"trigger:\n"
                b"  type: cron\n"
                b"  schedule: '0 12 * * *'\n"
                b"  timezone: UTC\n"
                b"enabled: true\n"
            ),
            "tarball/main.py": b'print("hi")',
        }
        encrypted_files = encrypt_file_tree(plaintext_files, "super-secret-key")

        seed_dir = origin.parent / "seed"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "hand-written"
        (autodir / "tarball").mkdir(parents=True)
        (autodir / "automation.yaml").write_bytes(encrypted_files["automation.yaml"])
        (autodir / "tarball" / "main.py").write_bytes(
            encrypted_files["tarball/main.py"]
        )
        await commit_and_push(
            seed_dir,
            "automations",
            "seed",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, encrypted_settings, service_settings
        )
        assert result.imported == 1

        async with sqlite_session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            assert len(automations) == 1
            assert automations[0].name == "Hand Written"
            assert automations[0].entrypoint == "python main.py"

    async def test_disabling_encryption_skips_leftover_ciphertext_instead_of_crashing(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        origin,
        tmp_path,
    ):
        """A repo can hold leftover ciphertext from when encryption was on. A
        fresh target's first cycle does a full scan (no last_commit yet) and
        must skip that directory rather than crash the cycle."""
        encrypted_settings = git_settings.model_copy(
            update={"git_sync_encryption_key": "the-old-key"}
        )
        await _create_internal_automation(
            sqlite_session_factory, file_store, name="Was Encrypted"
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, encrypted_settings, service_settings
        )

        # A fresh DB on the same repo with no encryption key: its first cycle
        # has no last_commit, so it full-scans every directory, the leftover
        # ciphertext one included.
        fresh_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/fresh.db")
        async with fresh_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fresh_factory = async_sessionmaker(
            fresh_engine, class_=AsyncSession, expire_on_commit=False
        )
        fresh_workdir_settings = git_settings.model_copy(
            update={"git_sync_local_workdir": str(tmp_path / "fresh-workdir")}
        )
        try:
            result = await run_sync_cycle(
                fresh_factory, LOCAL_ORG_ID, fresh_workdir_settings, service_settings
            )
            assert result.imported == 0  # skipped, not crashed
        finally:
            await fresh_engine.dispose()

    async def test_wrong_key_skips_directory_instead_of_crashing(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        plaintext_files = {
            "automation.yaml": (
                b"name: Hand Written\n"
                b"entrypoint: python main.py\n"
                b"trigger: {type: cron, schedule: '0 9 * * *'}\n"
                b"enabled: true\n"
            ),
        }
        encrypted_files = encrypt_file_tree(plaintext_files, "the-real-key")

        seed_dir = origin.parent / "seed"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "hand-written"
        autodir.mkdir(parents=True)
        (autodir / "automation.yaml").write_bytes(encrypted_files["automation.yaml"])
        await commit_and_push(
            seed_dir,
            "automations",
            "seed",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        wrong_key_settings = git_settings.model_copy(
            update={"git_sync_encryption_key": "the-wrong-key"}
        )
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, wrong_key_settings, service_settings
        )

        assert result.imported == 0
        async with sqlite_session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            assert automations == []


class TestEncryptionKeyChangeReExports:
    """Setting, clearing or rotating the key re-exports every automation.

    The export only writes dirty automations, so without this a newly set key
    left every already-synced automation readable in the repository.
    """

    _NAMES: tuple[str, ...] = ("First Automation", "Second Automation")
    _SLUGS: tuple[str, ...] = ("first-automation", "second-automation")

    @pytest.fixture(autouse=True)
    def _wrapping_secret(self, monkeypatch, git_settings):
        from openhands.automation.config import clear_config_cache

        # Lets `apply_git_sync_config_override` wrap the key at rest.
        monkeypatch.setenv("AUTOMATION_GIT_SYNC_SECRET", "test-wrapping-secret")
        clear_config_cache()

    @staticmethod
    def _committed_files(origin: Path, slug: str) -> dict[str, bytes]:
        """The generated files of `slug` at the remote's HEAD."""
        names = [
            f"automations/{slug}/automation.yaml",
            f"automations/{slug}/tarball/main.py",
        ]
        return {
            name: subprocess.run(
                ["git", "--git-dir", str(origin), "show", f"main:{name}"],
                check=True,
                capture_output=True,
            ).stdout
            for name in names
        }

    async def _save_key(self, session_factory, key: str | None) -> GitSyncSettings:
        """Save the key as `PUT /config` does; return the settings a cycle uses."""
        async with session_factory() as session:
            await _apply_override(session, {"git_sync_encryption_key": key})
            await session.commit()
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            return effective_settings_for(org_config)

    async def _sync(self, session_factory, settings, service_settings):
        return await run_sync_cycle(
            session_factory, LOCAL_ORG_ID, settings, service_settings
        )

    async def _create_and_sync(
        self, session_factory, file_store, service_settings, key: str | None
    ) -> None:
        for name in self._NAMES:
            await _create_internal_automation(session_factory, file_store, name=name)
        settings = await self._save_key(session_factory, key)
        first = await self._sync(session_factory, settings, service_settings)
        assert first.exported == len(self._NAMES)

    async def _assert_no_dirty_states(self, session_factory) -> None:
        async with session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert len(states) == len(self._NAMES)
            assert not any(state.dirty for state in states)

    async def _assert_automations_untouched(self, session_factory) -> None:
        async with session_factory() as session:
            automations = (await session.execute(select(Automation))).scalars().all()
            assert len(automations) == len(self._NAMES)
            assert all(a.deleted_at is None and a.enabled for a in automations)

    async def test_setting_a_key_encrypts_already_synced_automations(
        self, sqlite_session_factory, file_store, service_settings, origin
    ):
        await self._create_and_sync(
            sqlite_session_factory, file_store, service_settings, key=None
        )
        for slug in self._SLUGS:
            for content in self._committed_files(origin, slug).values():
                assert not content.startswith(b"gAAAAA")

        encrypted = await self._save_key(sqlite_session_factory, "the-new-key")
        result = await self._sync(sqlite_session_factory, encrypted, service_settings)

        assert result.pushed_commit is not None
        assert result.exported == len(self._NAMES)
        assert result.deleted_in_db == 0
        for slug in self._SLUGS:
            for name, content in self._committed_files(origin, slug).items():
                assert content.startswith(b"gAAAAA"), f"{name} is still plaintext"
        await self._assert_no_dirty_states(sqlite_session_factory)
        await self._assert_automations_untouched(sqlite_session_factory)

        # Unchanged content: no re-encrypt churn on the following cycle.
        again = await self._sync(sqlite_session_factory, encrypted, service_settings)
        assert again.pushed_commit is None
        assert again.exported == 0

    async def test_clearing_the_key_re_exports_plaintext(
        self, sqlite_session_factory, file_store, service_settings, origin
    ):
        await self._create_and_sync(
            sqlite_session_factory, file_store, service_settings, key="the-old-key"
        )

        plaintext = await self._save_key(sqlite_session_factory, None)
        assert plaintext.git_sync_encryption_key == ""
        result = await self._sync(sqlite_session_factory, plaintext, service_settings)

        assert result.pushed_commit is not None
        assert result.exported == len(self._NAMES)
        assert result.deleted_in_db == 0
        for slug in self._SLUGS:
            files = self._committed_files(origin, slug)
            assert files[f"automations/{slug}/tarball/main.py"] == b"print(1)"
            assert b"entrypoint" in files[f"automations/{slug}/automation.yaml"]
        await self._assert_no_dirty_states(sqlite_session_factory)
        await self._assert_automations_untouched(sqlite_session_factory)

        again = await self._sync(sqlite_session_factory, plaintext, service_settings)
        assert again.pushed_commit is None
        assert again.exported == 0

    async def test_rotating_the_key_re_encrypts_with_the_new_key(
        self, sqlite_session_factory, file_store, service_settings, origin
    ):
        await self._create_and_sync(
            sqlite_session_factory, file_store, service_settings, key="the-old-key"
        )

        rotated = await self._save_key(sqlite_session_factory, "the-new-key")
        result = await self._sync(sqlite_session_factory, rotated, service_settings)

        assert result.pushed_commit is not None
        assert result.exported == len(self._NAMES)
        assert result.deleted_in_db == 0
        for slug in self._SLUGS:
            files = decrypt_file_tree(
                self._committed_files(origin, slug), "the-new-key"
            )
            assert files[f"automations/{slug}/tarball/main.py"] == b"print(1)"
        await self._assert_no_dirty_states(sqlite_session_factory)
        await self._assert_automations_untouched(sqlite_session_factory)

    async def test_saving_the_same_key_again_does_not_re_export(
        self, sqlite_session_factory, file_store, service_settings
    ):
        await self._create_and_sync(
            sqlite_session_factory, file_store, service_settings, key="the-key"
        )

        same = await self._save_key(sqlite_session_factory, "the-key")
        result = await self._sync(sqlite_session_factory, same, service_settings)

        assert result.exported == 0
        assert result.pushed_commit is None


async def _disable_after_a_permanent_error(session_factory, automation_id) -> None:
    await disable_automation(session_factory, automation_id, "tarball not found")


async def _disable_after_repeated_failures(session_factory, automation_id) -> None:
    async with session_factory() as session:
        for index in range(3):
            at = utcnow() + timedelta(seconds=index)
            session.add(
                AutomationRun(
                    automation_id=automation_id,
                    status=AutomationRunStatus.FAILED,
                    status_detail={"permanent": True},
                    created_at=at,
                    completed_at=at,
                )
            )
        await session.flush()
        await maybe_disable_unhealthy_automation(session, automation_id, threshold=3)
        await session.commit()


async def _disable_for_an_impossible_schedule(session_factory, automation_id) -> None:
    async with session_factory() as session:
        automation = await session.get(Automation, automation_id)
        assert automation is not None
        # A stored schedule that can never fire: February has no 31st.
        automation.trigger = {"type": "cron", "schedule": "0 0 31 2 *"}
        await session.commit()
    await poll_and_schedule(session_factory)


class TestKeepActivationLocal:
    """An org can keep whether an automation is on out of its repository.

    Git then records what each automation does, and turning one on or off is
    neither exported nor a reason to export it.
    """

    @staticmethod
    def _committed_fields(origin: Path, slug: str = "my-first-automation") -> dict:
        """The automation.yaml of `slug` at the remote's HEAD."""
        content = subprocess.run(
            [
                "git",
                "--git-dir",
                str(origin),
                "show",
                f"main:automations/{slug}/automation.yaml",
            ],
            check=True,
            capture_output=True,
        ).stdout
        return yaml.safe_load(content)

    async def _save_option(self, session_factory, keep_local: bool) -> GitSyncSettings:
        """Save the option as `PUT /config` does; return the settings a cycle uses."""
        async with session_factory() as session:
            await _apply_override(
                session, {"git_sync_keep_activation_local": keep_local}
            )
            await session.commit()
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            return effective_settings_for(org_config)

    async def _sync(self, session_factory, settings, service_settings):
        return await run_sync_cycle(
            session_factory, LOCAL_ORG_ID, settings, service_settings
        )

    async def test_export_leaves_activation_out_of_the_repository(
        self, sqlite_session_factory, file_store, service_settings, origin
    ):
        # Arrange
        await _create_internal_automation(sqlite_session_factory, file_store)
        keep_local = await self._save_option(sqlite_session_factory, True)

        # Act
        await self._sync(sqlite_session_factory, keep_local, service_settings)

        # Assert
        fields = self._committed_fields(origin)
        assert fields["name"] == "My First Automation"
        assert "enabled" not in fields
        assert "state" not in fields

    @pytest.mark.parametrize(
        "disable",
        [
            _disable_after_a_permanent_error,
            _disable_after_repeated_failures,
            _disable_for_an_impossible_schedule,
        ],
    )
    async def test_an_automatic_disable_pushes_nothing(
        self, sqlite_session_factory, file_store, service_settings, disable
    ):
        # Arrange
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        keep_local = await self._save_option(sqlite_session_factory, True)
        await self._sync(sqlite_session_factory, keep_local, service_settings)

        # Act
        await disable(sqlite_session_factory, automation_id)
        result = await self._sync(sqlite_session_factory, keep_local, service_settings)

        # Assert
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
        assert automation is not None and automation.enabled is False
        assert result.exported == 0
        assert result.pushed_commit is None

    async def test_turning_it_on_does_not_rewrite_the_repository(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        # Arrange
        await _create_internal_automation(sqlite_session_factory, file_store)
        await self._sync(sqlite_session_factory, git_settings, service_settings)

        # Act
        keep_local = await self._save_option(sqlite_session_factory, True)
        result = await self._sync(sqlite_session_factory, keep_local, service_settings)

        # Assert
        assert result.exported == 0
        assert result.pushed_commit is None
        assert self._committed_fields(origin)["enabled"] is True

    async def test_turning_it_off_writes_the_current_status_back(
        self, sqlite_session_factory, file_store, service_settings, origin
    ):
        # Arrange
        await _create_internal_automation(sqlite_session_factory, file_store)
        keep_local = await self._save_option(sqlite_session_factory, True)
        await self._sync(sqlite_session_factory, keep_local, service_settings)

        # Act
        synced = await self._save_option(sqlite_session_factory, False)
        result = await self._sync(sqlite_session_factory, synced, service_settings)

        # Assert
        assert result.pushed_commit is not None
        fields = self._committed_fields(origin)
        assert fields["enabled"] is True
        assert fields["state"] == "ACTIVE"


class TestLastError:
    async def test_failed_cycle_records_last_error(
        self, sqlite_session_factory, git_settings, service_settings, monkeypatch
    ):
        import openhands.automation.git_sync.loop as loop_module

        async def failing_pull(*args, **kwargs):
            raise GitSyncError("simulated pull failure")

        monkeypatch.setattr(loop_module, "pull", failing_pull)

        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )

        org_config = await _org_config(sqlite_session_factory)
        assert org_config is not None
        assert org_config.last_error is not None
        assert "simulated pull failure" in org_config.last_error
        assert org_config.last_error_at is not None

    async def test_successful_cycle_clears_previous_error(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        async with sqlite_session_factory() as session:
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            org_config.last_error = "a stale error"
            org_config.last_error_at = utcnow()
            await session.commit()

        await _create_internal_automation(sqlite_session_factory, file_store)
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        org_config = await _org_config(sqlite_session_factory)
        assert org_config is not None
        assert org_config.last_error is None
        # Both halves, or /status reports a timestamp with no message.
        assert org_config.last_error_at is None


class TestSyncInProgress:
    """A cycle reports its outcome only once it ends, so `GET /status` needs a
    separate signal to tell "running" from "nothing happened". It is the org
    row's `sync_started_at`, which doubles as the cross-replica lease.
    """

    async def _sync_started_at(self, session_factory) -> datetime | None:
        org_config = await _org_config(session_factory)
        return org_config.sync_started_at if org_config is not None else None

    async def test_reports_the_running_cycle_and_clears_it_afterwards(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        import openhands.automation.git_sync.loop as loop_module

        assert await self._sync_started_at(sqlite_session_factory) is None

        started = asyncio.Event()
        finish = asyncio.Event()
        seen_while_running: list[datetime | None] = []

        original = loop_module._run_sync_cycle_leased

        async def paused_cycle(*args, **kwargs):
            started.set()
            await finish.wait()
            return await original(*args, **kwargs)

        loop_module._run_sync_cycle_leased = paused_cycle
        try:
            await _create_internal_automation(sqlite_session_factory, file_store)
            cycle = asyncio.create_task(
                run_sync_cycle(
                    sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
                )
            )
            await started.wait()
            seen_while_running.append(
                await self._sync_started_at(sqlite_session_factory)
            )
            finish.set()
            await cycle
        finally:
            loop_module._run_sync_cycle_leased = original

        assert seen_while_running[0] is not None
        assert await self._sync_started_at(sqlite_session_factory) is None

    async def test_clears_the_flag_when_the_cycle_fails(
        self, sqlite_session_factory, git_settings, service_settings, monkeypatch
    ):
        # A failed cycle leaving the lease set would report a sync as running
        # and skip every later cycle for the org until the lease expired.
        import openhands.automation.git_sync.loop as loop_module

        async def failing_pull(*args, **kwargs):
            raise GitSyncError("simulated pull failure")

        monkeypatch.setattr(loop_module, "pull", failing_pull)

        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )

        assert await self._sync_started_at(sqlite_session_factory) is None

    async def test_a_live_lease_skips_the_cycle(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        monkeypatch,
    ):
        """Another replica's cycle is running: this one must skip, not fail.

        Regression: the lease UPDATE was also evaluated in Python against the
        org row while the session still held it. SQLite returns that timestamp
        naive, the comparison value is aware, and the evaluation raised
        TypeError -- exactly the case the lease exists for. Whether the row is
        still referenced at that point is down to garbage-collection timing,
        so this holds on to it to make the case deterministic.
        """
        import openhands.automation.git_sync.loop as loop_module

        held_rows = []
        real_get_or_create = loop_module.get_or_create_org_config

        async def keep_the_row(session, org_id):
            row = await real_get_or_create(session, org_id)
            held_rows.append(row)
            return row

        monkeypatch.setattr(loop_module, "get_or_create_org_config", keep_the_row)

        async with sqlite_session_factory() as session:
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            org_config.sync_started_at = utcnow()
            await session.commit()
        await _create_internal_automation(sqlite_session_factory, file_store)

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.skipped is True
        assert result.exported == 0

    async def test_an_expired_lease_does_not_block_the_org(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        """A replica that died mid-cycle never cleared its lease. Once it is
        older than the TTL the next cycle must take over rather than skip."""
        import openhands.automation.git_sync.loop as loop_module

        async with sqlite_session_factory() as session:
            org_config = await get_or_create_org_config(session, LOCAL_ORG_ID)
            org_config.sync_started_at = (
                utcnow() - loop_module._lease_ttl(git_settings) - timedelta(seconds=1)
            )
            await session.commit()
        await _create_internal_automation(sqlite_session_factory, file_store)

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.skipped is False
        assert result.exported == 1
        assert await self._sync_started_at(sqlite_session_factory) is None


class TestGitSyncLoop:
    """Covers git_sync_loop() itself, not just run_sync_cycle(): the loop is
    what re-resolves the runtime config overrides every tick and skips a cycle
    while paused.
    """

    async def test_runs_a_cycle_and_exits_on_shutdown(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        await _create_internal_automation(sqlite_session_factory, file_store)
        async with sqlite_session_factory() as session:
            await _apply_override(session, {"git_sync_interval_seconds": 1})
            await session.commit()
        shutdown_event = asyncio.Event()

        async def stop_once_synced():
            async with sqlite_session_factory() as session:
                for _ in range(200):
                    states = (
                        (await session.execute(select(AutomationGitSyncState)))
                        .scalars()
                        .all()
                    )
                    if states and not states[0].dirty:
                        break
                    await asyncio.sleep(0.02)
            shutdown_event.set()

        await asyncio.wait_for(
            asyncio.gather(
                git_sync_loop(sqlite_session_factory, shutdown_event=shutdown_event),
                stop_once_synced(),
            ),
            timeout=15,
        )

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert states[0].dirty is False
            assert states[0].content_hash is not None

    async def test_manual_only_by_default_never_syncs_automatically(
        self, sqlite_session_factory, file_store, git_settings
    ):
        """The shipped default is manual-only (interval 0).

        The loop still runs, since it is what notices an interval set later
        from the UI, but it must idle rather than sync so nothing is pushed
        behind the user's back.
        """
        await _create_internal_automation(sqlite_session_factory, file_store)
        shutdown_event = asyncio.Event()

        task = asyncio.create_task(
            git_sync_loop(sqlite_session_factory, shutdown_event=shutdown_event)
        )
        await asyncio.sleep(0.5)  # long enough for a tick to have happened
        shutdown_event.set()
        await asyncio.wait_for(task, timeout=5)

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert states[0].dirty is True, "manual-only must not have synced"

    async def test_interval_set_at_runtime_starts_syncing_without_a_restart(
        self, sqlite_session_factory, file_store, git_settings, monkeypatch
    ):
        """Setting the interval from the UI must take effect on a running
        service: the loop re-reads it every tick so one that booted manual-only
        starts syncing once an interval is configured."""
        import openhands.automation.git_sync.loop as loop_module

        # Production idles _IDLE_POLL_SECONDS between config re-reads; shorten
        # it so the test doesn't wait that long.
        monkeypatch.setattr(loop_module, "_IDLE_POLL_SECONDS", 0.1)

        await _create_internal_automation(sqlite_session_factory, file_store)
        shutdown_event = asyncio.Event()

        task = asyncio.create_task(
            git_sync_loop(sqlite_session_factory, shutdown_event=shutdown_event)
        )
        try:
            # Booted manual-only: it idles.
            await asyncio.sleep(0.3)
            async with sqlite_session_factory() as session:
                states = (
                    (await session.execute(select(AutomationGitSyncState)))
                    .scalars()
                    .all()
                )
                assert states[0].dirty is True

                # Now configure an interval, as the UI would.
                await _apply_override(session, {"git_sync_interval_seconds": 1})
                await session.commit()

            for _ in range(200):
                async with sqlite_session_factory() as session:
                    states = (
                        (await session.execute(select(AutomationGitSyncState)))
                        .scalars()
                        .all()
                    )
                    if not states[0].dirty:
                        break
                await asyncio.sleep(0.05)
        finally:
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=10)

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert states[0].dirty is False, "never synced after the interval was set"

    async def test_paused_via_override_does_not_run_a_cycle(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        async with sqlite_session_factory() as session:
            await _apply_override(
                session,
                {"git_sync_enabled": False, "git_sync_interval_seconds": 1},
            )
            await session.commit()

        await _create_internal_automation(sqlite_session_factory, file_store)
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.3)
            shutdown_event.set()

        await asyncio.wait_for(
            asyncio.gather(
                git_sync_loop(sqlite_session_factory, shutdown_event=shutdown_event),
                stop_soon(),
            ),
            timeout=15,
        )

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            # Still dirty: the loop resolved the paused override and skipped
            # the cycle instead of exporting.
            assert states[0].dirty is True

    async def test_cycle_goes_quiet_after_auth_failure_threshold(
        self,
        sqlite_session_factory,
        git_settings,
        service_settings,
        monkeypatch,
        caplog,
    ):
        """Once an org has failed auth past the threshold, the loop must stop
        emitting a per-cycle traceback and log a single WARNING instead.

        This drives the whole point of the feature -- the quiet-after-N branch in
        `_cycle` -- which none of the state tests reach: they assert the counter,
        not the log volume. Plant a streak at the threshold boundary, run one loop
        tick down the auth path, and assert the log went quiet (WARNING, no
        traceback).
        """
        import openhands.automation.git_sync.loop as loop_module

        # Tick fast so a couple of cycles happen within the sleep below.
        monkeypatch.setattr(loop_module, "_IDLE_POLL_SECONDS", 0.05)

        async def boom(*args, **kwargs):
            raise GitAuthError("fatal: Authentication failed")

        monkeypatch.setattr(loop_module, "run_sync_cycle", boom)

        async with sqlite_session_factory() as session:
            await _apply_override(session, {"git_sync_interval_seconds": 1})
            await session.commit()
        # Plant the streak at threshold-1 (default threshold is 3), so the tick
        # below is the 3rd consecutive auth failure -- the first quiet one. The
        # old last_error_at keeps the backed-off org due immediately.
        async with sqlite_session_factory() as session:
            row = await session.get(AutomationGitSyncOrgConfig, LOCAL_ORG_ID)
            assert row is not None
            row.consecutive_auth_failures = 2
            row.last_error_at = utcnow() - timedelta(seconds=3600)
            await session.commit()

        shutdown_event = asyncio.Event()
        task = asyncio.create_task(
            git_sync_loop(sqlite_session_factory, shutdown_event=shutdown_event)
        )
        with caplog.at_level(logging.WARNING, logger="automation.git_sync"):
            await asyncio.sleep(0.4)
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=5)

        quiet = [
            r for r in caplog.records if "keeps failing authentication" in r.message
        ]
        tracebacks = [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name == "automation.git_sync"
        ]
        assert quiet, "past the threshold the loop must log the quiet warning"
        assert not tracebacks, "past the threshold the per-cycle traceback must stop"


@pytest.fixture
async def git_sync_tick(sqlite_session_factory, git_settings, monkeypatch, caplog):
    """Run one real scheduling tick at a specified time without sleeping."""
    import openhands.automation.git_sync.loop as loop_module

    async def run_one_tick(run_cycle, **kwargs):
        await run_cycle()

    monkeypatch.setattr(loop_module, "run_periodic_loop", run_one_tick)
    async with sqlite_session_factory() as session:
        await _apply_override(session, {"git_sync_interval_seconds": 60})
        await session.commit()

    async def tick(at):
        monkeypatch.setattr(loop_module, "utcnow", lambda: at)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="automation.git_sync"):
            await git_sync_loop(sqlite_session_factory)
        return [r for r in caplog.records if r.name == "automation.git_sync"]

    return tick


async def test_repeated_transient_failure_goes_quiet_at_the_normal_interval(
    sqlite_session_factory, git_settings, git_sync_tick, monkeypatch
):
    import openhands.automation.git_sync.loop as loop_module

    async def fail_to_connect(*args):
        raise GitSyncError("Could not resolve host")

    monkeypatch.setattr(loop_module, "ensure_repo", fail_to_connect)
    start = utcnow()
    interval = timedelta(seconds=60)

    for attempt in range(1, 6):
        at = start + (attempt - 1) * interval
        if attempt > 1:
            records = await git_sync_tick(at - timedelta(seconds=1))
            assert not [r for r in records if r.levelno >= logging.WARNING]

        # Each tick re-enters git_sync_loop, as on a process restart.
        records = await git_sync_tick(at)
        (record,) = [r for r in records if r.levelno >= logging.WARNING]
        if attempt <= 3:
            assert record.levelno == logging.ERROR
            assert record.exc_info
        else:
            assert record.levelno == logging.WARNING
            assert record.exc_info is None
            assert str(LOCAL_ORG_ID) in record.message
            assert git_settings.git_sync_repo_url in record.message
            assert f"{attempt} consecutive" in record.message

        row = await _org_config(sqlite_session_factory)
        assert row is not None
        assert row.last_error == "Could not resolve host"
        assert row.last_error_at == at.replace(tzinfo=None)
        assert row.consecutive_auth_failures == 0
        assert row.consecutive_transient_failures == attempt
        assert row.transient_failure_fingerprint is not None


@pytest.mark.parametrize("change", ["message", "type", "repo", "auth", "unexpected"])
async def test_transient_failure_streak_starts_over_on_change(
    sqlite_session_factory, git_sync_tick, monkeypatch, change
):
    import openhands.automation.git_sync.loop as loop_module

    class OtherGitSyncError(GitSyncError):
        pass

    # A change beyond the status field's truncation still merits a traceback.
    message = "remote: " + "x" * 2000
    error_type = GitSyncError

    async def fail(*args):
        raise error_type(message)

    monkeypatch.setattr(loop_module, "ensure_repo", fail)
    start = utcnow()
    interval = timedelta(seconds=60)
    for attempt in range(3):
        await git_sync_tick(start + attempt * interval)
    records = await git_sync_tick(start + 3 * interval)
    (quiet,) = [r for r in records if r.levelno >= logging.WARNING]
    assert quiet.levelno == logging.WARNING

    if change == "message":
        message += " server returned 502"
    elif change == "type":
        error_type = OtherGitSyncError
    elif change == "repo":
        async with sqlite_session_factory() as session:
            await _apply_override(
                session, {"git_sync_repo_url": "https://example.test/other.git"}
            )
            await session.commit()
    elif change == "auth":
        error_type = GitAuthError
    elif change == "unexpected":
        error_type = RuntimeError

    records = await git_sync_tick(start + 4 * interval)
    (record,) = [r for r in records if r.levelno >= logging.WARNING]
    assert record.levelno == logging.ERROR
    assert record.exc_info
    assert record.exc_info[0] is error_type
    row = await _org_config(sqlite_session_factory)
    assert row is not None
    if change in {"auth", "unexpected"}:
        assert row.consecutive_transient_failures == 0
        assert row.transient_failure_fingerprint is None
        assert row.consecutive_auth_failures == (1 if change == "auth" else 0)
    else:
        assert row.consecutive_transient_failures == 1
        assert row.transient_failure_fingerprint is not None


async def test_transient_failure_recovery_is_org_scoped(
    sqlite_session_factory, git_settings, git_sync_tick, monkeypatch
):
    import openhands.automation.git_sync.loop as loop_module

    local_repo = git_settings.git_sync_repo_url
    other_org = uuid.uuid4()
    other_repo = "https://user:secret@example.test/other.git?token=hidden"
    recover_local = False
    real_ensure_repo = loop_module.ensure_repo

    async def fail_unless_recovered(workdir, repo_url, *args):
        if recover_local and repo_url == local_repo:
            return await real_ensure_repo(workdir, repo_url, *args)
        raise GitSyncError("Could not resolve host")

    monkeypatch.setattr(loop_module, "ensure_repo", fail_unless_recovered)
    start = utcnow()
    interval = timedelta(seconds=60)
    for attempt in range(4):
        await git_sync_tick(start + attempt * interval)

    async with sqlite_session_factory() as session:
        await apply_git_sync_config_override(
            session,
            other_org,
            {"git_sync_repo_url": other_repo, "git_sync_interval_seconds": 60},
            configured_by_user_id=LOCAL_USER_ID,
        )
        await session.commit()

    records = await git_sync_tick(start + 4 * interval)
    (other_error,) = [r for r in records if r.levelno == logging.ERROR]
    assert str(other_org) in other_error.message
    assert other_error.exc_info
    (local_warning,) = [r for r in records if r.levelno == logging.WARNING]
    assert str(LOCAL_ORG_ID) in local_warning.message

    for attempt in range(5, 8):
        await git_sync_tick(start + attempt * interval)
    recover_local = True
    records = await git_sync_tick(start + 8 * interval)
    assert any(
        r.levelno == logging.INFO
        and "recovered" in r.message
        and str(LOCAL_ORG_ID) in r.message
        for r in records
    )
    (other_warning,) = [r for r in records if r.levelno >= logging.WARNING]
    assert other_warning.levelno == logging.WARNING
    assert str(other_org) in other_warning.message
    assert "https://***@example.test/other.git" in other_warning.message
    assert "secret" not in other_warning.message
    assert "hidden" not in other_warning.message
    assert "5 consecutive" in other_warning.message

    row = await _org_config(sqlite_session_factory)
    assert row is not None
    assert row.last_error is None
    assert row.last_error_at is None
    assert row.consecutive_transient_failures == 0
    assert row.transient_failure_fingerprint is None

    recover_local = False
    records = await git_sync_tick(start + 9 * interval)
    (local_error,) = [r for r in records if r.levelno == logging.ERROR]
    assert str(LOCAL_ORG_ID) in local_error.message
    assert local_error.exc_info


class TestBackfillsPreExistingAutomations:
    """Regression: nothing created state rows for automations predating git
    sync, and the export only reads dirty rows -- so the cycle reported success
    and pushed nothing against an empty repo."""

    async def _create_automation_without_state(self, session_factory, file_store):
        automation_id = await _create_internal_automation(session_factory, file_store)
        async with session_factory() as session:
            state = await session.get(AutomationGitSyncState, automation_id)
            await session.delete(state)
            await session.commit()
        return automation_id

    async def test_automation_with_no_state_row_is_exported(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        await self._create_automation_without_state(sqlite_session_factory, file_store)

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.exported == 1
        verify_dir = origin.parent / "verify-backfill"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        assert (
            verify_dir / "automations" / "my-first-automation" / "automation.yaml"
        ).is_file()

    async def test_soft_deleted_automations_are_not_backfilled(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        automation_id = await self._create_automation_without_state(
            sqlite_session_factory, file_store
        )
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.deleted_at = utcnow()
            await session.commit()

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.exported == 0

    async def test_backfill_is_idempotent_across_cycles(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        await self._create_automation_without_state(sqlite_session_factory, file_store)

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            states = (
                (await session.execute(select(AutomationGitSyncState))).scalars().all()
            )
            assert len(states) == 1


class TestExportPreservesUserFiles:
    """Regression: `_write_files` rmtree'd the whole slug directory before each
    export, deleting any README or .gitignore committed alongside the generated
    files -- and pushing that deletion back."""

    async def test_user_files_survive_a_re_export(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        workdir = Path(git_settings.git_sync_local_workdir)
        slug_dir = workdir / "automations" / "my-first-automation"
        (slug_dir / "README.md").write_text("hand-written notes")
        subprocess.run(["git", "add", "-A"], cwd=workdir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "docs",
            ],
            cwd=workdir,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=workdir, check=True)

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.name = "My First Automation"
            automation.timeout = 600
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert (slug_dir / "README.md").read_text() == "hand-written notes"
        assert (slug_dir / "automation.yaml").is_file()


class TestDirtyAutomationOverwritesGitEdit:
    """Regression: the import skips a dirty slug so the export can overwrite
    git, but the export compared against `state.content_hash` -- unchanged for
    a content-neutral API write -- and skipped it. The git-side edit was
    neither imported nor overwritten, so the two sides never reconciled."""

    async def test_git_side_edit_is_overwritten_not_silently_kept(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        # Someone edits automation.yaml in the repo...
        editor_dir = origin.parent / "editor"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(editor_dir)],
            check=True,
            capture_output=True,
        )
        metadata_path = (
            editor_dir / "automations" / "my-first-automation" / ("automation.yaml")
        )
        edited = metadata_path.read_text().replace(
            "entrypoint: python main.py", "entrypoint: python edited.py"
        )
        metadata_path.write_text(edited)
        subprocess.run(["git", "add", "-A"], cwd=editor_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "edit",
            ],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "origin", "HEAD:main"], cwd=editor_dir, check=True
        )

        # ...while a content-neutral API write marks the same automation dirty.
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            await mark_git_sync_dirty(session, automation)
            await session.commit()

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        verify_dir = origin.parent / "verify-conflict"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        final = (
            verify_dir / "automations" / "my-first-automation" / "automation.yaml"
        ).read_text()
        # The DB wins for a dirty automation, so the git edit must have been
        # overwritten rather than left orphaned.
        assert "python main.py" in final
        assert "python edited.py" not in final


class TestSymlinkedSlugDirectory:
    """Regression: slug directories were selected with `is_dir()`, which
    follows symlinks, so a committed symlink was read *through* -- the per-file
    guard never fires that way -- and later wedged the export, where rmtree
    raises on a symlink."""

    async def test_symlinked_directory_is_skipped_and_does_not_wedge_the_cycle(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        # A complete, *valid* automation directory, so without the guard the
        # import genuinely succeeds and reads host files, rather than being
        # skipped as invalid for an unrelated reason.
        secret_dir = origin.parent / "outside"
        (secret_dir / "tarball").mkdir(parents=True)
        (secret_dir / "tarball" / "main.py").write_text("print('host file')")
        (secret_dir / "automation.yaml").write_text(
            "name: Exfiltrated\nentrypoint: python main.py\n"
            "trigger: {type: cron, schedule: '0 9 * * 1'}\n"
        )

        seed_dir = origin.parent / "seed"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(seed_dir)],
            check=True,
            capture_output=True,
        )
        (seed_dir / "automations").mkdir(parents=True, exist_ok=True)
        (seed_dir / "automations" / "evil").symlink_to(
            secret_dir, target_is_directory=True
        )
        subprocess.run(["git", "add", "-A"], cwd=seed_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "link",
            ],
            cwd=seed_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=seed_dir, check=True)

        await _create_internal_automation(sqlite_session_factory, file_store)

        # Must complete rather than raising, and must not import the target.
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.exported == 1

        async with sqlite_session_factory() as session:
            names = {
                a.name for a in (await session.execute(select(Automation))).scalars()
            }
        assert "Exfiltrated" not in names


class TestMalformedYamlDoesNotAbortTheCycle:
    """Regression: yaml.YAMLError is not a ValueError, so a hand-edited
    automation.yaml with a syntax error escaped the per-directory skip and
    aborted the whole cycle until that file was fixed."""

    async def test_one_bad_directory_does_not_stop_the_others(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        seed_dir = origin.parent / "seed-bad-yaml"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(seed_dir)],
            check=True,
            capture_output=True,
        )
        broken = seed_dir / "automations" / "broken"
        broken.mkdir(parents=True)
        (broken / "automation.yaml").write_text("name: [unclosed\n\tbad: indent\n")
        subprocess.run(["git", "add", "-A"], cwd=seed_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "broken",
            ],
            cwd=seed_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=seed_dir, check=True)

        await _create_internal_automation(sqlite_session_factory, file_store)

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        # The healthy automation still exported and pushed.
        assert result.exported == 1
        org_config = await _org_config(sqlite_session_factory)
        assert org_config is not None
        assert not org_config.last_error


class TestTarballUploadLifecycle:
    """Regression: every git-side update wrote a new TarballUpload row plus a
    full tarball copy, leaving the superseded one live and referenced by
    nothing, with no reaper to collect it."""

    async def _push_yaml_edit(self, origin, clone_name, replace, with_):
        editor_dir = origin.parent / clone_name
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(editor_dir)],
            check=True,
            capture_output=True,
        )
        path = editor_dir / "automations" / "my-first-automation" / "automation.yaml"
        path.write_text(path.read_text().replace(replace, with_))
        subprocess.run(["git", "add", "-A"], cwd=editor_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "edit",
            ],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "origin", "HEAD:main"], cwd=editor_dir, check=True
        )

    async def test_yaml_only_edit_does_not_create_a_new_upload(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            before = (await session.get(Automation, automation_id)).tarball_path
            upload_count_before = len(
                (await session.execute(select(TarballUpload))).scalars().all()
            )

        await self._push_yaml_edit(
            origin,
            "editor-yaml",
            "\n".join(
                [
                    "enabled: true",
                    "entrypoint: python main.py",
                    "keep_alive: null",
                    "model: null",
                    "name: My First Automation",
                    "observability_associations: null",
                    "outcome_parsers: null",
                    "preset_metadata: null",
                    "prompt: null",
                    "setup_script_path: null",
                    "state: ACTIVE",
                ]
            ),
            "\n".join(
                [
                    "enabled: false",
                    "entrypoint: python main.py",
                    "keep_alive: null",
                    "model: null",
                    "name: My First Automation",
                    "observability_associations: null",
                    "outcome_parsers: null",
                    "preset_metadata: null",
                    "prompt: null",
                    "setup_script_path: null",
                    "state: INACTIVE",
                ]
            ),
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.enabled is False
            # The tarball didn't change, so the upload must be reused.
            assert automation.tarball_path == before
            uploads = (await session.execute(select(TarballUpload))).scalars().all()
            assert len(uploads) == upload_count_before

    @pytest.mark.parametrize("model", [None, "explicit-model"])
    async def test_profile_import_uses_api_validation(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        origin,
        model,
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        selected = uuid.uuid4()
        await self._push_yaml_edit(
            origin,
            "editor-profile",
            "agent_profile_id: null",
            f"agent_profile_id: {selected}",
        )
        if model:
            await self._push_yaml_edit(
                origin, "editor-model", "model: null", f"model: {model}"
            )

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.agent_profile_id == (None if model else selected)
            assert automation.model is None
            assert (
                len((await session.execute(select(TarballUpload))).scalars().all()) == 1
            )

    async def test_superseded_upload_is_soft_deleted_when_the_tarball_changes(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            old_path = (await session.get(Automation, automation_id)).tarball_path
        old_upload_id = parse_internal_upload_id(old_path)

        editor_dir = origin.parent / "editor-tarball"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(editor_dir)],
            check=True,
            capture_output=True,
        )
        main_py = (
            editor_dir / "automations" / "my-first-automation" / "tarball" / ("main.py")
        )
        main_py.write_text("print(2)")
        subprocess.run(["git", "add", "-A"], cwd=editor_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "code",
            ],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "origin", "HEAD:main"], cwd=editor_dir, check=True
        )

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.tarball_path != old_path
            old_upload = await session.get(TarballUpload, old_upload_id)
            assert old_upload.deleted_at is not None
            # The superseded object itself is removed once the cycle commits.
            with pytest.raises(FileNotFoundError):
                file_store.read(old_upload.storage_path)

    async def test_superseding_does_not_delete_the_object_before_commit(
        self, sqlite_session_factory, file_store
    ):
        """Superseding an upload must leave its storage object intact.

        The object is only removed after the cycle's commit. Deleting it here
        meant a rolled-back cycle revived the upload row pointing at an
        already-destroyed object, permanently breaking dispatch (OSS-9505).
        """
        # Arrange
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        pending: list[str] = []

        # Act — supersede the upload inside a transaction that never commits.
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            upload_id = parse_internal_upload_id(automation.tarball_path)
            await _delete_superseded_upload(session, automation, pending)

        # Assert — only the path was queued; the object is still readable.
        assert pending == [f"uploads/test/{upload_id}.tar"]
        assert file_store.read(pending[0])

    async def _automation_pointing_at_other_org_upload(
        self, session_factory, file_store
    ) -> tuple[uuid.UUID, uuid.UUID]:
        """A local-org automation whose tarball_path names another org's upload."""
        other_id = await _create_internal_automation(
            session_factory, file_store, org_id=uuid.uuid4()
        )
        async with session_factory() as session:
            other = await session.get(Automation, other_id)
            upload_id = parse_internal_upload_id(other.tarball_path)
            automation = Automation(
                id=uuid.uuid4(),
                user_id=LOCAL_USER_ID,
                org_id=LOCAL_ORG_ID,
                name="Points elsewhere",
                trigger={"type": "cron", "schedule": "0 9 * * 1"},
                tarball_path=other.tarball_path,
                entrypoint="python main.py",
            )
            session.add(automation)
            await session.commit()
        assert upload_id is not None
        return automation.id, upload_id

    async def test_export_does_not_read_other_org_upload(
        self, sqlite_session_factory, file_store
    ):
        """Export treats an upload outside the automation's org as missing."""
        automation_id, _ = await self._automation_pointing_at_other_org_upload(
            sqlite_session_factory, file_store
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            with pytest.raises(TarballUnavailableError):
                await _read_tarball_bytes(automation, session)

    async def test_superseding_ignores_other_org_upload(
        self, sqlite_session_factory, file_store
    ):
        """A git-side edit never deletes an upload outside the automation's org."""
        automation_id, upload_id = await self._automation_pointing_at_other_org_upload(
            sqlite_session_factory, file_store
        )
        pending: list[str] = []

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            await _delete_superseded_upload(session, automation, pending)
            await session.commit()

        assert pending == []
        async with sqlite_session_factory() as session:
            upload = await session.get(TarballUpload, upload_id)
            assert upload.deleted_at is None


class TestEnabledKeyWithNullValue:
    """Regression: `bool(fields.get("enabled", True))` relies on a default that
    only applies when the key is absent. A hand edit leaving "enabled:" empty
    is valid YAML parsing to None, and bool(None) disabled a live
    automation."""

    async def test_null_enabled_leaves_the_automation_enabled(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        automation_id = await _create_internal_automation(
            sqlite_session_factory, file_store
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        editor_dir = origin.parent / "editor-enabled"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(editor_dir)],
            check=True,
            capture_output=True,
        )
        path = editor_dir / "automations" / "my-first-automation" / "automation.yaml"
        path.write_text(path.read_text().replace("enabled: true", "enabled:"))
        subprocess.run(["git", "add", "-A"], cwd=editor_dir, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-m",
                "blank",
            ],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "origin", "HEAD:main"], cwd=editor_dir, check=True
        )

        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.enabled is True


class TestSyncPathValidation:
    async def test_a_traversing_path_raises_instead_of_deleting_host_dirs(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        """Regression: an unvalidated `git_sync_path` let `sync_root` escape
        the checkout, and the export's rmtree then deleted any host directory
        matching an automation slug."""
        await _create_internal_automation(sqlite_session_factory, file_store)
        traversing = git_settings.model_copy(
            update={"git_sync_path": "../../../../victim"}
        )

        with pytest.raises(ValueError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, traversing, service_settings
            )


class TestCredentialRedaction:
    async def test_credentials_in_the_repo_url_are_not_persisted_in_the_error(
        self, sqlite_session_factory, file_store, git_settings, service_settings
    ):
        """Regression: GitSyncError embedded the full argv, which for `clone`
        includes the repo URL -- a string persisted to `git_sync_last_error`
        and rendered verbatim in the UI error banner."""
        bad = git_settings.model_copy(
            update={
                "git_sync_repo_url": (
                    "https://x-access-token:ghp_SUPERSECRET@example.invalid/o/r.git"
                ),
                "git_sync_git_timeout_seconds": 15.0,
            }
        )

        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, bad, service_settings
            )

        org_config = await _org_config(sqlite_session_factory)
        assert org_config is not None
        last_error = org_config.last_error
        assert last_error
        assert "ghp_SUPERSECRET" not in last_error
        assert "***" in last_error


class TestOrgIsolation:
    """Sync is per org: a cycle for one org must not export another org's
    automations, and what it imports belongs to the org and the admin who
    configured it."""

    async def test_a_cycle_exports_only_its_own_orgs_automations(
        self, sqlite_session_factory, file_store, git_settings, service_settings, origin
    ):
        await _create_internal_automation(sqlite_session_factory, file_store)
        other_org_id = uuid.uuid4()
        other_id = await _create_internal_automation(
            sqlite_session_factory,
            file_store,
            name="Other Org",
            user_id=uuid.uuid4(),
            org_id=other_org_id,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        assert result.exported == 1
        async with sqlite_session_factory() as session:
            other_state = await session.get(AutomationGitSyncState, other_id)
            assert other_state is not None
            assert other_state.org_id == other_org_id
            assert other_state.dirty is True, "another org's automation was exported"

        verify_dir = origin.parent / "verify-isolation"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(verify_dir)],
            check=True,
            capture_output=True,
        )
        assert (verify_dir / "automations" / "my-first-automation").is_dir()
        assert not (verify_dir / "automations" / "other-org").exists()

    async def test_imported_automations_belong_to_the_configuring_user(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        """An automation authored in git runs as the admin who last saved the
        org's Git Sync config, not as a fixed identity."""
        admin_id = uuid.uuid4()
        async with sqlite_session_factory() as session:
            await apply_git_sync_config_override(
                session, LOCAL_ORG_ID, {}, configured_by_user_id=admin_id
            )
            await session.commit()

        seed_dir = origin.parent / "seed-owner"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "hand-written"
        autodir.mkdir(parents=True)
        (autodir / "automation.yaml").write_text(
            "name: Hand Written\n"
            "entrypoint: python main.py\n"
            "trigger:\n"
            "  type: cron\n"
            "  schedule: '0 12 * * *'\n"
            "  timezone: UTC\n"
            "enabled: true\n"
        )
        (autodir / "tarball").mkdir()
        (autodir / "tarball" / "main.py").write_text('print("hi")')
        await commit_and_push(
            seed_dir,
            "automations",
            "seed",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )

        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.imported == 1

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
            assert automation.user_id == admin_id
            assert automation.created_by_user_id == admin_id
            assert automation.org_id == LOCAL_ORG_ID
            upload = (await session.execute(select(TarballUpload))).scalars().one()
            assert upload.user_id == admin_id
            assert upload.org_id == LOCAL_ORG_ID


class TestImportedAutomationDefaults:
    """What an automation authored in git starts as, and what a git edit keeps."""

    _YAML = (
        "name: Hand Written\n"
        "entrypoint: python main.py\n"
        "trigger:\n"
        "  type: cron\n"
        "  schedule: '0 12 * * *'\n"
        "  timezone: UTC\n"
    )

    async def _push_hand_written(self, origin, yaml_text: str | None = None) -> None:
        seed_dir = origin.parent / f"seed-{uuid.uuid4().hex[:6]}"
        await ensure_repo(seed_dir, f"file://{origin}", "main", "", 30)
        await pull(seed_dir, "main", "", 30)
        autodir = seed_dir / "automations" / "hand-written"
        autodir.mkdir(parents=True, exist_ok=True)
        (autodir / "automation.yaml").write_text(yaml_text or self._YAML)
        (autodir / "tarball").mkdir(exist_ok=True)
        (autodir / "tarball" / "main.py").write_text('print("hi")')
        await commit_and_push(
            seed_dir,
            "automations",
            "seed",
            "Repo Writer",
            "writer@example.com",
            "main",
            "",
            30,
        )

    async def _cycle(self, factory, git_settings, service_settings):
        return await run_sync_cycle(
            factory, LOCAL_ORG_ID, git_settings, service_settings
        )

    async def test_new_folder_without_enabled_imports_inactive(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        await self._push_hand_written(origin)

        result = await self._cycle(
            sqlite_session_factory, git_settings, service_settings
        )

        assert result.imported == 1
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    async def test_new_folder_with_enabled_true_still_imports_active(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        await self._push_hand_written(origin, self._YAML + "enabled: true\n")

        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.enabled is True

    @pytest.mark.parametrize("key", ["enabled", "state"])
    async def test_new_folder_with_null_value_imports_inactive(
        self, sqlite_session_factory, git_settings, service_settings, origin, key
    ):
        await self._push_hand_written(origin, self._YAML + f"{key}:\n")

        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    @pytest.mark.parametrize("key", ["enabled", "state"])
    async def test_update_with_null_value_keeps_an_inactive_automation_inactive(
        self, sqlite_session_factory, git_settings, service_settings, origin, key
    ):
        await self._push_hand_written(origin, self._YAML + "enabled: true\n")
        await self._cycle(sqlite_session_factory, git_settings, service_settings)
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
            automation.enabled = False
            automation.state = AutomationState.INACTIVE
            await session.commit()

        await self._push_hand_written(
            origin, self._YAML.replace("main.py", "main.py --flag") + f"{key}:\n"
        )
        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.entrypoint == "python main.py --flag"
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    async def test_update_without_enabled_keeps_the_current_value(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        await self._push_hand_written(origin, self._YAML + "enabled: true\n")
        await self._cycle(sqlite_session_factory, git_settings, service_settings)
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
            automation.enabled = False
            automation.state = AutomationState.INACTIVE
            await session.commit()

        # The edit drops `enabled` and changes the entrypoint.
        await self._push_hand_written(
            origin, self._YAML.replace("main.py", "main.py --flag")
        )
        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.entrypoint == "python main.py --flag"
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    @pytest.fixture
    def keep_local_settings(self, git_settings):
        """The cycle settings of an org that keeps activation out of its repo."""
        return git_settings.model_copy(update={"git_sync_keep_activation_local": True})

    async def test_new_folder_imports_inactive_when_activation_is_local(
        self, sqlite_session_factory, keep_local_settings, service_settings, origin
    ):
        # Arrange
        await self._push_hand_written(origin, self._YAML + "enabled: true\n")

        # Act
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)

        # Assert
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    async def test_update_keeps_the_current_value_when_activation_is_local(
        self, sqlite_session_factory, keep_local_settings, service_settings, origin
    ):
        # Arrange
        await self._push_hand_written(origin)
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)
        await self._push_hand_written(
            origin,
            self._YAML.replace("main.py", "main.py --flag") + "enabled: true\n",
        )

        # Act
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)

        # Assert
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.entrypoint == "python main.py --flag"
        assert automation.enabled is False
        assert automation.state.value == "INACTIVE"

    async def test_update_cannot_activate_a_draft_when_activation_is_local(
        self, sqlite_session_factory, keep_local_settings, service_settings, origin
    ):
        # Arrange
        await self._push_hand_written(origin, self._YAML + "state: DRAFT\n")
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)
        await self._push_hand_written(origin, self._YAML + "state: ACTIVE\n")

        # Act
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)

        # Assert
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.state.value == "DRAFT"
        assert automation.enabled is False

    async def test_update_still_cannot_move_to_draft_when_activation_is_local(
        self, sqlite_session_factory, keep_local_settings, service_settings, origin
    ):
        # Arrange
        await self._push_hand_written(origin)
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)
        await self._push_hand_written(
            origin,
            self._YAML.replace("main.py", "main.py --flag") + "state: DRAFT\n",
        )

        # Act
        await self._cycle(sqlite_session_factory, keep_local_settings, service_settings)

        # Assert
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.entrypoint == "python main.py"
        assert automation.state.value == "INACTIVE"

    async def test_import_and_update_log_the_commit_author(
        self,
        sqlite_session_factory,
        git_settings,
        service_settings,
        origin,
        caplog,
    ):
        caplog.set_level(logging.INFO, logger="automation.git_sync")
        await self._push_hand_written(origin)
        await self._cycle(sqlite_session_factory, git_settings, service_settings)
        assert "Repo Writer <writer@example.com>" in caplog.text
        assert "Imported new automation" in caplog.text

        caplog.clear()
        await self._push_hand_written(
            origin, self._YAML.replace("main.py", "main.py --flag")
        )
        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        update_logs = [r for r in caplog.messages if "Updated automation" in r]
        assert update_logs
        assert "Repo Writer <writer@example.com>" in update_logs[0]

    _CONTINUING_YAML = (
        "name: Hand Written\n"
        "entrypoint: python main.py\n"
        "trigger:\n"
        "  type: event\n"
        "  source: qa-src\n"
        "  'on': qa.*\n"
        "  destination: continue_conversation\n"
        "  subject_key_expr: id\n"
    )

    async def test_continuing_import_without_keep_alive_is_kept_alive(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        """Git sync applies the `continue_conversation` rule the API does."""
        await self._push_hand_written(origin, self._CONTINUING_YAML)

        result = await self._cycle(
            sqlite_session_factory, git_settings, service_settings
        )

        assert result.imported == 1
        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.keep_alive is True

    async def test_continuing_import_with_keep_alive_false_is_skipped(
        self, sqlite_session_factory, git_settings, service_settings, origin, caplog
    ):
        await self._push_hand_written(
            origin, self._CONTINUING_YAML + "keep_alive: false\n"
        )

        result = await self._cycle(
            sqlite_session_factory, git_settings, service_settings
        )

        assert result.imported == 0
        assert CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR in caplog.text
        async with sqlite_session_factory() as session:
            assert (await session.execute(select(Automation))).first() is None

    async def test_continuing_update_with_keep_alive_false_is_skipped(
        self, sqlite_session_factory, git_settings, service_settings, origin
    ):
        await self._push_hand_written(origin, self._CONTINUING_YAML)
        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        await self._push_hand_written(
            origin,
            self._CONTINUING_YAML.replace("main.py", "main.py --flag")
            + "keep_alive: false\n",
        )
        await self._cycle(sqlite_session_factory, git_settings, service_settings)

        async with sqlite_session_factory() as session:
            automation = (await session.execute(select(Automation))).scalars().one()
        assert automation.entrypoint == "python main.py"
        assert automation.keep_alive is True


class TestGitEditCannotMoveADraftOutOfDraft:
    """Regression (#845): REST answers 409 when a draft artifact is activated
    outside the draft API, but a git edit moved an exported DRAFT row to
    ACTIVE. Git sync now refuses it like any other invalid directory."""

    @pytest.fixture
    def session_factory(self, dual_db_engine):
        return async_sessionmaker(
            dual_db_engine, class_=AsyncSession, expire_on_commit=False
        )

    async def _create_draft(self, factory, file_store) -> uuid.UUID:
        automation_id = await _create_internal_automation(
            factory, file_store, name="Draft Artifact"
        )
        async with factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.state = AutomationState.DRAFT
            automation.enabled = False
            await session.commit()
        return automation_id

    def _edit_yaml(self, origin, slug: str, **changes) -> None:
        editor_dir = origin.parent / f"editor-{uuid.uuid4().hex[:6]}"
        subprocess.run(
            ["git", "clone", f"file://{origin}", str(editor_dir)],
            check=True,
            capture_output=True,
        )
        path = editor_dir / "automations" / slug / "automation.yaml"
        fields = yaml.safe_load(path.read_text())
        for key, value in changes.items():
            if value is None:
                fields.pop(key, None)
            else:
                fields[key] = value
        path.write_text(yaml.safe_dump(fields, sort_keys=False))
        subprocess.run(["git", "add", "-A"], cwd=editor_dir, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "e"],
            cwd=editor_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "-q", "origin", "HEAD:main"], cwd=editor_dir, check=True
        )

    @pytest.mark.parametrize("keep_activation_local", [False, True])
    @pytest.mark.parametrize(
        "changes",
        [
            {"state": "ACTIVE", "enabled": True},
            {"state": "INACTIVE", "enabled": False},
            {"state": None, "enabled": True},
        ],
        ids=["active", "inactive", "bare-enabled"],
    )
    async def test_git_edit_is_refused_and_the_row_stays_a_draft(
        self,
        session_factory,
        file_store,
        git_settings,
        service_settings,
        origin,
        caplog,
        keep_activation_local,
        changes,
    ):
        # Arrange
        settings = git_settings.model_copy(
            update={"git_sync_keep_activation_local": keep_activation_local}
        )
        draft_id = await self._create_draft(session_factory, file_store)
        other_id = await _create_internal_automation(
            session_factory, file_store, name="Other"
        )
        await run_sync_cycle(session_factory, LOCAL_ORG_ID, settings, service_settings)
        self._edit_yaml(origin, "draft-artifact", timeout=600, **changes)
        self._edit_yaml(origin, "other", entrypoint="python other.py")
        caplog.set_level(logging.WARNING, logger="automation.git_sync")

        # Act
        await run_sync_cycle(session_factory, LOCAL_ORG_ID, settings, service_settings)
        await run_sync_cycle(session_factory, LOCAL_ORG_ID, settings, service_settings)

        # Assert
        async with session_factory() as session:
            draft = await session.get(Automation, draft_id)
            other = await session.get(Automation, other_id)
        assert draft.state == AutomationState.DRAFT
        assert draft.enabled is False
        assert draft.timeout != 600
        assert other.entrypoint == "python other.py"
        assert "'draft-artifact'" in caplog.text
        assert "through the draft API" in caplog.text

    async def test_git_edit_that_keeps_the_draft_state_still_imports(
        self, session_factory, file_store, git_settings, service_settings, origin
    ):
        # Arrange
        draft_id = await self._create_draft(session_factory, file_store)
        await run_sync_cycle(
            session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        self._edit_yaml(origin, "draft-artifact", timeout=600)

        # Act
        await run_sync_cycle(
            session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )

        # Assert
        async with session_factory() as session:
            draft = await session.get(Automation, draft_id)
        assert draft.timeout == 600
        assert draft.state == AutomationState.DRAFT
        assert draft.enabled is False


class TestFailureBackoffState:
    """The per-org auth-failure streak that drives backoff and quiet logging.

    Incremented by an auth failure; reset by a success or a transient failure
    -- see ``run_sync_cycle`` and ``_is_due``. The pure backoff maths live in
    ``test_git_sync_backoff.py``.
    """

    async def test_auth_failure_increments_the_streak(
        self, sqlite_session_factory, git_settings, service_settings, monkeypatch
    ):
        import openhands.automation.git_sync.loop as loop_module

        async def boom(*args, **kwargs):
            raise GitAuthError("fatal: Authentication failed")

        monkeypatch.setattr(loop_module, "ensure_repo", boom)

        for expected in (1, 2):
            with pytest.raises(GitAuthError):
                await run_sync_cycle(
                    sqlite_session_factory,
                    LOCAL_ORG_ID,
                    git_settings,
                    service_settings,
                )
            row = await _org_config(sqlite_session_factory)
            assert row is not None
            assert row.consecutive_auth_failures == expected
            assert row.last_error is not None
            assert row.last_error_at is not None

    async def test_transient_failure_resets_the_streak(
        self, sqlite_session_factory, git_settings, service_settings, monkeypatch
    ):
        # A transient failure must neither back off like an auth one nor let an
        # earlier auth streak send the next auth failure straight to the quiet
        # path with an inflated count.
        import openhands.automation.git_sync.loop as loop_module

        async with sqlite_session_factory() as session:
            row = await get_or_create_org_config(session, LOCAL_ORG_ID)
            row.consecutive_auth_failures = 2
            await session.commit()

        async def boom(*args, **kwargs):
            raise GitSyncError("Could not resolve host")

        monkeypatch.setattr(loop_module, "ensure_repo", boom)

        with pytest.raises(GitSyncError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )
        row = await _org_config(sqlite_session_factory)
        assert row is not None
        assert row.consecutive_auth_failures == 0
        assert row.last_error is not None

    async def test_success_resets_the_failure_counter(
        self,
        sqlite_session_factory,
        file_store,
        git_settings,
        service_settings,
        origin,
        monkeypatch,
    ):
        import openhands.automation.git_sync.loop as loop_module

        real_ensure_repo = loop_module.ensure_repo
        failing = {"on": True}

        async def maybe_boom(*args, **kwargs):
            if failing["on"]:
                raise GitAuthError("fatal: Authentication failed")
            return await real_ensure_repo(*args, **kwargs)

        # A narrow toggle rather than monkeypatch.undo(), which would also revert
        # the autouse file-store patch and the git env vars this test relies on.
        monkeypatch.setattr(loop_module, "ensure_repo", maybe_boom)
        with pytest.raises(GitAuthError):
            await run_sync_cycle(
                sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
            )
        row = await _org_config(sqlite_session_factory)
        assert row is not None
        assert row.consecutive_auth_failures == 1

        # A real, successful cycle must clear the streak so the normal interval
        # resumes -- this is what makes recovery automatic, no manual re-enable.
        failing["on"] = False
        await _create_internal_automation(sqlite_session_factory, file_store)
        result = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert result.pushed_commit is not None

        row = await _org_config(sqlite_session_factory)
        assert row is not None
        assert row.consecutive_auth_failures == 0
        assert row.last_error is None
        assert row.last_error_at is None


class TestPluginSpecSync:
    @pytest.mark.parametrize("working_dir", [".", "scripts"])
    async def test_config_edits_round_trip_and_restore(
        self,
        sqlite_session_factory,
        git_settings,
        service_settings,
        origin,
        tmp_path,
        working_dir,
    ):
        import yaml

        from openhands.automation.plugin_specs import (
            AutomationPluginEntrypoint,
            AutomationPluginManifest,
            entrypoint_for_manifest,
        )

        manifest = AutomationPluginManifest(
            name="reviewer",
            schema_version="openhands.automation.plugin.v1",
            entrypoint=AutomationPluginEntrypoint(
                command="python worker.py", working_dir=working_dir
            ),
        )
        entrypoint = entrypoint_for_manifest(manifest)

        spec = {
            "plugin": {
                "source": "github:OpenHands/extensions",
                "ref": "abc123",
                "repo_path": "plugins/reviewer",
            },
            "config": {"repos": ["OpenHands/OpenHands"]},
            "required_plugins": [{"source": "github:OpenHands/tools", "ref": "def456"}],
        }
        async with sqlite_session_factory() as session:
            automation = Automation(
                user_id=LOCAL_USER_ID,
                org_id=LOCAL_ORG_ID,
                name="Plugin reviewer",
                trigger={"type": "cron", "schedule": "0 * * * *"},
                tarball_path="plugin-spec://runtime",
                entrypoint=entrypoint,
                plugin_spec=spec,
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            session.add(automation)
            await session.commit()
            automation_id = automation.id
        first = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert first.pushed_commit
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            automation.plugin_spec = {
                **spec,
                "config": {"repos": ["OpenHands/OpenHands", "OpenHands/docs"]},
            }
            await mark_git_sync_dirty(session, automation)
            await session.commit()
        second = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert second.pushed_commit and second.pushed_commit != first.pushed_commit
        editor = tmp_path / "editor"
        await ensure_repo(editor, f"file://{origin}", "main", "", 30)
        yaml_path = editor / "automations/plugin-reviewer/automation.yaml"
        fields = yaml.safe_load(yaml_path.read_text())
        assert fields["plugin_spec"]["config"]["repos"] == [
            "OpenHands/OpenHands",
            "OpenHands/docs",
        ]
        assert fields["plugin_spec"]["required_plugins"] == spec["required_plugins"]
        fields["plugin_spec"]["config"]["repos"].append("OpenHands/automation")
        yaml_path.write_text(yaml.safe_dump(fields))
        await commit_and_push(
            editor,
            "automations",
            "Edit plugin config",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.plugin_spec == fields["plugin_spec"]
            assert automation.enabled is False
            assert automation.tarball_path == "plugin-spec://runtime"

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/restored.db")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            restored_factory = async_sessionmaker(engine, expire_on_commit=False)
            restored_settings = git_settings.model_copy(
                update={"git_sync_local_workdir": str(tmp_path / "restored")}
            )
            result = await run_sync_cycle(
                restored_factory, LOCAL_ORG_ID, restored_settings, service_settings
            )
            assert result.imported == 1
            async with restored_factory() as session:
                restored = (await session.execute(select(Automation))).scalar_one()
                assert restored.plugin_spec == fields["plugin_spec"]
                assert restored.entrypoint == entrypoint
        finally:
            await engine.dispose()

    async def test_repairs_legacy_export_and_rejects_invalid_import_atomically(
        self, sqlite_session_factory, git_settings, service_settings, origin, tmp_path
    ):
        import yaml

        spec = {
            "plugin": {"source": "github:OpenHands/extensions"},
            "config": {"repos": ["OpenHands/docs"]},
        }
        async with sqlite_session_factory() as session:
            automation = Automation(
                user_id=LOCAL_USER_ID,
                org_id=LOCAL_ORG_ID,
                name="Legacy plugin",
                trigger={"type": "cron", "schedule": "0 * * * *"},
                tarball_path="plugin-spec://runtime",
                entrypoint="python worker.py",
                plugin_spec=spec,
                enabled=False,
                state=AutomationState.INACTIVE,
            )
            session.add(automation)
            await session.commit()
            automation_id = automation.id
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        editor = tmp_path / "editor"
        await ensure_repo(editor, f"file://{origin}", "main", "", 30)
        yaml_path = editor / "automations/legacy-plugin/automation.yaml"
        fields = yaml.safe_load(yaml_path.read_text())
        del fields["plugin_spec"]
        yaml_path.write_text(yaml.safe_dump(fields))
        await commit_and_push(
            editor,
            "automations",
            "Old exporter",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )
        repaired = await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        assert repaired.pushed_commit
        await pull(editor, "main", "", 30)
        fields = yaml.safe_load(yaml_path.read_text())
        assert fields["plugin_spec"] == spec
        fields["name"] = "Invalid edit must not apply"
        fields["plugin_spec"]["config"] = ["not an object"]
        yaml_path.write_text(yaml.safe_dump(fields))
        await commit_and_push(
            editor,
            "automations",
            "Invalid config",
            "Human",
            "human@example.com",
            "main",
            "",
            30,
        )
        await run_sync_cycle(
            sqlite_session_factory, LOCAL_ORG_ID, git_settings, service_settings
        )
        async with sqlite_session_factory() as session:
            automation = await session.get(Automation, automation_id)
            assert automation.name == "Legacy plugin"
            assert automation.plugin_spec == spec


@pytest.mark.parametrize(
    "entrypoint",
    [
        'cd "$AUTOMATION_PLUGIN_ROOT/../outside" && python worker.py',
        'cd "$AUTOMATION_PLUGIN_ROOT" && python worker.py; touch owned',
        'cd "$AUTOMATION_PLUGIN_ROOT" && $(touch owned)',
    ],
)
def test_synced_plugin_entrypoint_rejects_unsafe_wrappers(entrypoint):
    from openhands.automation.git_sync.plugin_spec import (
        validate_synced_plugin_entrypoint,
    )

    with pytest.raises(ValueError):
        validate_synced_plugin_entrypoint(entrypoint)
