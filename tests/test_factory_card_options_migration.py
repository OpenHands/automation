"""Migration 054: the saved options of each card placement."""

import os
import sqlite3
import subprocess
import uuid

from alembic.config import Config
from alembic.script import ScriptDirectory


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


def test_there_is_one_head_and_it_includes_this_migration():
    config = Config(os.path.join(PROJECT_ROOT, "alembic.ini"))
    config.set_main_option("script_location", os.path.join(PROJECT_ROOT, "migrations"))
    script = ScriptDirectory.from_config(config)
    (head,) = script.get_heads()
    assert "054" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_a_released_schema_upgrades_and_options_go_with_their_factory(tmp_path):
    db_path = str(tmp_path / "options.db")
    db_url = f"sqlite:///{db_path}"
    _alembic(db_url, "upgrade", "053")
    factory_id = uuid.uuid4().hex
    with sqlite3.connect(db_path) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO factories (id, org_id, name, outcome_keys) VALUES (?,?,?,?)",
            (factory_id, uuid.uuid4().hex, "F", "{}"),
        )
        con.execute(
            "INSERT INTO factory_pages (factory_id, page_id, cards, version)"
            " VALUES (?,?,?,?)",
            (factory_id, "default", '[{"card_id":"a","view":{}}]', 1),
        )

    _alembic(db_url, "upgrade", "head")

    with sqlite3.connect(db_path) as con:
        con.execute("PRAGMA foreign_keys=ON")
        assert con.execute(
            "SELECT count(*) FROM factory_page_card_options"
        ).fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM factory_pages").fetchone() == (1,)
        con.execute(
            "INSERT INTO factory_page_card_options"
            " (factory_id, page_id, placement_id, card_id, options) VALUES (?,?,?,?,?)",
            (factory_id, "default", "a", "a", '{"window":"7d"}'),
        )
        con.execute("DELETE FROM factories WHERE id = ?", (factory_id,))
        assert con.execute(
            "SELECT count(*) FROM factory_page_card_options"
        ).fetchone() == (0,)

    _alembic(db_url, "downgrade", "053")
    with sqlite3.connect(db_path) as con:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master")}
    assert "factory_page_card_options" not in tables
