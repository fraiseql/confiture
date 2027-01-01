"""A generated down drops an extension or a schema only when its up created it.

``CREATE EXTENSION IF NOT EXISTS`` and ``CREATE SCHEMA IF NOT EXISTS`` do nothing
where the object exists, and then it is someone else's. ``migrate up`` records
what appeared while the up ran; the down asks that record, in its own SQL, so a
down run by hand asks it too.
"""

from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from confiture.cli.main import app
from confiture.core import sql_lexer
from confiture.core.differ import SchemaDiffer
from confiture.core.migration_generator import MigrationGenerator

pytestmark = pytest.mark.integration

runner = CliRunner()

TREE = "CREATE EXTENSION IF NOT EXISTS unaccent;\nCREATE SCHEMA IF NOT EXISTS app;\n"
VERSION = "20260101000000"


def _migration(tmp_path: Path) -> tuple[list[str], Path]:
    """The CLI's common arguments, and the generated down file."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    up = MigrationGenerator(migrations_dir=migrations).generate_sql(
        SchemaDiffer().compare("", TREE), name="adopt", version=VERSION
    )
    return ["--migrations-dir", str(migrations)], up.with_name(
        up.name.replace(".up.sql", ".down.sql")
    )


def _config(tmp_path: Path, url: str) -> list[str]:
    config = tmp_path / "local.yaml"
    config.write_text(f"name: test\ndatabase_url: {url}\n")
    return ["--config", str(config)]


def _held(url: str) -> tuple[bool, bool]:
    """Whether the database holds the extension, and the schema."""
    with psycopg.connect(url) as conn:
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'unaccent'),"
            " EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'app')"
        ).fetchone()
    assert row is not None
    return row[0], row[1]


def _run(url: str, sql: str) -> None:
    """*sql* as a deployer runs a file by hand: each statement, in autocommit."""
    with psycopg.connect(url, autocommit=True) as conn:
        for statement in sql_lexer.split_statements(sql):
            if sql_lexer.code_text(statement).text.strip():
                conn.execute(statement)


def _invoke(*args: str) -> None:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output


def test_the_down_drops_what_the_up_created(tmp_path: Path, fresh_database: str) -> None:
    common, _ = _migration(tmp_path)
    common += _config(tmp_path, fresh_database)

    _invoke("migrate", "up", *common)
    with psycopg.connect(fresh_database) as conn:
        row = conn.execute(
            "SELECT created_extensions, created_schemas FROM tb_confiture WHERE version = %s",
            (VERSION,),
        ).fetchone()
    assert row == (["unaccent"], ["app"])
    assert _held(fresh_database) == (True, True)

    _invoke("migrate", "down", *common)

    assert _held(fresh_database) == (False, False)


def test_the_down_leaves_what_was_there_before_the_up(tmp_path: Path, fresh_database: str) -> None:
    _run(fresh_database, TREE)
    common, _ = _migration(tmp_path)
    common += _config(tmp_path, fresh_database)

    _invoke("migrate", "up", *common)
    _invoke("migrate", "down", *common)

    assert _held(fresh_database) == (True, True)


def test_a_down_run_by_hand_with_no_ledger_drops_nothing(
    tmp_path: Path, fresh_database: str
) -> None:
    _run(fresh_database, TREE)
    _, down = _migration(tmp_path)

    _run(fresh_database, down.read_text())

    assert _held(fresh_database) == (True, True)


def test_a_down_run_by_hand_reads_the_ledger_migrate_up_wrote(
    tmp_path: Path, fresh_database: str
) -> None:
    common, down = _migration(tmp_path)
    _invoke("migrate", "up", *common, *_config(tmp_path, fresh_database))

    _run(fresh_database, down.read_text())

    assert _held(fresh_database) == (False, False)


def test_a_ledger_from_before_the_record_drops_nothing(tmp_path: Path, fresh_database: str) -> None:
    common, down = _migration(tmp_path)
    _invoke("migrate", "up", *common, *_config(tmp_path, fresh_database))
    _run(
        fresh_database,
        "ALTER TABLE tb_confiture DROP COLUMN created_extensions, DROP COLUMN created_schemas;",
    )

    _run(fresh_database, down.read_text())

    assert _held(fresh_database) == (True, True)
