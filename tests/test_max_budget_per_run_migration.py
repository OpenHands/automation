"""Migration 045: existing automations and runs stay uncapped."""

import os
import sqlite3
import subprocess
import uuid

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from openhands.automation.models import Automation, AutomationRun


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


def test_existing_rows_have_no_cap_and_the_downgrade_drops_it(tmp_path):
    db_path = str(tmp_path / "budget.db")
    db_url = f"sqlite:///{db_path}"
    _alembic(db_url, "upgrade", "044")
    automation_id = uuid.uuid4()
    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO automations (id, user_id, created_by_user_id, org_id, name,"
            " trigger, tarball_path, entrypoint, enabled)"
            " VALUES (?,?,?,?,?,?,?,?,1)",
            (
                automation_id.hex,
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                "legacy",
                "{}",
                "s3://bucket/code.tar.gz",
                "run",
            ),
        )
        con.execute(
            "INSERT INTO automation_runs (id, automation_id, status, trigger_source)"
            " VALUES (?,?,?,?)",
            (uuid.uuid4().hex, automation_id.hex, "COMPLETED", "manual"),
        )
    _alembic(db_url, "upgrade", "head")

    engine = create_engine(db_url)
    with Session(engine) as session:
        automation = session.scalars(select(Automation)).one()
        run = session.scalars(select(AutomationRun)).one()
        assert automation.max_budget_per_run is None
        assert run.max_budget_per_run is None
        automation.max_budget_per_run = 1.25
        session.commit()
        session.refresh(automation)
        assert automation.max_budget_per_run == 1.25
    engine.dispose()

    _alembic(db_url, "downgrade", "044")
    with sqlite3.connect(db_path) as con:
        for table in ("automations", "automation_runs"):
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            assert "max_budget_per_run" not in columns
