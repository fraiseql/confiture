"""Drift and ``migrate diff`` see a table's row-level security.

A table's ``ENABLE`` / ``FORCE ROW LEVEL SECURITY`` (``pg_class.relrowsecurity`` /
``relforcerowsecurity``) is part of what the table is: switched off, every policy on
it is inert and every row readable. So either switch differing between the tree and
the database is ``row_security_mismatch``, critical, at both tiers, and ``migrate
diff`` writes the ``ALTER TABLE`` that puts it back.
"""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from confiture.cli.main import app
from confiture.core.differ import CATALOGUED, SchemaDiffer
from confiture.core.differ_sql import DifferSQLGenerator
from confiture.core.drift import SchemaDriftDetector
from confiture.core.schema_change import RowSecurityChanged
from confiture.core.schema_read import read_text
from confiture.core.schema_sources import database_side

runner = CliRunner()

TREE = """
CREATE SCHEMA app;
CREATE TABLE app.tb_doc (id bigint PRIMARY KEY, owner text, tenant int);
ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;
CREATE POLICY own_docs ON app.tb_doc USING (owner = current_user);
CREATE TABLE app.tb_open (id bigint PRIMARY KEY);
"""

Item = tuple[str, str, str | None, str | None]


def _built(make_database: Callable[[str], str], *statements: str) -> str:
    url = make_database("confiture_rls")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(TREE)
        for statement in statements:
            conn.execute(statement)
    return url


def _items(url: str, tree: Path, scratch_url: str | None = None) -> list[Item]:
    with psycopg.connect(url) as conn:
        detector = SchemaDriftDetector(conn, scratch_url=scratch_url)
        report = detector.compare_with_schema_file(str(tree))
    return sorted(
        (
            i.drift_type.value,
            i.severity.value,
            i.subject.relation if i.subject else None,
            i.subject.name if i.subject else None,
        )
        for i in report.drift_items
    )


def _tree(tmp_path: Path, sql: str = TREE) -> Path:
    path = tmp_path / "schema.sql"
    path.write_text(sql)
    return path


@pytest.fixture(params=["structural", "materialised"])
def scratch(request: pytest.FixtureRequest, test_db_url: str) -> str | None:
    """Both tiers: no scratch server, and the test server as one."""
    return None if request.param == "structural" else test_db_url


def test_a_database_built_from_the_tree_has_no_drift(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    assert _items(_built(fresh_database_factory), _tree(tmp_path), scratch) == []


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY",
        "ALTER TABLE app.tb_doc NO FORCE ROW LEVEL SECURITY",
    ],
)
def test_row_security_switched_off_in_the_database_is_critical(
    statement: str,
    tmp_path: Path,
    fresh_database_factory: Callable[[str], str],
    scratch: str | None,
) -> None:
    url = _built(fresh_database_factory, statement)
    assert _items(url, _tree(tmp_path), scratch) == [
        ("row_security_mismatch", "critical", "tb_doc", None)
    ]


def test_row_security_switched_on_in_the_database_is_critical(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    url = _built(fresh_database_factory, "ALTER TABLE app.tb_open ENABLE ROW LEVEL SECURITY")
    assert _items(url, _tree(tmp_path), scratch) == [
        ("row_security_mismatch", "critical", "tb_open", None)
    ]


def test_a_tree_that_lost_its_enable_is_critical(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    tree = _tree(tmp_path, TREE.replace("ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;", ""))
    assert _items(_built(fresh_database_factory), tree, scratch) == [
        ("row_security_mismatch", "critical", "tb_doc", None)
    ]


def test_a_later_disable_in_the_tree_is_read(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    """The tree's last word on a table is what it declares, as PostgreSQL applies it."""
    tree = _tree(tmp_path, TREE + "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY;\n")
    url = _built(fresh_database_factory, "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY")
    assert _items(url, tree, scratch) == []


def test_drift_exits_non_zero_when_row_security_is_off(
    tmp_path: Path, fresh_database_factory: Callable[[str], str]
) -> None:
    url = _built(fresh_database_factory, "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY")
    config = tmp_path / "local.yaml"
    config.write_text(f"name: test\ndatabase_url: {url}\n")
    result = runner.invoke(
        app, ["drift", "--config", str(config), "--schema", str(_tree(tmp_path))]
    )
    assert result.exit_code == 1, result.output


def test_the_diff_from_the_database_switches_row_security_back_on(
    fresh_database_factory: Callable[[str], str],
) -> None:
    url = _built(
        fresh_database_factory,
        "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY",
        "ALTER TABLE app.tb_doc NO FORCE ROW LEVEL SECURITY",
    )
    read = read_text(TREE)
    diff = SchemaDiffer().compare_sides(
        database_side(url, against=read.model),
        SchemaDiffer().parse_schema(TREE),
        replace(CATALOGUED, author="new"),
    )
    changes = [c for c in diff.changes if isinstance(c, RowSecurityChanged)]
    assert [(c.table.name, c.enabled, c.forced) for c in changes] == [("tb_doc", True, True)]
    generator = DifferSQLGenerator()
    sql = "".join(filter(None, (generator.generate_up(c) for c in diff.changes)))
    assert "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;" in sql
    assert "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;" in sql
