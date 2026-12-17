"""Tests for database module."""

import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation import db as db_module
from openhands.automation.config import ServiceSettings
from openhands.automation.db import (
    _build_asyncpg_connect_args,
    _build_pg8000_connect_args,
    _create_sqlite_engine,
    alembic_engine_args,
    get_read_session,
    is_sqlite_url,
    normalize_url_for_alembic,
    set_sqlite_mode,
    using_sqlite,
)


# Get the project root directory (parent of tests/)
PROJECT_ROOT = Path(__file__).parent.parent


class TestIsSqliteUrl:
    """Tests for is_sqlite_url helper function."""

    def test_sqlite_url(self):
        """Standard SQLite URL is detected."""
        assert is_sqlite_url("sqlite:///test.db") is True

    def test_sqlite_aiosqlite_url(self):
        """SQLite with aiosqlite driver is detected."""
        assert is_sqlite_url("sqlite+aiosqlite:///test.db") is True

    def test_sqlite_absolute_path(self):
        """SQLite URL with absolute path is detected."""
        assert is_sqlite_url("sqlite+aiosqlite:////data/automations.db") is True

    def test_postgresql_url(self):
        """PostgreSQL URL is not detected as SQLite."""
        assert is_sqlite_url("postgresql://user:pass@host/db") is False

    def test_postgresql_asyncpg_url(self):
        """PostgreSQL with asyncpg driver is not detected as SQLite."""
        assert is_sqlite_url("postgresql+asyncpg://user:pass@host/db") is False

    def test_empty_url(self):
        """Empty URL is not detected as SQLite."""
        assert is_sqlite_url("") is False


class TestSqliteModeFlag:
    """Tests for SQLite mode flag functions."""

    def test_default_is_false(self):
        """Default mode is not SQLite."""
        set_sqlite_mode(False)  # Reset to default
        assert using_sqlite() is False

    def test_set_sqlite_mode_true(self):
        """Setting SQLite mode to True works."""
        set_sqlite_mode(True)
        assert using_sqlite() is True
        set_sqlite_mode(False)  # Reset

    def test_set_sqlite_mode_false(self):
        """Setting SQLite mode to False works."""
        set_sqlite_mode(True)
        set_sqlite_mode(False)
        assert using_sqlite() is False


class TestCreateSqliteEngine:
    """Tests for SQLite engine creation."""

    def test_creates_engine_with_aiosqlite_driver(self):
        """Engine is created with aiosqlite driver."""
        result = _create_sqlite_engine("sqlite:///test.db")
        assert result.is_sqlite is True
        assert result.connector is None
        # Check that the URL was converted to use aiosqlite
        url_str = str(result.engine.url)
        assert "aiosqlite" in url_str

    def test_preserves_aiosqlite_driver(self):
        """If aiosqlite is already specified, it's preserved."""
        result = _create_sqlite_engine("sqlite+aiosqlite:///test.db")
        assert result.is_sqlite is True
        url_str = str(result.engine.url)
        assert "aiosqlite" in url_str

    def test_absolute_path(self):
        """SQLite with absolute path works."""
        result = _create_sqlite_engine("sqlite+aiosqlite:////data/automations.db")
        assert result.is_sqlite is True

    @pytest.mark.asyncio
    async def test_configures_file_database_for_concurrent_service_tasks(
        self, tmp_path: Path
    ):
        result = _create_sqlite_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
        try:
            async with result.engine.connect() as connection:
                assert (
                    await connection.execute(text("PRAGMA journal_mode"))
                ).scalar() == "wal"
                assert (
                    await connection.execute(text("PRAGMA foreign_keys"))
                ).scalar() == 1
                assert (
                    await connection.execute(text("PRAGMA busy_timeout"))
                ).scalar() == 30_000
        finally:
            await result.dispose()

    @pytest.mark.asyncio
    async def test_waits_for_a_short_lived_write_lock(self, tmp_path: Path):
        path = tmp_path / "contention.db"
        result = _create_sqlite_engine(f"sqlite+aiosqlite:///{path}")
        try:
            async with result.engine.begin() as connection:
                await connection.execute(text("CREATE TABLE writes (value INTEGER)"))

            lock = sqlite3.connect(path)
            lock.execute("BEGIN IMMEDIATE")
            lock.execute("INSERT INTO writes VALUES (1)")

            async def write_from_service_connection() -> None:
                async with result.engine.begin() as connection:
                    await connection.execute(text("INSERT INTO writes VALUES (2)"))

            pending_write = asyncio.create_task(write_from_service_connection())
            await asyncio.sleep(0.1)
            assert not pending_write.done()
            lock.commit()
            lock.close()
            await asyncio.wait_for(pending_write, timeout=2)

            async with result.engine.connect() as connection:
                count = (
                    await connection.execute(text("SELECT count(*) FROM writes"))
                ).scalar()
            assert count == 2
        finally:
            await result.dispose()


class TestEngineResult:
    """Tests for EngineResult dataclass."""

    def test_is_sqlite_default(self):
        """is_sqlite defaults to False."""
        from openhands.automation.db import EngineResult

        # Can't easily create a real engine without a database,
        # so just test the default value logic
        assert EngineResult.__dataclass_fields__["is_sqlite"].default is False

    @pytest.mark.asyncio
    async def test_dispose_without_connector(self):
        """Dispose works when connector is None."""
        result = _create_sqlite_engine("sqlite+aiosqlite:///:memory:")
        await result.dispose()  # Should not raise


class TestPostgresSslMode:
    """Tests for PostgreSQL SSL mode mapping."""

    def test_build_asyncpg_connect_args_for_ssl_modes(self):
        assert _build_asyncpg_connect_args(None) == {}
        assert _build_asyncpg_connect_args("") == {}
        assert _build_asyncpg_connect_args("prefer") == {}
        assert _build_asyncpg_connect_args("require") == {"ssl": "require"}
        assert _build_asyncpg_connect_args("disable") == {"ssl": "disable"}

    def test_build_pg8000_connect_args_for_ssl_modes(self):
        assert _build_pg8000_connect_args(None) == {}
        assert _build_pg8000_connect_args("") == {}
        assert _build_pg8000_connect_args("prefer") == {}
        assert _build_pg8000_connect_args("require") == {"ssl_context": True}
        assert _build_pg8000_connect_args("disable") == {"ssl_context": False}

    def test_build_connect_args_rejects_unsupported_ssl_mode(self):
        with pytest.raises(ValueError, match="Unsupported AUTOMATION_DB_SSL_MODE"):
            _build_asyncpg_connect_args("verify-full")

    @pytest.mark.asyncio
    async def test_create_engine_passes_asyncpg_ssl_connect_args(self, monkeypatch):
        captured: dict[str, Any] = {}
        fake_engine: Any = object()

        def fake_create_async_engine(*args: Any, **kwargs: Any) -> Any:
            captured["args"] = args
            captured["kwargs"] = kwargs
            return fake_engine

        monkeypatch.setattr(db_module, "create_async_engine", fake_create_async_engine)
        settings = ServiceSettings(
            db_host="db.example.com",
            db_port=5433,
            db_name="automations",
            db_user="openhands",
            db_pass="secret",
            db_ssl_mode="require",
            db_url="",
            gcp_db_instance=None,
        )

        result = await db_module.create_engine(settings)

        assert result.engine is fake_engine
        url = captured["args"][0]
        assert url.drivername == "postgresql+asyncpg"
        assert url.host == "db.example.com"
        assert url.port == 5433
        assert captured["kwargs"]["connect_args"] == {"ssl": "require"}
        assert captured["kwargs"]["hide_parameters"] is True
        assert captured["kwargs"]["pool_size"] == settings.db_pool_size
        assert captured["kwargs"]["max_overflow"] == settings.db_max_overflow
        assert captured["kwargs"]["pool_recycle"] == settings.db_pool_recycle
        assert captured["kwargs"]["pool_pre_ping"] is True


class TestReadDatabase:
    @pytest.mark.asyncio
    async def test_create_read_engine_returns_none_without_read_config(self):
        settings = ServiceSettings(db_url="sqlite+aiosqlite:///:memory:")

        assert await db_module.create_read_engine(settings) is None

    @pytest.mark.asyncio
    async def test_create_read_engine_uses_read_database_config(self, tmp_path):
        settings = ServiceSettings(
            db_url="sqlite+aiosqlite:///:memory:",
            read_db_url=f"sqlite+aiosqlite:///{tmp_path / 'read.db'}",
        )

        result = await db_module.create_read_engine(settings)

        assert result is not None
        try:
            assert result.is_sqlite is True
            async with result.engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1
        finally:
            await result.dispose()

    @pytest.mark.asyncio
    async def test_get_read_session_falls_back_to_primary_factory(self, tmp_path):
        result = _create_sqlite_engine(f"sqlite+aiosqlite:///{tmp_path / 'primary.db'}")
        try:
            primary_factory = async_sessionmaker(
                result.engine, class_=AsyncSession, expire_on_commit=False
            )
            request = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(session_factory=primary_factory)
                )
            )

            async for session in get_read_session(cast(Any, request)):
                assert isinstance(session, AsyncSession)
                assert await session.scalar(text("SELECT 1")) == 1
        finally:
            await result.dispose()

    @pytest.mark.asyncio
    async def test_get_read_session_uses_configured_read_factory(self, tmp_path):
        result = _create_sqlite_engine(f"sqlite+aiosqlite:///{tmp_path / 'read.db'}")
        try:
            read_factory = async_sessionmaker(
                result.engine, class_=AsyncSession, expire_on_commit=False
            )
            request = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        session_factory=object(),
                        read_session_factory=read_factory,
                    )
                )
            )

            async for session in get_read_session(cast(Any, request)):
                assert await session.scalar(text("SELECT 1")) == 1
        finally:
            await result.dispose()


class TestNormalizeUrlForAlembic:
    """Tests for normalize_url_for_alembic helper function."""

    def test_converts_aiosqlite_to_sqlite(self):
        """Converts sqlite+aiosqlite:// to sqlite://."""
        url = "sqlite+aiosqlite:///test.db"
        assert normalize_url_for_alembic(url) == "sqlite:///test.db"

    def test_converts_aiosqlite_with_absolute_path(self):
        """Converts sqlite+aiosqlite with absolute path."""
        url = "sqlite+aiosqlite:////data/automations.db"
        assert normalize_url_for_alembic(url) == "sqlite:////data/automations.db"

    def test_preserves_plain_sqlite_url(self):
        """Plain sqlite:// URL is unchanged."""
        url = "sqlite:///test.db"
        assert normalize_url_for_alembic(url) == "sqlite:///test.db"

    def test_preserves_postgresql_url(self):
        """PostgreSQL URLs are unchanged."""
        url = "postgresql://user:pass@host/db"
        assert normalize_url_for_alembic(url) == url

    def test_converts_asyncpg_to_pg8000(self):
        """Converts postgresql+asyncpg:// to postgresql+pg8000://."""
        url = "postgresql+asyncpg://user:pass@host/db"
        assert normalize_url_for_alembic(url) == "postgresql+pg8000://user:pass@host/db"

    def test_converts_only_the_asyncpg_driver_prefix(self):
        """A password containing the driver name is left alone."""
        url = "postgresql+asyncpg://user:postgresql+asyncpg@host/db"
        assert normalize_url_for_alembic(url) == (
            "postgresql+pg8000://user:postgresql+asyncpg@host/db"
        )

    def test_preserves_postgresql_psycopg_url(self):
        """Other PostgreSQL drivers are unchanged."""
        url = "postgresql+psycopg2://user:pass@host/db"
        assert normalize_url_for_alembic(url) == url

    def test_handles_memory_database(self):
        """Memory database URL is converted correctly."""
        url = "sqlite+aiosqlite:///:memory:"
        assert normalize_url_for_alembic(url) == "sqlite:///:memory:"

    def test_preserves_empty_url(self):
        """Empty URL is unchanged."""
        assert normalize_url_for_alembic("") == ""


class TestAlembicEngineArgs:
    """Tests for alembic_engine_args, the sync URL + pg8000 TLS args for migrations."""

    def test_plain_asyncpg_url_gets_no_tls_args(self):
        url, connect_args = alembic_engine_args("postgresql+asyncpg://u:p@h/db")
        assert url == "postgresql+pg8000://u:p@h/db"
        assert connect_args == {}

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("require", {"ssl_context": True}),
            ("disable", {"ssl_context": False}),
            ("prefer", {}),
        ],
    )
    def test_ssl_query_param_moves_into_pg8000_connect_args(self, mode, expected):
        url, connect_args = alembic_engine_args(
            f"postgresql+asyncpg://u:p@h/db?ssl={mode}&application_name=mig"
        )
        assert url == "postgresql+pg8000://u:p@h/db?application_name=mig"
        assert connect_args == expected

    @pytest.mark.parametrize("mode", ["verify-full", "sometimes"])
    def test_unsupported_ssl_mode_is_rejected(self, mode):
        with pytest.raises(ValueError, match="Unsupported ssl="):
            alembic_engine_args(f"postgresql+asyncpg://u:p@h/db?ssl={mode}")

    def test_percent_encoded_password_survives(self):
        url, _ = alembic_engine_args(
            "postgresql+asyncpg://u:p%40ss%25w@h/db?ssl=disable"
        )
        assert url == "postgresql+pg8000://u:p%40ss%25w@h/db"

    def test_sqlite_url_is_only_normalized(self):
        assert alembic_engine_args("sqlite+aiosqlite:///x.db?ssl=require") == (
            "sqlite:///x.db?ssl=require",
            {},
        )

    def test_pg8000_accepts_the_result(self):
        url, connect_args = alembic_engine_args(
            "postgresql+asyncpg://u:p@h/db?ssl=require"
        )
        engine = create_engine(url, connect_args=connect_args)
        _, cparams = engine.dialect.create_connect_args(engine.url)
        assert "ssl" not in cparams


class TestSqliteMigrations:
    """Tests for SQLite migration support."""

    def test_migrations_run_on_sqlite(self, monkeypatch):
        """Alembic migrations can run on SQLite via CLI."""
        import subprocess

        # Create a temporary SQLite database
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            db_url = f"sqlite:///{db_path}"

            # Run alembic upgrade head via subprocess with the env var set
            # This ensures the env.py picks up AUTOMATION_DB_URL correctly
            env = os.environ.copy()
            env["AUTOMATION_DB_URL"] = db_url

            result = subprocess.run(
                ["uv", "run", "alembic", "upgrade", "head"],
                env=env,
                capture_output=True,
                text=True,
                cwd=str(PROJECT_ROOT),
            )
            assert result.returncode == 0, f"Alembic upgrade failed: {result.stderr}"

            # Verify tables were created by checking the schema
            from sqlalchemy import create_engine, inspect

            engine = create_engine(db_url)
            inspector = inspect(engine)
            tables = inspector.get_table_names()

            # Verify all expected tables exist
            assert "automations" in tables
            assert "automation_runs" in tables
            assert "tarball_uploads" in tables
            assert "custom_webhooks" in tables
            assert "alembic_version" in tables

            automation_columns = {
                column["name"] for column in inspector.get_columns("automations")
            }
            assert "description" in automation_columns

            run_indexes = {
                index["name"] for index in inspector.get_indexes("automation_runs")
            }
            automation_indexes = {
                index["name"] for index in inspector.get_indexes("automations")
            }
            assert "ix_automation_runs_automation_id" in run_indexes
            assert "ix_automation_runs_status_created_at" in run_indexes
            assert "ix_automation_runs_status_timeout_at" in run_indexes
            assert "ix_automation_runs_timeout_at" not in run_indexes
            assert automation_indexes.isdisjoint(
                {
                    "ix_automations_user_id",
                    "ix_automations_org_id",
                    "ix_automations_enabled",
                    "ix_automations_deleted_at",
                    "ix_automations_last_polled_at",
                }
            )

            run_columns = {
                column["name"] for column in inspector.get_columns("automation_runs")
            }
            assert "cost" in run_columns
            assert "agent_profile_id" in {
                column["name"] for column in inspector.get_columns("automations")
            }

            engine.dispose()
        finally:
            # Clean up
            if os.path.exists(db_path):
                os.unlink(db_path)

    def test_auto_migration_applies_schema(self):
        """Auto-migration on startup creates all required tables.

        This tests the auto-migration behavior added in app.py for SQLite,
        using the normalize_url_for_alembic helper function.
        """
        import subprocess

        # Create a temporary SQLite database
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            # Test the URL normalization helper
            async_url = f"sqlite+aiosqlite:///{db_path}"
            sync_url = normalize_url_for_alembic(async_url)
            assert sync_url == f"sqlite:///{db_path}"

            # Run migrations using subprocess to avoid env.py PostgreSQL defaults
            env = os.environ.copy()
            env["AUTOMATION_DB_URL"] = sync_url

            result = subprocess.run(
                ["uv", "run", "alembic", "upgrade", "head"],
                env=env,
                capture_output=True,
                text=True,
                cwd=str(PROJECT_ROOT),
            )
            assert result.returncode == 0, f"Alembic upgrade failed: {result.stderr}"

            # Verify tables were created
            from sqlalchemy import create_engine, inspect

            engine = create_engine(sync_url)
            inspector = inspect(engine)
            tables = inspector.get_table_names()

            assert "automations" in tables
            assert "automation_runs" in tables
            assert "tarball_uploads" in tables
            assert "alembic_version" in tables

            engine.dispose()
        finally:
            if os.path.exists(db_path):
                os.unlink(db_path)

    def test_auto_migration_error_handling(self):
        """Migration failure returns non-zero exit code.

        This tests that migration failures are properly propagated.
        """
        import subprocess

        # Use an invalid database path that will cause a migration error
        env = os.environ.copy()
        # Path that doesn't exist and can't be created
        env["AUTOMATION_DB_URL"] = "sqlite:////nonexistent/path/test.db"

        result = subprocess.run(
            ["uv", "run", "alembic", "upgrade", "head"],
            env=env,
            capture_output=True,
            text=True,
            cwd=str(PROJECT_ROOT),
        )
        # The migration should fail (non-zero exit code)
        assert result.returncode != 0


async def test_sql_bind_logging_hides_webhook_secrets(tmp_path, caplog):
    """Even SQL INFO logging must not expose a provider-issued token."""
    result = _create_sqlite_engine(f"sqlite+aiosqlite:///{tmp_path / 'secret-log.db'}")
    try:
        with caplog.at_level("INFO", logger="sqlalchemy.engine"):
            async with result.engine.begin() as connection:
                await connection.execute(text("CREATE TABLE secret_probe (value TEXT)"))
                await connection.execute(
                    text("INSERT INTO secret_probe VALUES (:value)"),
                    {"value": "synthetic-provider-token-do-not-log"},
                )
        assert "synthetic-provider-token-do-not-log" not in caplog.text
        assert "SQL parameters hidden" in caplog.text
    finally:
        await result.dispose()
