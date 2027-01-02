"""Migration 055: automations that already exist do not accept broadcast events."""

import os
import sqlite3
import subprocess
import uuid

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from openhands.automation.models import Automation


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _alembic(db_url: str, *args: str) -> None:
    env = os.environ.copy()
    env["AUTOMATION_DB_URL"] = db_url
    result = subprocess.run(
        ["uv", "run", "alembic", *args],
        env=env,
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
    )
    assert result.returncode == 0, f"alembic {args} failed: {result.stderr}"


def test_there_is_one_head_and_it_is_this_migration():
    config = Config(os.path.join(PROJECT_ROOT, "alembic.ini"))
    config.set_main_option("script_location", os.path.join(PROJECT_ROOT, "migrations"))
    assert ScriptDirectory.from_config(config).get_heads() == ["055"]


def test_only_automations_created_after_the_upgrade_accept_broadcast_events(tmp_path):
    db_path = str(tmp_path / "broadcast.db")
    db_url = f"sqlite:///{db_path}"
    _alembic(db_url, "upgrade", "054")
    existing_id = uuid.uuid4()
    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO automations (id, user_id, created_by_user_id, org_id, name,"
            " trigger, tarball_path, entrypoint, enabled)"
            " VALUES (?,?,?,?,?,?,?,?,1)",
            (
                existing_id.hex,
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                "existing",
                '{"type": "event", "source": "github", "on": "*"}',
                "s3://bucket/code.tar.gz",
                "run",
            ),
        )
    _alembic(db_url, "upgrade", "head")

    engine = create_engine(db_url)
    with Session(engine) as session:
        existing = session.scalars(select(Automation)).one()
        assert existing.accepts_broadcast_events is False
        created = Automation(
            user_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="created after the upgrade",
            trigger={"type": "event", "source": "github", "on": "*"},
            tarball_path="s3://bucket/code.tar.gz",
            entrypoint="run",
        )
        session.add(created)
        session.commit()
        session.refresh(created)
        assert created.accepts_broadcast_events is True
    engine.dispose()

    _alembic(db_url, "downgrade", "054")
    with sqlite3.connect(db_path) as con:
        columns = {row[1] for row in con.execute("PRAGMA table_info(automations)")}
        assert "accepts_broadcast_events" not in columns
