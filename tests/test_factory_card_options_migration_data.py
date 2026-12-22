"""Migration 054 moves placement options out of the layout and back, on both DBs."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from openhands.automation.schemas import FactoryPagePlacement


ROOT = Path(__file__).resolve().parents[1]


def migrate(url: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "AUTOMATION_DB_URL": url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    # The service's logger writes to stdout.
    return result.stdout + result.stderr


@pytest.fixture(params=["sqlite", "postgresql"])
def db_url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'options-054.db'}"
        return
    server = (
        request.getfixturevalue("postgres_container")
        .get_connection_url()
        .replace("postgresql+psycopg2://", "postgresql+pg8000://")
    )
    name = f"migration_054_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield server.rsplit("/", 1)[0] + f"/{name}"
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


def _uuid(engine, value: uuid.UUID):
    # SQLite stores a Uuid as 32 hex digits; PostgreSQL has a native type.
    return value.hex if engine.dialect.name == "sqlite" else value


def _json(value) -> Any:
    # SQLite returns JSON columns read with text() as strings.
    return value if not isinstance(value, str) else json.loads(value)


SPEC = {
    "kind": "factory_spec",
    "identifier": "s",
    "factory_plugin": {"source": "github:OpenHands/extensions"},
    "manifest": {"name": "S"},
    "metrics": {
        "cards": [
            {
                "id": "merged-prs",
                "type": "metric",
                "title": "Merged",
                "query": {"key": "merged_prs", "operation": "sum"},
            },
            {
                "id": "open-prs",
                "type": "table",
                "title": "Open",
                "query": {"key": "open_prs"},
            },
        ]
    },
}
ARRANGED = [
    {
        "card_id": "merged-prs",
        "placement_id": "total",
        "view": {"size": "large", "title": "Merged this week", "window": "7d"},
    },
    {
        "card_id": "merged-prs",
        "placement_id": "bars",
        "view": {"group_by": "day", "footer": "count", "chart": "sparkline"},
    },
    {"card_id": "platform:runs", "view": {"size": "small"}},
]


class World:
    def __init__(self, url: str):
        self.engine = create_engine(url, hide_parameters=True)
        self.arranged = uuid.uuid4()
        self.reset = uuid.uuid4()
        self.unarranged = uuid.uuid4()

    def seed_053(self) -> None:
        with self.engine.begin() as conn:
            for factory_id, spec in (
                (self.arranged, SPEC),
                (self.reset, None),
                (self.unarranged, SPEC),
            ):
                conn.execute(
                    text(
                        "INSERT INTO factories (id, org_id, name, outcome_keys, "
                        "spec_metadata) VALUES (:id, :org, 'F', :keys, :spec)"
                    ),
                    {
                        "id": _uuid(self.engine, factory_id),
                        "org": _uuid(self.engine, uuid.uuid4()),
                        "keys": json.dumps({"merged_prs": {"type": "number"}}),
                        "spec": None if spec is None else json.dumps(spec),
                    },
                )
            for factory_id, cards, version in (
                (self.arranged, ARRANGED, 3),
                (self.reset, None, 2),
            ):
                conn.execute(
                    text(
                        "INSERT INTO factory_pages (factory_id, page_id, cards, "
                        "version) VALUES (:id, 'default', :cards, :version)"
                    ),
                    {
                        "id": _uuid(self.engine, factory_id),
                        "cards": None if cards is None else json.dumps(cards),
                        "version": version,
                    },
                )

    def pages(self) -> dict[uuid.UUID, tuple[list | None, int]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT factory_id, cards, version FROM factory_pages")
            ).all()
        return {
            self._id(factory_id): (_json(cards), version)
            for factory_id, cards, version in rows
        }

    def options(self) -> dict[tuple[uuid.UUID, str], tuple[str, dict]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT factory_id, placement_id, card_id, options "
                    "FROM factory_page_card_options"
                )
            ).all()
        return {
            (self._id(factory_id), placement): (card, _json(options))
            for factory_id, placement, card, options in rows
        }

    def add_option(self, factory_id, placement, card, options) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO factory_page_card_options (factory_id, page_id, "
                    "placement_id, card_id, options) "
                    "VALUES (:id, 'default', :placement, :card, :options)"
                ),
                {
                    "id": _uuid(self.engine, factory_id),
                    "placement": placement,
                    "card": card,
                    "options": json.dumps(options),
                },
            )

    @staticmethod
    def _id(value) -> uuid.UUID:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


PLATFORM_LAYOUT = [
    {"card_id": card_id, "view": {}}
    for card_id in (
        "platform:runs",
        "platform:completed",
        "platform:failed",
        "platform:success-rate",
        "platform:runs-per-day",
    )
]


def test_upgrade_moves_options_and_downgrade_writes_them_back(db_url):
    world = World(db_url)
    try:
        migrate(db_url, "upgrade", "053")
        world.seed_053()

        migrate(db_url, "upgrade", "054")

        # The layout keeps which placements, their order and their size.
        assert world.pages() == {
            world.arranged: (
                [
                    {
                        "card_id": "merged-prs",
                        "placement_id": "total",
                        "view": {"size": "large"},
                    },
                    {"card_id": "merged-prs", "placement_id": "bars", "view": {}},
                    {"card_id": "platform:runs", "view": {"size": "small"}},
                ],
                3,
            ),
            world.reset: (None, 2),
        }
        assert world.options() == {
            (world.arranged, "total"): (
                "merged-prs",
                {"title": "Merged this week", "window": "7d"},
            ),
            (world.arranged, "bars"): (
                "merged-prs",
                {"group_by": "day", "footer": "count", "chart": "sparkline"},
            ),
        }

        # What this branch can write that 2.2.0 cannot read, and options of pages
        # with no stored placements.
        with world.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE factory_page_card_options SET options = :options "
                    "WHERE placement_id = 'total'"
                ),
                {
                    "options": json.dumps(
                        {
                            "title": "Merged this week",
                            "window": "7d",
                            "max_rows": 50,
                            "pinned": True,
                        }
                    )
                },
            )
        world.add_option(world.arranged, "gone", "merged-prs", {"window": "24h"})
        world.add_option(world.reset, "platform:runs", "platform:runs", {"title": "R"})
        world.add_option(
            world.unarranged, "merged-prs", "merged-prs", {"window": "30d"}
        )

        logged = migrate(db_url, "downgrade", "053")

        pages = world.pages()
        assert pages[world.arranged] == (
            [
                {
                    "card_id": "merged-prs",
                    "placement_id": "total",
                    "view": {
                        "size": "large",
                        "title": "Merged this week",
                        "window": "7d",
                    },
                },
                {
                    "card_id": "merged-prs",
                    "placement_id": "bars",
                    "view": {
                        "group_by": "day",
                        "footer": "count",
                        "chart": "sparkline",
                    },
                },
                {"card_id": "platform:runs", "view": {"size": "small"}},
            ],
            4,
        )
        # A page reset to the default gets the default layout Canvas drew.
        assert pages[world.reset] == (
            [
                {"card_id": "platform:runs", "view": {"title": "R"}},
                *PLATFORM_LAYOUT[1:],
            ],
            3,
        )
        # The table card has no table.v1 key, so Canvas did not draw it.
        assert pages[world.unarranged] == (
            [{"card_id": "merged-prs", "view": {"window": "30d"}}],
            1,
        )
        for cards, _version in pages.values():
            for placement in cards or []:
                FactoryPagePlacement.model_validate(placement)
        assert "max_rows=50" in logged and "pinned=True" in logged
        assert "'gone'" in logged
        with world.engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "053"
            )

        # And back again: the round trip keeps every option 2.2.0 kept.
        migrate(db_url, "upgrade", "054")
        assert world.options() == {
            (world.arranged, "total"): (
                "merged-prs",
                {"title": "Merged this week", "window": "7d"},
            ),
            (world.arranged, "bars"): (
                "merged-prs",
                {"group_by": "day", "footer": "count", "chart": "sparkline"},
            ),
            (world.reset, "platform:runs"): ("platform:runs", {"title": "R"}),
            (world.unarranged, "merged-prs"): ("merged-prs", {"window": "30d"}),
        }
        assert world.pages()[world.unarranged] == (
            [{"card_id": "merged-prs", "view": {}}],
            1,
        )
    finally:
        world.engine.dispose()


def test_upgrade_leaves_a_layout_2_2_0_could_not_have_written(db_url):
    world = World(db_url)
    try:
        migrate(db_url, "upgrade", "053")
        world.seed_053()
        odd = [
            {"card_id": "merged-prs", "view": {"window": "7d"}},
            {"card_id": "merged-prs", "view": {"window": "30d"}},
            {"view": {"title": "No card"}},
            "not a placement",
        ]
        with world.engine.begin() as conn:
            conn.execute(
                text("UPDATE factory_pages SET cards = :cards WHERE version = 3"),
                {"cards": json.dumps(odd)},
            )

        logged = migrate(db_url, "upgrade", "054")

        # The first placement of the card moves; the repeat and the placement
        # without a card stay as they were, and the upgrade says so.
        assert world.pages()[world.arranged][0] == [
            {"card_id": "merged-prs", "view": {}},
            *odd[1:],
        ]
        assert world.options() == {
            (world.arranged, "merged-prs"): ("merged-prs", {"window": "7d"})
        }
        assert "repeats one" in logged
    finally:
        world.engine.dispose()


def test_downgrade_does_not_put_a_made_up_placement_in_the_default_layout(db_url):
    world = World(db_url)
    try:
        migrate(db_url, "upgrade", "053")
        world.seed_053()
        migrate(db_url, "upgrade", "054")
        # Rows an earlier build of this branch stored for ids that are not cards.
        for factory_id in (world.unarranged, world.reset):
            for made_up in ("platform:runs-2", "platform:nope"):
                world.add_option(factory_id, made_up, made_up, {"window": "7d"})
        world.add_option(
            world.unarranged, "merged-prs", "merged-prs", {"window": "30d"}
        )
        world.add_option(
            world.reset, "platform:failed", "platform:failed", {"title": "F"}
        )
        logged = migrate(db_url, "downgrade", "053")

        pages = world.pages()
        assert pages[world.unarranged] == (
            [{"card_id": "merged-prs", "view": {"window": "30d"}}],
            1,
        )
        reset_layout = pages[world.reset][0]
        assert reset_layout is not None
        assert [p["card_id"] for p in reset_layout] == [
            "platform:runs",
            "platform:completed",
            "platform:failed",
            "platform:success-rate",
            "platform:runs-per-day",
        ]
        assert reset_layout[2]["view"] == {"title": "F"}
        assert "'platform:runs-2'" in logged and "'platform:nope'" in logged
        assert "it is not on the page's layout" in logged
    finally:
        world.engine.dispose()
