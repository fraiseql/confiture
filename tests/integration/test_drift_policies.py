"""Drift reports any difference in a policy as critical.

A policy is an access rule. One the database defines otherwise — its command, its
roles, permissive or restrictive, its ``USING`` or its ``WITH CHECK`` — or one the
database holds on a table the tree declares and the tree does not, is critical at
both tiers, and ``confiture drift`` exits non-zero on it. Without a scratch server
the two ``USING`` / ``WITH CHECK`` expressions are compared as the database's own
server reads them, so a spelling PostgreSQL stores otherwise is no difference.
"""

import uuid
from collections.abc import Callable
from pathlib import Path

import psycopg
import psycopg.sql
import pytest
from tests.conftest import drop_roles
from typer.testing import CliRunner

from confiture.cli.main import app
from confiture.core.drift import SchemaDriftDetector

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
    url = make_database("confiture_policies")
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
    "replacement",
    [
        "CREATE POLICY own_docs ON app.tb_doc USING (true)",
        "CREATE POLICY own_docs ON app.tb_doc USING (owner = session_user)",
        "CREATE POLICY own_docs ON app.tb_doc FOR SELECT USING (owner = current_user)",
        "CREATE POLICY own_docs ON app.tb_doc AS RESTRICTIVE USING (owner = current_user)",
        "CREATE POLICY own_docs ON app.tb_doc TO pg_read_all_data USING (owner = current_user)",
        "CREATE POLICY own_docs ON app.tb_doc USING (owner = current_user) WITH CHECK (true)",
    ],
)
def test_a_policy_the_database_defines_otherwise_is_critical(
    replacement: str,
    tmp_path: Path,
    fresh_database_factory: Callable[[str], str],
    scratch: str | None,
) -> None:
    url = _built(fresh_database_factory, "DROP POLICY own_docs ON app.tb_doc", replacement)
    assert _items(url, _tree(tmp_path), scratch) == [
        ("object_definition_mismatch", "critical", None, "tb_doc.own_docs")
    ]


def test_a_policy_spelled_otherwise_is_the_same_policy(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    """``(owner = CURRENT_USER)`` is what PostgreSQL stores for ``owner = current_user``."""
    tree = _tree(
        tmp_path,
        TREE.replace(
            "USING (owner = current_user)", "FOR ALL TO PUBLIC USING ((OWNER = CURRENT_USER))"
        ),
    )
    assert _items(_built(fresh_database_factory), tree, scratch) == []


def test_a_stray_policy_on_a_declared_table_is_critical(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    url = _built(fresh_database_factory, "CREATE POLICY stray ON app.tb_doc USING (true)")
    assert _items(url, _tree(tmp_path), scratch) == [
        ("extra_object", "critical", None, "tb_doc.stray")
    ]


def test_drift_exits_non_zero_on_a_permissive_stray_policy(
    tmp_path: Path, fresh_database_factory: Callable[[str], str]
) -> None:
    url = _built(fresh_database_factory, "CREATE POLICY stray ON app.tb_doc USING (true)")
    config = tmp_path / "local.yaml"
    config.write_text(f"name: test\ndatabase_url: {url}\n")
    result = runner.invoke(
        app, ["drift", "--config", str(config), "--schema", str(_tree(tmp_path))]
    )
    assert result.exit_code == 1, result.output


def test_a_policy_the_server_cannot_plan_is_critical_and_says_what_to_do(
    tmp_path: Path, fresh_database_factory: Callable[[str], str]
) -> None:
    """A role without ``SELECT`` on the table cannot plan its expressions: drift fails closed.

    An unproven policy is not a matching one: it is critical, and the message says
    why and how to get a verdict (``SELECT`` for the role, or a scratch server).
    """
    url = _built(
        fresh_database_factory,
        "DROP POLICY own_docs ON app.tb_doc",
        "CREATE POLICY own_docs ON app.tb_doc USING (owner = session_user)",
    )
    role = f"confiture_no_select_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(psycopg.sql.SQL("CREATE ROLE {}").format(psycopg.sql.Identifier(role)))
        admin.execute(
            psycopg.sql.SQL("GRANT USAGE ON SCHEMA app TO {}").format(psycopg.sql.Identifier(role))
        )
        try:
            with psycopg.connect(url) as conn:
                conn.execute(psycopg.sql.SQL("SET ROLE {}").format(psycopg.sql.Identifier(role)))
                report = SchemaDriftDetector(conn).compare_with_schema_file(str(_tree(tmp_path)))
        finally:
            drop_roles(admin, role)
    (item,) = report.drift_items
    assert (item.drift_type.value, item.severity.value) == (
        "object_definition_mismatch",
        "critical",
    )
    assert "could not be compared" in item.message
    assert "GRANT SELECT ON app.tb_doc" in item.message
    assert "scratch_url" in item.message
